"""Enroll only the selected Windows Orca bridge. Never log credentials or terminal contents."""

import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import peer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

PROFILE = Path.home() / ".t3/userdata"
ORCA = Path(os.environ["LOCALAPPDATA"]) / "Programs/orca/resources/bin/orca.exe"


def call(*args):
    p = subprocess.run(
        [ORCA, *args, "--environment", environment_name, "--json"],
        capture_output=True,
        timeout=40,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    d = json.loads(p.stdout)
    if not d.get("ok"):
        raise RuntimeError("Orca " + args[0] + " failed: " + str(d.get("error", {}).get("code")))
    return d["result"]


def remote(script):
    saved = json.loads(
        (Path(os.environ["APPDATA"]) / "orca/orca-environments.json").read_text(encoding="utf-8")
    )
    (target,) = [e for e in saved["environments"] if e["name"] == environment_name]
    r = call("status")["runtime"]
    if r["runtimeId"] != target["runtimeId"] or not r["reachable"]:
        raise ValueError("Remote identity mismatch")
    w = next(
        w for w in call("worktree", "list")["worktrees"] if w["isMainWorktree"] and not w["isArchived"]
    )
    # Return only metadata and (during enrollment) a one-use envelope encrypted for this process.
    body = (
        "$ErrorActionPreference='Stop';try{"
        + script
        + """;$s=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($result|ConvertTo-Json -Compress)));Write-Output ('ORCABEFORE'+$s+'ORCAAFTER')}catch{Write-Output 'ORCAFAILED'}"""
    )
    command = (
        "powershell.exe -NoProfile -NonInteractive -EncodedCommand "
        + base64.b64encode(body.encode("utf-16-le")).decode()
    )
    h = call(
        "terminal",
        "create",
        "--worktree",
        "id:" + w["id"],
        "--title",
        "Orca bridge setup",
        "--command",
        command,
    )["terminal"]["handle"]
    try:
        for _ in range(5):
            time.sleep(0.8)
            d = call("terminal", "read", "--terminal", h)
            raw = "".join(d["terminal"]["tail"])
            raw = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", raw)
            raw = re.sub(r"\\[rn]|\s", "", raw)
            m = re.search("ORCABEFORE([A-Za-z0-9+/=]+)ORCAAFTER", raw)
            if m:
                return json.loads(base64.b64decode(m[1]))
            if "ORCAFAILED" in raw:
                raise RuntimeError("Remote setup failed")
        raise RuntimeError("No response " + str(list(d)))
    finally:
        try:
            call("terminal", "close", "--terminal", h)
        except Exception:
            print("Check setup terminal closure")


def discover():
    data = remote(r"""
    $u=Join-Path $HOME '.t3\userdata'
    $r=Get-Content (Join-Path $u 'server-runtime.json') -Raw|ConvertFrom-Json
    $e=(Get-Content (Join-Path $u 'environment-id') -Raw).Trim()
    $result=@{id=$e;version=$r.serverVersion;host=$r.connectTunnel.hostname;offline=$r.connectTunnel.unreachable}
    """)
    config = json.loads((PROFILE / "fixed-forward.json").read_text("utf-8-sig"))
    print(
        "Remote T3",
        data["version"],
        "offline",
        data["offline"],
        "matched",
        data["id"] == config["environmentId"],
    )
    if data["id"] != config["environmentId"] or not re.fullmatch(
        r"[a-zA-Z0-9.-]+\.t3coderelay\.com", data["host"]
    ):
        raise ValueError("Unexpected endpoint")
    origin = "https://" + data["host"]
    with httpx.Client(timeout=12, trust_env=False) as c:
        r = c.get(origin + "/.well-known/t3/environment")
        print("Relay endpoint descriptor", r.status_code)
        if r.status_code != 200 or r.json()["environmentId"] != data["id"]:
            raise ValueError("Remote T3 identity not confirmed")
    return origin, data["id"]


def enroll():
    if peer.STATE.exists():
        raise ValueError("Already paired")
    origin, environment = discover()
    box = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    modulus = base64.b64encode(box.public_key().public_numbers().n.to_bytes(384)).decode()
    # Only the public key travels to the remote shell. No credential is printed in its terminal.
    d = remote(
        r"""
    $u=Join-Path $HOME '.t3'
    $r=Get-Content (Join-Path $u 'userdata\server-runtime.json') -Raw|ConvertFrom-Json
    if($r.connectTunnel.hostname -ne 'HOSTNAME' -or $r.serverVersion -notmatch '^\d+\.\d+\.\d+$'){throw 'Server changed'}
    $app=Join-Path $u ('runtime\versions\'+$r.serverVersion+'\t3.exe')
    if(!(Test-Path -LiteralPath $app)){throw 'No matching T3 CLI'}
    $rsa=[Security.Cryptography.RSACng]::new()
    $rsa.FromXmlString('<RSAKeyValue><Modulus>MODULUS</Modulus><Exponent>AQAB</Exponent></RSAKeyValue>')
    $d=(& $app auth pairing create --scope terminal:operate --ttl 3m --label Orca-Bridge --json 2>$null | Out-String | ConvertFrom-Json)
    if(!$d.credential -or ($d.scopes -join ',') -ne 'terminal:operate'){throw 'Incorrect grant'}
    $result=@{envelope=[Convert]::ToBase64String($rsa.Encrypt([Text.Encoding]::UTF8.GetBytes($d.credential),[Security.Cryptography.RSAEncryptionPadding]::OaepSHA256))}
    """.replace("HOSTNAME", origin[8:]).replace("MODULUS", modulus)
    )
    token = box.decrypt(
        base64.b64decode(d["envelope"]),
        padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    ).decode()
    key = ec.generate_private_key(ec.SECP256R1())
    k = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return dict(id=environment, origin=origin, key=base64.b64encode(k).decode()), token


async def test():
    if not peer.STATE.exists():
        if not options.pair:
            raise ValueError("Pass --pair to enroll")
        data, token = enroll()
        client = peer.Peer(data)
        await client.exchange(token)
        print("Saved dedicated pairing")
    else:
        client = peer.Peer()
        if client.data["expires"] < time.time() + 660:
            raise RuntimeError("Allow the live service to renew first")
    try:
        await client.media()
        print("Media ticket OK")
        ws = await client.dial()
        print("T3 WebSocket OK")
        await ws.close()
    finally:
        await client.http.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--pair", action="store_true", help="Create one scoped peer using a paired Windows Orca host"
    )
    parser.add_argument("--environment", help="Saved Orca host name for initial pairing")
    options = parser.parse_args()
    environment_name = options.environment
    if options.pair and not environment_name:
        parser.error("--pair requires --environment")
    try:
        asyncio.run(test())
    except Exception as e:
        print("Failed", type(e).__name__, getattr(getattr(e, "response", None), "status_code", None))
        if type(e) is RuntimeError:
            print(str(e)[:80])
        if isinstance(e, httpx.HTTPStatusError):
            print("API", e.request.url.path)
            try:
                print(
                    "error type",
                    re.sub("[^a-zA-Z_ -]", "", str(e.response.json().get("error", "")))[:45],
                )
            except Exception:
                pass
        sys.exit(1)
