"""Instant sign-in -- test [IS] (broker/app.py api_auth_collect / ws_relay, setup_cookie.py).

    python broker/test_instant_signin.py

  IS1 the sign-in answers as soon as Supabase confirms the person, NOT after their machine starts: the session cookie
      and the sealed setup cookie (HttpOnly) are set; the machine is set up in the background
  IS2 the app connects while that setup is still running: the connection waits for it and goes on (no bounce to the
      sign-in page)
  IS3 the app reaches ANOTHER broker instance (no background setup there): it signs the machine in from the setup
      cookie, as the right owner
  IS4 the machine refuses the sign-in (e.g. a blocked network): the app is told why (4401 with the reason)
  IS5 the machine can't start yet: sign-in still succeeds; the app is told "starting" (1013) and retries
  IS6 no setup anywhere (no task, no cookie) and the machine isn't signed in: "sign in again" (4401), as before
  IS7 signing out clears the setup cookie
  IS8 the setup cookie can't be read, reused for another person, forged, or used after it expires
"""
import asyncio, json, os, sys, time
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["SESSION_SECRET"] = "s" * 48
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer
import app as A
import setup_cookie as SC

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")

UID = "11111111-2222-3333-4444-555555555555"
STATE = "w_" + "a" * 30
KEY = "k" * 40
S = {"signed": False, "uid": "", "adopts": [], "adopt_reply": {"ok": True}, "ensure_delay": 0.0, "ensure_fail": False,
     "relayed": 0}


class FakeMachines:
    async def ensure(self, uid, f, may_upgrade=None, **kw):
        await asyncio.sleep(S["ensure_delay"])
        if S["ensure_fail"]:
            raise RuntimeError("the machine did not become ready in time")
        return type("E", (), {"ws_url": "ws://x", "token": "t", "device_id": "mdev"})()

    async def device_id(self, uid):
        return "mdev"


async def fake_control(endpoint, payload, timeout=90):
    if payload.get("status"):
        return {"signed_in": S["signed"], "user_id": S["uid"], "clients": 0, "quiet_s": 999}
    if "adopt" in payload:
        S["adopts"].append(payload["owner"])
        await asyncio.sleep(0.2)
        r = dict(S["adopt_reply"])
        if r.get("ok"):
            S["signed"], S["uid"] = True, payload["owner"]
        return r
    return {}


async def fake_relay(ws, endpoint, page=""):
    S["relayed"] += 1
    async for _ in ws:
        pass


async def nothing(*a, **k):
    return None

A.machines = FakeMachines()
A.machine_control = fake_control
A.relay = fake_relay
A.report_presence = nothing
A.keep_presence = nothing
A.DEV_SKIP_SIGNIN_TO_MACHINE = False
A.INSTANT_SIGNIN = True
A.limits.allow = lambda *a, **k: (True, 0)


async def fake_cloud():
    """Kryex Cloud's /auth/oauth/poll and Supabase's /auth/v1/user, as the broker calls them."""
    async def poll(request):
        return web.json_response({"ok": True, "access_token": "sb-access", "refresh_token": "sb-refresh", "expires_in": 3600})

    async def user(request):
        return web.json_response({"id": UID, "email": "maya@example.com"})
    app = web.Application()
    app.router.add_get("/auth/oauth/poll", poll)
    app.router.add_get("/auth/v1/user", user)
    srv = TestServer(app)
    await srv.start_server()
    return srv


async def main():
    cloud = await fake_cloud()
    A.KRYEX_CLOUD_URL = str(cloud.make_url("")).rstrip("/")
    A.SUPABASE_URL = A.KRYEX_CLOUD_URL
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()
    origin = {"Origin": A.PUBLIC_ORIGIN}

    async def collect():
        t0 = time.monotonic()
        r = await c.post("/api/auth/collect", json={"state": STATE, "poll_key": KEY}, headers=origin)
        return r, time.monotonic() - t0, await r.json()

    async def connect():
        """Connect; return once the connection reached the machine (relayed) or was closed (with its message)."""
        before = S["relayed"]
        ws = await c.ws_connect("/ws", headers=origin)
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if S["relayed"] > before:
                return ws, None
            try:
                m = await ws.receive(timeout=0.25)
                return ws, m
            except asyncio.TimeoutError:
                continue
        return ws, None

    try:
        print("[IS1/IS2] instant, then the app waits for the setup")
        S.update(signed=False, uid="", adopts=[], adopt_reply={"ok": True}, ensure_delay=2.5, ensure_fail=False, relayed=0)
        r, took, j = await collect()
        setc = r.cookies.get(SC.SETUP_COOKIE)
        sess = r.cookies.get(A.SESSION_COOKIE)
        check("IS1 signed in at once (well before the 2.5 s machine start), session + HttpOnly setup cookie set",
              r.status == 200 and j.get("ok") and j.get("setup") and took < 2.0 and sess is not None and setc is not None
              and setc["httponly"], (r.status, j, round(took, 2)))
        ws, m = await connect()
        relayed_soon = S["relayed"]
        check("IS2 the app's connection waited for the background setup and went on (not 4401)",
              relayed_soon == 1 and S["signed"] and S["adopts"] == [UID] and not ws.closed, (relayed_soon, S, m))
        await ws.close()

        print("[IS3] another broker instance")
        A._setup_tasks.clear()
        S.update(signed=False, uid="", adopts=[], adopt_reply={"ok": True}, ensure_delay=0, relayed=0)
        ws, m = await connect()
        check("IS3 no background setup here: signed the machine in from the setup cookie, as the right owner",
              S["relayed"] == 1 and S["adopts"] == [UID] and S["signed"], (S, m))
        await ws.close()

        print("[IS4] refused")
        A._setup_tasks.clear()
        S.update(signed=False, uid="", adopts=[], relayed=0,
                 adopt_reply={"ok": False, "kind": "refused", "detail": "Access from this network has been blocked by Kryex Labs."})
        ws, m = await connect()
        check("IS4 a refused machine sign-in: 4401 with the reason (shown on the sign-in page)",
              m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED) and ws.close_code == 4401 and "blocked" in (m.extra or ""),
              (m.type, ws.close_code, m.extra))

        print("[IS5] machine can't start yet")
        A._setup_tasks.clear()
        S.update(signed=False, uid="", adopts=[], relayed=0, adopt_reply={"ok": True}, ensure_delay=0, ensure_fail=True)
        r, took, j = await collect()
        await asyncio.sleep(0.2)
        ws, m = await connect()
        check("IS5 sign-in still succeeds; the app is told 'starting' (1013) and retries",
              r.status == 200 and j.get("ok") and ws.close_code == 1013, (r.status, j, ws.close_code))
        S["ensure_fail"] = False

        print("[IS6] nothing to finish with")
        A._setup_tasks.clear()
        c.session.cookie_jar.update_cookies({SC.SETUP_COOKIE: ""})
        jar = c.session.cookie_jar
        jar.clear(lambda cookie: cookie.key == SC.SETUP_COOKIE)
        S.update(signed=False, uid="", adopts=[], relayed=0)
        ws, m = await connect()
        check("IS6 no task, no cookie, machine not signed in: 'sign in again' (4401), as before",
              ws.close_code == 4401 and (m.extra or "") == "sign in again" and S["adopts"] == [], (ws.close_code, m.extra, S["adopts"]))

        print("[IS7] sign out")
        r, took, j = await collect()
        r2 = await c.post("/api/signout", headers=origin)
        raw = r2.headers.getall("Set-Cookie", [])
        check("IS7 signing out clears the setup cookie too", r2.status == 200 and any(h.startswith(SC.SETUP_COOKIE + "=") for h in raw), raw)
    finally:
        await c.close()
        await cloud.close()

    print("[IS8] the setup cookie")
    sb = {"access_token": "a", "refresh_token": "r", "user": {"id": UID, "email": "m@x"}}
    v = SC.seal("s" * 48, UID, sb)
    ok = SC.open_("s" * 48, v, UID)
    other = SC.open_("s" * 48, v, "99999999-2222-3333-4444-555555555555")
    wrong_secret = SC.open_("t" * 48, v, UID)
    tampered = SC.open_("s" * 48, v[:-3] + ("AAA" if v[-3:] != "AAA" else "BBB"), UID)
    expired = SC.open_("s" * 48, SC.seal("s" * 48, UID, sb, now=time.time() - SC.SETUP_TTL_S - 5), UID)
    check("IS8 only the person it was sealed for, only with the server's secret, unaltered, unexpired",
          ok and ok["refresh_token"] == "r" and other is None and wrong_secret is None and tampered is None and expired is None
          and "refresh" not in v and "a\"" not in v, (bool(ok), other, wrong_secret, tampered, expired))


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
