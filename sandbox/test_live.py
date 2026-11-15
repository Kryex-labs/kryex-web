"""Uploads, the terminal, and answers that survive a dropped connection -- test [LV], against a FRESH running sandbox
(docker run ... -p 127.0.0.1:18080:8080 -e SANDBOX_TOKEN=test-token-123; start this within a few seconds of it).

    python sandbox/test_live.py <container> [ws://127.0.0.1:18080/ws] [token]

  LV1 a page that drops and comes back with the same page id gets the answer that came meanwhile; another page id
      doesn't
  LV2 upload: begin/chunk/end -> the file under /data/uploads with the right bytes; a name can't climb out
      ("../../etc/x" stays inside); over 50 MB refused; a chunk out of order refused; an unfinished upload isn't kept
  LV3 terminal: a real shell (echo comes back as output), list() returns its recent output, cwd outside /data falls
      back inside, kill -> exit event; nothing listens on a new port
"""
import asyncio
import base64
import json
import subprocess
import sys
import time

from websockets.asyncio.client import connect

CONTAINER = sys.argv[1] if len(sys.argv) > 1 else "kx-t1"
URL = sys.argv[2] if len(sys.argv) > 2 else "ws://127.0.0.1:18080/ws"
TOKEN = sys.argv[3] if len(sys.argv) > 3 else "test-token-123"
ok = True


def check(cond, label, detail=""):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  {str(detail)[:300]}"))


def sh(cmd):
    return subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", cmd], capture_output=True, text=True).stdout


def hdr(page=""):
    h = {"Authorization": f"Bearer {TOKEN}"}
    if page:
        h["X-Kryex-Page"] = page
    return h


async def call(ws, rid, path, body=None, timeout=30, events=None):
    await ws.send(json.dumps({"command": "rpc", "id": rid, "method": "POST", "path": path, "body": body or {}}))
    while True:
        f = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if f.get("id") == rid and f.get("type") in ("response", "error"):
            return f
        if events is not None:
            events.append(f)


async def lv1():
    page = "pageAAAA1111"
    # The backend is still starting: the answer to this call can only come after we've gone.
    async with connect(URL, additional_headers=hdr(page), max_size=64 * 1024 * 1024) as ws:
        await ws.send(json.dumps({"command": "rpc", "id": "slow1", "method": "POST", "path": "/models/list", "body": {}}))
    await asyncio.sleep(1)
    async with connect(URL, additional_headers=hdr("pageBBBB2222"), max_size=64 * 1024 * 1024) as other:
        got_other = []
        try:
            while True:
                f = json.loads(await asyncio.wait_for(other.recv(), 3))
                got_other.append(f.get("id"))
        except asyncio.TimeoutError:
            pass
    # wait for the backend to be up, then come back as the same page
    end = time.time() + 90
    seen = None
    async with connect(URL, additional_headers=hdr(page), max_size=64 * 1024 * 1024) as ws:
        while time.time() < end and seen is None:
            try:
                f = json.loads(await asyncio.wait_for(ws.recv(), 5))
            except asyncio.TimeoutError:
                continue
            if f.get("id") == "slow1":
                seen = f
    check(seen is not None and seen.get("status") == 200,
          "LV1 the same page, back after a drop, gets the answer that came while it was away", seen)
    check("slow1" not in got_other, "LV1 another page id never gets it", got_other)


async def lv2(ws):
    data = bytes(range(256)) * 20000        # ~5 MB: more than one chunk
    r = await call(ws, "u1", "/kxweb/upload/begin", {"name": "../../etc/Report Q3.pdf", "size": len(data)})
    uid, path = (r.get("body") or {}).get("id"), (r.get("body") or {}).get("path", "")
    check(r.get("status") == 200 and path.startswith("/data/uploads/") and "/etc/" not in path and path.endswith("Report Q3.pdf"),
          "LV2a begin: the file lands in /data/uploads under its cleaned name", r)
    off = 0
    for i in range(0, len(data), 3 * 1024 * 1024):
        part = data[i:i + 3 * 1024 * 1024]
        rr = await call(ws, f"u2{i}", "/kxweb/upload/chunk", {"id": uid, "offset": off, "b64": base64.b64encode(part).decode()})
        off += len(part)
    e = await call(ws, "u3", "/kxweb/upload/end", {"id": uid})
    size = sh(f"stat -c %s '{path}'").strip()
    digest_in = sh(f"sha256sum '{path}' | cut -c1-64").strip()
    import hashlib
    check(e.get("status") == 200 and size == str(len(data)) and digest_in == hashlib.sha256(data).hexdigest(),
          "LV2b chunks -> the exact bytes on the machine", (e, size))
    big = await call(ws, "u4", "/kxweb/upload/begin", {"name": "huge.bin", "size": 51 * 1024 * 1024})
    check(big.get("status") == 413, "LV2c over 50 MB refused", big)
    r = await call(ws, "u5", "/kxweb/upload/begin", {"name": "x.txt", "size": 10})
    bad = await call(ws, "u6", "/kxweb/upload/chunk", {"id": r["body"]["id"], "offset": 5, "b64": base64.b64encode(b"hello").decode()})
    check(bad.get("status") == 400, "LV2d a chunk out of order refused", bad)
    r = await call(ws, "u7", "/kxweb/upload/begin", {"name": "half.txt", "size": 10})
    await call(ws, "u8", "/kxweb/upload/chunk", {"id": r["body"]["id"], "offset": 0, "b64": base64.b64encode(b"hello").decode()})
    half = await call(ws, "u9", "/kxweb/upload/end", {"id": r["body"]["id"]})
    left = sh(f"ls '{r['body']['path']}' '{r['body']['path']}.part' 2>/dev/null")
    check(half.get("status") == 400 and not left.strip(), "LV2e an unfinished upload is refused and nothing is kept", (half, left))


async def lv3(ws):
    ports_before = sh("cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk '$4==\"0A\"' | wc -l").strip()
    ev = []
    r = await call(ws, "t1", "/kxweb/term/create", {"convId": "c-test", "cwd": "/etc", "cols": 100, "rows": 30}, events=ev)
    tid = (r.get("body") or {}).get("termId")
    check(r.get("status") == 200 and tid and (r["body"].get("cwd") or "").startswith("/data"),
          "LV3a a shell starts; a cwd outside /data falls back inside", r)
    await call(ws, "t2", "/kxweb/term/write", {"termId": tid, "data": "echo kx-$((40+2))\r"}, events=ev)
    out, end = "", time.time() + 15
    while "kx-42" not in out and time.time() < end:
        try:
            f = json.loads(await asyncio.wait_for(ws.recv(), 3))
        except asyncio.TimeoutError:
            continue
        ev.append(f)
        out = "".join(x.get("data", "") for x in ev if x.get("type") == "kx_term" and x.get("termId") == tid)
    check("kx-42" in out, "LV3b typed command runs; its output comes back", out[-200:])
    lst = await call(ws, "t3", "/kxweb/term/list", {"convId": "c-test"})
    terms = (lst.get("body") or {}).get("terms") or []
    check(terms and "kx-42" in terms[0].get("buffer", ""), "LV3c list() returns the terminal with its recent output", lst)
    ports_after = sh("cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk '$4==\"0A\"' | wc -l").strip()
    check(ports_before == ports_after, "LV3d no new listening port", (ports_before, ports_after))
    await call(ws, "t4", "/kxweb/term/kill", {"termId": tid})
    exited, end = False, time.time() + 10
    while not exited and time.time() < end:
        try:
            f = json.loads(await asyncio.wait_for(ws.recv(), 3))
        except asyncio.TimeoutError:
            continue
        exited = f.get("type") == "kx_term" and f.get("event") == "exit" and f.get("termId") == tid
    check(exited, "LV3e kill -> the shell exits and says so")


async def main():
    await lv1()
    async with connect(URL, additional_headers=hdr("pageCCCC3333"), max_size=64 * 1024 * 1024) as ws:
        await lv2(ws)
        await lv3(ws)


asyncio.run(main())
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
