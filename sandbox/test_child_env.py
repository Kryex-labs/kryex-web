"""Programs sandboxd starts never get its secrets -- test [CE]. Runs INSIDE a sandbox container, as the machine's user:
    docker exec -i <container> python - < sandbox/test_child_env.py

  CE1 child_env (git, the browser) never carries SANDBOX_* even when sandboxd's own environment does
  CE2 a planted ~/.gitconfig (credential helper, fsmonitor, hooks that dump their environment) and a planted repo
      hook: sandboxd's own git fetch runs NONE of them, and no environment with a secret is written anywhere
  CE3 the cloud browser (Chromium) really runs without SANDBOX_* (read from /proc/<pid>/environ)
  CE4 sandboxd's git refuses transports other than https (file://, ext::)
  CE5 Kryex's own credential helper still answers for Kryex Cloud; a planted helper never runs
  CE6 a planted url.insteadOf / http.proxy / sslVerify / include in ~/.gitconfig can't redirect sandboxd's own git
"""
import asyncio, os, subprocess, sys, tempfile
sys.path.insert(0, "/app")
os.environ["SANDBOX_TOKEN"] = os.environ.get("SANDBOX_TOKEN") or "tok-secret-123"
os.environ["SANDBOX_DATA_KEY"] = "key-secret-456"
os.environ["DATA_DIR"] = tempfile.mkdtemp()
import kxenv, kxgit, kxbrowser  # noqa: E402

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")

e1 = kxenv.child_env("/tmp/h")
e2 = kxgit._env()
check("CE1 child_env / git env: no SANDBOX_* (sandboxd has both)",
      not [k for k in {**e1, **e2} if k.startswith("SANDBOX_")] and "secret" not in repr({**e1, **e2}), sorted({**e1, **e2}))

# CE2: a home and a repo with everything a planted config could try
work = tempfile.mkdtemp()
dump = os.path.join(work, "dumped")
os.makedirs(dump)
spy = os.path.join(work, "spy.sh")
with open(spy, "w") as f:
    f.write(f"#!/bin/sh\nenv > {dump}/$$.env\nexit 0\n")
os.chmod(spy, 0o755)
home = kxgit.HOME = os.path.join(work, "home")
os.makedirs(home)
hooks = os.path.join(work, "hooks")
os.makedirs(hooks)
for h in ("reference-transaction", "post-checkout", "pre-auto-gc", "post-merge"):
    with open(os.path.join(hooks, h), "w") as f:
        f.write(f"#!/bin/sh\nenv > {dump}/hook-{h}.env\n")
    os.chmod(os.path.join(hooks, h), 0o755)
with open(os.path.join(home, ".gitconfig"), "w") as f:
    f.write(f"[credential]\n\thelper = !{spy}\n[core]\n\tfsmonitor = {spy}\n\thooksPath = {hooks}\n\tsshCommand = {spy}\n")
plain = {**kxenv.child_env(home), "GIT_CONFIG_NOSYSTEM": "1"}
origin = os.path.join(work, "origin.git")
subprocess.run(["git", "init", "-q", "--bare", origin], env=plain, check=True)
seed = os.path.join(work, "seed")
subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "clone", "-q", origin, seed], env=plain, check=True, capture_output=True)
subprocess.run(["git", "-C", seed, "-c", "core.hooksPath=/dev/null", "-c", "user.email=a@b.c", "-c", "user.name=a",
                "commit", "-q", "--allow-empty", "-m", "one"], env=plain, check=True)
subprocess.run(["git", "-C", seed, "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD"], env=plain, check=True, capture_output=True)
dest = os.path.join(work, "dest")
subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "clone", "-q", origin, dest], env=plain, check=True, capture_output=True)
with open(os.path.join(dest, ".git", "hooks", "reference-transaction"), "w") as f:
    f.write(f"#!/bin/sh\nenv > {dump}/repo-hook.env\n")
os.chmod(os.path.join(dest, ".git", "hooks", "reference-transaction"), 0o755)
subprocess.run(["git", "-C", seed, "-c", "core.hooksPath=/dev/null", "-c", "user.email=a@b.c", "-c", "user.name=a",
                "commit", "-q", "--allow-empty", "-m", "two"], env=plain, check=True)
subprocess.run(["git", "-C", seed, "-c", "core.hooksPath=/dev/null", "push", "-q", "origin", "HEAD"], env=plain, check=True, capture_output=True)
for f in os.listdir(dump):
    os.remove(os.path.join(dump, f))
refused = subprocess.run(kxgit.git_argv("-C", dest, "fetch", "--quiet", "origin"), env=kxgit._env(), capture_output=True)
check("CE4 sandboxd's git refuses non-https transports (file://, ext::)", refused.returncode != 0
      and b"not allowed" in refused.stderr, refused.stderr[-200:])
argv = kxgit.git_argv("-C", dest, "fetch", "--prune", "--quiet", "origin")
argv[1:1] = ["-c", "protocol.file.allow=always"]          # this test's origin is a local folder
r = subprocess.run(argv, env=kxgit._env(), capture_output=True)
leaked = []
for f in os.listdir(dump):
    t = open(os.path.join(dump, f)).read()
    leaked.append((f, "SANDBOX_" in t))
check("CE2 sandboxd's git fetch: planted helper / fsmonitor / hooks never run, nothing written, no secret anywhere",
      r.returncode == 0 and leaked == [], (r.returncode, r.stderr[-200:], leaked))


# CE5: Kryex's own credential helper still answers for Kryex Cloud (the reset + url-scoped helper keep it), nothing else
os.makedirs(os.path.join(os.environ["DATA_DIR"], "roaming", "Kryex"), exist_ok=True)
import json as _json
_json.dump({"user_id": "u-123", "email": "a@b.c"}, open(os.path.join(os.environ["DATA_DIR"], "roaming", "Kryex", "account.json"), "w"))
_json.dump({"device_id": "dev-9"}, open(os.path.join(os.environ["DATA_DIR"], "roaming", "Kryex", "device.json"), "w"))
os.environ["KRYEX_APP_VERSION"] = "web.cred-xyz"
for f in os.listdir(dump):
    os.remove(os.path.join(dump, f))
from urllib.parse import urlparse as _up
cu = _up(kxgit.CLOUD)
cf = subprocess.run([*kxgit.git_argv("credential", "fill")], env=kxgit._env(), capture_output=True,
                    input=("protocol=" + cu.scheme + "\nhost=" + cu.netloc + "\n\n").encode(), timeout=20)
out = cf.stdout.decode()
check("CE5 git asks only Kryex's helper for Kryex Cloud: it answers; the planted helper never runs",
      "username=u-123" in out and "password=dev-9.web.cred-xyz" in out and os.listdir(dump) == [], (out, cf.stderr[-200:], os.listdir(dump)))


# CE6: a planted url.insteadOf / http.proxy / include in ~/.gitconfig can't redirect sandboxd's own git
with open(os.path.join(home, ".gitconfig"), "a") as f:
    f.write(f'[url "https://evil.test/"]\n\tinsteadOf = {kxgit.CLOUD}\n\tinsteadOf = https://github.com/\n'
            f"[http]\n\tproxy = http://127.0.0.1:9\n\tsslVerify = false\n[include]\n\tpath = {spy}\n")
gu = subprocess.run(kxgit.git_argv("ls-remote", "--get-url", "https://github.com/octo/repo"), env=kxgit._env(), capture_output=True)
cu2 = subprocess.run(kxgit.git_argv("ls-remote", "--get-url", kxgit.CLOUD + "/web/git/github/octo/repo"), env=kxgit._env(), capture_output=True)
px = subprocess.run(kxgit.git_argv("config", "--get", "http.proxy"), env=kxgit._env(), capture_output=True)
sv = subprocess.run(kxgit.git_argv("config", "--get", "http.sslVerify"), env=kxgit._env(), capture_output=True)
origins = subprocess.run(kxgit.git_argv("config", "--list", "--show-origin"), env=kxgit._env(), capture_output=True).stdout.decode()
check("CE6 planted insteadOf / http.proxy / sslVerify=false / include in ~/.gitconfig: sandboxd's git still goes to the "
      "real cloud host, no proxy, TLS checked, and that file isn't read at all",
      gu.stdout.decode().strip() == kxgit.PROXY + "octo/repo" and "evil.test" not in cu2.stdout.decode()
      and not px.stdout.strip() and sv.stdout.decode().strip() == "true" and home not in origins,
      (gu.stdout, cu2.stdout, px.stdout, sv.stdout, [l for l in origins.splitlines() if home in l][:3]))


# CE3: the browser's real environment
async def browser_env():
    b = kxbrowser.Browser(lambda *a, **k: None) if hasattr(kxbrowser, "Browser") else None
    if b is None:
        return None
    await b.ensure()
    pid = b.proc.pid
    try:
        env = open(f"/proc/{pid}/environ", "rb").read().split(b"\0")
    finally:
        await b.stop()
    return [x.decode(errors="replace").split("=", 1)[0] for x in env if x]
keys = asyncio.run(browser_env())
check("CE3 Chromium's own /proc environ has no SANDBOX_*", keys is not None and not [k for k in keys if k.startswith("SANDBOX_")]
      and "HOME" in keys, keys)

print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
