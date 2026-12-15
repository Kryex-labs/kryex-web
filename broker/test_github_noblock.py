"""GitHub (repos, grants) never waits on the cloud machine -- test [GN] (broker/app.py _cloud_github).

    python broker/test_github_noblock.py

On 2026-11-19 /api/github/grants waited behind a machine being upgraded (machines.ensure holds the machine's lock
while its files come back from storage): the page's 15 s polls piled up for half an hour and ended in 503s.
  GN1 the machine is stuck starting (ensure never returns): grants and repos still answer within 2 s, from Kryex Cloud
  GN2 the machine is never started or waited on for them (ensure not called); its device id signs the call
  GN3 Kryex Cloud refuses -> its status reaches the page as before (403 stays 403, 500 -> 502)
"""
import asyncio, json, os, sys, time
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import app as A

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


UID = "11111111-2222-3333-4444-555555555555"
seen = {"ensure": 0, "cloud": []}
cloud_status = {"v": 200}


class StuckMachines:
    async def ensure(self, uid, f, **kw):
        seen["ensure"] += 1
        await asyncio.sleep(3600)                        # a machine restoring a big workspace, being upgraded ...

    async def device_id(self, uid):
        return "dev-gn"


async def main():
    async def cloud(request):
        seen["cloud"].append((request.method, request.path))
        if cloud_status["v"] != 200:
            return web.json_response({"detail": "nope"}, status=cloud_status["v"])
        if request.path.endswith("/repos"):
            return web.json_response({"repos": [{"full_name": "a/b"}]})
        return web.json_response({"grants": [{"repo": "a/b", "allowed": True}]})
    capp = web.Application()
    capp.router.add_route("*", "/web/github/b/{tail:.*}", cloud)
    cs = TestServer(capp)
    await cs.start_server()
    A.KRYEX_CLOUD_URL = str(cs.make_url("")).rstrip("/")
    A.machines = StuckMachines()
    A.current_user = lambda r: {"uid": UID, "email": "x@y"}
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()
    try:
        hdr = {"Origin": A.PUBLIC_ORIGIN}
        t0 = time.monotonic()
        r1 = await asyncio.wait_for(c.get("/api/github/grants", headers=hdr), 5)
        j1 = await r1.json()
        r2 = await asyncio.wait_for(c.get("/api/github/repos", headers=hdr), 5)
        j2 = await r2.json()
        took = time.monotonic() - t0
        check(f"GN1 machine stuck starting: grants and repos answer in {took:.2f}s, from Kryex Cloud",
              r1.status == 200 and j1.get("grants") and r2.status == 200 and j2.get("repos") and took < 2,
              (r1.status, j1, r2.status, j2, took))
        check("GN2 the machine is never started or waited on for them", seen["ensure"] == 0, seen)
        cloud_status["v"] = 403
        r3 = await c.get("/api/github/grants", headers=hdr)
        cloud_status["v"] = 500
        r4 = await c.get("/api/github/grants", headers=hdr)
        check("GN3 Kryex Cloud's refusals reach the page as before (403 -> 403, 500 -> 502)",
              r3.status == 403 and r4.status == 502, (r3.status, r4.status))
    finally:
        await c.close()
        await cs.close()


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
