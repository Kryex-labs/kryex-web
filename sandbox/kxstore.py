"""kxstore — a cloud machine's files live in Cloud Storage, not on a disk of its own.

A machine is a throwaway sandbox: its /data is the node's fast temporary disk. Everything that must survive (the
person's conversations, settings, memory, uploads, workspace) is mirrored to ONE folder in the Kryex user-data bucket:
gs://<KX_STORE_BUCKET>/<KX_STORE_PREFIX>  (prefix = "m/<machine name>/", one per person, never reversible to them).

  restore()   on start, before the backend runs: the folder's files back into /data (in parallel), times and modes
              from the manifest. A /data that already holds files (an older machine still on its own disk) is left
              alone and becomes the source instead: its first full save uploads everything (the move to storage).
  save loop   every FAST_S the conversations / settings part of /data, every FULL_S all of it: changed files up,
              removed files deleted (the bucket keeps old versions for 30 days, so nothing is ever lost for good),
              then the manifest. A file still being written is picked up on the next round.
  final()     on idle exit and on shutdown: one full save.

Access: a short-lived key that only opens this machine's folder (a Google "downscoped" token the broker mints from
its own service account, see broker/store.py). Fetched from the broker with the machine's own SANDBOX_TOKEN and
refreshed before it expires. No bucket-wide credential ever exists in a machine.

Never synced: caches and package folders that are rebuilt on demand (node_modules, .venv, __pycache__, .cache, ...),
logs, sockets and anything that is not a regular file. Files over MAX_FILE are skipped (logged), and a folder over
MAX_TOTAL stops taking new files (logged) so one runaway build can't fill the bucket. Standard library only.
"""
from __future__ import annotations

import concurrent.futures as cf
import http.client
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("KX_STORE_API", "https://storage.googleapis.com")
BUCKET = os.environ.get("KX_STORE_BUCKET", "")
PREFIX = os.environ.get("KX_STORE_PREFIX", "")           # "m/<machine>/"
TOKEN_URL = os.environ.get("KX_STORE_TOKEN_URL", "")     # broker: POST -> {"token", "expires_in"}
TOKEN_MIN_GAP_S = 20                                         # never ask for a new key more often while one still works
TOKEN_FAIL_PAUSE_S = 5                                       # after a refusal with no working key: wait before asking again
MACHINE = os.environ.get("KX_MACHINE", "")
FAST_S = float(os.environ.get("KX_STORE_FAST_S", "5"))
FULL_S = float(os.environ.get("KX_STORE_FULL_S", "60"))
MAX_FILE = int(os.environ.get("KX_STORE_MAX_FILE", str(200 * 1024 * 1024)))
MAX_TOTAL = int(os.environ.get("KX_STORE_MAX_TOTAL", str(5 * 1024 * 1024 * 1024)))
WORKERS = 16
MANIFEST = "_manifest.json"
FAST_PARTS = ("roaming", "local/Kryex")                 # conversations, settings, memory: saved every few seconds
SKIP_DIRS = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".cache", ".npm", ".pnpm-store", ".yarn",
                       ".gradle", ".m2", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".next", ".turbo",
                       ".parcel-cache", "logs", "Cache", "Code Cache", "GPUCache", "DawnCache", "Crashpad"})
SKIP_SUFFIX = (".log", ".sock", ".pid", ".lock.tmp")


def enabled() -> bool:
    return bool(BUCKET and PREFIX and (TOKEN_URL or os.environ.get("KX_STORE_TOKEN")))


class Store:
    def __init__(self, data_dir: str, log, sandbox_token: str = ""):
        self.root = os.path.abspath(data_dir)
        self.log = log
        self.sandbox_token = sandbox_token
        self._token = os.environ.get("KX_STORE_TOKEN", "")
        self._token_exp = time.time() + 3000 if self._token else 0.0
        self._token_margin = 300.0
        self._token_asked = 0.0
        self._token_failed_at = 0.0
        self._token_lock = threading.Lock()        # parallel transfers share one key and one request for a new one
        self._lock = threading.Lock()              # one save at a time
        self.state: dict[str, list] = {}           # rel -> [size, mtime_ns, mode] as last saved
        self.total = 0
        self.stats = {"up": 0, "down": 0, "deleted": 0, "skipped_big": 0, "errors": 0, "last_full": 0.0,
                      "migrated": False}
        self.source_is_local = False               # an older machine's own disk: it is the truth on its first save

    # ── access ──────────────────────────────────────────────────────────────
    def token(self) -> str:
        """The storage key, fetched again only when it is near its end. 'Near' is relative to how long it was given
        for (a quarter of it, at most 5 minutes), never asked for more than once in TOKEN_MIN_GAP_S unless it has
        really run out, and a key that still works is kept when asking for a new one fails -- so a short-lived key or
        a busy broker can never turn every file into a request (2026-11-17: 962 refused in ten minutes)."""
        now = time.time()
        with self._token_lock:
            if self._token and now < self._token_exp - self._token_margin:
                return self._token
            if not TOKEN_URL:
                return self._token
            usable = bool(self._token) and now < self._token_exp - 15
            if usable and now - self._token_asked < TOKEN_MIN_GAP_S:
                return self._token
            if not usable and now - self._token_failed_at < TOKEN_FAIL_PAUSE_S:
                # No working key and the broker just said no: don't ask again for every file (a broker outage must
                # not turn into a flood of requests from every machine).
                raise RuntimeError("no storage key right now (the broker refused moments ago)")
            self._token_asked = now
            req = urllib.request.Request(TOKEN_URL, data=b"{}", method="POST", headers={
                "Authorization": f"Bearer {self.sandbox_token}", "X-Kryex-Machine": MACHINE,
                "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    j = json.loads(r.read().decode() or "{}")
                if not j.get("token"):
                    raise RuntimeError("the broker gave no storage key")
            except Exception:
                self._token_failed_at = time.time()
                if usable:
                    return self._token                # still good: use it, ask again later
                raise
            self._token_failed_at = 0.0
            life = max(30.0, float(j.get("expires_in") or 3000))
            self._token = j["token"]
            self._token_exp = now + life
            self._token_margin = min(300.0, life / 4)
            return self._token

    # One kept-alive connection per worker thread and host. A new TLS connection per file cost ~0.2 s of a small
    # machine's CPU: 10,000 files took 144 s to restore and a machine upgrade timed out (2026-11-19).
    _conns = threading.local()

    def _conn(self, scheme: str, netloc: str, fresh: bool = False):
        pool = getattr(self._conns, "pool", None)
        if pool is None:
            pool = self._conns.pool = {}
        key = (scheme, netloc)
        c = pool.get(key)
        if c is not None and fresh:
            c.close(); c = None
        if c is None:
            cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
            c = pool[key] = cls(netloc, timeout=120)
        return c

    def _call(self, method: str, url: str, data=None, headers: dict | None = None, tries: int = 4, sink=None):
        """One API call with retries, over this thread's kept-alive connection. data: bytes, or a callable returning a
        fresh file object (streamed, closed after). sink: a callable(response) that streams the body somewhere
        instead of returning it. Errors as before: 404 -> (404, b""); others raise urllib.error.HTTPError."""
        h = {"Authorization": f"Bearer {self.token()}", **(headers or {})}
        u = urllib.parse.urlsplit(url)
        path = u.path + ("?" + u.query if u.query else "")
        delay = 0.5
        fresh = False
        for i in range(tries):
            body = data() if callable(data) else data
            if body is not None and not isinstance(body, (bytes, bytearray)):
                h["Content-Length"] = str(os.fstat(body.fileno()).st_size)
            elif body is None and method in ("POST", "PUT"):
                h["Content-Length"] = "0"
            try:
                c = self._conn(u.scheme, u.netloc, fresh)
                fresh = False
                c.request(method, path, body=body, headers=h)
                r = c.getresponse()
                if r.status == 404:
                    r.read()
                    return 404, b""
                if r.status >= 400:
                    err = r.read()[:300]
                    if r.status == 401 and i == 0:
                        self._token_exp = 0.0; self._token_asked = 0.0
                        h["Authorization"] = f"Bearer {self.token()}"
                        continue
                    if r.status in (429, 500, 502, 503, 504) and i < tries - 1:
                        time.sleep(delay); delay *= 2
                        continue
                    raise urllib.error.HTTPError(url, r.status, err.decode("utf-8", "replace"), r.headers, None)
                out = sink(r) if sink else r.read()
                if sink:
                    r.read()                              # whatever the sink left: the connection is reused next
                return r.status, out
            except urllib.error.HTTPError:
                raise
            except (OSError, http.client.HTTPException):
                fresh = True                              # this connection is gone: a new one next try
                if i < tries - 1:
                    time.sleep(delay); delay *= 2
                    continue
                raise
            finally:
                if body is not None and hasattr(body, "close"):
                    body.close()
        raise RuntimeError(f"{method} {url} failed")

    def _obj(self, rel: str) -> str:
        return urllib.parse.quote(PREFIX + rel, safe="")

    # ── files ───────────────────────────────────────────────────────────────
    def _skip(self, rel: str) -> bool:
        parts = rel.split("/")
        return any(p in SKIP_DIRS for p in parts[:-1]) or parts[-1].endswith(SKIP_SUFFIX)

    def _scan(self, parts: tuple | None = None) -> dict:
        """rel -> [size, mtime_ns, mode] for every regular file worth keeping (no symlinks followed)."""
        out = {}
        bases = [os.path.join(self.root, p) for p in parts] if parts else [self.root]
        for base in bases:
            if not os.path.isdir(base):
                continue
            for d, dirs, files in os.walk(base, followlinks=False):
                dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
                for f in files:
                    p = os.path.join(d, f)
                    rel = os.path.relpath(p, self.root).replace(os.sep, "/")
                    if self._skip(rel):
                        continue
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    out[rel] = [st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode)]
        return out

    def _upload(self, rel: str, meta: list) -> bool:
        p = os.path.join(self.root, rel)
        if meta[0] > MAX_FILE:
            self.stats["skipped_big"] += 1
            return False
        url = f"{API}/upload/storage/v1/b/{BUCKET}/o?uploadType=media&name={self._obj(rel)}"
        self._call("POST", url, data=lambda: open(p, "rb"), headers={"Content-Type": "application/octet-stream"})
        try:
            st = os.lstat(p)
            if st.st_mtime_ns != meta[1] or st.st_size != meta[0]:
                return False                        # changed while uploading: next round takes it again
        except OSError:
            return False
        return True

    def _delete(self, rel: str):
        self._call("DELETE", f"{API}/storage/v1/b/{BUCKET}/o/{self._obj(rel)}")

    def _put_manifest(self):
        data = json.dumps({"v": 1, "saved_at": time.time(), "files": self.state}, separators=(",", ":")).encode()
        self._call("POST", f"{API}/upload/storage/v1/b/{BUCKET}/o?uploadType=media&name={self._obj(MANIFEST)}",
                   data=data, headers={"Content-Type": "application/json"})

    # ── restore ─────────────────────────────────────────────────────────────
    def restore(self) -> dict:
        """Bring this person's files back into an empty /data. Returns a small report."""
        t0 = time.time()
        local = self._scan()
        if local:
            # An older machine still on its own disk (or a pod that kept its files): that disk is the truth, and its
            # first full save copies it all to storage. Nothing is downloaded over it.
            self.source_is_local = True
            self.log(f"kxstore: /data already holds {len(local)} files: keeping them, saving them to storage")
            return {"restored": 0, "source": "local", "files": len(local)}
        st, raw = self._call("GET", f"{API}/storage/v1/b/{BUCKET}/o/{self._obj(MANIFEST)}?alt=media")
        if st == 404:
            self.log("kxstore: nothing saved yet for this machine: starting fresh")
            return {"restored": 0, "source": "none"}
        files = (json.loads(raw.decode() or "{}") or {}).get("files") or {}

        def get(item):
            rel, meta = item
            if self._skip(rel) or ".." in rel.split("/") or rel.startswith("/"):
                return None
            p = os.path.join(self.root, rel)
            if not os.path.abspath(p).startswith(self.root + os.sep):
                return None
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".kxstore-part"

            def to_file(r):
                with open(tmp, "wb") as fh:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
                return b""
            code, _ = self._call("GET", f"{API}/storage/v1/b/{BUCKET}/o/{self._obj(rel)}?alt=media", sink=to_file)
            if code == 404:
                return None
            os.chmod(tmp, int(meta[2]) & 0o777 if len(meta) > 2 else 0o600)
            os.replace(tmp, p)
            os.utime(p, ns=(int(meta[1]), int(meta[1])))
            st2 = os.lstat(p)
            return rel, [st2.st_size, st2.st_mtime_ns, stat.S_IMODE(st2.st_mode)]

        restored = 0
        with cf.ThreadPoolExecutor(WORKERS) as ex:
            for res in ex.map(get, files.items()):
                if res:
                    self.state[res[0]] = res[1]
                    restored += 1
        self.total = sum(m[0] for m in self.state.values())
        self.stats["down"] += restored
        self.log(f"kxstore: restored {restored} files in {time.time() - t0:.1f}s")
        return {"restored": restored, "source": "storage", "seconds": round(time.time() - t0, 1)}

    # ── save ────────────────────────────────────────────────────────────────
    def save(self, full: bool) -> dict:
        """One round: changed files up, removed files gone, then the manifest. Thread-safe (one at a time)."""
        with self._lock:
            parts = None if full else FAST_PARTS
            now = self._scan(parts)
            scope = (lambda rel: True) if full else (lambda rel: rel.startswith(tuple(p + "/" for p in FAST_PARTS)))
            changed = [(r, m) for r, m in now.items() if self.state.get(r, [None, None])[:2] != m[:2]]
            gone = [r for r in list(self.state) if scope(r) and r not in now]
            up = 0
            room = MAX_TOTAL - self.total

            def put(item):
                rel, meta = item
                try:
                    return rel, meta, self._upload(rel, meta)
                except Exception as e:
                    self.stats["errors"] += 1
                    self.log(f"kxstore: could not save {rel[:120]}: {e}")
                    return rel, meta, False

            todo = []
            for rel, meta in changed:
                grow = meta[0] - (self.state.get(rel) or [0])[0]
                if grow > 0 and grow > room:
                    self.stats["skipped_big"] += 1
                    continue
                room -= max(grow, 0)
                todo.append((rel, meta))
            with cf.ThreadPoolExecutor(WORKERS) as ex:
                for rel, meta, ok in ex.map(put, todo):
                    if ok:
                        self.state[rel] = meta
                        up += 1
            deleted = 0
            for rel in gone:
                try:
                    self._delete(rel)
                    self.state.pop(rel, None)
                    deleted += 1
                except Exception as e:
                    self.stats["errors"] += 1
                    self.log(f"kxstore: could not remove {rel[:120]}: {e}")
            if up or deleted or (full and not self.stats["last_full"]):
                self._put_manifest()
            self.total = sum(m[0] for m in self.state.values())
            self.stats["up"] += up
            self.stats["deleted"] += deleted
            if full:
                self.stats["last_full"] = time.time()
                if self.source_is_local and not self.stats["errors"]:
                    self.stats["migrated"] = True
            return {"up": up, "deleted": deleted, "pending": len(changed) - up}

    def final(self, attempts: int = 3, pause_s: float = 5.0, budget_s: float = 35.0) -> dict:
        """The last save before the machine stops (it has about 60 s). Files that couldn't be saved (no storage key
        for a moment, a busy store) are tried again a few times; whatever is still missing is named in ONE clear line
        ("kxstore: FINAL SAVE INCOMPLETE ...") so it shows up in the logs."""
        total = {"up": 0, "deleted": 0, "pending": 0}
        last_err = ""
        start = time.time()   # the machine has ~60 s to stop (gke.py); stay well inside it
        for i in range(attempts):
            try:
                r = self.save(full=True)
                total["up"] += r["up"]; total["deleted"] += r["deleted"]; total["pending"] = r["pending"]
                if not r["pending"]:
                    break
            except Exception as e:
                last_err = str(e)[:200]
                total["pending"] = -1                # unknown: the save itself could not run
            if i < attempts - 1:
                if time.time() - start + pause_s > budget_s:
                    break
                # Said BEFORE each retry: even if the machine is stopped mid-retry, the count is already in the logs.
                left = 'an unknown number of' if total['pending'] < 0 else str(total['pending'])
                self.log(f"kxstore: final save: retrying, {left} files pending")
                time.sleep(pause_s)
        if total["pending"]:
            missing = "an unknown number of" if total["pending"] < 0 else str(total["pending"])
            self.log(f"kxstore: FINAL SAVE INCOMPLETE: {missing} files not saved before the machine stopped"
                     f"{f' (last error: {last_err})' if last_err else ''}")
        else:
            self.log(f"kxstore: final save: {total['up']} up, {total['deleted']} removed, 0 left")
        return total

    def loop(self, stop: threading.Event):
        """The save loop (a thread): fast rounds every FAST_S, a full round every FULL_S."""
        last_full = 0.0
        while not stop.wait(FAST_S):
            try:
                full = time.time() - last_full >= FULL_S
                self.save(full=full)
                if full:
                    last_full = time.time()
            except Exception as e:
                self.stats["errors"] += 1
                self.log(f"kxstore: save round failed: {e}")
