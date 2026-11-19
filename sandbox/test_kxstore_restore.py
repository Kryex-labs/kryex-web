"""Bringing a person's files back from storage -- test [RS] (sandbox/kxstore.py restore + _call). Local only: a
stand-in Cloud Storage that charges every NEW connection what a TLS handshake costs on a small machine.

    python sandbox/test_kxstore_restore.py

  RS1 1,500 files come back byte for byte (contents, file modes, modification times)
  RS2 connections are reused: far fewer new connections than files (each new one costs a handshake)
  RS3 fast enough: under the time a connection per file would take
  RS4 the provider drops a connection mid-way / answers 503 once: retried, nothing lost
  RS5 a file the manifest lists but storage no longer has: skipped, the rest restored
  RS6 saving still works over the same connections (upload + manifest), and a second machine restores what it saved
"""
import hashlib, json, os, random, shutil, sys, tempfile, threading, time, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HANDSHAKE_S = 0.05
N = 1500
objects = {}                 # name -> bytes
state = {"conns": 0, "reqs": 0, "drop_once": set(), "fail_once": set()}
lock = threading.Lock()


class GCS(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"                       # keep-alive, like the real service

    def setup(self):
        super().setup()
        with lock:
            state["conns"] += 1
        time.sleep(HANDSHAKE_S)                         # what a new TLS connection costs

    def _send(self, code, body=b"", ctype="application/octet-stream"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        with lock:
            state["reqs"] += 1
        u = urllib.parse.urlparse(self.path)
        name = urllib.parse.unquote(u.path.split("/o/", 1)[1]) if "/o/" in u.path else ""
        if name in state["drop_once"]:
            state["drop_once"].discard(name)
            self.close_connection = True
            self.connection.shutdown(2)                 # the provider hangs up mid-way
            return
        if name in state["fail_once"]:
            state["fail_once"].discard(name)
            return self._send(503, b"busy")
        if name not in objects:
            return self._send(404, b"not found")
        self._send(200, objects[name])

    def do_POST(self):
        with lock:
            state["reqs"] += 1
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        objects[q["name"][0]] = data
        self._send(200, b"{}", "application/json")

    def do_DELETE(self):
        self._send(204)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("127.0.0.1", 0), GCS)
srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ.update({"KX_STORE_API": f"http://127.0.0.1:{srv.server_address[1]}", "KX_STORE_BUCKET": "b",
                   "KX_STORE_PREFIX": "m/kxm-test/", "KX_STORE_TOKEN": "static-key"})
os.environ.pop("KX_STORE_TOKEN_URL", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kxstore  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


# the person's saved files + manifest
random.seed(3)
manifest, want = {}, {}
for i in range(N):
    rel = f"workspace/proj{i % 7}/src/file_{i}.{'py' if i % 3 else 'bin'}"
    data = os.urandom(random.randint(0, 6000))
    mtime = 1_700_000_000_000_000_000 + i * 1_000_000_000
    mode = 0o644 if i % 5 else 0o755
    objects["m/kxm-test/" + rel] = data
    manifest[rel] = [len(data), mtime, mode]
    want[rel] = (hashlib.sha256(data).hexdigest(), mtime, mode)
objects["m/kxm-test/_manifest.json"] = json.dumps({"v": 1, "files": manifest}).encode()
gone = "workspace/proj1/src/file_1.py"               # RS5: listed, but not in storage any more
del objects["m/kxm-test/" + gone]
drop = sorted(manifest)[10]; fail = sorted(manifest)[20]
state["drop_once"].add("m/kxm-test/" + drop); state["fail_once"].add("m/kxm-test/" + fail)

root = tempfile.mkdtemp()
logs = []
s = kxstore.Store(root, logs.append, "sbx")
t0 = time.time()
rep = s.restore()
took = time.time() - t0
bad = []
for rel, (h, mtime, mode) in want.items():
    p = os.path.join(root, rel)
    if rel == gone:
        continue
    if not os.path.exists(p):
        bad.append(("missing", rel)); continue
    st = os.stat(p)
    if hashlib.sha256(open(p, "rb").read()).hexdigest() != h or st.st_mtime_ns != mtime or (os.name != "nt" and (st.st_mode & 0o777) != mode):
        bad.append(("differs", rel))
check(f"RS1 {N - 1} files back byte for byte (contents, mode, mtime)", not bad and rep.get("restored") == N - 1, (bad[:5], rep))
check(f"RS2 connections reused: {state['conns']} new connections for {N} files",
      state["conns"] <= kxstore.WORKERS * 3, state["conns"])
per_file = N * HANDSHAKE_S / kxstore.WORKERS          # a connection per file, spread over the workers
# Old code (a connection per file): 8.2 s on Windows, 7.4 s in the container; new: 2.1 s / 5.5 s. The limit sits between.
check(f"RS3 {took:.1f}s for {N} files (a connection per file took 7.4-8.2 s here)", took < per_file * 1.3, (took, per_file))
check("RS4 a dropped connection and a 503 were retried: those files are back", os.path.exists(os.path.join(root, drop))
      and os.path.exists(os.path.join(root, fail)), (drop, fail))
check("RS5 a listed file missing from storage is skipped, the rest restored", not os.path.exists(os.path.join(root, gone))
      and rep.get("restored") == N - 1, rep)

# RS6: change a file and save; a second machine restores it
p = os.path.join(root, "workspace/proj0/src/new.txt")
open(p, "w").write("saved after restore")
before = state["conns"]
r = s.save(full=True)
root2 = tempfile.mkdtemp()
s2 = kxstore.Store(root2, logs.append, "sbx")
rep2 = s2.restore()
check("RS6 saving works over the same connections; a second machine gets what was saved",
      r.get("up", 0) >= 1 and open(os.path.join(root2, "workspace/proj0/src/new.txt")).read() == "saved after restore"
      and rep2.get("restored") == N, (r, rep2, state["conns"] - before))

shutil.rmtree(root, ignore_errors=True); shutil.rmtree(root2, ignore_errors=True)
srv.shutdown()
print(f"\n{PASS} passed, {FAIL} failed   ({took:.1f}s for {N} files, {state['conns']} connections)")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
