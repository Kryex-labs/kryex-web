"""Broker security helpers: signed session cookies, rate limits, response headers, client IP.

Everything here is about the public edge (docs/SECURITY.md). Nothing in it trusts the client:
  * the session cookie is HMAC-signed and expires; a tampered or expired cookie is simply "signed out";
  * the client IP is taken from Google's front end (the LAST hop it appended), never from a header a client can
    set first -- a spoofed X-Forwarded-For only adds entries BEFORE Google's;
  * rate limits key on the signed-in person AND the IP, so neither a new account nor a new IP resets both.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import time
from collections import defaultdict, deque

SESSION_COOKIE = "kx_web"
SESSION_DAYS = 30


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Signer:
    def __init__(self, secret: str):
        if len(secret) < 32:
            raise ValueError("SESSION_SECRET must be at least 32 characters")
        self.key = hashlib.sha256(secret.encode()).digest()

    def sign(self, payload: dict) -> str:
        body = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
        mac = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{mac}"

    def verify(self, token: str | None) -> dict | None:
        if not token or token.count(".") != 1 or len(token) > 4096:
            return None
        body, mac = token.split(".")
        want = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, want):
            return None
        try:
            payload = json.loads(_unb64(body))
        except Exception:
            return None
        if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
            return None
        return payload


def new_session(user_id: str, email: str) -> dict:
    now = int(time.time())
    return {"uid": user_id, "email": email, "iat": now, "exp": now + SESSION_DAYS * 86400,
            "sid": _b64(os.urandom(12))}


# Our own infrastructure in X-Forwarded-For: the external load balancer in front of app.kryexlabs.com (shared with
# auth.kryexlabs.com) and Google's front-end ranges. TRUSTED_PROXIES (comma-separated IPs/CIDRs) replaces the list.
_TRUSTED = []
for _t in (os.environ.get("TRUSTED_PROXIES") or "34.107.225.42,35.191.0.0/16,130.211.0.0/22").split(","):
    try:
        _TRUSTED.append(ipaddress.ip_network(_t.strip(), strict=False))
    except ValueError:
        pass


def _is_proxy(ip) -> bool:
    return any(ip in n for n in _TRUSTED)


def client_ip(request) -> str:
    """The real client IP. Each Google proxy in front of us (Cloud Run's front end; the load balancer when the request
    comes through app.kryexlabs.com) APPENDS to X-Forwarded-For, so the client is the right-most entry that is not our
    own infrastructure. Entries further left are whatever the client sent and are never reached -- that's how a forged
    X-Forwarded-For can't choose the IP our rate limits and Kryex Cloud's network rules see (the presence report).
    Works the same with or without the load balancer. TRUSTED_PROXY_HOPS=0 (local dev) = the socket peer."""
    hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "0") or 0)
    if hops > 0:
        # Every header line (a proxy may append a second line instead of joining with a comma), in order.
        lines = request.headers.getall("X-Forwarded-For", [])
        parts = [p.strip() for v in lines for p in v.split(",") if p.strip()]
        for p in reversed(parts):
            try:
                ip = ipaddress.ip_address(p)
            except ValueError:
                return "unknown"            # garbage where our own proxies write: trust nothing further left
            if not _is_proxy(ip):
                return str(ip)
        return "unknown"
    peer = request.transport.get_extra_info("peername") if request.transport else None
    return peer[0] if peer else "unknown"


class RateLimiter:
    """Sliding-window counters, per key. In-memory per instance: a speed bump against floods, with Cloud Armor
    at the load balancer as the shared limit in production."""

    def __init__(self):
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_s: int) -> tuple[bool, int]:
        now = time.time()
        q = self.hits[key]
        while q and q[0] <= now - window_s:
            q.popleft()
        if len(q) >= limit:
            return False, int(q[0] + window_s - now) + 1
        q.append(now)
        if len(self.hits) > 50000:                       # bounded memory under a flood of distinct keys
            for k in list(self.hits)[:25000]:
                self.hits.pop(k, None)
        return True, 0


def security_headers(prod: bool) -> dict:
    h = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "X-Frame-Options": "DENY",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        # microphone=(self): the mic in Chat and Code (dictation, 2026-11-26) -- this site's own pages only, never a
        # frame from anywhere else. With microphone=() every browser refused it before even asking the person.
        "Permissions-Policy": "camera=(), microphone=(self), geolocation=(), payment=(), usb=()",
    }
    if prod:
        h["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return h
