"""A loopback-only WebSocket upgrade switch. The Orca endpoints retain their own E2EE."""

import asyncio as aio
import ipaddress
import json
import logging
import logging.handlers
import pathlib
import socket
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent
LOCAL = "127.0.0.1"
log = logging.getLogger("bridge")


async def pump(src, dst):
    while data := await src.read(65536):
        dst.write(data)
        await dst.drain()


def upgrade(header):
    fields = {}
    for line in header.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        fields[k.lower()] = v.strip()
    return fields.get(b"upgrade", b"").lower() == b"websocket"


async def open_route(target, request):
    reader, writer = await aio.open_connection(*target, limit=16384)
    try:
        writer.write(request)
        await writer.drain()
        reply = await reader.readuntil(b"\r\n\r\n")
        if not reply.startswith(b"HTTP/1.1 101 ") or not upgrade(reply):
            raise ConnectionError("Upgrade refused")
        return reader, writer, reply
    except BaseException:
        writer.close()
        raise


class Tunnel:
    """Expose the T3 binary WebSocket as an ordered, backpressured byte stream."""

    def __init__(self, ws):
        self.ws = ws
        self.buf = bytearray()
        self.pending = None

    async def read(self, size):
        if not self.buf:
            while not self.buf:
                data = await self.ws.recv()
                if not isinstance(data, bytes):
                    raise ConnectionError("Expected binary tunnel")
                self.buf.extend(data)
        chunk = bytes(self.buf[:size])
        del self.buf[:size]
        return chunk

    def write(self, data):
        self.pending = data

    async def drain(self):
        data, self.pending = self.pending, None
        await self.ws.send(data)

    def close(self):
        task = aio.create_task(self.ws.close())
        closing.add(task)
        task.add_done_callback(closing.discard)


closing = set()


async def open_peer(peer, request):
    if peer is None:
        raise ConnectionError("Peer not ready")
    tunnel = Tunnel(await peer.dial())
    try:
        tunnel.write(request)
        await tunnel.drain()
        header = bytearray()
        while True:
            header.extend(await tunnel.read(16384))
            end = header.find(b"\r\n\r\n")
            if end > 16384 or (end == -1 and len(header) > 16384):
                raise ConnectionError("Large upgrade")
            if end != -1:
                reply = bytes(header[: end + 4])
                if not reply.startswith(b"HTTP/1.1 101 ") or not upgrade(reply):
                    raise ConnectionError("Upgrade refused")
                tunnel.buf[:0] = header[end + 4 :]
                return tunnel, tunnel, reply
    except BaseException:
        tunnel.close()
        raise


async def maintain_peer(switch):
    # Keep Tailscale operational even if a dependency is unavailable or re-pairing is due.
    while True:
        try:
            from peer import Peer

            client = Peer()
            switch.primary = client
            log.info("independent T3 peer loaded")
            try:
                await client.keep_ready()
            finally:
                switch.primary = None
                await client.http.aclose()
        except Exception as exc:
            log.warning("T3 peer unavailable (%s)", type(exc).__name__)
            await aio.sleep(60)


def independent(config, root=None):
    if root is None:
        root = ROOT
    # Existing installations predate the flag. Keep their desktop route until enrolled.
    return config.get(
        "independent", (root / "thailand-peer.dpapi").is_file() or (root / "peer.dpapi").is_file()
    )


class Switch:
    def __init__(self, primary, backup):
        self.primary, self.backup = primary, backup
        self.retry_at = 0
        self.count = 0
        self.open = {"t3": 0, "tailscale": 0}

    async def connect(self, request):
        # Only the initial WebSocket upgrade may be retried. Never replay application data.
        if time.monotonic() >= self.retry_at:
            try:
                route = open_route if isinstance(self.primary, tuple) else open_peer
                result = await aio.wait_for(route(self.primary, request), 4.5)
                self.retry_at = 0
                return "t3", result
            except Exception as exc:
                self.retry_at = time.monotonic() + 5
                log.info("T3 unavailable (%s), trying Tailscale", type(exc).__name__)
        try:
            return "tailscale", await aio.wait_for(open_route(self.backup, request), 6)
        except (OSError, aio.IncompleteReadError, aio.LimitOverrunError):
            self.retry_at = 0
            raise

    async def client(self, reader, writer):
        if self.count >= 96:
            writer.close()
            return
        self.count += 1
        upstream = route = None
        tasks = []
        try:
            request = await aio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            if not request.startswith(b"GET ") or not upgrade(request):
                return
            route, (remote, upstream, reply) = await self.connect(request)
            self.open[route] += 1
            log.info("connected %s active=%s", route, self.open)
            writer.write(reply)
            await writer.drain()
            tasks = [aio.create_task(pump(reader, upstream)), aio.create_task(pump(remote, writer))]
            await aio.wait(tasks, return_when=aio.FIRST_COMPLETED)
        except Exception as exc:
            log.info("connection closed (%s)", type(exc).__name__)
        finally:
            self.count -= 1
            writer.close()
            if upstream:
                upstream.close()
                self.open[route] -= 1
                log.info("released %s active=%s", route, self.open)
            for task in tasks:
                task.cancel()
            await aio.gather(*tasks, return_exceptions=True)


async def watch_desktop():
    from desktop_addon import update

    last = None
    while True:
        try:
            state = await aio.to_thread(update, ROOT)
        except Exception as exc:
            state = "unchanged (" + type(exc).__name__ + ")"
        if last != state:
            log.info("desktop add-on: %s", state)
            last = state
        await aio.sleep(120)


async def main():
    config = json.loads((ROOT / "bridge.json").read_text(encoding="utf-8-sig"))
    host = ipaddress.ip_address(config["tailnet"])
    if host not in ipaddress.ip_network("100.64.0.0/10"):
        raise ValueError("Expected a Tailscale address")
    ports = (config["entry"], config["forward"], config["remote"])
    if len(set(ports)) != 3 or not all(1024 <= n <= 65535 for n in ports):
        raise ValueError("Expected three separate unprivileged ports")
    dedicated = independent(config)
    if dedicated and ports[2] != 6768:
        raise ValueError("The independent peer expects Orca on port 6768")
    switch = Switch(None if dedicated else (LOCAL, ports[1]), (str(host), ports[2]))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sys.platform == "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # A stopped Windows task may release its exclusive listener a few seconds later.
        for attempt in range(61):
            try:
                sock.bind((LOCAL, ports[0]))
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in (10048, 10013) or attempt == 60:
                    raise
                if not attempt:
                    log.info("waiting for exclusive listener release")
                await aio.sleep(0.25)
        sock.setblocking(False)
        async with await aio.start_server(switch.client, sock=sock, limit=16384) as server:
            log.info(
                "listening on loopback %s; T3 primary=%s",
                ports[0],
                "independent" if dedicated else "desktop",
            )
            tasks = [server.serve_forever()]
            if dedicated:
                tasks.append(maintain_peer(switch))
            if config.get("updateWhenClosed") is True:
                tasks.append(watch_desktop())
            await aio.gather(*tasks)


if __name__ == "__main__":
    handler = logging.handlers.RotatingFileHandler(ROOT / "bridge.log", maxBytes=512000, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        aio.run(main())
    except Exception as exc:
        log.error("startup failed (%s, code=%s)", type(exc).__name__, getattr(exc, "winerror", None))
        sys.exit(1)
