"""Exercise real Orca WebSocket handshakes on an isolated, ephemeral loopback listener."""

import asyncio as a
import json
from pathlib import Path

import bridge
import peer
from websockets.asyncio.client import connect


async def main():
    cfg = json.loads((Path(__file__).resolve().parent / "bridge.json").read_text("utf-8-sig"))
    import time

    client = peer.Peer()
    if client.data["expires"] < time.time() + 660:
        raise RuntimeError("Allow the live service to renew first")
    switch = bridge.Switch(client, (cfg["tailnet"], cfg["remote"]))
    async with await a.start_server(switch.client, "127.0.0.1", 0) as server:
        url = "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
        try:
            async with connect(url, proxy=None) as one:
                assert switch.open == dict(t3=1, tailscale=0), switch.open
                print("Primary 101; desktop independent")
                switch.primary = None
                async with connect(url, proxy=None) as two:
                    assert switch.open == dict(t3=1, tailscale=1), switch.open
                    print("Forced primary outage: Tailscale 101")
                    switch.retry_at = 0
                    switch.primary = client
                    async with connect(url, proxy=None) as three:
                        assert switch.open == dict(t3=2, tailscale=1), switch.open
                        for conn in (one, two, three):
                            await a.wait_for(await conn.ping(), 3)
                        print("Recovered primary; both originals still respond")
        finally:
            await client.http.aclose()
            await a.sleep(0.5)


if __name__ == "__main__":
    a.run(a.wait_for(main(), 30))
