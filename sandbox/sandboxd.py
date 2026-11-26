"""sandboxd — the host inside each Kryex web sandbox.

Starts the Kryex Code backend (the desktop app's own http_server.py, unchanged) in stdio mode and relays its
line-delimited JSON frames over ONE authenticated WebSocket to the broker. It plays the part Electron's main
process plays on the desktop: it hands the backend its local data key, maps the backend's "ready" frame to the
renderer's host_event, and keeps the backend running across reconnects.

Security (docs/SECURITY.md):
  * Only the broker can connect: every WebSocket must present the session's token (constant-time compare).
    The pod has no public address; NetworkPolicy allows ingress from the broker only.
  * Frames from the client are size-capped and must be one of the bridge's known shapes; anything else is dropped.
  * The backend runs as this (non-root) user with its data under /data; no cloud credentials exist in the pod.

Environment (set by the broker when it creates the pod):
  SANDBOX_BOOT      a one-time boot code; traded at KX_BOOT_URL (with KX_MACHINE) for the two secrets below, before
                    anything else starts. They then live in this process's memory only (see boot_exchange).
  SANDBOX_TOKEN     secret the broker must present -- only from the env for local tests and the legacy fallback pod
  SANDBOX_DATA_KEY  base64 32-byte key for the backend's secret store (same)
  BACKEND_DIR       where http_server.py lives (default /app/backend)
  DATA_DIR          persistent session data (default /data)
  KRYEX_APP_VERSION reported to Kryex Cloud (default web)
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import signal
import sys
import threading
import time

from websockets.asyncio.server import ServerConnection, serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kxgit  # noqa: E402  GitHub through Kryex Cloud's git proxy (no token on this machine)
import kxbrowser  # noqa: E402  the Code tab's browser: headless Chromium on this machine
import kxfiles  # noqa: E402  attachments the browser uploads (/data/uploads)
import kxterm  # noqa: E402  the Code tab's terminal: a shell on this machine
import kxsummary  # noqa: E402  the session list, for the desktop app (no content)
import kxstore  # noqa: E402  the person's files live in Cloud Storage, not on a disk of this machine
import re as _re  # noqa: E402

TOKEN = os.environ.get("SANDBOX_TOKEN", "")
DATA_KEY = os.environ.get("SANDBOX_DATA_KEY", "")
BOOT_URL = os.environ.get("KX_BOOT_URL", "")
BOOT_GEN = os.environ.get("KX_BOOT_GEN", "")[:16]
MACHINE = os.environ.get("KX_MACHINE", "")
BACKEND_DIR = os.environ.get("BACKEND_DIR", "/app/backend")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
PORT = int(os.environ.get("PORT", "8080"))
MAX_FRAME = 16 * 1024 * 1024          # attachments (images, PDFs) travel inline as base64
MAX_LINE = 64 * 1024 * 1024           # one backend output line (a whole session load can be large)
# The only frame the renderer sends the backend (Electron's main.js forwards exactly `command: "rpc"`; everything
# else is host-side). Notably a client can never send `type: "local_key"` and swap the backend's data key.
ALLOWED_COMMANDS = {"rpc"}
MAX_CLIENTS = 8
# A page whose connection dropped (network blip, broker restart) and comes back within ORPHAN_S, saying the same page
# id, gets the SAME client number back and everything that came for it meanwhile: a running answer keeps streaming
# into that page instead of being dropped. Bounded per page.
ORPHAN_S = 180
ORPHAN_MAX_BYTES = 32 * 1024 * 1024
PAGE_ID = _re.compile(r"^[A-Za-z0-9_-]{8,40}$")
# The backend's own sign-in / sign-out / account-switch actions. Refused here: the broker signs the cloud machine in
# as its owner, and a session inside must not be able to sign it out or into someone else.
IDENTITY_PATHS = {f"/account/{a}" for a in ("signin", "signup", "verify-otp", "resend", "oauth", "signin-browser",
                                            "signout", "sessions-signout", "providers")}


def log(*a):
    print(time.strftime("%H:%M:%S"), "sandboxd:", *a, file=sys.stderr, flush=True)


class Client:
    """One open connection, with its OWN outgoing queue and sender. The backend's output is read by one pump and
    handed to each tab's queue without ever waiting on a tab: a slow tab (busy browser, bad network) can no longer
    stall the pump -> fill the backend's stdout -> block the agent and freeze every other tab. A tab that falls
    hopelessly behind is disconnected (it reconnects and reloads); nobody else notices."""
    QUEUE_MAX = 20000

    def __init__(self, conn: ServerConnection):
        self.conn = conn
        self.q: asyncio.Queue = asyncio.Queue()
        self.dead = False
        self.task = asyncio.create_task(self._send_loop())

    def push(self, text: str):
        if self.dead:
            return
        if self.q.qsize() >= self.QUEUE_MAX:
            self.dead = True
            log("a tab fell too far behind: disconnecting it (it will reconnect)")
            _keep(self.conn.close(4408, "Reconnecting: this tab fell behind."))
            return
        self.q.put_nowait(text)

    async def _send_loop(self):
        try:
            while True:
                await self.conn.send(await self.q.get())
        except Exception:
            self.dead = True

    def stop(self):
        self.task.cancel()


class Backend:
    """The Kryex backend process; outlives any one client connection."""

    def __init__(self):
        self.proc: asyncio.subprocess.Process | None = None
        self.ready = False
        # Every open connection to this machine (browser tabs, web + desktop at once). Requests are tagged with their
        # connection's number on the way in, so each answer goes back only to the tab that asked.
        self.clients: dict[int, Client] = {}
        self.pages: dict[int, str] = {}                   # client number -> the page id it said it was
        self.orphans: dict[int, dict] = {}                # client number -> {page, at, buf, bytes} after a drop
        self.next_no = 0
        self.last_activity = time.time()
        self.restarting = False

    @staticmethod
    def env() -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": f"{DATA_DIR}/home",
            "APPDATA": f"{DATA_DIR}/roaming",
            "LOCALAPPDATA": f"{DATA_DIR}/local",
            "KRYEX_LOG_DIR": f"{DATA_DIR}/logs",
            "KRYEX_APP_VERSION": os.environ.get("KRYEX_APP_VERSION", "web"),
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
            "LANG": "C.UTF-8",
            # The key frame below is always our first write: the patched backend installs it before its startup hooks
            # (sandbox/backend_patch.py; without it a cold start waited 15 s for the key).
            "KRYEX_KEY_FRAME_FIRST": "1",
            # One person per machine: the backend keeps its files in the flat layout (the desktop app separates
            # local sessions per Kryex account because several people can share one computer; code_agent
            # _one_account_machine).
            "KRYEX_ONE_ACCOUNT": "1",
        }
        for k in ("KRYEX_CLOUD_URL", "TZ"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        return env

    async def start(self):
        env = self.env()
        for d in ("home", "roaming", "local", "logs", "workspace", "roaming/Kryex"):
            os.makedirs(f"{DATA_DIR}/{d}", exist_ok=True)
        try:
            await asyncio.to_thread(kxgit.setup)       # git -> Kryex Cloud's proxy for github.com (sandbox/kxgit.py)
        except Exception as e:
            log("git setup skipped:", type(e).__name__)
        # The device identity the broker assigned this cloud machine (Kryex Cloud checks the web credential in
        # KRYEX_APP_VERSION against the signed-in person AND this id). Written before the backend reads it.
        dev_id = os.environ.get("SANDBOX_DEVICE_ID", "")
        dev_path = f"{DATA_DIR}/roaming/Kryex/device.json"
        if dev_id and len(dev_id) == 32 and all(c in "0123456789abcdef" for c in dev_id):
            try:
                with open(dev_path, encoding="utf-8") as f:
                    current = json.load(f).get("device_id")
            except Exception:
                current = None
            if current != dev_id:
                with open(dev_path, "w", encoding="utf-8") as f:
                    json.dump({"device_id": dev_id, "label": "Kryex web · cloud machine", "platform": "web",
                               "created_at": int(time.time())}, f)
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, f"{BACKEND_DIR}/http_server.py", "--mode", "stdio",
            cwd=BACKEND_DIR, env=env, limit=MAX_LINE,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None,
        )
        # The backend's secret store: on non-Windows hosts the host hands it a key at startup
        # (the desktop's Electron does the same with the OS keychain).
        await self.write({"type": "local_key", "key": DATA_KEY or None, "source": "kryex-web",
                          "problem": "" if DATA_KEY else "keystore-unavailable"})
        _keep(self.pump(self.proc))
        log("backend started, pid", self.proc.pid)

    async def write(self, obj: dict):
        if not self.proc or not self.proc.stdin:
            return
        self.proc.stdin.write((json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def pump(self, proc: asyncio.subprocess.Process):
        assert proc.stdout
        while True:
            try:
                raw = await proc.stdout.readline()
            except (asyncio.LimitOverrunError, ValueError):
                log("dropped an oversized backend line")
                continue
            if not raw:
                break
            before = self.last_activity
            self.last_activity = time.time()              # the agent is working (even with no one watching)
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue                                   # stray print from a library: not a frame
            if obj.get("type") == "ready":
                self.ready = True
                line = json.dumps({"type": "host_event", "event": "backend-ready"})
            rid = obj.get("id")
            if isinstance(rid, str) and rid.startswith("kxs:"):
                # sandboxd's own call (the session summary): not activity -- it must never keep an idle machine up
                self.last_activity = before
                fut = _internal.get(rid)
                if fut is not None and not fut.done():
                    fut.set_result(obj)
                continue
            if isinstance(rid, str) and rid.startswith("c") and ":" in rid:
                no, _, orig = rid[1:].partition(":")
                c = self.clients.get(int(no)) if no.isdigit() else None
                obj["id"] = orig
                if c is None:
                    o = self.orphans.get(int(no)) if no.isdigit() else None
                    if o is not None and o["bytes"] < ORPHAN_MAX_BYTES:
                        text = json.dumps(obj)
                        o["buf"].append(text)              # kept for that page, if it comes back soon
                        o["bytes"] += len(text)
                    continue                               # that tab is gone: nobody to answer
                c.push(json.dumps(obj))
            else:
                for c in list(self.clients.values()):      # machine-wide events (ready, status) go to every tab
                    c.push(line)
        code = await proc.wait()
        if self.restarting or proc is not self.proc:
            return                                         # stopped on purpose (sign-in); start() follows
        log("backend exited with", code, "- stopping the sandbox")
        os.kill(os.getpid(), signal.SIGTERM)               # the pod restarts or the broker recreates it

    async def stop(self):
        if self.proc and self.proc.returncode is None:
            self.restarting = True
            self.ready = False
            try:
                self.proc.stdin.close()                    # the backend's own clean shutdown on stdin EOF
                await asyncio.wait_for(self.proc.wait(), 10)
            except Exception:
                self.proc.kill()
                await self.proc.wait()

    async def adopt(self, session: dict, owner: str) -> dict:
        """Sign this machine in as its owner (sandbox/adopt.py), with the backend stopped, then start it again."""
        await self.stop()
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "adopt.py"),
                cwd=BACKEND_DIR, env={**self.env(), "BACKEND_DIR": BACKEND_DIR},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None)
            payload = json.dumps({"session": session, "owner": owner, "data_key": DATA_KEY}) + "\n"
            stdout, _ = await asyncio.wait_for(proc.communicate(payload.encode()), 60)
            try:
                result = json.loads(stdout.decode().strip().splitlines()[-1])
            except Exception:
                result = {"ok": False, "kind": "crashed", "detail": "sign-in helper failed"}
        finally:
            self.restarting = False
            await self.start()
        return result

    @staticmethod
    def status() -> dict:
        """Who this machine is signed in as (account.json's plain user_id; bearer fields stay encrypted)."""
        try:
            with open(f"{DATA_DIR}/roaming/Kryex/account.json", encoding="utf-8") as f:
                acc = json.load(f)
            return {"signed_in": bool(acc.get("license")), "user_id": acc.get("user_id", "")}
        except Exception:
            return {"signed_in": False, "user_id": ""}


backend = Backend()
# Files in Cloud Storage (kxstore.py) when the broker gave this machine a folder; None = an older-style machine whose
# /data is its own disk (nothing to restore or save elsewhere).
store = kxstore.Store(DATA_DIR, log, TOKEN) if kxstore.enabled() else None


def _authorized(headers: Headers) -> bool:
    auth = headers.get("Authorization", "")
    given = auth[7:] if auth.startswith("Bearer ") else ""
    return bool(TOKEN) and hmac.compare_digest(given.encode(), TOKEN.encode())


def _from_this_machine(conn: ServerConnection) -> bool:
    import ipaddress
    try:
        peer = ipaddress.ip_address(str(conn.remote_address[0]).split("%")[0])
        local = ipaddress.ip_address(str(conn.local_address[0]).split("%")[0])
    except Exception:
        return True                                        # can't tell: refuse
    if getattr(peer, "ipv4_mapped", None):
        peer = peer.ipv4_mapped
    if getattr(local, "ipv4_mapped", None):
        local = local.ipv4_mapped
    return peer.is_loopback or peer.is_unspecified or peer == local


def process_request(conn: ServerConnection, request: Request) -> Response | None:
    # Only the broker talks to sandboxd, and it is not a browser: anything carrying a browser Origin is a web page --
    # e.g. one opened in this machine's own Code-tab browser (sandbox/kxbrowser.py) -- and is refused before the token
    # check. (The token is required on top; a page can't set an Authorization header on a WebSocket anyway.)
    if request.headers.get("Origin") is not None:
        return conn.respond(403, "forbidden\n")
    # Only the broker, from outside this machine. Code running here (the agent, a terminal, its browser) runs as the
    # same user as this server. The token is no longer in the container's environment (only a used boot code is,
    # boot_exchange), but defence in depth: a connection from this machine itself (loopback, or its own address) is
    # refused whatever
    # token it carries -- so nothing on the machine can type into the person's terminal or drive their browser tab.
    if _from_this_machine(conn):
        return conn.respond(403, "forbidden\n")
    if request.path == "/healthz":
        return conn.respond(200, "ok\n")
    if request.path not in ("/ws", "/control"):
        return conn.respond(404, "not found\n")
    if not _authorized(request.headers):
        return conn.respond(401, "unauthorized\n")
    return None


async def control(conn: ServerConnection):
    """The broker's private channel: {"status": true} -> who this machine is signed in as;
    {"adopt": <Supabase session>, "owner": "<user id>"} -> sign it in as its owner. One request per connection."""
    try:
        req = json.loads(await asyncio.wait_for(conn.recv(), 15))
    except Exception:
        return
    if not isinstance(req, dict):
        return
    if req.get("status"):
        # clients / quiet_s: whether a tab is open or the agent worked recently -- the broker only replaces a machine
        # running an older image when neither (broker/gke.py ensure()).
        # turns_running: replies the agent is working on right now (the backend's live_sync), so the broker only moves a
        # machine to a bigger size when nothing would be cut off. None = this backend can't say (older image).
        turns = None
        if backend.ready:
            try:
                r = await backend_call("/code/resume_notifications",
                                       {"since": time.time(), "client_id": "kxsandboxd0status", "sync_since": None}, timeout=3)
                live = (r.get("body") or {}).get("live")
                turns = len(live) if isinstance(live, list) else None
            except Exception:
                turns = None
        await conn.send(json.dumps({**backend.status(), "clients": len(backend.clients),
                                    "quiet_s": int(time.time() - backend.last_activity),
                                    "turns_running": turns,
                                    # Files in Cloud Storage (kxstore): "migrated" once an older machine's own disk
                                    # has been copied there completely -- the broker can then stop using that disk.
                                    "store": dict(store.stats) if store else None}))
    elif isinstance(req.get("adopt"), dict) and isinstance(req.get("owner"), str):
        log("signing in as the owner")
        result = await backend.adopt(req["adopt"], req["owner"])
        log("sign-in", "ok" if result.get("ok") else f"failed: {result.get('kind')}")
        await conn.send(json.dumps(result))


async def handler(conn: ServerConnection):
    if conn.request.path == "/control":
        return await control(conn)
    # Several at once (tabs, web + desktop). Each gets a number; its requests are tagged with it.
    if len(backend.clients) >= MAX_CLIENTS:
        await conn.close(4429, "Too many open Kryex tabs on this machine. Close one and reload.")
        return
    page = conn.request.headers.get("X-Kryex-Page") or ""
    page = page if PAGE_ID.match(page) else ""
    now = time.time()
    for n, o in list(backend.orphans.items()):
        if now - o["at"] > ORPHAN_S:
            backend.orphans.pop(n, None)
    back = next((n for n, o in backend.orphans.items() if page and o["page"] == page), None)
    if back is not None:
        no = back
        kept = backend.orphans.pop(no)["buf"]
    else:
        backend.next_no += 1
        no = backend.next_no
        kept = []
    client = Client(conn)
    backend.clients[no] = client
    if page:
        backend.pages[no] = page
    log(f"client {no} {'re' if back is not None else ''}attached from {conn.remote_address[0]} ({len(backend.clients)} open"
        f"{f', {len(kept)} kept frames' if kept else ''})")
    if backend.ready:
        client.push(json.dumps({"type": "host_event", "event": "backend-ready"}))
    for text in kept:
        client.push(text)
    try:
        async for msg in conn:
            backend.last_activity = time.time()
            if isinstance(msg, bytes) or len(msg) > MAX_FRAME:
                continue
            try:
                obj = json.loads(msg)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("command") not in ALLOWED_COMMANDS:
                continue
            path = str(obj.get("path") or "")
            if path.startswith("/kxweb/"):
                _keep(kxweb(client, obj))                   # web-only calls sandboxd answers itself
                continue
            if path in IDENTITY_PATHS:
                # Who this cloud machine belongs to is decided by the web sign-in, never from inside it.
                client.push(json.dumps({"id": obj.get("id"), "type": "response", "status": 403, "body": {
                    "ok": False, "error": "Sign-in is managed by app.kryexlabs.com. Sign out or switch accounts there."}}))
                continue
            if obj.get("id") is not None:
                obj["id"] = f"c{no}:{obj['id']}"
            await backend.write(obj)
    except ConnectionClosed:
        pass                                               # replaced, reloaded, or the network dropped: normal
    finally:
        if backend.clients.get(no) is client:
            backend.clients.pop(no, None)
            if backend.pages.get(no):
                backend.orphans[no] = {"page": backend.pages[no], "at": time.time(), "buf": [], "bytes": 0}
        client.stop()
        backend.last_activity = time.time()
        log(f"client {no} detached ({len(backend.clients)} open)")


_tasks: set = set()
_internal: dict = {}                                       # sandboxd's own backend calls: id -> future


async def backend_call(path: str, body: dict, timeout: float = 20) -> dict:
    """Ask the backend something on sandboxd's own account (not a tab's). Doesn't count as activity."""
    import secrets as _secrets
    rid = f"kxs:{_secrets.token_hex(6)}"
    fut = asyncio.get_running_loop().create_future()
    _internal[rid] = fut
    try:
        await backend.write({"command": "rpc", "id": rid, "method": "POST", "path": path, "body": body})
        return await asyncio.wait_for(fut, timeout)
    finally:
        _internal.pop(rid, None)


def _keep(coro):
    """A background task with a reference (an unreferenced pending task can be garbage-collected mid-flight)."""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def kxweb(client: "Client", obj: dict):
    """/kxweb/github/clone {full_name}: clone (or fetch) a repo the person allowed, into /data/workspace."""
    rid, path, body = obj.get("id"), str(obj.get("path") or ""), obj.get("body") or {}
    try:
        if path.startswith("/kxweb/browser/") and isinstance(body, dict):
            status, out = await kxbrowser.handle(browser, path, body)
        elif path == "/kxweb/github/clone" and isinstance(body, dict):
            status, out = await kxgit.clone(str(body.get("full_name") or ""))
        elif path == "/kxweb/github/local":
            status, out = 200, {"repos": await asyncio.to_thread(_local_repos)}
        elif path == "/kxweb/project/new" and isinstance(body, dict):
            status, out = await asyncio.to_thread(kxgit.new_project, str(body.get("name") or ""))
        elif path.startswith("/kxweb/upload/") and isinstance(body, dict):
            status, out = await asyncio.to_thread(kxfiles.handle, path, body)
        elif path.startswith("/kxweb/term/") and isinstance(body, dict):
            status, out = await terminals.handle(path, body)
        else:
            status, out = 404, {"error": "unknown"}
    except Exception as e:
        status, out = 500, {"error": type(e).__name__}
    if rid is not None:
        client.push(json.dumps({"id": rid, "type": "response", "status": status, "body": out}))


def _local_repos() -> list:
    """Repos already cloned on this machine (/data/workspace/<owner>/<repo> with a .git), most recently used first --
    so coming back to the Code tab reopens the last one instead of asking (and cloning) again."""
    root = os.path.join(DATA_DIR, "workspace")
    out = []
    try:
        for owner in os.listdir(root):
            od = os.path.join(root, owner)
            if owner.startswith(".") or not os.path.isdir(od) or os.path.islink(od):
                continue
            for name in os.listdir(od):
                rd = os.path.join(od, name)
                if (os.path.isdir(os.path.join(rd, ".git")) or (owner == "my_projects" and os.path.isdir(rd))) \
                        and not os.path.islink(rd) and not name.startswith("."):
                    out.append({"full_name": f"{owner}/{name}", "path": rd, "used": os.path.getmtime(rd),
                                # started without GitHub (kxgit.new_project): it lives only on this machine
                                **({"local": True} if owner == "my_projects" else {})})
    except OSError:
        pass
    return sorted(out, key=lambda r: -r["used"])


def _browser_push(event: dict):
    """Browser events (loads, title, console, live screen frames) go to every open tab of this person."""
    text = json.dumps(event)
    for c in list(backend.clients.values()):
        c.push(text)


browser = kxbrowser.Browser(_browser_push)


def _term_push(event: dict):
    """Terminal output goes to every open tab of this person; a busy terminal keeps the machine awake."""
    backend.last_activity = time.time()
    _browser_push(event)


terminals = kxterm.Terminals(_term_push, lambda: backend.env())

IDLE_EXIT_S = int(os.environ.get("IDLE_EXIT_S", "0") or 0)


async def idle_watch():
    """Stop the machine after IDLE_EXIT_S with no one connected AND the agent quiet: a finished pod costs nothing,
    its disk (/data) stays, and the broker starts it again on the next visit. A long task keeps it alive."""
    while True:
        await asyncio.sleep(30)
        if not backend.clients and time.time() - backend.last_activity > IDLE_EXIT_S:
            log(f"idle for {IDLE_EXIT_S}s with no one connected: stopping (data is kept)")
            await backend.stop()
            os.kill(os.getpid(), signal.SIGTERM)
            return


def _not_dumpable():
    """The agent, its tools and the terminal run as this same user, so by default they could read this process's
    environment (/proc/<pid>/environ holds SANDBOX_TOKEN) or attach a debugger, then connect to this server as if they
    were the broker: type into the person's terminal, drive their browser tab. Non-dumpable makes /proc/<pid>/environ,
    /proc/<pid>/mem and ptrace off-limits to same-user processes. Children (backend, shell) are unaffected: execve
    makes them dumpable again, and they never get the token (Backend.env is an allow-list)."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(4, 0, 0, 0, 0) != 0:                # PR_SET_DUMPABLE = 4
            log("could not make this process non-dumpable:", ctypes.get_errno())
    except Exception as e:
        log("could not make this process non-dumpable:", e)


def boot_exchange(boot: str) -> bool:
    """The one-time boot code -> this machine's secrets (broker /api/machine/boot), into memory only.

    Why: everything on the machine runs as one user, so a secret in the pod's env sat in /proc/1/environ (tini) where
    the agent could read it (security review 2026-11-19). Now PID 1's environ holds only this code, used up by the
    time anything else runs. Removing SANDBOX_BOOT from os.environ below only keeps it out of children's env: it does
    NOT change /proc/<pid>/environ (the original env block) -- nothing may rely on that; the protection is that the
    code is single-use, and that this process is non-dumpable (_not_dumpable)."""
    global TOKEN, DATA_KEY
    import urllib.error
    import urllib.request
    for attempt in range(8):                              # ~1 minute: the broker may be busy starting up
        req = urllib.request.Request(BOOT_URL, data=b"{}", method="POST",
                                     headers={"Authorization": f"Bearer {boot}", "X-Kryex-Machine": MACHINE,
                                              "Content-Type": "application/json",
                                              # which start's code (broker gke.py: each start has its own)
                                              **({"X-Kryex-Boot-Gen": BOOT_GEN} if BOOT_GEN else {})})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                j = json.loads(r.read() or b"{}")
            if j.get("token") and j.get("data_key"):
                TOKEN, DATA_KEY = str(j["token"]), str(j["data_key"])
                return True
            log("boot: the broker's answer had no secrets")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404):                # wrong, used or expired: retrying can't help
                log(f"boot: refused ({e.code}): stopping (the broker starts a fresh machine next time)")
                return False
            log(f"boot attempt {attempt + 1}: {e.code}")
        except Exception as e:
            log(f"boot attempt {attempt + 1}: {e}")
        time.sleep(min(2 ** attempt, 15))
    return False


async def restore_files() -> bool:
    """Bring the person's files back from Cloud Storage before anything runs. If storage can't be reached, refuse to
    start rather than run on an empty /data (whose saves could make the saved copy look emptier than it is)."""
    for attempt in range(6):
        try:
            await asyncio.to_thread(store.restore)
            return True
        except Exception as e:
            log(f"kxstore: restore attempt {attempt + 1} failed: {e}")
            await asyncio.sleep(min(2 ** attempt, 20))
    return False


async def main():
    _not_dumpable()
    boot = os.environ.pop("SANDBOX_BOOT", "")
    if boot:
        if not (BOOT_URL and MACHINE and await asyncio.to_thread(boot_exchange, boot)):
            log("boot: no secrets for this machine: refusing to start")
            sys.exit(4)
        if store:
            store.sandbox_token = TOKEN
    if not TOKEN:
        log("SANDBOX_TOKEN is not set: refusing to start")
        sys.exit(2)
    save_stop = threading.Event()
    if store:
        if not await restore_files():
            log("kxstore: the person's files could not be restored: refusing to start (nothing is lost)")
            sys.exit(3)
    await backend.start()
    if store:
        threading.Thread(target=store.loop, args=(save_stop,), name="kxstore", daemon=True).start()
    if IDLE_EXIT_S > 0:
        _keep(idle_watch())
    _keep(kxsummary.loop(backend, backend_call, log))
    stop = asyncio.get_running_loop().create_future()
    for s in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(s, lambda: stop.done() or stop.set_result(None))
        except NotImplementedError:
            pass                                           # Windows (local tests only)
    async with serve(handler, "0.0.0.0", PORT, process_request=process_request, max_size=MAX_FRAME,
                     ping_interval=20, ping_timeout=40):
        log("listening on", PORT)
        await stop
    if backend.proc and backend.proc.returncode is None:
        backend.proc.terminate()
        try:
            await asyncio.wait_for(backend.proc.wait(), 10)   # its last writes land before the final save
        except Exception:
            pass
    if store:
        save_stop.set()
        await asyncio.to_thread(store.final)


if __name__ == "__main__":
    asyncio.run(main())
