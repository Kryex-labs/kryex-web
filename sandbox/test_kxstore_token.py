"""The storage key on a machine -- test [TK] (sandbox/kxstore.py Store.token). Local only: a stand-in broker.

    python sandbox/test_kxstore_token.py

  TK1 a key given for an hour is fetched once for many files
  TK2 a short key (4 min, the 2026-11-17 incident) is NOT fetched again for every file: at most once per 20 s
  TK3 the broker refusing (429) while the key still works: the key is kept, no error
  TK4 the key has run out and the broker refuses: an error (nothing pretends to work)
  TK5 parallel transfers share one key: 16 threads at once -> one request
  TK6 the broker is down and there's no key: one request, then a 5 s pause (no flood); then it asks again
  TK7 the final save retries what it couldn't save, and names what's still missing in one clear log line
"""
import json, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

state = {"life": 3600, "status": 200, "calls": 0}


class Broker(BaseHTTPRequestHandler):
    def do_POST(self):
        state["calls"] += 1
        self.rfile.read(int(self.headers.get("content-length") or 0))
        if state["status"] != 200:
            self.send_response(state["status"]); self.end_headers(); return
        b = json.dumps({"token": f"tok-{state['calls']}", "expires_in": state["life"]}).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(b)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), Broker)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["KX_STORE_TOKEN_URL"] = f"http://127.0.0.1:{srv.server_address[1]}/api/machine/store-token"
os.environ["KX_MACHINE"] = "kxm-" + "a" * 20
os.environ.pop("KX_STORE_TOKEN", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kxstore

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


def fresh():
    state["calls"] = 0
    return kxstore.Store(tempfile.mkdtemp(), lambda *a: None, "sbx-token")


s = fresh(); state.update(life=3600, status=200)
toks = {s.token() for _ in range(200)}
check("TK1 an hour-long key: fetched once for 200 files", state["calls"] == 1 and len(toks) == 1, (state["calls"], toks))

s = fresh(); state.update(life=240, status=200)
for _ in range(200):
    s.token()
check("TK2 a 4-minute key: not fetched per file (once, within 20 s)", state["calls"] == 1, state["calls"])
s._token_asked -= 25                                   # 25 s later, still inside the key's own margin (60 s of 240)
s._token_exp = time.time() + 50                        # ...now within its last minute: ask again, once
for _ in range(50):
    s.token()
check("TK2b near its end: asked again once, not per file", state["calls"] == 2, state["calls"])

s = fresh(); state.update(life=3600, status=200)
first = s.token()
s._token_exp = time.time() + 100                       # within the margin: it wants a new one
s._token_asked -= 25
state.update(status=429)
try:
    t = s.token(); ok = t == first
except Exception as e:
    ok = False; t = repr(e)
check("TK3 broker refuses (429) while the key still works: the key is kept, no error", ok, t)

s = fresh(); state.update(life=3600, status=200)
s.token()
s._token_exp = time.time() - 1                         # ran out
state.update(status=429)
try:
    s.token(); raised = False
except Exception:
    raised = True
check("TK4 the key has run out and the broker refuses: an error", raised)

s = fresh(); state.update(life=3600, status=200)
ts = [threading.Thread(target=s.token) for _ in range(16)]
[t.start() for t in ts]; [t.join() for t in ts]
check("TK5 16 parallel transfers -> one request for the key", state["calls"] == 1, state["calls"])

s = fresh(); state.update(life=3600, status=503)    # the broker is down and there's no key yet
errs = 0
for _ in range(100):
    try:
        s.token()
    except Exception:
        errs += 1
check("TK6 broker down, no key: 100 files -> ONE request (then a 5 s pause), each file gets an error",
      state["calls"] == 1 and errs == 100, (state["calls"], errs))
s._token_failed_at -= 6
try:
    s.token()
except Exception:
    pass
state.update(status=200)
s._token_failed_at -= 6
check("TK6b after the pause it asks again (and recovers once the broker answers)", state["calls"] == 2 and s.token() == "tok-3",
      state["calls"])

# TK7 the final save: retried while it can't save, then ONE clear line naming what's missing
logs = []
st = kxstore.Store(tempfile.mkdtemp(), lambda m: logs.append(m), "sbx")
seq = [{"up": 3, "deleted": 0, "pending": 2}, {"up": 2, "deleted": 0, "pending": 0}]
st.save = lambda full: seq.pop(0)
r = st.final(pause_s=0.01)
ok1 = (r["pending"] == 0 and r["up"] == 5 and any("final save: 5 up" in m for m in logs)
       and any("retrying, 2 files pending" in m for m in logs))
logs.clear()
st.save = lambda full: (_ for _ in ()).throw(RuntimeError("no storage key right now"))
r2 = st.final(pause_s=0.01)
ok2 = any("FINAL SAVE INCOMPLETE" in m and "no storage key" in m for m in logs)
check("TK7 final save: retried until done; if it can't, one 'FINAL SAVE INCOMPLETE' line with the reason", ok1 and ok2, logs)

srv.shutdown()
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
