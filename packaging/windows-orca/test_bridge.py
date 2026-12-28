import asyncio as a
import base64
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import bridge
import httpx
import peer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

REQ = b"GET / HTTP/1.1\r\nUpgrade: websocket\r\n\r\n"
OK = b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n\r\n"


class Fake:
    def __init__(self, response):
        self.chunks = a.Queue()
        for data in response:
            self.chunks.put_nowait(data)
        self.sent = []
        self.closed = a.Event()
        self.received = a.Event()
        self.reading = a.Event()

    async def send(self, data):
        self.sent.append(data)
        if data != REQ:
            self.received.set()

    async def recv(self):
        self.reading.set()
        return await self.chunks.get()

    async def close(self):
        self.closed.set()


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_desktop_without_enrollment(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(bridge, "ROOT", Path(folder)):
            self.assertFalse(bridge.independent({}))
            self.assertTrue(bridge.independent({"independent": True}))
            (Path(folder) / "thailand-peer.dpapi").touch()
            self.assertTrue(bridge.independent({}))
            self.assertFalse(bridge.independent({"independent": False}))
        dest = ("127.0.0.1", 16769)
        with patch.object(bridge, "open_route", new=AsyncMock(return_value="accepted")) as route:
            self.assertEqual(await bridge.Switch(dest, None).connect(REQ), ("t3", "accepted"))
            route.assert_awaited_once_with(dest, REQ)

    async def test_fragmented_coalesced(self):
        ws = Fake([OK[:7], OK[7:] + b"abc" + b"x" * 65537])
        r, w, reply = await bridge.open_peer(AsyncMock(dial=AsyncMock(return_value=ws)), REQ)
        self.assertEqual(reply, OK)
        self.assertEqual(await r.read(3), b"abc")
        self.assertEqual(await r.read(65537), b"x" * 65537)
        w.write(b"next")
        await w.drain()
        self.assertEqual(ws.sent, [REQ, b"next"])
        w.close()
        await a.wait_for(ws.closed.wait(), 2)

    async def test_bad_upgrade_falls_back(self):
        for response in [b"HTTP/1.1 502 Bad\r\n\r\n", b"y" * 16390, "text"]:
            ws = Fake([response])
            switch = bridge.Switch(AsyncMock(dial=AsyncMock(return_value=ws)), ("backup", 1))
            with patch.object(bridge, "open_route", new=AsyncMock(return_value="fallback")) as backup:
                self.assertEqual(await switch.connect(REQ), ("tailscale", "fallback"))
                backup.assert_awaited_once_with(("backup", 1), REQ)
                self.assertGreater(switch.retry_at, time.monotonic())
            await a.wait_for(ws.closed.wait(), 2)

    async def test_cancel_closes(self):
        ws = Fake([])
        opening = a.create_task(bridge.open_peer(AsyncMock(dial=AsyncMock(return_value=ws)), REQ))
        await a.wait_for(ws.reading.wait(), 2)
        opening.cancel()
        with self.assertRaises(a.CancelledError):
            await opening
        await a.wait_for(ws.closed.wait(), 2)

    async def test_no_replay(self):
        ws = Fake([OK, b"answer"])
        switch = bridge.Switch(AsyncMock(dial=AsyncMock(return_value=ws)), ("backup", 1))
        async with await a.start_server(switch.client, "127.0.0.1", 0) as server:
            with patch.object(bridge, "open_route", new=AsyncMock()) as backup:
                r, w = await a.open_connection(*server.sockets[0].getsockname())
                w.write(REQ + b"only once")
                self.assertEqual(await a.wait_for(r.readexactly(len(OK) + 6), 2), OK + b"answer")
                await a.wait_for(ws.received.wait(), 2)
                w.close()
                await w.wait_closed()
                await a.wait_for(ws.closed.wait(), 2)
                self.assertEqual(ws.sent, [REQ, b"only once"])
                backup.assert_not_awaited()

    async def test_offline_peer(self):
        switch = bridge.Switch(None, ("backup", 1))
        with patch.object(bridge, "open_route", new=AsyncMock(return_value="open")):
            self.assertEqual(await switch.connect(REQ), ("tailscale", "open"))


class PeerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state"
        profile = Path(tmp.name) / "fixed.json"
        profile.write_text(json.dumps(dict(environmentId="test", remotePort=6768)))
        pt = patch.object(peer, "PROFILE", profile)
        pt.start()
        self.addCleanup(pt.stop)
        k = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
        self.data = dict(
            key=base64.b64encode(k).decode(),
            origin="https://test.t3coderelay.com",
            id="test",
            token="private-test-token",
            expires=0,
        )
        peer.persist(self.path, self.data)
        self.client = peer.Peer(path=self.path)
        self.addAsyncCleanup(self.client.http.aclose)

    async def test_protected_storage(self):
        self.assertNotIn(b"private-test-token", self.path.read_bytes())
        self.assertEqual(self.client.data, self.data)
        with patch.object(peer.os, "replace", side_effect=OSError):
            with self.assertRaises(OSError):
                peer.persist(self.path, dict(self.data, token="other"))
        self.assertEqual(json.loads(peer.protect(self.path.read_bytes(), False)), self.data)

    async def test_reject_changed_identity(self):
        for fields in [
            dict(id="changed"),
            dict(origin="https://test.t3coderelay.com.example.org"),
            dict(origin="http://test.t3coderelay.com"),
        ]:
            with self.assertRaises(ValueError):
                peer.Peer(dict(self.data, **fields), self.path)

    async def test_rotation_singleflight(self):
        calls = []

        def mock(req):
            calls.append(req.url.path)
            self.assertIn("dpop", req.headers)
            if req.url.path == "/oauth/token":
                return httpx.Response(
                    200,
                    json=dict(token_type="DPoP", scope=peer.SCOPE, access_token="new", expires_in=3600),
                )
            self.assertEqual(req.headers["Authorization"], "DPoP new")
            return httpx.Response(200, json=dict(ticket="media", expiresAt="2099-01-01T00:00:00Z"))

        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            with patch.object(self.client, "http", http):
                self.assertEqual(
                    await a.gather(*(self.client.media() for _ in range(8))), ["media"] * 8
                )
        self.assertEqual(calls, ["/oauth/token", "/api/auth/websocket-ticket/media"])
        self.assertEqual(json.loads(peer.protect(self.path.read_bytes(), False))["token"], "new")

    async def test_revocation_no_privilege_expansion(self):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(401))
        ) as http:
            with patch.object(self.client, "http", http):
                with self.assertRaises(httpx.HTTPStatusError):
                    await self.client.media()
        self.assertEqual(json.loads(peer.protect(self.path.read_bytes(), False)), self.data)


if __name__ == "__main__":
    unittest.main()
