"""Kryex web broker — the only public service of app.kryexlabs.com (docs/ARCHITECTURE.md, docs/SECURITY.md).

  GET  /signin, /api/me                 the sign-in page and who is signed in
  POST /api/signin, /api/signup, /api/verify, /api/signout
                                        Kryex accounts (Supabase), the same as Kryex Code desktop
  GET  /chat, /code                     the Kryex Code app (build/web) for the signed-in person
  GET  /ws                              the app's live connection, relayed to that person's own cloud machine
  GET  /healthz

Every state-changing request must come from our own origin (Origin header), carry JSON, and fit the size caps;
every live connection must be signed in and from our origin. Rate limits key on the IP AND the person.
The person's Supabase tokens pass through once, at sign-in, to their own machine (which signs itself in like a
desktop install); the broker keeps only a signed cookie.

Run locally:  python broker/app.py   (BROKER_MODE=dev, see README)
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

import aiohttp
from aiohttp import WSMsgType, web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from machines import DockerProvider  # noqa: E402
from security import (SESSION_COOKIE, SESSION_DAYS, RateLimiter, Signer, client_ip, new_session,  # noqa: E402
                      security_headers)

ROOT = Path(__file__).resolve().parent.parent
MODE = os.environ.get("BROKER_MODE", "dev")
PROD = MODE == "prod"
PUBLIC_ORIGIN = os.environ.get("PUBLIC_ORIGIN", "http://127.0.0.1:8787").rstrip("/")
WEB_DIR = Path(os.environ.get("WEB_DIR", ROOT / "build" / "web"))
STATIC_DIR = ROOT / "broker" / "static"
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://dtbqczgyiqoawmulaean.supabase.co").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
WEB_CLIENT_KEY = os.environ.get("WEB_CLIENT_KEY", "")
KRYEX_CLOUD_URL = os.environ.get("KRYEX_CLOUD_URL", "https://auth.kryexlabs.com")
DEV_SKIP_SIGNIN_TO_MACHINE = (not PROD) and os.environ.get("DEV_SKIP_ADOPT") == "1"

MAX_JSON = 8 * 1024
MAX_FRAME = 16 * 1024 * 1024
WS_PER_USER = 4
EMAIL_RE = re.compile(r"^[^\s@<>\"'(),;:\\]+@[^\s@<>\"'(),;:\\]+\.[^\s@<>\"'(),;:\\]+$")
STATIC_PREFIXES = ("/js/", "/css/", "/assets/", "/locales/", "/vendor/", "/artifact-kit/")

log = logging.getLogger("broker")
signer = Signer(os.environ.get("SESSION_SECRET") or ("dev-" + "x" * 40 if not PROD else ""))
limits = RateLimiter()
open_ws: dict[str, int] = {}

if PROD:
    for k, v in {"SESSION_SECRET": os.environ.get("SESSION_SECRET"), "SUPABASE_ANON_KEY": SUPABASE_ANON_KEY,
                 "WEB_CLIENT_KEY": WEB_CLIENT_KEY}.items():
        if not v:
            raise SystemExit(f"{k} must be set in production")
    if not PUBLIC_ORIGIN.startswith("https://"):
        raise SystemExit("PUBLIC_ORIGIN must be https in production")


def web_credential(user_id: str, device_id: str) -> str:
    """KRYEX_APP_VERSION for a person's machine: 'web.' + HMAC(user:device). Kryex Cloud recomputes it for the
    signed-in person and this device id; worthless for any other account or device."""
    mac = hmac.new(WEB_CLIENT_KEY.encode() or b"dev", f"{user_id}:{device_id}".encode(), hashlib.sha256).digest()
    return "web." + base64.urlsafe_b64encode(mac).decode().rstrip("=")[:43]


# The machine provider: Docker on this computer in development, GKE in production (gke.py).
if os.environ.get("SANDBOX_PROVIDER", "docker") == "gke":
    from gke import GKEProvider  # noqa: E402
    machines = GKEProvider()
else:
    machines = DockerProvider(
        image=os.environ.get("SANDBOX_IMAGE", "kryex-sandbox:dev"),
        state_file=ROOT / "build" / "dev-machines.json",
        env={k: v for k, v in {"KRYEX_CLOUD_URL": KRYEX_CLOUD_URL}.items() if v})


# ── helpers ──────────────────────────────────────────────────────────────────
def json_error(status: int, message: str, **extra) -> web.Response:
    return web.json_response({"ok": False, "error": message, **extra}, status=status)


def current_user(request: web.Request) -> dict | None:
    return signer.verify(request.cookies.get(SESSION_COOKIE))


def same_origin(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if origin is not None:
        return origin == PUBLIC_ORIGIN                  # "null" (sandboxed frames, file://) never matches
    return request.headers.get("Sec-Fetch-Site") == "same-origin"


# NOTE: aiohttp responses are falsy (they are empty MutableMappings) -- always test guards with `is not None`.
def limited(key: str, limit: int, window: int) -> web.Response | None:
    ok, retry = limits.allow(key, limit, window)
    if ok:
        return None
    return web.json_response({"ok": False, "error": "Too many attempts. Please wait and try again.",
                              "retry_after": retry}, status=429, headers={"Retry-After": str(retry)})


async def read_json(request: web.Request) -> dict | None:
    if request.content_type != "application/json" or (request.content_length or 0) > MAX_JSON:
        return None
    try:
        raw = await request.content.read(MAX_JSON + 1)
        if len(raw) > MAX_JSON:
            return None
        body = json.loads(raw)
        return body if isinstance(body, dict) else None
    except Exception:
        return None


def set_session_cookie(resp: web.Response, payload: dict):
    resp.set_cookie(SESSION_COOKIE, signer.sign(payload), max_age=SESSION_DAYS * 86400, path="/",
                    httponly=True, secure=PROD, samesite="Lax")


async def supabase(path: str, body: dict) -> tuple[int, dict]:
    headers = {"apikey": SUPABASE_ANON_KEY, "Content-Type": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
        async with s.post(f"{SUPABASE_URL}{path}", json=body, headers=headers) as r:
            try:
                return r.status, await r.json(content_type=None)
            except Exception:
                return r.status, {}


async def machine_control(endpoint, payload: dict, timeout: float = 90) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.ws_connect(f"{endpoint.ws_url}/control",
                                headers={"Authorization": f"Bearer {endpoint.token}"}) as ws:
            await ws.send_str(json.dumps(payload))
            msg = await ws.receive(timeout=timeout)
            return json.loads(msg.data) if msg.type == WSMsgType.TEXT else {"ok": False, "kind": "no_reply"}


async def finish_signin(request: web.Request, sb: dict) -> web.Response:
    """A verified Supabase session: start the person's machine, sign it in as them, give the browser a cookie."""
    user = sb.get("user") or {}
    uid, email = str(user.get("id") or ""), str(user.get("email") or "")
    if not uid or not sb.get("access_token"):
        return json_error(502, "Sign-in didn't complete. Please try again.")
    try:
        endpoint = await machines.ensure(uid, lambda dev: web_credential(uid, dev))
        if not DEV_SKIP_SIGNIN_TO_MACHINE:
            result = await machine_control(endpoint, {"adopt": sb, "owner": uid})
            if not result.get("ok"):
                log.warning("adopt failed for %s: %s", uid[:8], result.get("kind"))
                msg = result.get("detail") if result.get("kind") in ("refused", "signed_out") else None
                return json_error(503, msg or "Your Kryex cloud machine couldn't sign in. Please try again shortly.")
    except Exception as e:
        log.exception("machine start failed: %s", e)
        return json_error(503, "Your Kryex cloud machine is starting slowly. Please try again in a minute.")
    resp = web.json_response({"ok": True, "email": email})
    set_session_cookie(resp, new_session(uid, email))
    return resp


# ── middleware: security headers everywhere ─────────────────────────────────
@web.middleware
async def headers_mw(request: web.Request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        resp = e
    for k, v in security_headers(PROD).items():
        resp.headers.setdefault(k, v)
    return resp


# ── pages ────────────────────────────────────────────────────────────────────
async def healthz(_):
    return web.Response(text="ok\n")


async def root(request):
    raise web.HTTPFound("/chat" if current_user(request) else "/signin")


async def signin_page(request):
    if current_user(request):
        raise web.HTTPFound("/chat")
    return web.FileResponse(STATIC_DIR / "signin.html", headers={"Cache-Control": "no-store", "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; connect-src 'self'; img-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")})


async def app_page(request):
    if not current_user(request):
        raise web.HTTPFound(f"/signin?next={request.path}")
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    # The page's own CSP is in its <meta> (build_web.py); a header adds what a meta tag can't: no framing.
    return web.Response(text=html, content_type="text/html", headers={
        "Cache-Control": "no-store", "Content-Security-Policy": "frame-ancestors 'none'"})


async def static_file(request):
    rel = request.path.lstrip("/")
    base = STATIC_DIR if request.path.startswith("/static/") else WEB_DIR
    if request.path.startswith("/static/"):
        rel = rel[len("static/"):]
    target = (base / rel).resolve()
    if base.resolve() not in target.parents or not target.is_file():  # no ../ escapes
        raise web.HTTPNotFound()
    return web.FileResponse(target, headers={"Cache-Control": "public, max-age=300"})


# ── accounts ─────────────────────────────────────────────────────────────────
def _guard(request) -> web.Response | None:
    if not same_origin(request):
        return json_error(403, "Forbidden.")
    return limited(f"ip:{client_ip(request)}:auth", 20, 600)


async def api_me(request):
    u = current_user(request)
    return web.json_response({"ok": True, "email": u["email"]}) if u else json_error(401, "Signed out.")


async def api_signin(request):
    if (r := _guard(request)) is not None:
        return r
    body = await read_json(request)
    email, password = str((body or {}).get("email", "")).strip().lower(), str((body or {}).get("password", ""))
    if not EMAIL_RE.match(email) or not (1 <= len(password) <= 200):
        return json_error(400, "Enter your email and password.")
    if (r := limited(f"email:{email}:signin", 8, 600)) is not None:
        return r
    status, sb = await supabase("/auth/v1/token?grant_type=password", {"email": email, "password": password})
    if status != 200:
        return json_error(401, "That email and password don't match a Kryex account.")
    return await finish_signin(request, sb)


async def api_signup(request):
    if (r := _guard(request)) is not None:
        return r
    body = await read_json(request)
    email, password = str((body or {}).get("email", "")).strip().lower(), str((body or {}).get("password", ""))
    if not EMAIL_RE.match(email) or not (8 <= len(password) <= 200):
        return json_error(400, "Enter an email and a password of at least 8 characters.")
    if (r := limited(f"email:{email}:signup", 3, 3600)) is not None:
        return r
    status, sb = await supabase("/auth/v1/signup", {"email": email, "password": password})
    if status >= 500:
        return json_error(502, "Couldn't create the account right now. Please try again.")
    # Same answer whether or not the address already has an account (no account enumeration).
    return web.json_response({"ok": True, "verify": True})


async def api_verify(request):
    if (r := _guard(request)) is not None:
        return r
    body = await read_json(request)
    email, code = str((body or {}).get("email", "")).strip().lower(), str((body or {}).get("code", "")).strip()
    if not EMAIL_RE.match(email) or not re.fullmatch(r"\d{6,10}", code):
        return json_error(400, "Enter the code from the email.")
    if (r := limited(f"email:{email}:verify", 6, 600)) is not None:
        return r
    status, sb = await supabase("/auth/v1/verify", {"type": "signup", "email": email, "token": code})
    if status != 200:
        return json_error(401, "That code isn't right or has expired.")
    return await finish_signin(request, sb)


async def api_dev_signin(request):
    """DEVELOPMENT ONLY (never registered in production): sign in as DEV_USER without Supabase, so the app can be
    tested on this computer with no real account or password."""
    if PROD or client_ip(request) not in ("127.0.0.1", "::1") or not same_origin(request):
        return json_error(403, "Forbidden.")
    uid = os.environ["DEV_USER"]
    await machines.ensure(uid, lambda dev: web_credential(uid, dev))
    resp = web.json_response({"ok": True, "email": f"{uid}@dev.local"})
    set_session_cookie(resp, new_session(uid, f"{uid}@dev.local"))
    return resp


async def api_signout(request):
    if not same_origin(request):
        return json_error(403, "Forbidden.")
    resp = web.json_response({"ok": True})
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


# ── the live connection ──────────────────────────────────────────────────────
async def ws_relay(request: web.Request):
    u = current_user(request)
    if not same_origin(request):
        return web.Response(status=403, text="forbidden")
    ws = web.WebSocketResponse(max_msg_size=MAX_FRAME, heartbeat=25)
    await ws.prepare(request)
    if not u:
        await ws.close(code=4401, message=b"signed out")
        return ws
    uid = u["uid"]
    if not limits.allow(f"user:{uid}:ws", 30, 60)[0] or not limits.allow(f"ip:{client_ip(request)}:ws", 60, 60)[0]:
        await ws.close(code=4429, message=b"Too many connections. Wait a minute and reload.")
        return ws
    if open_ws.get(uid, 0) >= WS_PER_USER:
        await ws.close(code=4429, message=b"Too many open Kryex tabs. Close one and reload.")
        return ws
    open_ws[uid] = open_ws.get(uid, 0) + 1
    try:
        try:
            endpoint = await machines.ensure(uid, lambda dev: web_credential(uid, dev))
            if not DEV_SKIP_SIGNIN_TO_MACHINE:
                st = await machine_control(endpoint, {"status": True}, timeout=15)
                if not st.get("signed_in") or st.get("user_id") != uid:
                    await ws.close(code=4401, message=b"sign in again")
                    return ws
        except Exception as e:
            log.warning("machine unavailable for %s: %s", uid[:8], e)
            await ws.close(code=1013, message=b"starting")
            return ws
        async with aiohttp.ClientSession() as s:
            async with s.ws_connect(f"{endpoint.ws_url}/ws", headers={"Authorization": f"Bearer {endpoint.token}"},
                                    max_msg_size=64 * 1024 * 1024, heartbeat=25) as up:
                async def browser_to_machine():
                    burst = 0.0
                    last = time.monotonic()
                    async for msg in ws:
                        if msg.type != WSMsgType.TEXT or len(msg.data) > MAX_FRAME:
                            continue
                        now = time.monotonic()                     # ~100 frames/s sustained per connection
                        burst = max(0.0, burst - (now - last) * 100)
                        last = now
                        burst += 1
                        if burst > 400:
                            await ws.close(code=4429, message=b"Too many requests.")
                            return
                        await up.send_str(msg.data)

                async def machine_to_browser():
                    async for msg in up:
                        if msg.type == WSMsgType.TEXT:
                            await ws.send_str(msg.data)
                        elif msg.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                            break

                a, b = asyncio.create_task(browser_to_machine()), asyncio.create_task(machine_to_browser())
                done, pending = await asyncio.wait({a, b}, return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
    finally:
        open_ws[uid] = max(0, open_ws.get(uid, 1) - 1)
        if not ws.closed:
            await ws.close()
    return ws


def build_app() -> web.Application:
    app = web.Application(middlewares=[headers_mw], client_max_size=MAX_JSON)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/health", healthz)          # Cloud Run reserves /healthz at its front end
    app.router.add_get("/", root)
    app.router.add_get("/signin", signin_page)
    app.router.add_get("/chat", app_page)
    app.router.add_get("/code", app_page)
    app.router.add_get("/ws", ws_relay)
    app.router.add_get("/api/me", api_me)
    app.router.add_post("/api/signin", api_signin)
    app.router.add_post("/api/signup", api_signup)
    app.router.add_post("/api/verify", api_verify)
    app.router.add_post("/api/signout", api_signout)
    if not PROD and os.environ.get("DEV_USER"):
        app.router.add_post("/api/dev-signin", api_dev_signin)
    app.router.add_get("/web-host.js", static_file)
    for p in STATIC_PREFIXES + ("/static/",):
        app.router.add_get(p + "{tail:.+}", static_file)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = os.environ.get("HOST", "127.0.0.1" if not PROD else "0.0.0.0")
    if not PROD and host != "127.0.0.1":
        raise SystemExit("dev mode only listens on 127.0.0.1")
    web.run_app(build_app(), host=host, port=int(os.environ.get("PORT", "8787")))
