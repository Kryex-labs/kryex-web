"""Sign this cloud machine in as its owner — the same thing Kryex Code desktop does after a sign-in.

Run by sandboxd (never by a client), with the backend stopped, reading one JSON object on stdin:
  {"session": <Supabase session: access_token, refresh_token, expires_in, user{id,email}>,
   "owner": "<the user id the broker signed in>", "data_key": "<base64>"}

It exchanges the Supabase session for a Kryex licence (/license/exchange, as this machine's device, with the web
client credential in KRYEX_APP_VERSION) and stores both with the backend's own code (kryex_account), encrypted with
the machine's data key. Refuses a session whose user is not the machine's owner.
Prints one JSON line: {"ok": true, "tier": ...} or {"ok": false, "kind": ..., "detail": ...}.
"""
import json
import os
import sys

BACKEND_DIR = os.environ.get("BACKEND_DIR", "/app/backend")
sys.path.insert(0, BACKEND_DIR)
os.chdir(BACKEND_DIR)


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    try:
        req = json.loads(sys.stdin.readline())
        sb, owner, key = req["session"], req["owner"], req["data_key"]
    except Exception:
        out({"ok": False, "kind": "bad_request", "detail": "malformed adoption request"})
        return 2
    user = sb.get("user") or {}
    if not owner or user.get("id") != owner:
        out({"ok": False, "kind": "wrong_owner", "detail": "session does not belong to this machine's owner"})
        return 3
    import kryex_secrets
    if not kryex_secrets.set_local_key(key, "kryex-web"):
        out({"ok": False, "kind": "no_key", "detail": "data key missing"})
        return 4
    import kryex_account as ka
    lic, kind, detail = ka._exchange_license_ex(sb["access_token"])
    if not lic:
        out({"ok": False, "kind": kind, "detail": detail[:300]})
        return 5
    ka._store_session(sb, lic)
    out({"ok": True, "tier": lic.get("tier", "")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
