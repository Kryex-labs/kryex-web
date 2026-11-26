"""A machine with a one-time boot code instead of secrets -- test [MB], against the real machine image (local only).

    python sandbox/test_boot.py [image]          (default kryex-sandbox:live; needs Docker)

A stand-in broker on this computer answers /api/machine/boot once per code, like broker/gke.py boot_exchange.
  MB1 the machine trades its code before anything else and comes up: it accepts the broker's real token, nothing else
  MB2 from inside (the agent's own user): no /proc/*/environ holds the token or the data key; the only boot code
      anywhere is the used one in PID 1; and no Kubernetes credentials exist in the container
  MB3 the leftover code is worthless: a replay is refused
  MB4 a refused code (used / wrong / expired): the machine stops at once (exit 4), no backend ever started
  MB5 the broker unreachable: retries for about a minute, then stops (exit 4), no backend ever started
  MB6 the backend, the terminal's shell and git still work after the trade (a session's command runs; git runs)
  MB7 a machine started with its own code slot (KX_BOOT_GEN, broker gke.py since 2026-11-26) names it when it trades
      (X-Kryex-Boot-Gen), and comes up
"""
import asyncio, json, os, secrets, subprocess, sys, threading, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "kryex-sandbox:live"
MACHINE = "kxm-" + "c" * 20
TOKEN = "real-token-" + secrets.token_hex(16)
DATA_KEY = __import__("base64").b64encode(os.urandom(32)).decode()
codes, calls = {}, []          # code -> used?


class Broker(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        auth = self.headers.get("Authorization", "")
        code = auth[7:] if auth.startswith("Bearer ") else ""
        calls.append((self.path, self.headers.get("X-Kryex-Machine"), code[:6], self.headers.get("X-Kryex-Boot-Gen", "")))
        if self.path != "/api/machine/boot" or self.headers.get("X-Kryex-Machine") != MACHINE or codes.get(code) is not False:
            self.send_response(403); self.end_headers(); return
        codes[code] = True
        b = json.dumps({"token": TOKEN, "data_key": DATA_KEY}).encode()
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers(); self.wfile.write(b)

    def log_message(self, *a):
        pass


srv = ThreadingHTTPServer(("0.0.0.0", 0), Broker)
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT = srv.server_address[1]
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:400]}")


def docker(*a, **kw):
    return subprocess.run(["docker", *a], capture_output=True, text=True, **kw)


def run(name, code, url=None, port=18090, gen=""):
    docker("rm", "-f", name)
    r = docker("run", "-d", "--name", name, "--add-host", "host.docker.internal:host-gateway", "-p", f"127.0.0.1:{port}:8080",
               "-e", f"SANDBOX_BOOT={code}", "-e", f"KX_BOOT_URL={url or f'http://host.docker.internal:{PORT}/api/machine/boot'}",
               "-e", f"KX_MACHINE={MACHINE}", "-e", "SANDBOX_DEVICE_ID=dev-mb", *(["-e", f"KX_BOOT_GEN={gen}"] if gen else []), IMAGE)
    return r.returncode == 0


def wait_exit(name, timeout):
    end = time.time() + timeout
    while time.time() < end:
        st = docker("inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", name).stdout.split()
        if st and st[0] == "exited":
            return int(st[1])
        time.sleep(1)
    return None


async def ws_ok(port, token):
    from websockets.asyncio.client import connect
    try:
        async with connect(f"ws://127.0.0.1:{port}/ws", additional_headers={"Authorization": f"Bearer {token}"},
                           open_timeout=10) as ws:
            await ws.send(json.dumps({"command": "rpc", "id": "r1", "method": "POST", "path": "/models/list", "body": {}}))
            for _ in range(50):
                m = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if m.get("id") == "r1":
                    return True
            return False
    except Exception as e:
        return repr(e)


# MB1
code = secrets.token_urlsafe(32); codes[code] = False
run("kxboot", code)
up = False
for _ in range(60):
    try:                                       # from outside, like the readiness probe (the machine refuses itself)
        urllib.request.urlopen("http://127.0.0.1:18090/healthz", timeout=2); up = True; break
    except Exception:
        pass
    time.sleep(1)
real = asyncio.run(ws_ok(18090, TOKEN)) if up else False
fake = asyncio.run(ws_ok(18090, code)) if up else False
check("MB1 the machine traded its code and came up: the real token works, the boot code doesn't",
      up and real is True and fake is not True and codes[code] is True, (up, real, fake, calls[-3:]))

# MB2
# env -i: the scan itself carries nothing (docker exec would hand it the container's env; nothing real runs that way)
scan = docker("exec", "-i", "kxboot", "env", "-i", "/usr/local/bin/python", "-", input=f"""
import os, glob
hits = []
for p in glob.glob('/proc/[0-9]*/environ'):
    try: b = open(p, 'rb').read()
    except Exception: continue
    for label, s in (('token', {TOKEN!r}), ('data_key', {DATA_KEY!r}), ('boot', {code!r})):
        if s.encode() in b: hits.append((p, label))
print(repr(hits)); print(os.path.exists('/var/run/secrets/kubernetes.io')); print(os.getuid())
""")
lines = scan.stdout.strip().splitlines()
hits = eval(lines[0]) if lines else None
check("MB2 from inside: no environ holds the token or data key; only PID 1 holds the (used) code; no k8s credentials",
      lines and hits is not None and not [h for h in hits if h[1] in ("token", "data_key")]
      and all(h[0] == "/proc/1/environ" for h in hits) and lines[1] == "False", (lines, scan.stderr[-200:]))

# MB3
try:
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}/api/machine/boot", data=b"{}", method="POST",
                           headers={"Authorization": f"Bearer {code}", "X-Kryex-Machine": MACHINE}), timeout=5)
    replay = 200
except urllib.error.HTTPError as e:
    replay = e.code
check("MB3 the leftover code is worthless: a replay is refused", replay == 403, replay)

# MB6
git = docker("exec", "kxboot", "git", "--version").stdout.strip()
term = docker("exec", "kxboot", "sh", "-c", "echo shell-ok").stdout.strip()
check("MB6 after the trade: the backend answers the broker (MB1), a shell and git run",
      real is True and git.startswith("git version") and term == "shell-ok", (git, term))
docker("rm", "-f", "kxboot")

# MB4
used = code
run("kxboot4", used, port=18091)
ec = wait_exit("kxboot4", 30)
logs = docker("logs", "kxboot4").stderr + docker("logs", "kxboot4").stdout
check("MB4 a refused (used) code: the machine stops at once with exit 4; the backend never started",
      ec == 4 and "refusing to start" in logs and "backend started" not in logs, (ec, logs[-300:]))
docker("rm", "-f", "kxboot4")

# MB5
t0 = time.time()
run("kxboot5", secrets.token_urlsafe(32), url="http://host.docker.internal:9/api/machine/boot", port=18092)
ec5 = wait_exit("kxboot5", 150)
logs5 = docker("logs", "kxboot5").stderr + docker("logs", "kxboot5").stdout
check("MB5 the broker unreachable: retried (~1 min), then exit 4; the backend never started",
      ec5 == 4 and time.time() - t0 > 40 and "boot attempt 8" in logs5 and "backend started" not in logs5,
      (ec5, round(time.time() - t0), logs5[-300:]))
docker("rm", "-f", "kxboot5")

# MB7
code7, gen7 = secrets.token_urlsafe(32), "0123456789ab"
codes[code7] = False
calls.clear()
run("kxboot7", code7, port=18093, gen=gen7)
up7 = False
end7 = time.time() + 60
while time.time() < end7 and not up7:
    try:
        up7 = urllib.request.urlopen("http://127.0.0.1:18093/healthz", timeout=2).status == 200
    except Exception:
        time.sleep(1)
check("MB7 started with its own code slot: names it (X-Kryex-Boot-Gen) when it trades, and comes up",
      up7 and any(c[0] == "/api/machine/boot" and c[3] == gen7 for c in calls), (up7, calls))
docker("rm", "-f", "kxboot7")

srv.shutdown()
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
