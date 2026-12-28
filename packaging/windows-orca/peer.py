"""Dedicated T3 peer. A single DPAPI-protected renewable pairing, no desktop process."""

import asyncio
import base64
import ctypes
import datetime
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from websockets.asyncio.client import connect

ROOT = Path(__file__).resolve().parent
# Reuse the original deployment's protected state without copying or rotating its key.
STATE = ROOT / "peer.dpapi"
if not STATE.exists() and (ROOT / "thailand-peer.dpapi").is_file():
    STATE = ROOT / "thailand-peer.dpapi"
PROFILE = Path.home() / ".t3/userdata/fixed-forward.json"
SCOPE = "terminal:operate"
ACCESS = "urn:ietf:params:oauth:token-type:access_token"
BOOT = "urn:t3:params:oauth:token-type:environment-bootstrap"
log = logging.getLogger("bridge")


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def protect(data, encrypt):
    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buf))
    dst = Blob()
    lib = ctypes.windll.crypt32
    fn = lib.CryptProtectData if encrypt else lib.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError("Windows user protection unavailable")
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def persist(path, data):
    blob = protect(json.dumps(data).encode(), True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(blob)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def proof(key, url, token=None):
    p = key.public_key().public_numbers()
    header = dict(
        typ="dpop+jwt",
        alg="ES256",
        jwk=dict(kty="EC", crv="P-256", x=b64(p.x.to_bytes(32)), y=b64(p.y.to_bytes(32))),
    )
    claims = dict(htu=url, htm="POST", jti=str(uuid.uuid4()), iat=int(time.time()))
    if token:
        claims["ath"] = b64(hashlib.sha256(token.encode()).digest())
    body = ".".join(b64(json.dumps(x, separators=(",", ":")).encode()) for x in (header, claims))
    r, s = utils.decode_dss_signature(key.sign(body.encode(), ec.ECDSA(hashes.SHA256())))
    return body + "." + b64(r.to_bytes(32) + s.to_bytes(32))


class DirectConnect(connect):
    def process_redirect(self, exc):
        # No forwarding of a ticket to a redirect target.
        return exc


class Peer:
    def __init__(self, data=None, path=STATE):
        self.path = path
        if data is None:
            data = json.loads(protect(path.read_bytes(), False))
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+\.t3coderelay\.com", data["origin"]):
            raise ValueError("Invalid T3 Connect origin")
        fixed = json.loads(PROFILE.read_text("utf-8-sig"))
        if data["id"] != fixed["environmentId"] or fixed["remotePort"] != 6768:
            raise ValueError("Environment changed")
        self.data = data
        self.key = serialization.load_der_private_key(base64.b64decode(data["key"]), password=None)
        self.lock = asyncio.Lock()
        self.ticket = None
        self.until = 0
        self.http = httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False)
        self.dirty = False

    async def exchange(self, pairing=None):
        url = self.data["origin"] + "/oauth/token"
        payload = dict(
            grant_type="urn:ietf:params:oauth:grant-type:token-exchange",
            requested_token_type=ACCESS,
            subject_token_type=BOOT if pairing else ACCESS,
            subject_token=pairing or self.data["token"],
        )
        if pairing:
            payload.update(scope=SCOPE, client_label="Orca Bridge", client_os="Windows")
        res = await self.http.post(url, headers={"DPoP": proof(self.key, url)}, data=payload)
        res.raise_for_status()
        d = res.json()
        if d["token_type"] != "DPoP" or d["scope"].split() != [SCOPE]:
            raise ValueError("Unexpected grant")
        self.data.update(token=d["access_token"], expires=time.time() + int(d["expires_in"]))
        self.dirty = True
        self.save()
        log.info("dedicated T3 session %s", "paired" if pairing else "renewed")

    def save(self):
        if self.dirty:
            persist(self.path, self.data)
            self.dirty = False

    async def media(self):
        async with self.lock:
            self.save()
            if self.data["expires"] < time.time() + 600:
                await self.exchange()
            if self.ticket and self.until > time.time() + 30:
                return self.ticket
            url = self.data["origin"] + "/api/auth/websocket-ticket/media"
            token = self.data["token"]
            res = await self.http.post(
                url, headers={"Authorization": "DPoP " + token, "DPoP": proof(self.key, url, token)}
            )
            res.raise_for_status()
            d = res.json()
            self.until = datetime.datetime.fromisoformat(d["expiresAt"]).timestamp()
            self.ticket = d["ticket"]
            return self.ticket

    async def keep_ready(self):
        delay = 5
        while True:
            try:
                await self.media()
                if delay != 5:
                    log.info("T3 peer ready again")
                delay = 5
                await asyncio.sleep(
                    max(
                        10,
                        min(
                            300, self.until - time.time() - 25, self.data["expires"] - time.time() - 590
                        ),
                    )
                )
            except Exception as exc:
                log.warning("T3 renewal deferred (%s)", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(300, delay * 2)

    async def dial(self):
        ticket = await self.media()
        url = (
            "wss://"
            + self.data["origin"][8:]
            + "/api/preview/tunnel?"
            + urlencode({"port": 6768, "wsTicket": ticket})
        )
        try:
            return await DirectConnect(
                url,
                proxy=None,
                compression=None,
                close_timeout=1,
                open_timeout=6,
                ping_interval=25,
                ping_timeout=35,
                max_size=2**20,
                max_queue=8,
            )
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
                self.until = 0
            raise
