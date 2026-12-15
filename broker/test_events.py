"""/api/events: what happened in the browser's GitHub steps, logged for support -- test [EV].

    python broker/test_events.py

  EV1 signed out, or from another origin: refused, nothing logged
  EV2 a known event: one JSON log line with the person's id, the event, short fields
  EV3 an unknown event name: 400, nothing logged
  EV4 long values are cut to 300 characters, at most 6 fields, nested objects become text
  EV5 over 60 a minute: dropped quietly (200), not logged
  EV6 a body over 2 KB: refused, nothing logged
"""
import asyncio, contextlib, io, json, os, sys
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aiohttp.test_utils import TestClient, TestServer
import app as A

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


async def main():
    who = {"u": None}
    A.current_user = lambda req: who["u"]
    same = {"v": True}
    A.same_origin = lambda req: same["v"]
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()

    async def send(body, raw=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            r = await c.post("/api/events", data=raw if raw is not None else json.dumps(body),
                             headers={"content-type": "application/json"})
        lines = [json.loads(x) for x in buf.getvalue().splitlines() if x.startswith("{") and "kx_event" in x]
        return r.status, lines

    st, lines = await send({"event": "gh_clone_ok"})
    check("EV1a signed out: 401, nothing logged", st == 401 and not lines, (st, lines))
    who["u"] = {"uid": "11111111-2222-3333-4444-555555555555", "email": "maya@example.test"}
    same["v"] = False
    st, lines = await send({"event": "gh_clone_ok"})
    check("EV1b another origin: refused, nothing logged", st == 401 and not lines, (st, lines))
    same["v"] = True

    st, lines = await send({"event": "gh_clone_failed", "detail": {"error": "Unknown endpoint: /kxweb/github/clone"}})
    ok = st == 200 and len(lines) == 1 and lines[0]["kx_event"] == "gh_clone_failed" \
        and lines[0]["uid"] == who["u"]["uid"] and lines[0]["severity"] == "WARNING" \
        and lines[0]["detail"]["error"].startswith("Unknown endpoint") and "maya@" not in json.dumps(lines[0])
    check("EV2 one structured line: id, event, detail, WARNING for a failure, no email", ok, (st, lines))

    st, lines = await send({"event": "rm_rf"})
    check("EV3 unknown event: 400, nothing logged", st == 400 and not lines, (st, lines))

    st, lines = await send({"event": "gh_error", "detail": {"a": "x" * 400, "n": {"deep": 1}} | {f"k{i}": "x" * 100 for i in range(10)}})
    d = lines[0]["detail"] if lines else {}
    check("EV4 at most 6 fields, each cut to 300", st == 200 and len(d) == 6 and len(d["a"]) == 300
          and d["n"] == "{'deep': 1}" and all(len(str(v)) <= 300 for v in d.values()), d)

    st, lines = await send({"event": "gh_error", "detail": {"error": "x" + chr(10) + '{"severity": "ERROR", "kx_event": "forged"}' + chr(13) + chr(0x2028)}})
    d = lines[0]["detail"]["error"] if lines else ""
    check("EV7 control characters and newlines removed from values", st == 200 and len(lines) == 1
          and not any(ch in d for ch in (chr(10), chr(13), chr(0x2028))), repr(d))

    st, lines = await send(None, raw=json.dumps({"event": "gh_error", "detail": {"e": "y" * 3000}}))
    check("EV6 a body over 2 KB: refused, nothing logged", st == 400 and not lines, (st, lines))

    logged = 0
    for _ in range(70):
        st, lines = await send({"event": "gh_repos", "detail": {"count": 3}})
        logged += len(lines)
    check("EV5 over 60 a minute: the rest dropped quietly", st == 200 and logged <= 60, logged)
    await c.close()


asyncio.run(main())
print("ALL PASS" if not FAIL else f"{FAIL} FAILED")
sys.exit(1 if FAIL else 0)
