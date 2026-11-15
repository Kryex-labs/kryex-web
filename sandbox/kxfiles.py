"""Attachments from the browser: files the person picks, drops or pastes in app.kryexlabs.com arrive here in chunks and
are saved under /data/uploads, so the agent reads them by path exactly as the desktop app reads a picked file.

    /kxweb/upload/begin {name, size}      -> {id, path}        a new upload (the name is cleaned; never a path)
    /kxweb/upload/chunk {id, offset, b64} -> {received}        in order; at most CHUNK bytes each
    /kxweb/upload/end   {id}              -> {path, size}      the finished file
    /kxweb/upload/abort {id}              -> {}

Caps: MAX_FILE per file, MAX_TOTAL for the whole uploads folder (oldest files are removed first to make room),
MAX_OPEN uploads in flight. Files land only in /data/uploads/<date>/; a name can't climb out of it.
"""
import base64
import datetime
import os
import re
import secrets
import time

DATA_DIR = os.environ.get("DATA_DIR", "/data")
UPLOADS = os.path.join(DATA_DIR, "uploads")
MAX_FILE = 50 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
MAX_OPEN = 6
STALE_S = 15 * 60

_open: dict[str, dict] = {}


def clean_name(name: str) -> str:
    """A safe file name: no folders, no control characters, no leading dots, at most 120 characters."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f/:*?\"<>|]", "_", base).strip().lstrip(".")
    if not base:
        base = "file"
    stem, ext = os.path.splitext(base)
    return (stem[: 120 - len(ext[:16])] + ext[:16]) or "file"


def _usage() -> list:
    out = []
    for root, _dirs, files in os.walk(UPLOADS):
        for f in files:
            p = os.path.join(root, f)
            try:
                st = os.stat(p)
                out.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
    return out


def _make_room(need: int) -> bool:
    files = _usage()
    total = sum(s for _, s, _ in files)
    for _mt, size, p in sorted(files):                      # oldest first
        if total + need <= MAX_TOTAL:
            break
        try:
            os.remove(p)
            total -= size
        except OSError:
            pass
    return total + need <= MAX_TOTAL


def _expire():
    now = time.time()
    for uid, u in list(_open.items()):
        if now - u["at"] > STALE_S:
            abort(uid)


def begin(body: dict):
    _expire()
    size = body.get("size")
    if not isinstance(size, int) or size < 0:
        return 400, {"error": "Missing file size."}
    if size > MAX_FILE:
        return 413, {"error": f"That file is over {MAX_FILE // (1024 * 1024)} MB."}
    if len(_open) >= MAX_OPEN:
        return 429, {"error": "Too many uploads at once. Wait for the others to finish."}
    if not _make_room(size):
        return 507, {"error": "Not enough room for uploads on your cloud machine."}
    day = datetime.date.today().isoformat()
    folder = os.path.join(UPLOADS, day)
    os.makedirs(folder, exist_ok=True)
    name = clean_name(body.get("name"))
    stem, ext = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while os.path.exists(path) or any(u["path"] == path for u in _open.values()):
        n += 1
        path = os.path.join(folder, f"{stem} ({n}){ext}")
    uid = secrets.token_urlsafe(12)
    tmp = path + ".part"
    open(tmp, "wb").close()
    _open[uid] = {"path": path, "tmp": tmp, "size": size, "got": 0, "at": time.time()}
    return 200, {"id": uid, "path": path}


def chunk(body: dict):
    u = _open.get(str(body.get("id") or ""))
    if not u:
        return 404, {"error": "That upload isn't open any more."}
    try:
        data = base64.b64decode(str(body.get("b64") or ""), validate=True)
    except Exception:
        return 400, {"error": "Bad data."}
    if body.get("offset") != u["got"] or len(data) > CHUNK or u["got"] + len(data) > u["size"]:
        abort(str(body.get("id")))
        return 400, {"error": "The upload got out of order. Try again."}
    with open(u["tmp"], "ab") as f:
        f.write(data)
    u["got"] += len(data)
    u["at"] = time.time()
    return 200, {"received": u["got"]}


def end(body: dict):
    uid = str(body.get("id") or "")
    u = _open.get(uid)
    if not u:
        return 404, {"error": "That upload isn't open any more."}
    if u["got"] != u["size"]:
        abort(uid)
        return 400, {"error": "The upload was incomplete. Try again."}
    os.replace(u["tmp"], u["path"])
    _open.pop(uid, None)
    return 200, {"path": u["path"], "size": u["size"]}


def abort(uid: str):
    u = _open.pop(uid, None)
    if u:
        try:
            os.remove(u["tmp"])
        except OSError:
            pass
    return 200, {}


def handle(path: str, body: dict):
    if path == "/kxweb/upload/begin":
        return begin(body)
    if path == "/kxweb/upload/chunk":
        return chunk(body)
    if path == "/kxweb/upload/end":
        return end(body)
    if path == "/kxweb/upload/abort":
        return abort(str(body.get("id") or ""))
    return 404, {"error": "unknown"}
