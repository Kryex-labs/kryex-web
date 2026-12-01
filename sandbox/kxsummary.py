"""The cloud machine's session list, reported to Kryex Cloud so the Kryex Code desktop app can list the person's cloud
sessions without waking this machine (kryex-cloud app/web_desktop.py: POST /web/sessions/summary).

Only a summary per session: id, title, Chat/Code, repo (owner/name), updated_at, pinned. Never content. Sent with this
machine's own credential (the one git uses, sandbox/kxgit.py), which Kryex Cloud accepts only from the web machines'
network for a verified machine. Reported when something changed (the agent or a tab was active since the last
report), at most once a minute, and once shortly after start.
"""
import asyncio
import base64
import json
import os
import time
import urllib.request

import kxgit

DATA_DIR = os.environ.get("DATA_DIR", "/data")
REPOS = os.path.join(DATA_DIR, "workspace")
CLOUD = os.environ.get("KRYEX_CLOUD_URL", "").rstrip("/")
EVERY_S = 60


def summarize(sessions: list) -> list:
    out = []
    for s in sessions or []:
        if not isinstance(s, dict) or not s.get("id"):
            continue
        repo_path = str(s.get("group_repo_path") or s.get("repo_path") or "")
        code = repo_path == REPOS or repo_path.startswith(REPOS + "/")
        parts = repo_path[len(REPOS) + 1:].split("/") if repo_path.startswith(REPOS + "/") else []
        out.append({
            "id": str(s["id"]),
            "title": str(s.get("title") or ""),
            "kind": "code" if code else "chat",
            "repo": "/".join(parts[:2]) if len(parts) >= 2 else "",
            "updated_at": float(s.get("timestamp") or 0),
            "pinned": bool(s.get("pinned")),          # the desktop's Kryex Cloud section lists pinned first
        })
    return out


def _post(payload: dict) -> int:
    auth = kxgit._basic()
    if not CLOUD or not auth:
        return 0
    req = urllib.request.Request(f"{CLOUD}/web/sessions/summary", method="POST", data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": "Basic "
                                          + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


async def loop(backend, call, log):
    """call(path, body) -> the backend's answer. Runs for the machine's life."""
    last_sent, last_seen_activity = 0.0, -1.0
    await asyncio.sleep(20)
    while True:
        try:
            changed = backend.last_activity != last_seen_activity
            if backend.ready and changed and time.time() - last_sent >= EVERY_S:
                last_seen_activity = backend.last_activity
                ans = await call("/code/sessions/list", {"limit": 200, "offset": 0})
                body = (ans or {}).get("body") or {}
                if (ans or {}).get("status") == 200 and isinstance(body.get("sessions"), list):
                    status = await asyncio.to_thread(_post, {"sessions": summarize(body["sessions"])})
                    last_sent = time.time()
                    if status not in (200, 404):
                        log(f"session summary not stored ({status})")
        except Exception as e:
            log(f"session summary failed: {type(e).__name__}")
        await asyncio.sleep(EVERY_S / 2)
