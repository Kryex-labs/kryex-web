"""A person's work from the Code tab's cloud machine, for them to take away -- without a machine.

Code on the web is off (app.py WEB_CODE): the machines are gone, what people made on them is not. It sits in their own
folder in Cloud Storage (sandbox/kxstore.py mirrored it there, with a manifest of every file). This lists it and hands it
over as .zip downloads, streamed straight from storage -- nothing is ever written, moved or deleted here.

    GET /api/code/work                 {"projects": [{"id", "name", "kind", "files", "bytes"}], "conversations": n,
                                        "saved_at": seconds}
    GET /api/code/work/zip?id=<id>     that project (its .git history included), as a .zip
    GET /api/code/work/zip?id=conversations    the Code conversations, one readable Markdown file each

What is offered is an allowlist: projects and repos, the files of sessions without a project, uploads, and the
conversations. Never the machine's own settings, keys or caches, which live beside them.

The manifest was written by a machine that ran the person's code, so nothing in it is trusted: ids are looked up, never
built into a path; a storage name always starts with this person's own folder; a name that would climb out of the .zip
is left out.
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures as cf
import datetime
import io
import json
import logging
import queue
import re
import threading
import time
import urllib.parse
import zipfile

from aiohttp import web

log = logging.getLogger("broker.export")

SESSION_RX = re.compile(r"^roaming/Kryex/code_sessions/(?:u_[0-9a-f]{1,64}/)?([A-Za-z0-9_-]{1,80})\.jsonl$")
MANIFEST_MAX = 96 * 1024 * 1024
SMALL = 1024 * 1024               # files up to this are fetched several at a time; bigger ones are streamed through
AHEAD = 24                        # how many small files are on their way at once (at most AHEAD * SMALL in memory)
CHUNK = 256 * 1024
CONV_MAX = 30 * 1024 * 1024
LIST_CACHE_S = 60
AT_ONCE = 2                       # downloads being built at the same time on one broker instance
STORED = (".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".mp3",
          ".woff", ".woff2", ".pdf", ".docx", ".xlsx", ".pptx", ".jar", ".whl", ".pack")
_threads = cf.ThreadPoolExecutor(AT_ONCE * 2, thread_name_prefix="export")   # its own: never the page's threads
_cache: dict = {}                 # uid -> (at, manifest files, saved_at)
_busy = 0


class Gone(Exception):
    """The reader went away: stop building the .zip."""


# ── what there is ────────────────────────────────────────────────────────────
def _clean_files(raw: bytes) -> tuple[dict, float]:
    """rel -> (size, mtime seconds, mode) from the machine's manifest; anything malformed is dropped."""
    j = json.loads(raw.decode("utf-8", "replace") or "{}")
    out = {}
    files = j.get("files") if isinstance(j, dict) else None
    for rel, m in (files.items() if isinstance(files, dict) else ()):
        if not isinstance(rel, str) or not isinstance(m, list) or len(m) < 2 or len(rel) > 1024:
            continue
        parts = rel.split("/")
        if any(p in ("", ".", "..") for p in parts) or "\\" in rel or re.search(r"[\x00-\x1f\x7f]", rel):
            continue
        try:
            out[rel] = (max(0, int(m[0])), max(0, int(m[1]) // 1_000_000_000), int(m[2]) if len(m) > 2 else 0o644)
        except (TypeError, ValueError):
            continue
    try:
        saved = float(j.get("saved_at") or 0)
    except (TypeError, ValueError):
        saved = 0.0
    return out, saved


def group(files: dict) -> dict:
    """id -> {"name", "kind", "files": {name in the .zip: storage name}}, in the order shown."""
    out: dict = {}

    def add(gid, name, kind, inner, rel):
        g = out.setdefault(gid, {"name": name, "kind": kind, "files": {}})
        g["files"][inner] = rel
    for rel in files:
        p = rel.split("/")
        if p[0] == "workspace":
            if len(p) > 3:
                own = p[1] == "my_projects"
                add(f"{p[1]}/{p[2]}", p[2] if own else f"{p[1]}/{p[2]}", "project" if own else "repo", "/".join(p[3:]), rel)
            else:
                add("other", "Other files", "other", "/".join(p[1:]), rel)
        elif rel.startswith("roaming/Kryex/worktrees/") and len(p) > 4:
            # A parallel session's own copy of a project (multi-session): what it changed may be nowhere else.
            add("parallel", "Copies made by parallel sessions", "other", "/".join(p[3:]), rel)
        elif (rel.startswith("roaming/Kryex/sandboxes/") or rel.startswith("roaming/Kryex/kryex_local_session/")) and len(p) > 3:
            add("sessions", "Files from sessions without a project", "other", "/".join(p[3:]), rel)
        elif p[0] == "uploads" and len(p) > 1:
            add("uploads", "Files you uploaded", "other", "/".join(p[1:]), rel)
    return out


def conversations(files: dict) -> list:
    """[(storage name, conversation id)] newest first."""
    found = [(files[r][1], r, m.group(1)) for r in files if (m := SESSION_RX.match(r)) and files[r][0] <= CONV_MAX]
    return [(r, cid) for _, r, cid in sorted(found, reverse=True)]


# ── Cloud Storage, read only, with the broker's own identity ─────────────────
class Reader:
    def __init__(self, h, uid: str):
        import requests
        self.h, self.prefix = h, h.store.prefix(h.machine_name(uid))
        self.base = f"https://storage.googleapis.com/storage/v1/b/{h.store.BUCKET}/o"
        self.s = requests.Session()
        self.s.mount("https://", requests.adapters.HTTPAdapter(pool_connections=AHEAD, pool_maxsize=AHEAD))
        self.lock = threading.Lock()

    def _headers(self) -> dict:
        import google.auth.transport.requests
        src = self.h.store_source()
        with self.lock:                                      # a long download outlives one token
            if not src.valid:
                src.refresh(google.auth.transport.requests.Request())
        return {"Authorization": f"Bearer {src.token}"}

    def open(self, rel: str):
        """A streamed response for this person's file, or None when it isn't there."""
        for i in range(4):
            try:
                r = self.s.get(f"{self.base}/{urllib.parse.quote(self.prefix + rel, safe='')}", params={"alt": "media"},
                               headers=self._headers(), timeout=60, stream=True)
            except OSError:                                  # requests' own errors are OSErrors
                if i == 3:
                    raise
                time.sleep(0.5 * 2 ** i)
                continue
            if r.status_code == 200:
                return r
            r.close()
            if r.status_code == 404:
                return None
            if r.status_code not in (401, 429, 500, 502, 503, 504) or i == 3:
                raise RuntimeError(f"storage answered {r.status_code}")
            time.sleep(0.5 * 2 ** i)

    def read(self, rel: str, cap: int) -> bytes | None:
        r = self.open(rel)
        if r is None:
            return None
        with r:
            buf = bytearray()
            for c in r.iter_content(CHUNK):
                buf += c
                if len(buf) > cap:
                    raise RuntimeError("larger than expected")
            return bytes(buf)


async def load(uid: str, h) -> tuple[dict, float]:
    at = _cache.get(uid)
    if at and time.time() - at[0] < LIST_CACHE_S:
        return at[1], at[2]
    if not h.store.enabled():
        return {}, 0.0
    await h.store._source_creds()
    raw = await asyncio.to_thread(lambda: Reader(h, uid).read("_manifest.json", MANIFEST_MAX))
    files, saved = await asyncio.to_thread(_clean_files, raw) if raw else ({}, 0.0)
    if len(_cache) > 50:                                     # a few people at a time; a manifest can be large
        _cache.clear()
    _cache[uid] = (time.time(), files, saved)
    return files, saved


# ── a conversation as something a person can read ────────────────────────────
def markdown(conv: dict) -> str:
    out = [f"# {str(conv.get('title') or 'Conversation').strip()}", ""]
    rp = str(conv.get("repo_path") or "")
    if rp.startswith("/data/workspace/"):
        out += [f"Project: {rp[len('/data/workspace/'):].removeprefix('my_projects/')}", ""]
    for m in conv.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant") or m.get("_nudge") or m.get("_retry_marker"):
            continue
        blocks = m.get("content") if isinstance(m.get("content"), list) else [{"type": "text", "text": str(m.get("content") or "")}]
        text, tools = [], []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and str(b.get("text") or "").strip():
                text.append(str(b["text"]).strip())
            elif b.get("type") == "tool_use":
                i = b.get("input") if isinstance(b.get("input"), dict) else {}
                about = str(i.get("command") or i.get("path") or i.get("file_path") or i.get("url") or i.get("query") or "")
                about = " ".join(about.split())[:160].replace("`", "'")
                tools.append(f"- {b.get('name') or 'step'}" + (f": `{about}`" if about else ""))
        if not text and not tools:
            continue                                         # a tool's result coming back, an image round: not speech
        out.append("## You" if m["role"] == "user" else "## Kryex")
        out.append("")
        if text:
            out += ["\n\n".join(text), ""]
        if tools:
            out += ["\n".join(tools), ""]
    return "\n".join(out)


def _file_name(title: str, used: set) -> str:
    base = re.sub(r"[^\w .()-]+", " ", title, flags=re.UNICODE)
    base = " ".join(base.split()).strip(" .")[:70] or "Conversation"
    name, n = base, 2
    while name.lower() in used:
        name, n = f"{base} ({n})", n + 1
    used.add(name.lower())
    return name + ".md"


# ── the .zip ─────────────────────────────────────────────────────────────────
class _Pipe(io.RawIOBase):
    """What the zip writer writes to: pieces go to the response as they are made; a full queue makes it wait."""
    def __init__(self, stop: threading.Event):
        self.q: queue.Queue = queue.Queue(maxsize=16)
        self.stop, self.buf = stop, bytearray()

    def writable(self): return True

    def write(self, b) -> int:
        self.buf += b
        if len(self.buf) >= CHUNK:
            self.push()
        return len(b)

    def push(self):
        if self.buf:
            self.put(bytes(self.buf)); self.buf.clear()

    def put(self, item):
        while True:
            if self.stop.is_set():
                raise Gone()
            try:
                return self.q.put(item, timeout=1)
            except queue.Full:
                continue

    def next(self):
        """The next piece (None = the end), also when the download was given up while waiting for one."""
        while True:
            try:
                return self.q.get(timeout=1)
            except queue.Empty:
                if self.stop.is_set():
                    return None


def _info(name: str, mtime: float, mode: int) -> zipfile.ZipInfo:
    t = datetime.datetime.fromtimestamp(max(mtime, 315619200), datetime.timezone.utc)      # a .zip starts in 1980
    zi = zipfile.ZipInfo(name, (t.year, t.month, t.day, t.hour, t.minute, t.second) if t.year < 2100 else (2026, 1, 1, 0, 0, 0))
    zi.external_attr = (0o100000 | (mode & 0o777 or 0o644)) << 16
    zi.compress_type = zipfile.ZIP_STORED if name.lower().endswith(STORED) else zipfile.ZIP_DEFLATED
    return zi


def build_project(pipe: _Pipe, reader: Reader, top: str, names: dict, files: dict) -> dict:
    """Every file of one group into the .zip, under `top`/. Small files are fetched ahead, in order."""
    got = missed = 0
    items = collections.deque(sorted(names.items()))
    with zipfile.ZipFile(pipe, "w", zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=1) as z, \
            cf.ThreadPoolExecutor(AHEAD) as ex:
        waiting: collections.deque = collections.deque()
        try:
            while items or waiting:
                while items and len(waiting) < AHEAD:
                    inner, rel = items.popleft()
                    small = files[rel][0] <= SMALL
                    waiting.append((inner, rel, ex.submit(reader.read, rel, 4 * SMALL) if small else None))
                inner, rel, fut = waiting.popleft()
                if pipe.stop.is_set():
                    raise Gone()
                zi = _info(f"{top}/{inner}", files[rel][1], files[rel][2])
                try:
                    if fut is not None:
                        data = fut.result()
                        if data is None:
                            missed += 1
                            continue
                        z.writestr(zi, data)
                    else:
                        r = reader.open(rel)
                        if r is None:
                            missed += 1
                            continue
                        with r, z.open(zi, "w", force_zip64=True) as out:
                            for c in r.iter_content(CHUNK):
                                out.write(c)
                    got += 1
                except (Gone, zipfile.BadZipFile):
                    raise
                except Exception as e:
                    if fut is None:
                        raise                                # half a big file is in the .zip: never pass that off as whole
                    missed += 1
                    log.warning("export: one file skipped: %s", e)
            if missed:
                z.writestr(_info(f"{top}/_FILES NOT INCLUDED.txt", time.time(), 0o644),
                           f"{missed} of {got + missed} files could not be read just now and are not in this .zip.\n"
                           "Download it again from app.kryexlabs.com to get them.\n")
        finally:
            for _, _, f in waiting:
                if f is not None:
                    f.cancel()
    pipe.push()
    return {"files": got, "missed": missed}


def build_conversations(pipe: _Pipe, reader: Reader, rows: list, fold) -> dict:
    got, used = 0, set()
    with zipfile.ZipFile(pipe, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for rel, _cid in rows:
            if pipe.stop.is_set():
                raise Gone()
            raw = reader.read(rel, CONV_MAX + CHUNK)
            conv = fold(raw) if raw else None
            if not conv or not any(isinstance(m, dict) and m.get("role") == "user" for m in conv["messages"]):
                continue
            z.writestr(_info("Kryex conversations/" + _file_name(str(conv["title"] or ""), used), time.time(), 0o644), markdown(conv))
            got += 1
        if not got:
            z.writestr(_info("Kryex conversations/README.txt", time.time(), 0o644), "There are no conversations to save.\n")
    pipe.push()
    return {"files": got, "missed": 0}


# ── routes ───────────────────────────────────────────────────────────────────
async def api_list(request: web.Request, h) -> web.Response:
    u = h.current_user(request)
    if not u:
        return h.json_error(401, "Signed out.")
    if (r := h.limited(f"user:{u['uid']}:work", 60, 600)) is not None:
        return r
    try:
        files, saved = await load(u["uid"], h)
    except Exception as e:
        log.warning("export: list for %s failed: %s", u["uid"][:8], e)
        return h.json_error(503, "Couldn’t load your projects just now. Try again in a moment.")
    rows = [{"id": gid, "name": g["name"], "kind": g["kind"], "files": len(g["files"]),
             "bytes": sum(files[r][0] for r in g["files"].values())} for gid, g in group(files).items()]
    rows.sort(key=lambda x: ({"project": 0, "repo": 1}.get(x["kind"], 2), x["name"].lower()))
    return web.json_response({"ok": True, "projects": rows, "conversations": len(conversations(files)), "saved_at": saved},
                             headers={"Cache-Control": "no-store"})


async def api_zip(request: web.Request, h) -> web.StreamResponse:
    global _busy
    u = h.current_user(request)
    if not u:
        return h.json_error(401, "Signed out.")
    # A download is a plain link (a navigation has no Origin); another site can't read it, and may not start one.
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        return h.json_error(403, "Forbidden.")
    if (r := h.limited(f"user:{u['uid']}:workzip{'-check' if request.query.get('check') else ''}", 60, 600)) is not None:
        return r
    if _busy >= AT_ONCE:
        return h.json_error(429, "Other downloads are being prepared right now. Try again in a minute.")
    if request.query.get("check"):      # the page asks first: a refused download would only be the browser's own "Failed"
        return web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
    gid = request.query.get("id", "")
    _busy += 1
    stop = threading.Event()
    task = None
    try:
        try:
            files, _ = await load(u["uid"], h)
        except Exception as e:
            log.warning("export: load for %s failed: %s", u["uid"][:8], e)
            return h.json_error(503, "Couldn’t load your projects just now. Try again in a moment.")
        pipe, reader = _Pipe(stop), Reader(h, u["uid"])
        if gid == "conversations":
            rows = conversations(files)
            if not rows:
                return h.json_error(404, "There are no conversations to download.")
            name, work = "Kryex conversations", (lambda: build_conversations(pipe, reader, rows, h.fold))
        else:
            g = group(files).get(gid)
            if not g:
                return h.json_error(404, "That project isn’t here any more.")
            name = re.sub(r"[^A-Za-z0-9._ -]+", "-", g["name"]).strip(" .-")[:80] or "project"
            work = lambda: build_project(pipe, reader, name, g["files"], files)   # noqa: E731

        def run():
            try:
                res = work()
                pipe.put(None)
                return res
            except Gone:
                return None
            except BaseException as e:
                try:
                    pipe.put(e)
                except Gone:
                    pass
                raise
        loop = asyncio.get_running_loop()
        task = loop.run_in_executor(_threads, run)
        resp = web.StreamResponse(headers={
            "Content-Type": "application/zip", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"attachment; filename=\"{name}.zip\"; filename*=UTF-8''{urllib.parse.quote(name)}.zip"})
        started = False
        while True:
            item = await loop.run_in_executor(_threads, pipe.next)
            if isinstance(item, BaseException):
                log.warning("export of one project for %s failed: %s", u["uid"][:8], item)
                if not started:
                    return h.json_error(503, "Couldn’t prepare that download just now. Try again in a moment.")
                if request.transport is not None:
                    request.transport.abort()                # a cut-off download says "failed", never a broken .zip
                return resp
            if not started:
                await resp.prepare(request)
                started = True
            if item is None:
                break
            await resp.write(item)
        await resp.write_eof()
        res = await task
        print(json.dumps({"severity": "INFO", "message": "web Code work downloaded", "kx_event": "code_work_zip",
                          "uid": u["uid"], "what": "conversations" if gid == "conversations" else "project", **(res or {})}), flush=True)
        return resp
    finally:
        stop.set()                                           # the person cancelled: the builder stops at its next step
        if task is not None:
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        _busy -= 1


def register(app: web.Application, h) -> None:
    async def _list(request):
        return await api_list(request, h)

    async def _zip(request):
        return await api_zip(request, h)
    app.router.add_get("/api/code/work", _list, allow_head=False)
    app.router.add_get("/api/code/work/zip", _zip, allow_head=False)
