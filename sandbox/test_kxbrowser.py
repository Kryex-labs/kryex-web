"""The Code tab's cloud browser, against a running sandbox -- test [KB] (sandbox/kxbrowser.py, security review items).

    docker run ... -p 127.0.0.1:18080:8080 -e SANDBOX_TOKEN=test-token-123 ... ; python sandbox/test_kxbrowser.py <container>

  KB1 it works: a page loads with the load / navigate / title events; a script runs; a screenshot comes back
  KB2 DevTools over a pipe: Chromium listens on NO TCP port (only sandboxd's 8080 is listening)
  KB3 a page inside the browser can't reach sandboxd: WebSocket / HTTP to 127.0.0.1:8080 refused (browser Origin)
  KB4 only http(s) pages: file://, chrome://, view-source:, javascript: refused
  KB5 popups a page opens are closed (and noted in its console)
  KB6 downloads denied: nothing is written
  KB7 throwaway profile: deleted when the last tab closes
  KB8 the DevTools allow-list: anything else refused
"""
import asyncio
import json
import subprocess
import sys

from websockets.asyncio.client import connect

CID = sys.argv[1]
URL, TOKEN = "ws://127.0.0.1:18080/ws", "test-token-123"
ok_all = True


def check(cond, label, detail=""):
    global ok_all
    ok_all &= bool(cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  {str(detail)[:300]}"))


def sh(cmd: str) -> str:
    return subprocess.run(["docker", "exec", CID, "sh", "-c", cmd], capture_output=True, text=True).stdout


def listening_ports() -> set:
    out = sh("cat /proc/net/tcp /proc/net/tcp6 2>/dev/null")
    ports = set()
    for line in out.splitlines()[1:]:
        f = line.split()
        if len(f) > 3 and f[3] == "0A":                       # LISTEN
            ports.add(int(f[1].rsplit(":", 1)[1], 16))
    return ports


async def main():
    async with connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}, max_size=64 * 1024 * 1024) as ws:
        events, n = [], 0

        async def rpc(op, body, t=90):
            nonlocal n
            n += 1
            rid = f"r{n}"
            await ws.send(json.dumps({"command": "rpc", "id": rid, "method": "POST", "path": f"/kxweb/browser/{op}", "body": body}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), t))
                if m.get("type") == "kx_browser":
                    events.append(m)
                elif m.get("id") == rid:
                    return m

        async def settle(sec=2.5):
            try:
                while True:
                    m = json.loads(await asyncio.wait_for(ws.recv(), sec))
                    if m.get("type") == "kx_browser":
                        events.append(m)
            except asyncio.TimeoutError:
                pass

        async def ev(code):
            r = await rpc("eval", {"key": "t1", "code": code})
            return r["body"].get("value") if r["body"].get("ok") else ("ERROR: " + str(r["body"].get("error")))

        await ws.recv()
        r = await rpc("open", {"key": "t1"})
        check(r["status"] == 200, "KB1a a browser tab opens", r)
        await rpc("navigate", {"key": "t1", "url": "https://example.com/"})
        await settle(5)
        names = {e["event"] for e in events}
        check({"did-start-loading", "did-navigate", "did-stop-loading", "page-title-updated"} <= names, "KB1b load / navigate / title events", names)
        check(await ev("document.title") == "Example Domain", "KB1c a script runs in the page")
        r = await rpc("capture", {"key": "t1"})
        check(r["body"].get("ok") and len(r["body"].get("data") or "") > 1000, "KB1d a screenshot comes back")

        ports = listening_ports()
        check(ports == {8080}, "KB2 DevTools over a pipe: only sandboxd's 8080 listens", ports)

        res = await ev("""new Promise((done) => { let w; try { w = new WebSocket('ws://127.0.0.1:8080/ws'); } catch (e) { return done('blocked:' + e.message); }
            w.onopen = () => done('OPEN'); w.onerror = () => done('refused'); setTimeout(() => done('timeout'), 4000); })""")
        check(res in ("refused", "timeout") or str(res).startswith("blocked"), "KB3a a page can't open sandboxd's WebSocket", res)
        res = await ev("fetch('http://127.0.0.1:8080/control', {method: 'POST', body: '{}'}).then(r => 'status ' + r.status, e => 'refused')")
        check(res in ("refused", "status 403", "status 404"), "KB3b a page can't POST to sandboxd", res)
        res = await ev("fetch('http://127.0.0.1:8080/ws').then(r => 'status ' + r.status, e => 'refused')")
        check(res in ("refused", "status 403"), "KB3c ... nor GET it (refused for a browser Origin)", res)

        for bad in ("file:///etc/passwd", "chrome://settings", "view-source:https://example.com", "javascript:alert(1)"):
            r = await rpc("navigate", {"key": "t1", "url": bad})
            check(r["body"].get("ok") is False, f"KB4 refused: {bad}", r["body"])

        events.clear()
        await ev("void window.open('https://example.org/', '_blank')")
        await settle(4)
        tabs = await ev("1")
        popup_note = [e for e in events if e["event"] == "console-message" and "popup" in e.get("message", "")]
        check(popup_note, "KB5 a popup is closed and noted in the console", [e.get("message") for e in events][:3])

        profile = sh("ls -d /tmp/kx-browser-* 2>/dev/null").strip()
        await ev("""(() => { const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob(['x'.repeat(5000)]));
            a.download = 'kryex-download-test.txt'; document.body.appendChild(a); a.click(); return 1; })()""")
        await settle(3)
        found = sh("find / -name 'kryex-download-test.txt*' 2>/dev/null | head -3").strip()
        check(not found, "KB6 a download is denied: nothing written", found)

        r = await rpc("cdp", {"key": "t1", "method": "Network.getAllCookies", "params": {}})
        check(r["body"].get("ok") is False, "KB8 Network.getAllCookies refused (allow-list)", r["body"])

        check(profile.startswith("/tmp/kx-browser-"), "KB7a the profile is a throwaway folder in /tmp", profile)
        await rpc("close", {"key": "t1"})
        await asyncio.sleep(1.5)
        gone = sh(f"test -e {profile} && echo still-there || echo gone").strip()
        check(gone == "gone", "KB7b ... deleted when the last tab closes", gone)
        procs = sh("for f in /proc/[0-9]*/comm; do cat $f; done 2>/dev/null").split()
        check(listening_ports() == {8080} and not [c for c in procs if c.startswith("chrom")], "KB7c the browser has stopped", procs)
    print("ALL PASS" if ok_all else "SOME FAILED")
    sys.exit(0 if ok_all else 1)


asyncio.run(main())
