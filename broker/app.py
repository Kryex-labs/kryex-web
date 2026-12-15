"""Kryex web broker — the only public service of app.kryexlabs.com (docs/ARCHITECTURE.md, docs/SECURITY.md).

  GET  /signin, /api/me                 the sign-in page and who is signed in
  POST /api/auth/collect, /api/signout
                                        Kryex accounts through Kryex Cloud's own sign-in page (the same as the desktop)
  GET  /chat, /code                     the Kryex Code app (build/web) for the signed-in person
  GET  /ws                              the app's live connection, relayed to that person's own cloud machine
                                        (only with KRYEX_WEB_CODE=on; off since 2026-12-16: see WEB_CODE)
  GET  /api/code/work[/zip]             the person's projects from the Code tab, to download (code_export.py)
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
import mimetypes
import os
import re
import sys
import time
import weakref

# Font files the app ships (KaTeX's maths fonts, vendor/katex/fonts): served as fonts on every Python / image,
# not as a generic download (an image without /etc/mime.types doesn't know .woff2).
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
from pathlib import Path

import setup_cookie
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
# The Kryex Code desktop app reaching the person's cloud machine: a short-lived pass Kryex Cloud mints from the desktop's
# licence (kryex-cloud app/web_desktop.py), signed with this key (Kryex Cloud and this broker only). Empty = off.
DESKTOP_BROKER_KEY = os.environ.get("DESKTOP_BROKER_KEY", "")
KRYEX_CLOUD_URL = os.environ.get("KRYEX_CLOUD_URL", "https://auth.kryexlabs.com")
DEV_SKIP_SIGNIN_TO_MACHINE = (not PROD) and os.environ.get("DEV_SKIP_ADOPT") == "1"
# Code on the web is OFF (Deepak, 2026-12-16): the machines behind it were three quarters of the whole bill for a handful
# of people a week. No machine is ever started: the Code tab shows "Code runs in the desktop app" with the download and
# the person's own projects to take away (code_export.py); Chat never used one. Everything below that starts or reaches
# a machine stays, for KRYEX_WEB_CODE=on (the cluster, its ComputeClass and people's files are kept).
WEB_CODE = os.environ.get("KRYEX_WEB_CODE", "off").strip().lower() == "on"
CODE_OFF_TEXT = "Code has moved to the Kryex Code desktop app. Your projects are kept: get them at app.kryexlabs.com, Code tab."

MAX_JSON = 8 * 1024
MAX_FRAME = 16 * 1024 * 1024
WS_PER_USER = 8                                  # browser tabs + the desktop app (one connection each); the machine allows 8
EMAIL_RE = re.compile(r"^[^\s@<>\"'(),;:\\]+@[^\s@<>\"'(),;:\\]+\.[^\s@<>\"'(),;:\\]+$")
STATIC_PREFIXES = ("/js/", "/css/", "/assets/", "/locales/", "/vendor/", "/artifact-kit/")

log = logging.getLogger("broker")
signer = Signer(os.environ.get("SESSION_SECRET") or ("dev-" + "x" * 40 if not PROD else ""))
limits = RateLimiter()
open_ws: dict[str, int] = {}
last_tab: dict[str, float] = {}                  # uid -> when this broker last had a tab open for them
BROKER_STARTED = time.time()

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

if not WEB_CODE:
    async def _no_machines(*_a, **_k):
        """The last word, whoever asks: with Code off nothing here can start a machine (each entry point answers first)."""
        raise RuntimeError("Code on the web is off: no machine is started")
    machines.ensure = _no_machines

import chat as chat_web  # noqa: E402  -- Chat without a machine (the /api/chat/* routes)
import code_export  # noqa: E402  -- a person's projects from the Code tab, to take away
import store as user_store  # noqa: E402
from machines import machine_name  # noqa: E402


# ── helpers ──────────────────────────────────────────────────────────────────
def json_error(status: int, message: str, **extra) -> web.Response:
    return web.json_response({"ok": False, "error": message, **extra}, status=status)


def current_user(request: web.Request) -> dict | None:
    return signer.verify(request.cookies.get(SESSION_COOKIE))


def desktop_user(request: web.Request) -> dict | None:
    """Authorization: Bearer kxd1.<payload>.<mac> from the Kryex Code desktop app (its main process, never a page).
    Refused when it carries a browser Origin: a web page must never be able to use a desktop pass."""
    if len(DESKTOP_BROKER_KEY) < 32 or request.headers.get("Origin") is not None:
        return None
    hdr = request.headers.get("Authorization", "")
    if not hdr.startswith("Bearer kxd1."):
        return None
    try:
        _, payload, mac = hdr[7:].strip().split(".")
        want = hmac.new(DESKTOP_BROKER_KEY.encode(), f"kryex-desktop-broker:{payload}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(want, mac.lower()):
            return None
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if not isinstance(claims, dict) or float(claims.get("e") or 0) < time.time():
            return None
        uid, dev = str(claims.get("u") or ""), str(claims.get("d") or "")
        if not re.fullmatch(r"[0-9a-f-]{36}", uid) or not dev:
            return None
        return {"uid": uid, "email": "", "via": "desktop", "device": dev[:64]}
    except Exception:
        return None


def who(request: web.Request) -> dict | None:
    """The signed-in person: the browser's session cookie, or the desktop app's pass (never both mixed)."""
    if request.headers.get("Authorization", "").startswith("Bearer kxd1."):
        # A pass and a session cookie in one request: refused (a desktop never has the browser's cookie).
        return None if request.cookies.get(SESSION_COOKIE) else desktop_user(request)
    return current_user(request)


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


async def machine_control(endpoint, payload: dict, timeout: float = 90) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.ws_connect(f"{endpoint.ws_url}/control",
                                headers={"Authorization": f"Bearer {endpoint.token}"}) as ws:
            await ws.send_str(json.dumps(payload))
            msg = await ws.receive(timeout=timeout)
            return json.loads(msg.data) if msg.type == WSMsgType.TEXT else {"ok": False, "kind": "no_reply"}


# ── presence: tell Kryex Cloud where the person's browser is ─────────────────
# Every machine's traffic leaves through one shared address, so Kryex Cloud judges the network of the person's
# BROWSER instead (kryex-cloud app/web_client.py): hosting networks, VPNs, blocked and busy networks get the same
# answers as on the desktop, and Kryex's free models work only while the browser was here in the last 30 minutes
# (a machine can't become a relay serving someone else). Signed with WEB_CLIENT_KEY, which no machine ever holds.
PRESENCE_EVERY_S = 5 * 60
_presence_sent: dict[str, float] = {}            # uid:device -> when last reported
_presence_off_until = 0.0                        # Kryex Cloud without the feature (404): stop asking for a while


def presence_ip(request: web.Request) -> str:
    """The browser's address, only if it is a real public one (never "unknown", never a private range in prod)."""
    import ipaddress
    try:
        a = ipaddress.ip_address(client_ip(request))
    except ValueError:
        return ""
    if PROD and not a.is_global:
        return ""
    return str(a)


async def report_presence(uid: str, device_id: str, ip: str, force: bool = False) -> bool:
    global _presence_off_until
    if not WEB_CLIENT_KEY or not uid or not device_id or not ip:
        return False
    now = time.time()
    k = f"{uid}:{device_id}"
    if not force and (now < _presence_off_until or now - _presence_sent.get(k, 0) < PRESENCE_EVERY_S - 30):
        return False
    ts = int(now)
    sig = hmac.new(WEB_CLIENT_KEY.encode(), f"kryex-web-presence:{uid}:{device_id}:{ip}:{ts}".encode(),
                   hashlib.sha256).hexdigest()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as s:
            async with s.post(f"{KRYEX_CLOUD_URL}/web/presence",
                              json={"user_id": uid, "device_id": device_id, "ip": ip, "ts": ts, "sig": sig}) as r:
                if r.status == 200:
                    _presence_sent[k] = now
                    if len(_presence_sent) > 50000:
                        _presence_sent.clear()
                    return True
                if r.status == 404:
                    _presence_off_until = now + 600
                log.warning("presence not accepted (%s) for %s", r.status, uid[:8])
    except Exception as e:
        log.warning("presence report failed for %s: %s", uid[:8], e)
    return False


async def keep_presence(uid: str, device_id: str, ip: str):
    """While a browser connection is open: report now, then every PRESENCE_EVERY_S (shared across a person's tabs)."""
    while True:
        await report_presence(uid, device_id, ip)
        await asyncio.sleep(PRESENCE_EVERY_S)


async def finish_signin(request: web.Request, sb: dict) -> web.Response:
    """A verified Supabase session: start the person's machine, sign it in as them, give the browser a cookie."""
    user = sb.get("user") or {}
    uid, email = str(user.get("id") or ""), str(user.get("email") or "")
    if not uid or not sb.get("access_token"):
        return json_error(502, "Sign-in didn't complete. Please try again.")
    try:
        endpoint = await machines.ensure(uid, lambda dev: web_credential(uid, dev))
        # Before the machine signs in: Kryex Cloud judges this sign-in by the browser's network.
        await report_presence(uid, endpoint.device_id, presence_ip(request), force=True)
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


# ── instant sign-in (setup_cookie.py): signed in at once, the machine set up right after ──────────────────
INSTANT_SIGNIN = os.environ.get("INSTANT_SIGNIN", "1") == "1"
_setup_tasks: dict = {}          # uid -> this instance's background machine setup (asyncio.Task)


def _final(kind: str) -> bool:
    return kind in ("refused", "signed_out", "wrong_owner")


def _adopt_result(result: dict) -> dict:
    if result.get("ok"):
        return {"ok": True}
    kind = result.get("kind") or "adopt"
    return {"ok": False, "kind": kind, "retry": not _final(kind),
            "detail": result.get("detail") if kind in ("refused", "signed_out") else ""}


async def setup_machine(uid: str, sb: dict, browser_ip: str, size: str = "chat") -> dict:
    """Start the person's machine and sign it in as them. {"ok": True} | {"ok": False, "kind", "detail", "retry"}:
    retry=True when the machine only didn't START or answer yet (capacity, slow start) -- the app keeps trying; a
    refusal from Kryex Cloud (blocked, signed out elsewhere, wrong owner) is final and shown to the person."""
    try:
        endpoint = await machines.ensure(uid, lambda dev: web_credential(uid, dev), size=size)
    except Exception as e:
        log.warning("machine start for %s failed: %s", uid[:8], e)
        return {"ok": False, "kind": "start", "retry": True, "detail": ""}
    try:
        await report_presence(uid, endpoint.device_id, browser_ip, force=True)
        if DEV_SKIP_SIGNIN_TO_MACHINE:
            return {"ok": True}
        result = await machine_control(endpoint, {"adopt": sb, "owner": uid})
    except Exception as e:
        log.warning("machine sign-in for %s failed: %s", uid[:8], e)
        return {"ok": False, "kind": "adopt", "retry": True, "detail": ""}
    if not result.get("ok"):
        log.warning("adopt failed for %s: %s", uid[:8], result.get("kind"))
    return _adopt_result(result)


def start_setup(uid: str, sb: dict, browser_ip: str, size: str = "chat") -> None:
    t = _setup_tasks.get(uid)
    if t and not t.done():
        return
    task = asyncio.create_task(setup_machine(uid, sb, browser_ip, size))
    _setup_tasks[uid] = task

    def forget(_t, u=uid):
        asyncio.get_running_loop().call_later(
            setup_cookie.SETUP_TTL_S, lambda: _setup_tasks.pop(u, None) if _setup_tasks.get(u) is _t else None)
    task.add_done_callback(forget)


async def finish_setup(request: web.Request, uid: str, endpoint) -> dict | None:
    """The app connected but the machine isn't signed in as this person yet: wait for this instance's own setup, or
    finish it here from the sealed setup cookie (another instance did the sign-in). None = nothing to finish with."""
    t = _setup_tasks.get(uid)
    if t:
        try:
            res = await asyncio.wait_for(asyncio.shield(t), 150)
        except asyncio.TimeoutError:
            res = {"ok": False, "retry": True, "kind": "slow", "detail": ""}
        if res.get("ok") or not res.get("retry"):
            return res
    sb = setup_cookie.open_(signer_secret(), request.cookies.get(setup_cookie.SETUP_COOKIE, ""), uid)
    if not sb:
        return None if not t else {"ok": False, "retry": True, "kind": "slow", "detail": ""}
    try:
        await report_presence(uid, endpoint.device_id, presence_ip(request), force=True)
        result = await machine_control(endpoint, {"adopt": sb, "owner": uid})
    except Exception as e:
        log.warning("machine sign-in (from the app) for %s failed: %s", uid[:8], e)
        return {"ok": False, "retry": True, "kind": "adopt", "detail": ""}
    return _adopt_result(result)


def signer_secret() -> str:
    return os.environ.get("SESSION_SECRET") or ("dev-" + "x" * 40 if not PROD else "")


# ── middleware: security headers everywhere ─────────────────────────────────
@web.middleware
async def headers_mw(request: web.Request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        resp = e
    if request.path.startswith("/artifact-kit/"):
        # The Artifacts pane frames artifact-kit/shell.html (sandbox="allow-scripts": an opaque origin, no access to
        # this site's cookies or pages). Framable by this site only; its own scripts load from a sandboxed (opaque)
        # document, so they can't be same-origin-only. Static, public files: nothing personal is served here.
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
        resp.headers["Cross-Origin-Resource-Policy"] = "cross-origin"
    for k, v in security_headers(PROD).items():
        resp.headers.setdefault(k, v)
    return resp


# ── pages ────────────────────────────────────────────────────────────────────
async def healthz(_):
    return web.Response(text="ok\n")


async def root(request):
    """Signed in: straight into the app. Signed out: the sign-in page itself, answered here with a 200, so the
    page's canonical (https://app.kryexlabs.com/) is a URL that doesn't redirect. /signin serves the same page
    (the app's own redirects use /signin?next=...) and declares the same canonical."""
    if current_user(request):
        raise web.HTTPFound("/chat")
    return await signin_page(request)


ROBOTS = ("User-agent: *\nAllow: /$\nAllow: /signin\nDisallow: /chat\nDisallow: /code\nDisallow: /api/\n"
          "Disallow: /ws\nSitemap: https://www.kryexlabs.com/sitemap.xml\n")


async def robots_txt(_):
    """The sign-in page may be found (it says what Kryex Code is); the app and its API never are."""
    return web.Response(text=ROBOTS, content_type="text/plain", headers={"Cache-Control": "public, max-age=3600"})


async def favicon(_):
    raise web.HTTPMovedPermanently("/assets/img/kryex-agent-mark.png")


_STATIC_V: dict = {}


def static_version(name: str) -> str:
    """A /static/ file's own fingerprint (its content hash), for its ?v= on the sign-in page: a versioned file is cached
    for a week (static_file), so a hand-bumped number that was forgotten kept returning visitors on the old script."""
    try:
        f = STATIC_DIR / name
        key = (name, f.stat().st_mtime_ns)
        if key not in _STATIC_V:
            _STATIC_V[key] = hashlib.sha256(f.read_bytes()).hexdigest()[:12]
        return _STATIC_V[key]
    except OSError:
        return "0"


async def signin_page(request):
    if current_user(request):
        raise web.HTTPFound("/chat")
    import html as _html
    page = (STATIC_DIR / "signin.html").read_text(encoding="utf-8").replace(
        "{{KRYEX_CLOUD_URL}}", _html.escape(KRYEX_CLOUD_URL, quote=True))
    page = re.sub(r'(/static/([A-Za-z0-9._-]+))\?v=[A-Za-z0-9._-]*',
                  lambda m: f"{m.group(1)}?v={static_version(m.group(2))}", page)
    return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store", "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
        f"font-src https://fonts.gstatic.com; connect-src 'self' {KRYEX_CLOUD_URL}; img-src 'self' data:; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")})


# Rolling out machine replacement: while KRYEX_WEB_UPGRADE_ONLY lists person ids (comma-separated), only their machines
# are replaced; empty = everyone's. Other machines keep their image until they stop by themselves, as before.
UPGRADE_ONLY = {x.strip() for x in os.environ.get("KRYEX_WEB_UPGRADE_ONLY", "").split(",") if x.strip()}


def upgrade_for(uid: str, own_tabs: int):
    """may_upgrade for machines.ensure(), or None when this person isn't in the rollout yet."""
    return upgrade_check(uid, own_tabs) if (not UPGRADE_ONLY or uid in UPGRADE_ONLY) else None


def upgrade_check(uid: str, own_tabs: int):
    """For machines.ensure(): may this person's machine, running an older image, be replaced by this release's now?
    Only when nothing is using it: no other open tab through this broker, no tab attached to it, and the agent quiet
    for a minute. A machine from before this check can't say whether a job is running with no tab open: it is replaced
    only after this broker has had no tab for the person for 10 minutes (counted from the broker's start too)."""
    async def may_upgrade(endpoint) -> bool:
        if open_ws.get(uid, 0) > own_tabs:
            return False
        st = await machine_control(endpoint, {"status": True}, timeout=5)
        if "clients" not in st:
            idle_for = time.time() - max(last_tab.get(uid, 0.0), BROKER_STARTED)
            ok = "signed_in" in st and idle_for >= 600
        else:
            ok = st.get("clients") == 0 and int(st.get("quiet_s") or 0) >= 60
        log.info("machine for %s is on an older image: %s", uid[:8], "replacing it" if ok else "in use, keeping it")
        return ok
    return may_upgrade


_prewarming: dict[str, asyncio.Task] = {}


def resize_for(uid: str):
    """may_resize for machines.ensure(): grow this person's Chat-size machine to Code size now? Only when no reply is
    running on it (the machine says so: turns_running). An older machine that can't say: only when no tab is open and
    it has been quiet for a minute (today's rule for replacing a machine)."""
    async def ok(endpoint) -> bool:
        try:
            st = await machine_control(endpoint, {"status": True}, timeout=5)
        except Exception:
            return False
        if isinstance(st.get("turns_running"), int):
            return st["turns_running"] == 0
        return st.get("clients") == 0 and int(st.get("quiet_s") or 0) >= 60
    return ok


def prewarm(uid: str, size: str = "chat") -> None:
    """Start the person's machine NOW, while the page downloads and runs (seconds the WebSocket would otherwise wait).
    One start per person at a time; never fails the page."""
    if not WEB_CODE:
        return
    t = _prewarming.get(uid)
    if t and not t.done():
        return

    async def run():
        try:
            await machines.ensure(uid, lambda dev: web_credential(uid, dev), may_upgrade=upgrade_for(uid, 0),
                                  size=size)
        except Exception as e:
            log.info("prewarm for %s: %s", uid[:8], e)
        finally:
            _prewarming.pop(uid, None)
    _prewarming[uid] = asyncio.create_task(run())


_BUILD = {"id": ""}


def build_id() -> str:
    """Which web release this is: the built page's own fingerprint (it names every file by its content hash), so it
    changes with any change to the app and nothing else."""
    if not _BUILD["id"]:
        try:
            _BUILD["id"] = hashlib.sha256((WEB_DIR / "index.html").read_bytes()).hexdigest()[:16]
        except Exception:
            return ""
    return _BUILD["id"]


async def api_web_version(_):
    """The live release, for a page left open (an installed phone app resumed from the background, a tab open for
    days) to notice a newer one and reload itself (web-host.js). No account data."""
    return web.json_response({"build": build_id()}, headers={"Cache-Control": "no-store"})


async def app_page(request):
    u = current_user(request)
    if not u:
        # Back from OpenRouter (Connect OpenRouter) while signed out: keep its ?code=&state= through sign-in -- the
        # code lasts 10 minutes and the cloud keeps the rest (signin.js accepts exactly this shape).
        code, state = request.query.get("code", ""), request.query.get("state", "")
        safe = re.compile(r"^[A-Za-z0-9._~-]{1,512}$")
        nxt = request.path + (f"?code={code}&state={state}" if safe.match(code) and safe.match(state) else "")
        from urllib.parse import quote as _quote
        # A link to the app with campaign tags (e.g. ChatGPT's ?utm_source=chatgpt.com): keep them for the sign-in
        # page's first-visit note (signin.js) -- plain tags only, nothing else from the address.
        tag = re.compile(r"^[A-Za-z0-9._~ -]{1,120}$")
        utm = "".join(f"&{k}={_quote(request.query[k], safe='')}" for k in ("utm_source", "utm_medium", "utm_campaign")
                      if tag.match(request.query.get(k, "")))
        raise web.HTTPFound("/signin?next=" + _quote(nxt, safe="") + utm)
    # Chat runs on Kryex Cloud's chat service (broker/chat.py): opening it never starts a machine. Code needs one.
    if request.path.startswith("/code"):
        prewarm(u["uid"], "code")
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    # An opaque per-account tag (not the id or email) so web-host.js keeps its instant-start copy per account.
    tag = hmac.new(signer.key, f"kx-account:{u['uid']}".encode(), hashlib.sha256).hexdigest()[:16]
    html = html.replace("<head>", f'<head>\n<meta name="kx-account" content="{tag}">\n<meta name="kx-build" content="{build_id()}">'
                        + ("" if WEB_CODE else '\n<meta name="kx-code" content="off">'), 1)
    # The page's own CSP is in its <meta> (build_web.py); a header adds what a meta tag can't: no framing.
    resp = web.Response(text=html, content_type="text/html", headers={
        "Cache-Control": "no-store", "Content-Security-Policy": "frame-ancestors 'none'"})
    resp.enable_compression()
    return resp


async def static_file(request):
    rel = request.path.lstrip("/")
    base = STATIC_DIR if request.path.startswith("/static/") else WEB_DIR
    if request.path.startswith("/static/"):
        rel = rel[len("static/"):]
    target = (base / rel).resolve()
    if base.resolve() not in target.parents or not target.is_file():  # no ../ escapes
        raise web.HTTPNotFound()
    # The app's files carry ?v=<n> cache-busters (bumped upstream on every change): cache those for a week.
    # aiohttp serves the .br / .gz written by build_web.py when the browser accepts it.
    versioned = "v" in request.query
    return web.FileResponse(target, headers={"Cache-Control": "public, max-age=604800, immutable" if versioned
                                             else "public, max-age=300, stale-while-revalidate=86400"})


# ── accounts ─────────────────────────────────────────────────────────────────
def _guard(request) -> web.Response | None:
    if not same_origin(request):
        return json_error(403, "Forbidden.")
    return limited(f"ip:{client_ip(request)}:auth", 20, 600)


async def api_me(request):
    u = current_user(request)
    return web.json_response({"ok": True, "email": u["email"]}) if u else json_error(401, "Signed out.")


# ── GitHub, from the person's browser (kryex-cloud app/web_github.py) ─────
# Which repos a cloud machine may use is decided HERE, in the signed-in browser, never from inside the machine (it runs
# untrusted code). The broker signs each call to Kryex Cloud for this person and their machine with WEB_CLIENT_KEY,
# which no machine holds: /api/github/repos lists their repos; /api/github/grants reads / changes this machine's list.
def broker_headers(uid: str, device_id: str, method: str, path: str, body: bytes = b"") -> dict:
    """Signs a call to Kryex Cloud for this person and their machine (WEB_CLIENT_KEY: no machine holds it)."""
    ts = int(time.time())
    mac = hmac.new(WEB_CLIENT_KEY.encode(), (f"kryex-web-broker:{uid}:{device_id}:{ts}:{method}:{path}:"
                                              f"{hashlib.sha256(body).hexdigest()}").encode(), hashlib.sha256).hexdigest()
    return {"X-Kryex-Broker": f"{uid}:{device_id}:{ts}:{mac}"}


async def cloud_signed(uid: str, method: str, path: str, body: bytes = b"", timeout: float = 15) -> tuple[int, dict]:
    """A broker-signed call to Kryex Cloud that never starts the person's machine."""
    dev = await machines.device_id(uid)
    headers = broker_headers(uid, dev, method, path, body)
    if body:
        headers["Content-Type"] = "application/json"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.request(method, f"{KRYEX_CLOUD_URL}{path}", data=body or None, headers=headers) as r:
                try:
                    j = await r.json(content_type=None)
                except Exception:
                    j = {}
                return r.status, (j if isinstance(j, dict) else {})
    except Exception as e:
        log.warning("cloud call %s failed: %s", path, e)
        return 0, {}


async def _cloud_github(u: dict, method: str, path: str, body: bytes = b"") -> web.Response:
    # Kryex Cloud answers these (repos, grants): the machine's device id signs the call, nothing more. Never
    # machines.ensure(): it waits behind a machine that is starting or being upgraded (restoring files can take
    # minutes), and the page's 15 s polls piled up for half an hour, then 503 (2026-11-19).
    try:
        device_id = await machines.device_id(u["uid"])
    except Exception as e:
        log.warning("github: machine id unavailable for %s: %s", u["uid"][:8], e)
        return json_error(503, "GitHub isn't available right now. Try again in a moment.")
    headers = broker_headers(u["uid"], device_id, method, path, body)
    if body:
        headers["Content-Type"] = "application/json"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as s:
            async with s.request(method, f"{KRYEX_CLOUD_URL}{path}", data=body or None, headers=headers) as r:
                try:
                    j = await r.json(content_type=None)
                except Exception:
                    j = {}
                if r.status == 200:
                    return web.json_response({"ok": True, **(j if isinstance(j, dict) else {})})
                detail = (j or {}).get("detail") if isinstance(j, dict) else ""
                print(json.dumps({"severity": "WARNING", "message": f"github {method} {path} -> {r.status}",
                                  "kx_event": "gh_cloud_refused", "uid": u["uid"], "status": r.status,
                                  "detail": str(detail)[:300] if isinstance(detail, str) else ""}), flush=True)
                return json_error(r.status if r.status in (401, 403, 404, 409, 422, 429) else 502,
                                  detail if isinstance(detail, str) and detail else "GitHub isn't available right now.")
    except Exception as e:
        log.warning("github: cloud call failed: %s", e)
        return json_error(502, "Couldn't reach Kryex Cloud. Try again in a moment.")


# ── what happened in the browser (GitHub steps and their errors), for support ──
# One JSON log line per event in Cloud Logging (jsonPayload.kx_event): the person's id, an event name from a fixed list
# and a few short fields. Never repo contents, tokens or emails. Rate-limited per person.
EVENTS = {"gh_welcome", "gh_connect_click", "gh_connect_started", "gh_connect_done", "gh_connect_waiting_gave_up",
          "gh_install_started", "gh_install_done", "gh_install_waiting_gave_up", "gh_repos", "gh_clone_ok",
          "gh_clone_failed", "gh_error", "gh_back_to_chat", "gh_switch_account",
          # "Your cloud machine is asking to use / push to <repo>" answered (web-host.js checkRequests)
          "gh_request_answered",
          # the Code tab's first screen (web-host.js startChooser): a project without GitHub, or a repo
          "start_choice_shown", "gh_from_start", "project_new_click", "project_new_ok", "project_new_failed", "project_switch",
          # the Code tab while Code on the web is off (web-host.js codeMoved): seen, the download clicked, back to Chat
          "code_moved_shown", "code_moved_download", "code_moved_chat", "code_moved_work"}


async def api_events(request):
    u = current_user(request)
    if not u or not same_origin(request):
        return json_error(401, "Signed out.")
    if not limits.allow(f"user:{u['uid']}:events", 60, 60)[0]:
        return web.json_response({"ok": True})                 # over the limit: dropped quietly
    try:
        raw = await request.content.read(2049)
        j = json.loads(raw) if len(raw) <= 2048 else {}
    except Exception:
        j = {}
    ev = j.get("event") if isinstance(j, dict) else None
    if ev not in EVENTS:
        return json_error(400, "Unknown event.")
    detail = j.get("detail") if isinstance(j.get("detail"), dict) else {}
    def text(v, n):   # no control characters or newlines: a value can't forge a log line
        return re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", " ", str(v))[:n]
    clean = {text(k, 24): (v if isinstance(v, (bool, int, float)) else text(v, 300)) for k, v in list(detail.items())[:6]}
    print(json.dumps({"severity": "WARNING" if ev in ("gh_error", "gh_clone_failed") else "INFO",
                      "message": f"web event {ev}", "kx_event": ev, "uid": u["uid"], "detail": clean,
                      "mode": request.headers.get("Referer", "").rsplit("/", 1)[-1][:8]}), flush=True)
    return web.json_response({"ok": True})


# ── Allowed computers: which Kryex Code desktops may open this person's cloud machine (kryex-cloud web_desktop) ──
desktop_sockets: dict = {}                      # (uid, device) -> {ws: its relay task} on this broker
DROPPED = "This computer is no longer allowed to open your Kryex cloud machine."
dropped_ws = weakref.WeakSet()                  # connections being dropped (Remove / revoked)


_closing: set = set()


def drop_desktop(ws, task=None) -> None:
    """Close a desktop connection with 4403, in a task of its own (never cancelled with the handler's helpers). The
    relay sees the close and ends; the handler then leaves the close to this task instead of closing it again."""
    if ws in dropped_ws or ws.closed:
        return
    dropped_ws.add(ws)
    t = asyncio.create_task(ws.close(code=4403, message=DROPPED.encode()))
    _closing.add(t)
    t.add_done_callback(_closing.discard)


async def api_desktop_computers(request):
    u = current_user(request)                     # the browser's own session only: a desktop pass can't pair itself
    if not u:
        return json_error(401, "Signed out.")
    if (r := limited(f"user:{u['uid']}:pairs", 60, 60)) is not None:
        return r
    if request.method == "GET":
        st, j = await cloud_signed(u["uid"], "GET", "/web/desktop/b/pairs")
        return web.json_response(j if st == 200 else {"computers": []}, status=200 if st == 200 else 502)
    if not same_origin(request):
        return json_error(403, "Forbidden.")
    body = await read_json(request)
    if body is None or not isinstance(body.get("device_id"), str):
        return json_error(400, "Bad request.")
    raw = json.dumps({"device_id": body["device_id"], "allowed": body.get("allowed") is True}).encode()
    st, j = await cloud_signed(u["uid"], "POST", "/web/desktop/b/pairs", raw)
    if st != 200:
        return json_error(st if st in (400, 404) else 502, (j.get("detail") if isinstance(j.get("detail"), str) else "")
                          or "Couldn't change that computer. Try again.")
    if body.get("allowed") is not True:                # removed: drop its open connections here at once
        for ws, task in list(desktop_sockets.get((u["uid"], body["device_id"]), {}).items()):
            drop_desktop(ws, task)
    return web.json_response({"ok": True})


async def desktop_allowed(u: dict, event: str, ip: str = "") -> bool:
    st, j = await cloud_signed(u["uid"], "POST", "/web/desktop/b/check",
                               json.dumps({"device_id": u.get("device", ""), "event": event, "ip": ip}).encode())
    return st == 200 and j.get("allowed") is True


async def watch_desktop(ws, u: dict, task):
    """An open desktop connection is re-checked every DESKTOP_RECHECK_S: removed or revoked -> dropped."""
    while not ws.closed:
        await asyncio.sleep(DESKTOP_RECHECK_S)
        if not ws.closed and not await desktop_allowed(u, "check"):
            drop_desktop(ws, task)
            return


DESKTOP_RECHECK_S = 20
DESKTOP_SETUP_FIRST = (b"Open app.kryexlabs.com in your browser once to set up your Kryex cloud machine, "
                       b"then try again.")       # a WebSocket close reason: at most 123 bytes


DESKTOP_CODE_OFF = (b"Cloud sessions have ended. Your projects from them are kept: app.kryexlabs.com, Code tab.")


async def api_machine_wake(request):
    """The desktop opens a cloud session: start the person's machine now (the WebSocket follows)."""
    u = who(request)
    if not u:
        return json_error(401, "Signed out.")
    if u.get("via") != "desktop" and not same_origin(request):
        return json_error(403, "Forbidden.")
    if (r := limited(f"user:{u['uid']}:wake", 20, 60)) is not None:
        return r
    if not WEB_CODE:
        return json_error(410, CODE_OFF_TEXT)
    if u.get("via") == "desktop" and not await desktop_allowed(u, "check"):
        return json_error(403, "This computer isn't allowed to open your Kryex cloud machine.")
    prewarm(u["uid"], "code" if u.get("via") == "desktop" else "chat")
    return web.json_response({"ok": True})


# The cloud machines reach this broker from one address (the cluster's Cloud NAT, kryex-web-egress; set by
# scripts/release.py). A machine's own SANDBOX_TOKEN is accepted only from there: a token that left a machine is no
# use from anywhere else. Production with no list set refuses (never open by mistake); dev (no NAT) allows.
MACHINE_EGRESS_IPS = {x.strip() for x in os.environ.get("MACHINE_EGRESS_IPS", "").split(",") if x.strip()}


def from_machines(request) -> bool:
    if not MACHINE_EGRESS_IPS:
        return not PROD
    return client_ip(request) in MACHINE_EGRESS_IPS


async def api_machine_store_token(request):
    """A cloud machine asking for the key to its own folder in Cloud Storage (sandbox/kxstore.py, broker/store.py).
    Machines only: its own SANDBOX_TOKEN for the machine it names, never a browser (an Origin is refused)."""
    if request.headers.get("Origin"):
        return json_error(403, "Forbidden.")
    if not from_machines(request):
        log.warning("store-token refused: not from the machines' address (%s)", client_ip(request)[:45])
        return json_error(403, "Forbidden.")
    machine = request.headers.get("X-Kryex-Machine", "")[:40]
    auth = request.headers.get("Authorization", "")
    token = auth[7:] if auth.startswith("Bearer ") else ""
    if (r := limited(f"store-key:{machine}", 30, 300)) is not None or \
            (r := limited(f"ip:{client_ip(request)}:store-key", 120, 300)) is not None:
        return r
    if not hasattr(machines, "storage_key_for"):
        return json_error(404, "Not found.")
    try:
        key = await machines.storage_key_for(machine, token)
    except Exception as e:
        log.warning("storage key for %s failed: %s", machine[:12], e)
        return json_error(503, "Storage is unavailable right now.")
    if not key:
        return json_error(403, "Forbidden.")
    return web.json_response(key, headers={"Cache-Control": "no-store"})


async def api_machine_boot(request):
    """A machine starting up trades its one-time boot code for its secrets (gke.py boot_exchange): only from the
    machines' own address, never a browser, once per pod start. Logged either way."""
    if request.headers.get("Origin") or not from_machines(request):
        log.warning("machine boot refused: not from the machines' address (%s)", client_ip(request)[:45])
        return json_error(403, "Forbidden.")
    machine = request.headers.get("X-Kryex-Machine", "")[:40]
    auth = request.headers.get("Authorization", "")
    boot = auth[7:] if auth.startswith("Bearer ") else ""
    if (r := limited(f"boot:{machine}", 10, 300)) is not None or \
            (r := limited(f"ip:{client_ip(request)}:boot", 120, 300)) is not None:
        return r
    if not hasattr(machines, "boot_exchange"):
        return json_error(404, "Not found.")
    try:
        got = await machines.boot_exchange(machine, boot[:200], request.headers.get("X-Kryex-Boot-Gen", "")[:16])
    except Exception as e:
        log.warning("machine boot for %s failed: %s", machine[:12], e)
        return json_error(503, "Unavailable right now.")
    if not got:
        log.warning(json.dumps({"severity": "WARNING", "message": f"machine boot refused for {machine[:24]} "
                                "(wrong, used or expired code)", "kx_event": "machine_boot_refused"}))
        return json_error(403, "Forbidden.")
    log.info(json.dumps({"severity": "NOTICE", "message": f"machine {machine[:24]}: boot code traded",
                         "kx_event": "machine_boot"}))
    return web.json_response(got, headers={"Cache-Control": "no-store"})


async def api_machine(request):
    """{"updated_at": seconds} -- when the person's cloud machine was last replaced by a newer image (0 = never), so the
    page can say once that anything running then was stopped and their files are kept."""
    u = who(request)
    if not u:
        return json_error(401, "Signed out.")
    if not WEB_CODE:
        return web.json_response({"updated_at": 0})
    try:
        endpoint = await machines.ensure(u["uid"], lambda dev: web_credential(u["uid"], dev))
    except Exception:
        return web.json_response({"updated_at": 0})
    return web.json_response({"updated_at": getattr(endpoint, "updated_at", 0.0) or 0})


async def _desktop_gate(request, u: dict):
    """Kryex Code desktop (the repo picker for a new cloud session): only a computer the person allows may list their
    repos or allow one for their machine -- the same check the desktop's connection to the machine gets."""
    if u.get("via") != "desktop":
        return None
    if await desktop_allowed(u, "github", client_ip(request)):
        return None
    return json_error(403, "This computer can't open your Kryex cloud machine. Allow it at app.kryexlabs.com, "
                           "Settings, Allowed computers.")


async def api_github_repos(request):
    u = who(request)
    if not u:
        return json_error(401, "Signed out.")
    if (r := limited(f"user:{u['uid']}:gh", 60, 60)) is not None:
        return r
    if not WEB_CODE:
        return json_error(410, CODE_OFF_TEXT)
    if (r := await _desktop_gate(request, u)) is not None:
        return r
    return await _cloud_github(u, "GET", "/web/github/b/repos")


async def api_github_grants(request):
    u = who(request)
    if not u:
        return json_error(401, "Signed out.")
    if (r := limited(f"user:{u['uid']}:gh", 60, 60)) is not None:
        return r
    if not WEB_CODE:
        return json_error(410, CODE_OFF_TEXT)
    if (r := await _desktop_gate(request, u)) is not None:
        return r
    if request.method == "GET":
        return await _cloud_github(u, "GET", "/web/github/b/grants")
    if u.get("via") != "desktop" and not same_origin(request):
        return json_error(403, "Forbidden.")
    body = await read_json(request)
    if body is None:
        return json_error(400, "Bad request.")
    clean = {"repo": str(body.get("repo") or "")[:210], "allowed": bool(body.get("allowed", True)),
             "can_push": bool(body.get("can_push")), "allow_delete": bool(body.get("allow_delete"))}
    return await _cloud_github(u, "POST", "/web/github/b/grants", json.dumps(clean, separators=(",", ":")).encode())


STATE_RE = re.compile(r"^w_[A-Za-z0-9_-]{20,60}$")       # a web sign-in state from /auth/session/init?client=web
POLL_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{30,60}$")


async def api_auth_collect(request):
    """The browser started a Kryex sign-in (/auth/session/init?client=web&bind=1, on ITS network) and opened Kryex
    Cloud's own sign-in page in a popup (Turnstile, Google, GitHub, email). This collects the result server-side with
    the single-use collect key, so the session never passes through page script, verifies it with Supabase, signs the
    person's cloud machine in, and sets our cookie. Long-polls up to ~20 s; the page calls again while it waits."""
    if (r := _guard(request)) is not None:
        return r
    body = await read_json(request)
    state, key = str((body or {}).get("state", "")), str((body or {}).get("poll_key", ""))
    if not STATE_RE.match(state) or not POLL_KEY_RE.match(key):
        return json_error(400, "Start the sign-in again.")
    if (r := limited(f"ip:{client_ip(request)}:collect", 120, 600)) is not None:
        return r
    deadline = time.monotonic() + 20
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
        while time.monotonic() < deadline:
            try:
                async with s.get(f"{KRYEX_CLOUD_URL}/auth/oauth/poll", params={"state": state, "poll_key": key}) as r:
                    j = await r.json(content_type=None) if r.status == 200 else {}
            except Exception:
                j = {}
            if j.get("ok") and j.get("access_token"):
                break
            if j.get("final"):
                return json_error(401, str(j.get("error") or "The sign-in didn't complete."))
            await asyncio.sleep(1.5)
        else:
            return web.json_response({"ok": False, "pending": True})
        # Never trust handed-over tokens blindly: ask Supabase who they belong to.
        async with s.get(f"{SUPABASE_URL}/auth/v1/user", headers={
                "apikey": SUPABASE_ANON_KEY, "Authorization": f"Bearer {j['access_token']}"}) as r:
            user = await r.json(content_type=None) if r.status == 200 else None
    if not isinstance(user, dict) or not user.get("id"):
        return json_error(401, "That sign-in couldn't be verified. Please try again.")
    sb = {"access_token": j["access_token"], "refresh_token": j.get("refresh_token", ""),
          "expires_in": j.get("expires_in") or 3600, "token_type": "bearer",
          "user": {"id": user["id"], "email": user.get("email", "")}}
    if WEB_CODE and (not INSTANT_SIGNIN or DEV_SKIP_SIGNIN_TO_MACHINE):
        return await finish_signin(request, sb)
    # Instant: signed in now; the machine is started and signed in right after (start_setup), and the app's own
    # connection finishes that if it gets there first or lands on another broker instance (finish_setup).
    uid, email = str(user["id"]), str(user.get("email") or "")
    if WEB_CODE and str((body or {}).get("mode")) == "code":
        start_setup(uid, sb, presence_ip(request), "code")
    else:
        # Chat: no machine (broker/chat.py). The sign-in a machine would have made runs now on Kryex Cloud instead
        # (/v1/web/chat-signin): the account is created for a first-time person, and the same checks apply (the
        # browser's network, the free plan, SSO, signed-out and revoked devices, audit, welcome email). A refusal is
        # shown to the person like a machine's; without it Chat can't work, so the sign-in doesn't complete.
        refused = await chat_signin(uid, sb["access_token"], presence_ip(request))
        if refused is not None:
            return refused
    resp = web.json_response({"ok": True, "email": email, "setup": True})
    set_session_cookie(resp, new_session(uid, email))
    if not WEB_CODE:
        return resp                                  # the sealed sign-in below is only ever for a machine
    resp.set_cookie(setup_cookie.SETUP_COOKIE, setup_cookie.seal(signer_secret(), uid, sb),
                    max_age=setup_cookie.SETUP_TTL_S, path="/", httponly=True, secure=PROD, samesite="Lax")
    return resp


async def chat_signin(uid: str, access_token: str, browser_ip: str):
    """Kryex Cloud's sign-in for a Chat session (no machine). None when it went through, else the response to send."""
    try:
        dev = await machines.device_id(uid)
        await report_presence(uid, dev, browser_ip, force=True)
        path = "/v1/web/chat-signin"
        headers = {**broker_headers(uid, dev, "POST", path), "Authorization": f"Bearer {access_token}"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.post(f"{KRYEX_CLOUD_URL}{path}", headers=headers) as r:
                status = r.status
                try:
                    j = await r.json(content_type=None)
                except Exception:
                    j = {}
    except Exception as e:
        log.warning("chat sign-in for %s failed: %s", uid[:8], e)
        return json_error(503, "Kryex couldn't finish signing you in. Please try again in a moment.")
    if status == 200:
        return None
    detail = (j or {}).get("detail") if isinstance(j, dict) else None
    detail = detail if isinstance(detail, str) else (detail or {}).get("message") if isinstance(detail, dict) else None
    log.warning("chat sign-in for %s refused: %s %s", uid[:8], status, (detail or "")[:160])
    if status in (401, 403, 429):
        return json_error(status, detail or "This sign-in wasn't accepted.")
    return json_error(503, "Kryex couldn't finish signing you in. Please try again in a moment.")


async def api_dev_signin(request):
    """DEVELOPMENT ONLY (never registered in production): sign in as DEV_USER without Supabase, so the app can be
    tested on this computer with no real account or password."""
    if PROD or client_ip(request) not in ("127.0.0.1", "::1") or not same_origin(request):
        return json_error(403, "Forbidden.")
    uid = os.environ["DEV_USER"]
    if WEB_CODE:
        await machines.ensure(uid, lambda dev: web_credential(uid, dev))
    resp = web.json_response({"ok": True, "email": f"{uid}@dev.local"})
    set_session_cookie(resp, new_session(uid, f"{uid}@dev.local"))
    return resp


async def api_signout(request):
    if not same_origin(request):
        return json_error(403, "Forbidden.")
    resp = web.json_response({"ok": True})
    resp.del_cookie(SESSION_COOKIE, path="/")
    resp.del_cookie(setup_cookie.SETUP_COOKIE, path="/")     # a pending machine sign-in goes with the session
    return resp


# ── the live connection ──────────────────────────────────────────────────────
async def ws_relay(request: web.Request):
    u = who(request)
    if not (u and u.get("via") == "desktop") and not same_origin(request):
        return web.Response(status=403, text="forbidden")
    # The page's own id travels as a WebSocket subprotocol ("kx-page.<id>"), not in the URL, so it never lands in
    # access logs; the handshake echoes it back.
    offered = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",")]
    page_proto = next((p for p in offered if re.fullmatch(r"kx-page\.[A-Za-z0-9_-]{8,40}", p)), "")
    ws = web.WebSocketResponse(max_msg_size=MAX_FRAME, heartbeat=25, protocols=(page_proto,) if page_proto else ())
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
    if not WEB_CODE:
        # Desktops up to 0.2.45, and a page left open from before: both codes make them stop asking and show the reason.
        if u.get("via") == "desktop":
            await ws.close(code=4403, message=DESKTOP_CODE_OFF)
        else:
            await ws.close(code=4429, message=b"Code has moved to the Kryex Code desktop app. Reload this page to get it.")
        return ws
    # A desktop must be one the person allowed from their browser (checked now, audited, and every 20 s after).
    if u.get("via") == "desktop" and not await desktop_allowed(u, "connect", client_ip(request)):
        await ws.close(code=4403, message=b"This computer was removed from your Kryex cloud machine. "
                                          b"Allow it again at app.kryexlabs.com, Settings, Allowed computers.")
        return ws
    open_ws[uid] = open_ws.get(uid, 0) + 1
    try:
        try:
            # Chat gets a small machine, Code (and the desktop app, which opens either) the full one.
            want = "code" if (u.get("via") == "desktop" or request.query.get("mode") == "code") else "chat"
            endpoint = await machines.ensure(uid, lambda dev: web_credential(uid, dev), may_upgrade=upgrade_for(uid, 1),
                                             size=want, may_resize=resize_for(uid))
            if not DEV_SKIP_SIGNIN_TO_MACHINE:
                st = await machine_control(endpoint, {"status": True}, timeout=15)
                if not st.get("signed_in") or st.get("user_id") != uid:
                    res = await finish_setup(request, uid, endpoint)
                    if res is None:
                        if u.get("via") == "desktop":
                            # Only a browser sign-in can set a new cloud machine up (it brings the person's session).
                            # 4403: the desktop stops and shows this, instead of retrying forever (2026-11-19).
                            await ws.close(code=4403, message=DESKTOP_SETUP_FIRST)
                        else:
                            await ws.close(code=4401, message=b"sign in again")
                        return ws
                    if not res.get("ok"):
                        if res.get("retry"):
                            await ws.close(code=1013, message=b"starting")      # the app says "setting up" and retries
                        else:
                            why = res.get("detail") or "Your Kryex cloud machine couldn't sign in."
                            await ws.close(code=4401, message=why.encode("utf-8", "ignore")[:120])
                        return ws
                    st = await machine_control(endpoint, {"status": True}, timeout=15)
                    if not st.get("signed_in") or st.get("user_id") != uid:
                        await ws.close(code=1013, message=b"starting")
                        return ws
                if hasattr(machines, "note_store"):
                    # An older machine's own disk fully copied to Cloud Storage: its next start uses storage.
                    asyncio.create_task(machines.note_store(uid, st))
        except Exception as e:
            log.warning("machine unavailable for %s: %s", uid[:8], e)
            await ws.close(code=1013, message=b"starting")
            return ws
        desktop = u.get("via") == "desktop"
        relay_task = asyncio.create_task(relay(ws, endpoint, page_proto[len("kx-page."):] if page_proto else ""))
        watch = None
        if desktop:
            key = (uid, u.get("device", ""))
            desktop_sockets.setdefault(key, {})[ws] = relay_task
            watch = asyncio.create_task(watch_desktop(ws, u, relay_task))
        # The person is HERE -- in their browser or in Kryex Code desktop (signed in on that computer; its pass was
        # minted only from an accepted network): Kryex's free models work on the cloud machine either way, like the
        # web (2026-11-16: cloud sessions open inside the desktop app over this connection).
        presence = asyncio.create_task(keep_presence(uid, endpoint.device_id, presence_ip(request)))
        try:
            await relay_task
        finally:
            presence.cancel()
            if watch:
                watch.cancel()
            if desktop:
                desktop_sockets.get((uid, u.get("device", "")), {}).pop(ws, None)

    finally:
        open_ws[uid] = max(0, open_ws.get(uid, 1) - 1)
        last_tab[uid] = time.time()
        if not ws.closed and ws not in dropped_ws:      # a dropped desktop is being closed with 4403 already
            await ws.close()
    return ws


async def relay(ws: web.WebSocketResponse, endpoint, page: str = ""):
    """Frames both ways between the browser and the machine, until either side closes. `page`: the page's own id, so
    a page that reconnects gets its running answers back (sandbox/sandboxd.py orphans)."""
    headers = {"Authorization": f"Bearer {endpoint.token}"}
    if page:
        headers["X-Kryex-Page"] = page
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(f"{endpoint.ws_url}/ws", headers=headers,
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


def build_app() -> web.Application:
    app = web.Application(middlewares=[headers_mw], client_max_size=MAX_JSON)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/health", healthz)          # Cloud Run reserves /healthz at its front end
    app.router.add_get("/", root)
    app.router.add_get("/signin", signin_page)
    app.router.add_get("/robots.txt", robots_txt)
    app.router.add_get("/favicon.ico", favicon)
    app.router.add_get("/chat", app_page)
    app.router.add_get("/code", app_page)
    app.router.add_get("/ws", ws_relay)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/web/version", api_web_version)
    app.router.add_post("/api/auth/collect", api_auth_collect)
    app.router.add_post("/api/signout", api_signout)
    app.router.add_post("/api/events", api_events)
    app.router.add_get("/api/machine", api_machine)
    app.router.add_post("/api/machine/wake", api_machine_wake)
    app.router.add_post("/api/machine/store-token", api_machine_store_token)
    app.router.add_post("/api/machine/boot", api_machine_boot)
    app.router.add_get("/api/desktop/computers", api_desktop_computers)
    app.router.add_post("/api/desktop/computers", api_desktop_computers)
    app.router.add_get("/api/github/repos", api_github_repos)
    app.router.add_get("/api/github/grants", api_github_grants)
    chat_web.register(app, chat_web.Helpers(
        current_user=current_user, same_origin=same_origin, limited=limited, json_error=json_error, machines=machines,
        broker_headers=broker_headers, report_presence=report_presence, presence_ip=presence_ip,
        cloud_url=lambda: KRYEX_CLOUD_URL, cloud_signed=cloud_signed, store=user_store, store_source=lambda: user_store._source,
        machine_name=machine_name))
    app.router.add_post("/api/github/grants", api_github_grants)
    code_export.register(app, chat_web.Helpers(
        current_user=current_user, limited=limited, json_error=json_error, machine_name=machine_name, store=user_store,
        store_source=lambda: user_store._source, fold=chat_web.fold))
    if not PROD and os.environ.get("DEV_USER"):
        app.router.add_post("/api/dev-signin", api_dev_signin)
    app.router.add_get("/web-host.js", static_file)
    app.router.add_get("/web.css", static_file)
    for p in STATIC_PREFIXES + ("/static/",):
        app.router.add_get(p + "{tail:.+}", static_file)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    host = os.environ.get("HOST", "127.0.0.1" if not PROD else "0.0.0.0")
    if not PROD and host != "127.0.0.1":
        raise SystemExit("dev mode only listens on 127.0.0.1")
    web.run_app(build_app(), host=host, port=int(os.environ.get("PORT", "8787")))
