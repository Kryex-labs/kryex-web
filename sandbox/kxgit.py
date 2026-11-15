"""GitHub on a Kryex web cloud machine, without a GitHub token on the machine.

Git on this machine talks to Kryex Cloud's git proxy instead of github.com (kryex-cloud app/web_github.py): a global
`url.<cloud>/web/git/github/.insteadOf https://github.com/` plus this file as the credential helper for the cloud
host only. Kryex Cloud adds the person's own GitHub authorization on its side. So `git clone https://github.com/o/r`
works the same from the Code tab's repo picker and from the agent mid-session, and nothing here can leak a token.

The credential this helper answers with (user id + "<device>.<web credential>") is only accepted from the web
machines' NAT, for this person and this device -- copied anywhere else it is worthless.

  python kxgit.py setup                 configure git for the machine's owner (sandboxd runs it at start)
  python kxgit.py credential get        git credential helper protocol (stdin key=value lines)
and, imported by sandboxd: repos(), clone(full_name).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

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
        return os.environ.get("SANDBOX_DEVICE_ID", "")


def _basic() -> tuple[str, str] | None:
    uid, dev, cred = str(_account().get("user_id") or ""), _device_id(), os.environ.get("KRYEX_APP_VERSION", "")
    if not uid or not dev or not cred.startswith("web."):
        return None
    return uid, f"{dev}.{cred}"


def _git(*args: str) -> None:
    subprocess.run(["git", *args], env={**os.environ, "HOME": HOME}, check=False, capture_output=True, timeout=20)


def setup() -> None:
    """Point git at the proxy for github.com, and at this helper for the proxy's host. Idempotent."""
    os.makedirs(HOME, exist_ok=True)
    os.makedirs(REPOS, exist_ok=True)
    helper = f"!{sys.executable} {os.path.abspath(__file__)} credential"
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


def _cloud_get(path: str, timeout: float = 30) -> tuple[int, dict]:
    pair = _basic()
    if not pair:
        return 401, {"error": "This cloud machine isn't signed in yet. Reload app.kryexlabs.com."}
    tok = base64.b64encode(f"{pair[0]}:{pair[1]}".encode()).decode()
    req = urllib.request.Request(f"{CLOUD}{path}", headers={"Authorization": f"Basic {tok}", "User-Agent": "kryex-web-machine"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read() or b"{}").get("detail")
        except Exception:
            detail = ""
        return e.code, {"error": detail or f"Kryex Cloud answered {e.code}"}
    except Exception as e:
        return 502, {"error": f"Couldn't reach Kryex Cloud: {type(e).__name__}"}


async def repos() -> tuple[int, dict]:
    return await asyncio.to_thread(_cloud_get, "/web/github/repos")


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
    env = {**os.environ, "HOME": HOME, "GIT_TERMINAL_PROMPT": "0"}
    if os.path.isdir(f"{dest}/.git"):
        p = await asyncio.create_subprocess_exec("git", "-C", dest, "fetch", "--prune", "--quiet", env=env,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(), 300)
        return 200, {"ok": True, "path": dest, "existed": True,
                     "warning": "" if p.returncode == 0 else (err or b"").decode(errors="replace")[-300:]}
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    p = await asyncio.create_subprocess_exec("git", "clone", "--quiet", "--filter=blob:none",
                                             f"https://github.com/{full_name}.git", dest, env=env,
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


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "setup":
        setup()
    elif len(sys.argv) >= 3 and sys.argv[1] == "credential":
        credential(sys.argv[2])
