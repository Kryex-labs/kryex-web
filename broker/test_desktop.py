"""The desktop app's pass at the broker -- test [DT].

    python broker/test_desktop.py

  DT1 a valid pass (signed with DESKTOP_BROKER_KEY, not expired) -> that person, via desktop
  DT2 refused: a wrong signature, an expired pass, a tampered payload, a non-uuid user, junk, the key unset or short
  DT3 refused when the request carries a browser Origin (a web page must never use a desktop pass)
  DT4 who(): a pass is used only when the request carries one; otherwise the cookie as before (never mixed)
  DT6 a pass together with a session cookie -> nobody (refused)
  DT7 desktop /ws: not allowed -> closed 4403; allowed -> open and reports presence (like a browser); removed (re-check
      says no) -> closed; the browser's Remove drops it at once; a pass can't change Allowed computers
  DT8 a desktop reaching a machine nobody set up yet (never opened in a browser): closed 4403 with "open
      app.kryexlabs.com once" (the desktop stops and shows it; it used to retry ~20 times); a browser: 4401 as before
  DT5 routes: /api/machine/wake needs the pass or the cookie (+ same origin); /ws without the pass and without the
      same origin -> 403; /api/github/grants POST with a pass needs no Origin, with a cookie still does; a desktop
      the person removed can't list repos or allow one (the repo picker of a new cloud session)
"""
import asyncio, base64, hashlib, hmac, json, os, sys, time, uuid
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
KEY = "k" * 40
os.environ["DESKTOP_BROKER_KEY"] = KEY
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
import app as A

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


def mint(uid, dev, exp, key=KEY, raw=None):
    payload = raw or base64.urlsafe_b64encode(json.dumps({"u": uid, "d": dev, "e": exp}).encode()).decode().rstrip("=")
    mac = hmac.new(key.encode(), f"kryex-desktop-broker:{payload}".encode(), hashlib.sha256).hexdigest()
    return f"kxd1.{payload}.{mac}"


def req(headers):
    return make_mocked_request("GET", "/api/machine", headers=headers)


UID = str(uuid.uuid4())
good = mint(UID, "dev-1", time.time() + 200)
u = A.desktop_user(req({"Authorization": "Bearer " + good}))
check("DT1 a valid pass -> that person via desktop", u and u["uid"] == UID and u["via"] == "desktop" and u["device"] == "dev-1", u)

cases = {
    "wrong signature": mint(UID, "dev-1", time.time() + 200, key="x" * 40),
    "expired": mint(UID, "dev-1", time.time() - 1),
    "tampered payload": good.split(".")[0] + "." + mint(str(uuid.uuid4()), "dev-1", time.time() + 200).split(".")[1] + "." + good.split(".")[2],
    "non-uuid user": mint("admin", "dev-1", time.time() + 200),
    "junk": "kxd1.!!!.zz",
}
for name, tok in cases.items():
    check(f"DT2 refused: {name}", A.desktop_user(req({"Authorization": "Bearer " + tok})) is None)
A.DESKTOP_BROKER_KEY = "short"
check("DT2 refused: key too short / unset", A.desktop_user(req({"Authorization": "Bearer " + good})) is None)
A.DESKTOP_BROKER_KEY = KEY
check("DT3 refused with a browser Origin",
      A.desktop_user(req({"Authorization": "Bearer " + good, "Origin": "https://evil.example"})) is None
      and A.desktop_user(req({"Authorization": "Bearer " + good, "Origin": A.PUBLIC_ORIGIN})) is None)

real_cookie = A.current_user
A.current_user = lambda r: {"uid": "cookie-user", "email": "x@y"}
w1 = A.who(req({"Authorization": "Bearer " + good}))
w2 = A.who(req({}))
w3 = A.who(req({"Authorization": "Bearer " + cases["expired"]}))
check("DT4 who(): pass -> desktop; none -> cookie; a bad pass -> nobody (no fallback to the cookie)",
      w1["via"] == "desktop" and w2["uid"] == "cookie-user" and w3 is None, (w1, w2, w3))
A.current_user = real_cookie


async def routes():
    calls = []
    A.prewarm = lambda uid, size="chat": calls.append(uid)
    async def ok_allowed(u, event, ip=""): return True
    A.desktop_allowed = ok_allowed
    async def fake_cloud(u, method, path, body=b""):
        from aiohttp import web
        return web.json_response({"ok": True, "via": u.get("via", "cookie")})
    A._cloud_github = fake_cloud
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()
    r1 = await c.post("/api/machine/wake", headers={"Authorization": "Bearer " + good})
    r2 = await c.post("/api/machine/wake")
    r3 = await c.get("/ws", headers={"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
                                     "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode()})
    r4 = await c.post("/api/github/grants", headers={"Authorization": "Bearer " + good, "Content-Type": "application/json"},
                      data=json.dumps({"repo": "a/b", "allowed": True}))
    A.current_user = lambda r: {"uid": UID, "email": "x@y"}
    r5 = await c.post("/api/github/grants", headers={"Content-Type": "application/json"}, data=json.dumps({"repo": "a/b"}))
    A.current_user = real_cookie
    check("DT5a wake with a pass -> 200 and the machine starts", r1.status == 200 and calls == [UID], (r1.status, calls))
    check("DT5b wake with nothing -> 401", r2.status == 401, r2.status)
    check("DT5c /ws with no pass and no same origin -> 403", r3.status == 403, r3.status)
    check("DT5d grants POST with a pass needs no Origin", r4.status == 200 and (await r4.json()).get("via") == "desktop", r4.status)
    check("DT5e grants POST with a cookie but no same origin -> 403", r5.status == 403, r5.status)
    # The repo picker for a new cloud session (desktop): only an allowed computer may list repos or allow one.
    seen = []
    async def no_allowed(u, event, ip=""): seen.append(event); return False
    A.desktop_allowed = no_allowed
    r6 = await c.get("/api/github/repos", headers={"Authorization": "Bearer " + good})
    r7 = await c.post("/api/github/grants", headers={"Authorization": "Bearer " + good, "Content-Type": "application/json"},
                      data=json.dumps({"repo": "a/b", "allowed": True}))
    A.current_user = lambda r: {"uid": UID, "email": "x@y"}
    r8 = await c.get("/api/github/repos")                    # the browser (cookie) isn't asked about Allowed computers
    A.current_user = real_cookie
    A.desktop_allowed = ok_allowed
    r9 = await c.get("/api/github/repos", headers={"Authorization": "Bearer " + good})
    check("DT5f a removed computer can't list repos or allow one (403, says where to allow it); the browser is unaffected",
          r6.status == 403 and r7.status == 403 and "Allowed computers" in (await r6.json()).get("error", "")
          and seen == ["github", "github"] and r8.status == 200, (r6.status, r7.status, r8.status, seen))
    check("DT5g an allowed computer lists repos through the broker", r9.status == 200 and (await r9.json()).get("via") == "desktop", r9.status)
    await c.close()

asyncio.run(routes())

r6 = make_mocked_request("GET", "/api/machine", headers={"Authorization": "Bearer " + good, "Cookie": f"{A.SESSION_COOKIE}=x"})
check("DT6 a pass and a session cookie together -> refused", A.who(r6) is None)


async def ws_flow():
    from aiohttp import WSMsgType
    allowed = {"v": False}
    events, presence = [], []
    async def fake_allowed(u, event, ip=""):
        events.append(event); return allowed["v"]
    A.desktop_allowed = fake_allowed
    A.DESKTOP_RECHECK_S = 0.3
    class FakeMachines:
        async def ensure(self, uid, f, may_upgrade=None, **kw):
            return A.Endpoint(ws_url="ws://x", token="t", device_id="mdev") if hasattr(A, "Endpoint") else type("E", (), {"ws_url": "ws://x", "token": "t", "device_id": "mdev"})()
        async def device_id(self, uid): return "mdev"
    A.machines = FakeMachines()
    A.DEV_SKIP_SIGNIN_TO_MACHINE = True
    async def fake_relay(ws, endpoint, page=""):
        async for m in ws:
            pass
    A.relay = fake_relay
    async def fake_presence(*a):
        presence.append(a)
    A.keep_presence = fake_presence
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()
    hdr = {"Authorization": "Bearer " + good}
    w1 = await c.ws_connect("/ws", headers=hdr)
    m1 = await w1.receive(timeout=5)
    check("DT7a not allowed -> closed 4403", m1.type in (WSMsgType.CLOSE, WSMsgType.CLOSED) and w1.close_code == 4403, (m1.type, w1.close_code))
    allowed["v"] = True
    w2 = await c.ws_connect("/ws", headers=hdr)
    await asyncio.sleep(0.8)
    open_ok = not w2.closed
    check("DT7b allowed -> open; connect checked; the person counts as present (free models work, like the web)", open_ok and "connect" in events and len(presence) >= 1, (open_ok, events, presence))
    allowed["v"] = False
    m2 = await w2.receive(timeout=5)
    check("DT7c removed (re-check says no) -> closed 4403", w2.close_code == 4403, (m2.type, w2.close_code))
    # the browser's Remove drops it at once
    allowed["v"] = True; A.DESKTOP_RECHECK_S = 60
    w3 = await c.ws_connect("/ws", headers=hdr)
    await asyncio.sleep(0.3)
    async def fake_cloud_signed(uid, method, path, body=b"", timeout=15): return 200, {"ok": True}
    A.cloud_signed = fake_cloud_signed
    A.current_user = lambda r: {"uid": UID, "email": "x@y"}
    rr = await c.post("/api/desktop/computers", json={"device_id": "dev-1", "allowed": False}, headers={"Origin": A.PUBLIC_ORIGIN})
    m3 = await w3.receive(timeout=5)
    check("DT7d the browser's Remove drops the open connection at once", rr.status == 200 and w3.close_code == 4403, (rr.status, w3.close_code))
    A.current_user = real_cookie
    rp = await c.post("/api/desktop/computers", json={"device_id": "dev-1", "allowed": True}, headers=hdr)
    check("DT7e a pass can't change Allowed computers", rp.status == 401, rp.status)
    # DT8: the machine isn't signed in as the person and there's nothing to sign it in with
    A.DEV_SKIP_SIGNIN_TO_MACHINE = False
    async def not_signed_in(endpoint, body, timeout=15): return {"signed_in": False}
    A.machine_control = not_signed_in
    async def nothing_to_finish(request, uid, endpoint): return None
    A.finish_setup = nothing_to_finish
    allowed["v"] = True
    w8 = await c.ws_connect("/ws", headers=hdr)
    m8 = await w8.receive(timeout=5)
    reason = (m8.extra or "") if m8.type == WSMsgType.CLOSE else ""
    check("DT8a desktop, machine never set up -> 4403 'open app.kryexlabs.com once' (fits a close reason)",
          w8.close_code == 4403 and "app.kryexlabs.com" in reason and len(A.DESKTOP_SETUP_FIRST) <= 123, (w8.close_code, reason))
    A.current_user = lambda r: {"uid": UID, "email": "x@y"}
    w9 = await c.ws_connect("/ws", headers={"Origin": A.PUBLIC_ORIGIN})
    m9 = await w9.receive(timeout=5)
    check("DT8b a browser in the same case -> 4401 'sign in again' (unchanged)", w9.close_code == 4401, (w9.close_code, m9.extra))
    A.current_user = real_cookie
    await c.close()

asyncio.run(ws_flow())
print("ALL PASS" if not FAIL else f"{FAIL} FAILED")
sys.exit(1 if FAIL else 0)
