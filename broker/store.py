"""Each person's files in Cloud Storage (sandbox/kxstore.py is the machine's half).

One bucket (USER_DATA_BUCKET: versioned, private, uniform access, Singapore), one folder per person's machine:
"m/<machine name>/" (the name is a one-way hash of the user id, never the id or an email).

  storage_key(machine)  a short-lived Google access token that only opens that folder: a "downscoped" credential
                        (Credential Access Boundary) cut from this broker's own service account. The rule allows
                        object reads/writes/deletes whose name starts with the folder, and listing only with that
                        folder as the prefix. The broker's account is the only one with access to the bucket at all.
  delete_folder(machine) the person deleted their cloud machine: every object AND every kept old version goes.

Off (None / no-op) until USER_DATA_BUCKET is set, so a broker without it keeps today's per-person disks.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import urllib.parse

import google.auth
import google.auth.transport.requests
from google.auth import downscoped

log = logging.getLogger("broker.store")

BUCKET = os.environ.get("USER_DATA_BUCKET", "")
MACHINE_RE = re.compile(r"^kxm-[0-9a-f]{20}$")
_source = None
_source_lock = asyncio.Lock()


def enabled() -> bool:
    return bool(BUCKET)


def prefix(machine: str) -> str:
    if not MACHINE_RE.fullmatch(machine or ""):
        raise ValueError("bad machine name")
    return f"m/{machine}/"


def _boundary(machine: str) -> downscoped.CredentialAccessBoundary:
    p = prefix(machine)
    expr = (f"resource.name.startsWith('projects/_/buckets/{BUCKET}/objects/{p}') || "
            f"api.getAttribute('storage.googleapis.com/objectListPrefix', '').startsWith('{p}')")
    rule = downscoped.AccessBoundaryRule(
        available_resource=f"//storage.googleapis.com/projects/_/buckets/{BUCKET}",
        available_permissions=["inRole:roles/storage.objectAdmin"],
        availability_condition=downscoped.AvailabilityCondition(expression=expr, title="one person's folder"))
    return downscoped.CredentialAccessBoundary(rules=[rule])


async def _source_creds():
    global _source
    async with _source_lock:
        if _source is None:
            _source, _ = await asyncio.to_thread(google.auth.default,
                                                 scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return _source


SOURCE_MIN_LEFT_S = 900          # refresh the broker's own credential when it has less than this left


def _utc_ts(dt) -> float:
    """google-auth keeps expiry as a NAIVE datetime in UTC: never read it as local time."""
    import calendar
    return float(calendar.timegm(dt.utctimetuple())) if dt else 0.0


async def storage_key(machine: str) -> dict:
    """{"token", "expires_in"} for that machine's folder only.

    A downscoped key lives only as long as the broker's own credential it is cut from. Cut from one with a few minutes
    left, every key handed out was already "about to expire", so each machine asked again on every file: 962 refused
    requests in ten minutes on 2026-11-17, saves failing meanwhile. So the broker's credential is refreshed first
    whenever it has under SOURCE_MIN_LEFT_S left, and every key comes out with close to an hour."""
    src = await _source_creds()
    async with _source_lock:
        if not src.valid or _utc_ts(getattr(src, "expiry", None)) - time.time() < SOURCE_MIN_LEFT_S:
            await asyncio.to_thread(src.refresh, google.auth.transport.requests.Request())
    creds = downscoped.Credentials(source_credentials=src, credential_access_boundary=_boundary(machine))
    await asyncio.to_thread(creds.refresh, google.auth.transport.requests.Request())
    exp = _utc_ts(creds.expiry) or time.time() + 3000
    return {"token": creds.token, "expires_in": max(60, int(exp - time.time()))}


async def delete_folder(machine: str) -> int:
    """Remove every object and kept version under the machine's folder (the person deleted their machine)."""
    if not enabled():
        return 0
    import requests

    src = await _source_creds()
    p = prefix(machine)

    def run() -> int:
        if not src.valid:
            src.refresh(google.auth.transport.requests.Request())
        h = {"Authorization": f"Bearer {src.token}"}
        gone, page = 0, ""
        while True:
            q = {"prefix": p, "versions": "true", "fields": "items(name,generation),nextPageToken"}
            if page:
                q["pageToken"] = page
            r = requests.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o", params=q, headers=h, timeout=30)
            r.raise_for_status()
            j = r.json()
            for it in j.get("items") or []:
                name = urllib.parse.quote(it["name"], safe="")
                d = requests.delete(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{name}",
                                    params={"generation": it["generation"]}, headers=h, timeout=30)
                if d.status_code in (200, 204, 404):
                    gone += 1
            page = j.get("nextPageToken") or ""
            if not page:
                return gone

    try:
        return await asyncio.to_thread(run)
    except Exception as e:
        log.warning("could not delete the storage folder of %s: %s", machine[:12], e)
        return 0
