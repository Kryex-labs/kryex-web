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
import stat
import time

DATA_DIR = os.environ.get("DATA_DIR", "/data")
UPLOADS = os.path.join(DATA_DIR, "uploads")
MAX_FILE = 50 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
MAX_OPEN = 6
STALE_S = 15 * 60

_open: dict[str, dict] = {}


class Unsafe(Exception):
    """Something under /data/uploads isn't a plain folder or file (e.g. a symlink planted by code running on the
    machine): refused, nothing written or deleted through it."""


def _plain_dir(path: str, create: bool = False) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise Unsafe(path)
        os.mkdir(path, 0o755)
        st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):                       # a symlink (lstat doesn't follow it) or anything else
        raise Unsafe(path)


def _inside(path: str) -> None:
    root = os.path.realpath(UPLOADS)
    real = os.path.realpath(path)
    if root != UPLOADS.rstrip("/") or not real.startswith(root + os.sep):
        raise Unsafe(path)


def _folder_for_today() -> str:
    """/data/uploads/<date>, every part checked: a plain folder, never through a link."""
    _plain_dir(DATA_DIR)
    _plain_dir(UPLOADS, create=True)
    folder = os.path.join(UPLOADS, datetime.date.today().isoformat())
    _plain_dir(folder, create=True)
    _inside(os.path.join(folder, "x"))
    return folder


def _new_file(path: str) -> None:
    """Create an empty file that didn't exist, never following a link, never executable."""
    _inside(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    os.close(fd)


def _append(path: str, data: bytes) -> None:
    _inside(path)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Unsafe(path)
        os.write(fd, data)
    finally:
        os.close(fd)


def _remove_plain(path: str) -> None:
    """Delete a plain file only (a link or folder is left alone)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISREG(st.st_mode):
        os.unlink(path)


def clean_name(name: str) -> str:
    """A safe file name: no folders, no control characters, no leading dots, at most 120 characters."""
    base = os.path.basename(str(name or "").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f/:*?\"<>|]", "_", base).strip().lstrip(".")
    if not base:
        base = "file"
    stem, ext = os.path.splitext(base)
    return (stem[: 120 - len(ext[:16])] + ext[:16]) or "file"


def _usage() -> list:
    """Plain files directly in the plain date folders (links are never followed or counted)."""
    out = []
    try:
        _plain_dir(UPLOADS)
    except Unsafe:
        return out
    for day in os.listdir(UPLOADS):
        d = os.path.join(UPLOADS, day)
        try:
            if not stat.S_ISDIR(os.lstat(d).st_mode):
                continue
            for f in os.listdir(d):
                p = os.path.join(d, f)
                st = os.lstat(p)
                if stat.S_ISREG(st.st_mode):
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
            _remove_plain(p)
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
    try:
        folder = _folder_for_today()
    except (Unsafe, OSError):
        return 409, {"error": "The uploads folder on your cloud machine isn't a plain folder. Remove /data/uploads and try again."}
    if not _make_room(size):
        return 507, {"error": "Not enough room for uploads on your cloud machine."}
    name = clean_name(body.get("name"))
    stem, ext = os.path.splitext(name)
    path, n = os.path.join(folder, name), 1
    while os.path.lexists(path) or os.path.lexists(path + ".part") or any(u["path"] == path for u in _open.values()):
        n += 1
        path = os.path.join(folder, f"{stem} ({n}){ext}")
    uid = secrets.token_urlsafe(12)
    tmp = path + ".part"
    try:
        _new_file(tmp)
    except (Unsafe, OSError):
        return 409, {"error": "Couldn't create the file on your cloud machine."}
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
    try:
        _append(u["tmp"], data)
    except (Unsafe, OSError):
        abort(str(body.get("id")))
        return 409, {"error": "The upload's file changed on your cloud machine. Try again."}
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
    try:
        _inside(u["tmp"])
        _inside(u["path"])
        if os.path.lexists(u["path"]) or not stat.S_ISREG(os.lstat(u["tmp"]).st_mode):
            raise Unsafe(u["path"])
        os.rename(u["tmp"], u["path"])                     # renames the entry itself: never follows a link
    except (Unsafe, OSError):
        abort(uid)
        return 409, {"error": "Couldn't save the file on your cloud machine. Try again."}
    _open.pop(uid, None)
    return 200, {"path": u["path"], "size": u["size"]}


def abort(uid: str):
    u = _open.pop(uid, None)
    if u:
        try:
            _remove_plain(u["tmp"])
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
