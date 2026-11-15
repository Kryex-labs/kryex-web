"""Checks a running sandbox (docker run ... -p 127.0.0.1:18080:8080 -e SANDBOX_TOKEN=test-token-123).

    python sandbox/test_sandboxd.py [ws://127.0.0.1:18080/ws] [token]

1. no token / wrong token -> refused (401) before any WebSocket opens
2. right token -> backend-ready, and real RPCs answered by the Kryex backend
3. frames that aren't the bridge's rpc shape (e.g. a forged local_key) are dropped, not forwarded
4. a newer connection replaces the older one (close code 4000)
"""
import asyncio
import json
import sys

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:18080/ws"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token-123"
ok = True


def check(cond, label):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + label)


async def refused(headers):
    try:
        async with connect(URL, additional_headers=headers):
            return False
    except InvalidStatus as e:
        return e.response.status_code == 401


async def rpc(ws, rid, path, body=None, timeout=20):
    await ws.send(json.dumps({"command": "rpc", "id": rid, "method": "POST", "path": path, "body": body or {}}))
    while True:
        f = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if f.get("id") == rid and f.get("type") in ("response", "error"):
            return f


async def main():
    check(await refused({}), "no token is refused")
    check(await refused({"Authorization": "Bearer wrong"}), "wrong token is refused")

    auth = {"Authorization": f"Bearer {TOKEN}"}
    async with connect(URL, additional_headers=auth, max_size=64 * 1024 * 1024) as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), 30))
        check(first == {"type": "host_event", "event": "backend-ready"}, "backend-ready on connect")

        r = await rpc(ws, "t1", "/models/list")
        models = (r.get("body") or {}).get("models") or []
        check(r.get("status") == 200, f"/models/list answered by the backend ({len(models)} models)")

        r = await rpc(ws, "t2", "/code/sessions/list", {"limit": 5, "offset": 0})
        check(r.get("status") == 200, "/code/sessions/list answered")

        # A forged frame: not the rpc shape. Must be dropped (no reply, no effect).
        await ws.send(json.dumps({"type": "local_key", "key": "AAAA", "source": "attacker"}))
        await ws.send("not json")
        await ws.send(json.dumps({"command": "openExternalUrl", "url": "https://evil.example"}))
        r = await rpc(ws, "t3", "/models/list")
        check(r.get("status") == 200, "backend unaffected by forged frames")

        async with connect(URL, additional_headers=auth) as ws2:
            await asyncio.wait_for(ws2.recv(), 10)
            try:
                await asyncio.wait_for(ws.recv(), 5)
                replaced = False
            except ConnectionClosed as e:
                replaced = e.rcvd is not None and e.rcvd.code == 4000
            check(replaced, "newer connection replaces the older one")
    print("ALL PASS" if ok else "SOME FAILED")
    sys.exit(0 if ok else 1)


asyncio.run(main())
