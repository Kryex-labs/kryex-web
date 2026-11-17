"""Instant sign-in: the person is signed in the moment Supabase confirms who they are; their cloud machine is set up
right after (started, then signed in as them), while the app is already open.

That last step (the machine signing in as its owner, sandbox/adopt.py) needs the person's Supabase session. It is done
right away in the background by the broker instance that handled the sign-in, and -- because the app's connection may
reach a different broker instance -- it can also be finished by whichever instance the connection lands on. For that,
the session rides in one short-lived cookie: AES-256-GCM encrypted with a key derived from SESSION_SECRET (so neither
the browser nor anyone else can read or alter it), HttpOnly (no page script sees it), bound to the user id it was
issued for, and expired after SETUP_TTL_S. It is only ever used to sign that same person's own machine in.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SETUP_COOKIE = "kx_setup"
SETUP_TTL_S = 900
_AAD = b"kryex-web-setup-v1"


def _key(secret: str) -> bytes:
    return hashlib.sha256(b"kryex-web-setup:" + (secret or "").encode()).digest()


def seal(secret: str, uid: str, sb: dict, now: float | None = None) -> str:
    """The cookie value for this person's pending machine sign-in."""
    body = {"u": uid, "e": int((now or time.time()) + SETUP_TTL_S),
            "s": {"access_token": sb.get("access_token", ""), "refresh_token": sb.get("refresh_token", ""),
                  "expires_in": sb.get("expires_in") or 3600, "token_type": "bearer",
                  "user": {"id": (sb.get("user") or {}).get("id", ""), "email": (sb.get("user") or {}).get("email", "")}}}
    nonce = os.urandom(12)
    ct = AESGCM(_key(secret)).encrypt(nonce, json.dumps(body, separators=(",", ":")).encode(), _AAD)
    return base64.urlsafe_b64encode(nonce + ct).decode().rstrip("=")


def open_(secret: str, value: str, uid: str, now: float | None = None) -> dict | None:
    """The Supabase session sealed for THIS user id, if the cookie is genuine and not expired; otherwise None."""
    if not value or not uid:
        return None
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        body = json.loads(AESGCM(_key(secret)).decrypt(raw[:12], raw[12:], _AAD))
    except Exception:
        return None
    if body.get("u") != uid or int(body.get("e") or 0) < (now or time.time()):
        return None
    sb = body.get("s") or {}
    if (sb.get("user") or {}).get("id") != uid or not sb.get("access_token"):
        return None
    return sb
