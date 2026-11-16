"""The desktop app's pass at the broker -- test [DT].

    python broker/test_desktop.py

  DT1 a valid pass (signed with DESKTOP_BROKER_KEY, not expired) -> that person, via desktop
  DT2 refused: a wrong signature, an expired pass, a tampered payload, a non-uuid user, junk, the key unset or short
  DT3 refused when the request carries a browser Origin (a web page must never use a desktop pass)
  DT4 who(): a pass is used only when the request carries one; otherwise the cookie as before (never mixed)
  DT5 routes: /api/machine/wake needs the pass or the cookie (+ same origin); /ws without the pass and without the
      same origin -> 403; /api/github/grants POST with a pass needs no Origin, with a cookie still does
"""
import asyncio, base64, hashlib, hmac, json, os, sys, time, uuid
os.environ.setdefault("BROKER_MODE", "dev")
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
    A.prewarm = lambda uid: calls.append(uid)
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
    await c.close()

asyncio.run(routes())
print("ALL PASS" if not FAIL else f"{FAIL} FAILED")
sys.exit(1 if FAIL else 0)
