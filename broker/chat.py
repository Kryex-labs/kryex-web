"""Kryex Chat on the web without a machine.

The page's Chat is the same app as always; its Chat requests go to Kryex Cloud's chat service instead of the person's
cloud machine (prototype/js/chat-cloud.js decides; web/web-host.js carries them here). This broker signs each one for
the signed-in person (WEB_CLIENT_KEY: no machine holds it, the browser never sees it) and passes it to
KRYEX_CLOUD_URL/v1/chat/*, streaming a reply as it comes. No machine is started for any of it.

    /api/chat/rpc/code/<...>       the app's own Chat request (sessions, a turn as server-sent events, stop, ...)
    /api/chat/rpc/account/<...>    the account features a Chat page uses (rating, request more access, limits, a
                                   bug report), answered by the cloud as the desktop's backend would
    /api/chat/bootstrap            the page's startup answers (account, models, edition, ...)
    /api/chat/files/<chat id>      attach a file;  /api/chat/raw/<chat id>?path=  download one
    /api/chat/models, /api/chat/keys[...]   the person's own API keys saved to the account
    /api/chat/keys/openrouter      Connect OpenRouter: the one-time code + verifier (the key is made and kept by the cloud)
    POST /api/chat/import-earlier  the person's earlier chats on their cloud machine come over (once each), read from
                                   the machine's own storage folder -- which only this broker can open

The browser's address is reported first (report_presence; rate-limited inside), so the free plan's network rules judge
the person's real network exactly as they do for a machine. Only paths on the list below are passed on.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import urllib.parse

import aiohttp
from aiohttp import web

log = logging.getLogger("broker.chat")

PATHS = re.compile(r"^(rpc/code/[a-z_]+(/[a-z_-]+)?|"
                   r"rpc/account/(rating-config|rating|rating-comment|request-access|limits|feedback|details|profile|avatar|"
                   r"avatar-remove|refresh|reset-learned|requests|requests-withdraw|reports|reports-unread|reports-seen|"
                   r"ratings|usage|covered|prefs|prefs-set)|"
                   r"rpc/connectors/(list|version|connect|install|status|disconnect)|"
                   r"rpc/personal-mcp/(list|add|update|refresh|remove)|"
                   r"bootstrap|models|keys|keys/models|keys/test|keys/openrouter|keys/openrouter/models|"
                   r"keys/openrouter/(start|complete|pending|dismiss)|keys/[0-9a-f-]{36}|"
                   r"keys/[0-9a-f-]{36}/account|"
                   r"files/[A-Za-z0-9_-]{1,64}|raw/[A-Za-z0-9_-]{1,64})$")
TURN_MAX = 40 * 1024 * 1024       # a message with pasted images (each up to 8 MB, base64)
UPLOAD_MAX = 15 * 1024 * 1024     # a 10 MB file as base64 JSON
VOICE_MAX = 6_500_000             # one dictation chunk as base64 JSON (Kryex Cloud takes up to 6,000,000 characters)
JSON_MAX = 1024 * 1024            # everything else
SESSIONS_DIR = "roaming/Kryex/code_sessions/"
CODE_ROOT = "/data/workspace"      # a session in a GitHub repo (Code); everything else on a web machine is a chat
_IMPORT_EVERY_S = 3600
_import_seen: dict = {}            # uid -> when this instance last brought earlier chats over
_import_running: dict = {}


class Helpers:
    """What chat.py needs from app.py (passed in, so neither imports the other)."""
    def __init__(self, **kw):
        self.__dict__.update(kw)


async def _read_body(request: web.Request, limit: int) -> bytes | None:
    """The request body, refused (None) when it's over `limit` (the app-wide JSON cap is far smaller)."""
    out = bytearray()
    while True:
        chunk = await request.content.read(65536)
        if not chunk:
            return bytes(out)
        out += chunk
        if len(out) > limit:
            return None


async def proxy(request: web.Request, h: Helpers) -> web.StreamResponse:
    u = h.current_user(request)
    if not u:
        return h.json_error(401, "Signed out.")
    if request.method != "GET" and not h.same_origin(request):
        return h.json_error(403, "Forbidden.")
    sub = request.match_info.get("tail", "")
    if not PATHS.match(sub):
        return h.json_error(404, "Not found.")
    if (r := h.limited(f"user:{u['uid']}:chat", 600, 60)) is not None:
        return r
    body = b""
    if request.method in ("POST", "PATCH", "PUT", "DELETE"):
        limit = (TURN_MAX if sub == "rpc/code/chat" else UPLOAD_MAX if (sub.startswith("files/") or sub == "rpc/account/avatar")
                 else VOICE_MAX if sub == "rpc/code/voice/transcribe_groq" else JSON_MAX)
        body = await _read_body(request, limit)
        if body is None:
            return h.json_error(413, "That's too big to send.")
    path = "/v1/chat/" + sub
    try:
        device_id = await h.machines.device_id(u["uid"])          # never starts the machine
    except Exception as e:
        log.warning("chat: no device id for %s: %s", u["uid"][:8], e)
        return h.json_error(503, "Chat isn't available right now. Try again in a moment.")
    await h.report_presence(u["uid"], device_id, h.presence_ip(request))
    headers = h.broker_headers(u["uid"], device_id, request.method, path, body)
    if body:
        headers["Content-Type"] = "application/json"
    base = h.cloud_url() if callable(h.cloud_url) else h.cloud_url
    url = f"{base}{path}" + (f"?{request.query_string}" if request.query_string else "")
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=900))
    try:
        upstream = await session.request(request.method, url, data=body or None, headers=headers)
    except Exception as e:
        await session.close()
        log.warning("chat: cloud unreachable for %s %s: %s", request.method, sub, e)
        return h.json_error(502, "Kryex Chat isn't reachable right now. Try again in a moment.")
    try:
        if upstream.status >= 500 or upstream.status in (401, 403):
            log.warning("chat: cloud answered %s for %s %s (user %s)", upstream.status, request.method, sub, u["uid"][:8])
        ctype = upstream.headers.get("Content-Type", "")
        if "text/event-stream" in ctype:
            resp = web.StreamResponse(status=upstream.status, headers={
                "Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"})
            await resp.prepare(request)
            try:
                async for chunk in upstream.content.iter_any():
                    await resp.write(chunk)
            except (ConnectionResetError, asyncio.CancelledError):
                pass       # the tab went away: closing the cloud stream lets the turn keep what it said so far
            return resp
        data = await upstream.read()
        keep = {k: v for k, v in upstream.headers.items()
                if k.lower() in ("content-type", "content-disposition", "x-content-type-options")}
        return web.Response(body=data, status=upstream.status, headers=keep)
    finally:
        upstream.release()
        await session.close()


# ── earlier chats from the person's cloud machine ────────────────────────────────────────────────────────────────
def fold(raw: bytes) -> dict:
    """A machine conversation's event log (the desktop backend's v3 .jsonl) -> its title, place, model and the
    messages the person saw (the same folding as code_agent._fold_events, only what an import needs)."""
    data = {"title": "", "repo_path": "", "model_id": "", "messages": []}
    seen_ids, seen_sigs = set(), set()

    def add(m):
        if not isinstance(m, dict):
            return
        mid = m.get("_id")
        if mid:
            if mid in seen_ids:
                return
            seen_ids.add(mid)
        else:
            sig = json.dumps(m, sort_keys=True, ensure_ascii=False)[:4000]
            if sig in seen_sigs:
                return
            seen_sigs.add(sig)
        data["messages"].append(m)

    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        kind, val = ev.get("event"), ev.get("value")
        if kind == "legacy_snapshot" and isinstance(val, dict):
            data["messages"], seen_ids, seen_sigs = [], set(), set()
            for m in (val.get("display_messages") or val.get("messages") or []):
                add(m)
            for k in ("title", "repo_path", "model_id"):
                if val.get(k):
                    data[k] = val[k]
        elif kind in ("msg", "display_msg"):
            add(val)
        elif kind in ("messages_replace", "messages_patch") and isinstance(val, list):
            for m in val:
                add(m)
        elif kind == "state" and isinstance(val, dict):
            for k in ("title", "repo_path", "model_id"):
                if k in val and val[k] is not None:
                    data[k] = val[k]
    return data


def is_chat(conv: dict) -> bool:
    rp = str(conv.get("repo_path") or "")
    return not (rp == CODE_ROOT or rp.startswith(CODE_ROOT + "/"))


def _gcs(h: Helpers, op: str, name: str = "", prefix: str = "") -> object:
    """Read-only Cloud Storage calls with the broker's own identity (runs in a thread)."""
    import google.auth.transport.requests
    import requests
    src = h.store_source()
    if not src.valid:
        src.refresh(google.auth.transport.requests.Request())
    hdr = {"Authorization": f"Bearer {src.token}"}
    base = f"https://storage.googleapis.com/storage/v1/b/{h.store.BUCKET}/o"
    if op == "list":
        out, page = [], ""
        while True:
            q = {"prefix": prefix, "delimiter": "/", "fields": "items(name,size,updated),nextPageToken"}
            if page:
                q["pageToken"] = page
            r = requests.get(base, params=q, headers=hdr, timeout=30)
            r.raise_for_status()
            j = r.json()
            out += j.get("items") or []
            page = j.get("nextPageToken") or ""
            if not page:
                return out
    r = requests.get(f"{base}/{urllib.parse.quote(name, safe='')}", params={"alt": "media"}, headers=hdr, timeout=60)
    return r.content if r.status_code == 200 else None


async def import_earlier(uid: str, h: Helpers) -> dict:
    if not h.store.enabled():
        return {"ok": True, "imported": 0, "reason": "no-storage"}
    await h.store._source_creds()               # the broker's own identity, ready for the reads below
    st, j = await h.cloud_signed(uid, "GET", "/v1/chat/imported", timeout=20)
    if st != 200:
        return {"ok": False, "imported": 0, "reason": f"cloud {st}"}
    have = set(j.get("refs") or [])
    prefix = h.store.prefix(h.machine_name(uid)) + SESSIONS_DIR
    items = await asyncio.to_thread(_gcs, h, "list", prefix=prefix)
    todo = []
    for it in items or []:
        name = str(it.get("name") or "")
        ref = name[len(prefix):][:-len(".jsonl")] if name.endswith(".jsonl") else ""
        if ref and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ref) and ref not in have and int(it.get("size") or 0) <= 30 * 1024 * 1024:
            todo.append((it.get("updated") or "", name, ref))
    todo.sort(reverse=True)                     # newest first
    n = 0
    for _, name, ref in todo[:300]:
        raw = await asyncio.to_thread(_gcs, h, "get", name=name)
        if not raw:
            continue
        conv = fold(raw)
        if not is_chat(conv) or not any(m.get("role") == "user" for m in conv["messages"]):
            continue
        payload = json.dumps({"legacy_ref": ref, "title": conv["title"] or "Earlier chat",
                              "model_id": conv["model_id"] or "", "messages": conv["messages"]},
                             ensure_ascii=False).encode("utf-8")
        st, _ = await h.cloud_signed(uid, "POST", "/v1/chat/import", payload, timeout=90)
        if st == 200:
            n += 1
        else:
            log.warning("chat import of %s for %s -> %s", ref[:12], uid[:8], st)
    return {"ok": True, "imported": n}


async def api_import_earlier(request: web.Request, h: Helpers) -> web.Response:
    u = h.current_user(request)
    if not u:
        return h.json_error(401, "Signed out.")
    if not h.same_origin(request):
        return h.json_error(403, "Forbidden.")
    uid = u["uid"]
    if time.time() - _import_seen.get(uid, 0) < _IMPORT_EVERY_S:
        return web.json_response({"ok": True, "imported": 0, "reason": "recent"})
    t = _import_running.get(uid)
    if t is None or t.done():
        t = _import_running[uid] = asyncio.create_task(import_earlier(uid, h))
    try:
        res = await asyncio.wait_for(asyncio.shield(t), 25)
    except asyncio.TimeoutError:
        return web.json_response({"ok": True, "imported": 0, "pending": True})
    except Exception as e:
        log.warning("chat import for %s failed: %s", uid[:8], e)
        return web.json_response({"ok": False, "imported": 0})
    if res.get("ok"):
        _import_seen[uid] = time.time()
    return web.json_response(res)


def register(app: web.Application, h: Helpers) -> None:
    async def _proxy(request):
        return await proxy(request, h)

    async def _import(request):
        return await api_import_earlier(request, h)
    app.router.add_post("/api/chat/import-earlier", _import)
    for method in ("GET", "POST", "PATCH", "DELETE"):
        app.router.add_route(method, "/api/chat/{tail:.+}", _proxy)
