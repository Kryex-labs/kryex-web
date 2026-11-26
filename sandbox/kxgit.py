"""GitHub on a Kryex web cloud machine, without a GitHub token on the machine.

Git on this machine talks to Kryex Cloud's git proxy instead of github.com (kryex-cloud app/web_github.py): a global
`url.<cloud>/web/git/github/.insteadOf https://github.com/` plus this file as the credential helper for the cloud
host only. Kryex Cloud adds the person's own GitHub authorization on its side. So `git clone https://github.com/o/r`
works the same from the Code tab's repo picker and from the agent mid-session, and nothing here can leak a token.

The credential this helper answers with (user id + "<device>.<web credential>") is only accepted from the web
machines' NAT, for this person and this device -- copied anywhere else it is worthless.

  python kxgit.py setup                 configure git for the machine's owner (sandboxd runs it at start)
  python kxgit.py credential get        git credential helper protocol (stdin key=value lines)
and, imported by sandboxd: clone(full_name). The repo LIST is the browser's (via the broker), never the machine's.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlparse

import kxenv

DATA_DIR = os.environ.get("DATA_DIR", "/data")
CLOUD = (os.environ.get("KRYEX_CLOUD_URL") or "https://auth.kryexlabs.com").rstrip("/")
PROXY = f"{CLOUD}/web/git/github/"
REPOS = f"{DATA_DIR}/workspace"
NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
HOME = f"{DATA_DIR}/home"


def _account() -> dict:
    try:
        with open(f"{DATA_DIR}/roaming/Kryex/account.json", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _device_id() -> str:
    try:
        with open(f"{DATA_DIR}/roaming/Kryex/device.json", encoding="utf-8") as f:
            return str(json.load(f).get("device_id") or "")
    except Exception:
        return os.environ.get("KX_DEVICE_ID", "") or os.environ.get("SANDBOX_DEVICE_ID", "")


def _basic() -> tuple[str, str] | None:
    uid, dev, cred = str(_account().get("user_id") or ""), _device_id(), os.environ.get("KRYEX_APP_VERSION", "")
    if not uid or not dev or not cred.startswith("web."):
        return None
    return uid, f"{dev}.{cred}"


def _env(own_ops: bool = True) -> dict:
    """git's environment: an allow-list (kxenv), never sandboxd's (SANDBOX_TOKEN / SANDBOX_DATA_KEY). The device id
    is passed under a plain name for the credential helper's fallback; no system config. For sandboxd's own clone /
    fetch (own_ops) the person's ~/.gitconfig is not read at all (GIT_CONFIG_GLOBAL=/dev/null): it is writable by the
    agent and the terminal, so a planted url.insteadOf, http.proxy, include.path or filter could otherwise redirect or
    run something in sandboxd's authenticated fetch. What sandboxd's git needs is passed on the command line
    (git_argv). setup() writes that file (for the person's own git) and so keeps it."""
    extra = {"GIT_CONFIG_GLOBAL": "/dev/null"} if own_ops else {}
    return kxenv.child_env(HOME, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                           KX_DEVICE_ID=os.environ.get("SANDBOX_DEVICE_ID", ""), **extra)


def _helper() -> str:
    return f"!{sys.executable} {os.path.abspath(__file__)} credential"


def git_argv(*args: str) -> list:
    """git with what a planted config could otherwise run during sandboxd's own clone / fetch switched off: no hooks,
    no fsmonitor, https only, and only Kryex's credential helper (an empty credential.helper first clears any other)."""
    local = ["-c", "protocol.http.allow=always"] if CLOUD.startswith("http://") else []   # a local test cloud only
    return ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", *local,
            "-c", "credential.helper=", "-c", f"credential.{CLOUD}.helper={_helper()}",
            "-c", f"url.{PROXY}.insteadOf=https://github.com/", "-c", f"url.{PROXY}.insteadOf=git@github.com:",
            "-c", "http.sslVerify=true", *args]


def _git(*args: str) -> None:
    subprocess.run(["git", *args], env=_env(own_ops=False), check=False, capture_output=True, timeout=20)


def setup() -> None:
    """Point git at the proxy for github.com, and at this helper for the proxy's host. Idempotent."""
    os.makedirs(HOME, exist_ok=True)
    os.makedirs(REPOS, exist_ok=True)
    helper = _helper()
    _git("config", "--global", "--replace-all", f"url.{PROXY}.insteadOf", "https://github.com/")
    _git("config", "--global", "--add", f"url.{PROXY}.insteadOf", "git@github.com:")
    _git("config", "--global", "--replace-all", f"credential.{CLOUD}.helper", "")       # no other helpers for us
    _git("config", "--global", "--add", f"credential.{CLOUD}.helper", helper)
    _git("config", "--global", "init.defaultBranch", "main")
    acc = _account()
    email = str(acc.get("email") or "").strip()
    if email:
        _git("config", "--global", "user.email", email)
        _git("config", "--global", "user.name", str(acc.get("name") or acc.get("display_name") or email.split("@")[0]))


def credential(op: str) -> None:
    """git-credential protocol: answer `get` for the cloud host only; ignore store/erase."""
    if op != "get":
        return
    req = {}
    for line in sys.stdin.read().splitlines():
        k, _, v = line.partition("=")
        req[k.strip()] = v.strip()
    want = urlparse(CLOUD)
    if req.get("protocol") != want.scheme or req.get("host") != want.netloc:
        return
    pair = _basic()
    if pair:
        sys.stdout.write(f"username={pair[0]}\npassword={pair[1]}\n")


def repo_dir(full_name: str) -> str | None:
    owner, _, name = str(full_name or "").partition("/")
    if not NAME.match(owner) or not NAME.match(name) or owner.startswith(".") or name.startswith("."):
        return None
    return f"{REPOS}/{owner}/{name}"


async def clone(full_name: str) -> tuple[int, dict]:
    """Clone (or, if already here, fetch) a repo into /data/workspace/<owner>/<repo>. {ok, path, existed}."""
    dest = repo_dir(full_name)
    if not dest:
        return 400, {"error": "That isn't a GitHub repo name (owner/repo)."}
    env = _env()
    if os.path.isdir(f"{dest}/.git"):
        p = await asyncio.create_subprocess_exec(*git_argv("-C", dest, "fetch", "--prune", "--quiet"), env=env,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(), 300)
        return 200, {"ok": True, "path": dest, "existed": True,
                     "warning": "" if p.returncode == 0 else (err or b"").decode(errors="replace")[-300:]}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    p = await asyncio.create_subprocess_exec(*git_argv("clone", "--quiet", "--filter=blob:none",
                                                      f"https://github.com/{full_name}.git", dest), env=env,
                                             stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(p.communicate(), 900)
    except asyncio.TimeoutError:
        p.kill()
        return 504, {"error": "Cloning took too long (15 minutes)."}
    if p.returncode != 0:
        msg = (err or b"").decode(errors="replace").strip().splitlines()
        return 502, {"error": (msg[-1] if msg else "git clone failed")[:300]}
    return 200, {"ok": True, "path": dest, "existed": False}


# Projects started WITHOUT GitHub (the Code tab's "Start a new project"): /data/workspace/my_projects/<name>. An
# underscore can never be in a GitHub user or organization name, so a clone (<owner>/<repo>) never lands in here. Each
# gets its own git history (init + a first commit) so it shows in "resume" like a clone and can go to GitHub later. It
# lives with the person's other files -- saved to Cloud Storage the same way, no disk of its own -- and a person keeps
# at most MAX_PROJECTS of them (each makes the machine's start a little slower).
PROJECTS = f"{REPOS}/my_projects"
MAX_PROJECTS = 10
README = ("# {title}\n\nStarted with Kryex Code in your browser. This project lives on your Kryex cloud machine: to keep "
          "a copy, download it (Files panel \u2192 Download project) or connect GitHub.\n")


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(name or "").strip()).strip("-._")[:60]


def projects() -> list:
    try:
        return sorted(d for d in os.listdir(PROJECTS) if not d.startswith(".") and os.path.isdir(f"{PROJECTS}/{d}"))
    except FileNotFoundError:
        return []


def new_project(name: str = "") -> tuple[int, dict]:
    """A new project on this machine, no GitHub: {ok, path, name, full_name}. 409 past MAX_PROJECTS."""
    have = projects()
    if len(have) >= MAX_PROJECTS:
        return 409, {"error": f"You already have {MAX_PROJECTS} projects on your cloud machine. Open one of them, or "
                              "connect GitHub to keep working on more.", "limit": MAX_PROJECTS}
    title = str(name or "").strip()[:60] or "My project"
    base = _slug(title) or "my-project"
    os.makedirs(PROJECTS, exist_ok=True)
    slug, i = base, 2
    while True:                                      # two quick clicks: each gets its own folder, never an error
        try:
            os.mkdir(f"{PROJECTS}/{slug}")
            break
        except FileExistsError:
            slug, i = f"{base}-{i}", i + 1
            if i > 500:
                return 409, {"error": "Too many projects with that name. Pick another name."}
    dest = f"{PROJECTS}/{slug}"
    with open(f"{dest}/README.md", "w", encoding="utf-8") as f:
        f.write(README.format(title=title))
    acc = _account()
    email = str(acc.get("email") or "").strip() or "you@kryex.local"
    who = str(acc.get("name") or acc.get("display_name") or email.split("@")[0])
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", f"user.name={who}",
           "-c", f"user.email={email}", "-C", dest]
    env = _env()                                     # no ~/.gitconfig: a planted config can't run anything here
    for args in (("init", "-q", "-b", "main"), ("add", "-A"), ("commit", "-q", "-m", f"Start {title}")):
        try:
            r = subprocess.run([*git, *args], env=env, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            break
        if r.returncode != 0:                        # a folder without history still works (and is still listed)
            break
    return 200, {"ok": True, "path": dest, "name": slug, "full_name": f"my_projects/{slug}"}


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "setup":
        setup()
    elif len(sys.argv) >= 3 and sys.argv[1] == "credential":
        credential(sys.argv[2])
