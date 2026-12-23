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
LOCAL = '127.0.0.1'
log = logging.getLogger('bridge')

async def pump(src, dst):
    while data := await src.read(65536):
        dst.write(data)
        await dst.drain()

def upgrade(header):
    fields = {}
    for line in header.split(b'\r\n')[1:]:
        k, _, v = line.partition(b':')
        fields[k.lower()] = v.strip()
    return fields.get(b'upgrade', b'').lower() == b'websocket'

async def open_route(target, request):
    reader, writer = await aio.open_connection(*target, limit=16384)
    try:
        writer.write(request)
        await writer.drain()
        reply = await reader.readuntil(b'\r\n\r\n')
        if not reply.startswith(b'HTTP/1.1 101 ') or not upgrade(reply):
            raise ConnectionError('Upgrade refused')
        return reader, writer, reply
    except BaseException:
        writer.close()
        raise

class Switch:
    def __init__(self, primary, backup):
        self.primary, self.backup = primary, backup
        self.retry_at = 0
        self.count = 0
        self.open = {'t3': 0, 'tailscale': 0}

    async def connect(self, request):
        # Only the initial WebSocket upgrade may be retried. Never replay application data.
        if time.monotonic() >= self.retry_at:
            try:
                result = await aio.wait_for(open_route(self.primary, request), 4.5)
                self.retry_at = 0
                return 't3', result
            except (OSError, aio.IncompleteReadError, aio.LimitOverrunError) as exc:
                self.retry_at = time.monotonic() + 5
                log.info('T3 unavailable (%s), trying Tailscale', type(exc).__name__)
        try:
            return 'tailscale', await aio.wait_for(open_route(self.backup, request), 6)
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
            request = await aio.wait_for(reader.readuntil(b'\r\n\r\n'), 5)
            if not request.startswith(b'GET ') or not upgrade(request):
                return
            route, (remote, upstream, reply) = await self.connect(request)
            self.open[route] += 1
            log.info('connected %s active=%s', route, self.open)
            writer.write(reply)
            await writer.drain()
            tasks = [aio.create_task(pump(reader, upstream)), aio.create_task(pump(remote, writer))]
            await aio.wait(tasks, return_when=aio.FIRST_COMPLETED)
        except (OSError, aio.IncompleteReadError, aio.LimitOverrunError) as exc:
            log.info('connection closed (%s)', type(exc).__name__)
        finally:
            self.count -= 1
            writer.close()
            if upstream:
                upstream.close()
                self.open[route] -= 1
                log.info('released %s active=%s', route, self.open)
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
            state = 'unchanged (' + type(exc).__name__ + ')'
        if last != state:
            log.info('desktop add-on: %s', state)
            last = state
        await aio.sleep(120)

async def main():
    config = json.loads((ROOT / 'bridge.json').read_text(encoding='utf-8-sig'))
    host = ipaddress.ip_address(config['tailnet'])
    if host not in ipaddress.ip_network('100.64.0.0/10'):
        raise ValueError('Expected a Tailscale address')
    ports = (config['entry'], config['forward'], config['remote'])
    if len(set(ports)) != 3 or not all(1024 <= n <= 65535 for n in ports):
        raise ValueError('Expected three separate unprivileged ports')
    switch = Switch((LOCAL, ports[1]), (str(host), ports[2]))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        if sys.platform == 'win32':
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((LOCAL, ports[0]))
        sock.setblocking(False)
        async with await aio.start_server(switch.client, sock=sock, limit=16384) as server:
            log.info('listening on loopback %s; preferred T3 port %s', *ports[:2])
            if config.get('updateWhenClosed') is True:
                await aio.gather(server.serve_forever(), watch_desktop())
            else:
                await server.serve_forever()

if __name__ == '__main__':
    handler = logging.handlers.RotatingFileHandler(ROOT / 'bridge.log', maxBytes=512000, backupCount=2)
    handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        aio.run(main())
    except Exception as exc:
        log.error('startup failed (%s)', type(exc).__name__)
        sys.exit(1)
