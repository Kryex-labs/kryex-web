"""A stand-in for Cloud Storage for local tests: one person's folder, served through the same calls code_export makes."""
import json, time, urllib.parse
NS = 1_000_000_000

def convo(title, repo, msgs):
    ev = [{"event": "state", "value": {"title": title, "repo_path": repo}}]
    ev += [{"event": "msg", "value": m} for m in msgs]
    return "\n".join(json.dumps(e) for e in ev).encode()

def person():
    now = int(time.time())
    f = {
        "workspace/my_projects/yoga-booking/index.html": b"<h1>Sunrise Yoga</h1>",
        "workspace/my_projects/yoga-booking/src/app.js": b"console.log('hi')\n" * 400,
        "workspace/my_projects/yoga-booking/.git/HEAD": b"ref: refs/heads/main\n",
        "workspace/my_projects/yoga-booking/run.sh": b"#!/bin/sh\necho ok\n",
        "workspace/acme/shop/README.md": b"# Shop\n",
        "workspace/acme/shop/data.bin": bytes(range(256)) * 4096 * 3,          # 3 MB: streamed, not fetched ahead
        "workspace/loose.txt": b"loose",
        "uploads/2026-11-21/brief.pdf": b"%PDF-1.4 x",
        "roaming/Kryex/sandboxes/conv_1/out.csv": b"a,b\n1,2\n",
        "roaming/Kryex/worktrees/shop/s1/fix.txt": b"fix",
        "roaming/Kryex/models.json": b'{"secret":"never"}',
        "home/.config/token": b"never",
        "roaming/Kryex/code_sessions/conv_code_1.jsonl": convo("Booking page", "/data/workspace/my_projects/yoga-booking", [
            {"role": "user", "_id": "1", "content": [{"type": "text", "text": "Build a booking page"}]},
            {"role": "assistant", "_id": "2", "content": [{"type": "text", "text": "On it."}, {"type": "tool_use", "name": "run_command", "input": {"command": "npm init -y"}}]},
            {"role": "user", "_id": "3", "content": [{"type": "tool_result", "content": "SECRET-RESULT"}]},
            {"role": "assistant", "_id": "4", "content": [{"type": "text", "text": "Done: it books classes."}]}]),
        "roaming/Kryex/code_sessions/conv_code_2.jsonl": convo("Booking page", "/data/workspace/acme/shop", [
            {"role": "user", "_id": "1", "content": [{"type": "text", "text": "Fix the cart"}]}]),
        "roaming/Kryex/code_sessions/conv_code_1.notes.md": b"internal",
    }
    man = {k: [len(v), (now - 86400) * NS, 0o755 if k.endswith(".sh") else 0o644] for k, v in f.items()}
    man["workspace/my_projects/../../../evil.txt"] = [4, now * NS, 0o644]          # a hostile manifest
    man["workspace/my_projects/yoga-booking/..\\..\\evil.txt"] = [4, now * NS, 0o644]
    man["workspace/acme/shop/gone.txt"] = [4, now * NS, 0o644]                      # listed, no longer in storage
    f["_manifest.json"] = json.dumps({"v": 1, "saved_at": now - 86400, "files": man}).encode()
    return f

def install(A, folders):
    """Point the broker's storage at `folders` ({uid: {rel: bytes}}). Returns the list of names asked for."""
    import code_export as X
    asked = []
    A.user_store.BUCKET = "test-bucket"
    async def creds(): return None
    A.user_store._source_creds = creds
    by = {A.user_store.prefix(A.machine_name(u)): v for u, v in folders.items()}

    class Resp:
        def __init__(self, code, data=b""): self.status_code, self.data = code, data
        def iter_content(self, n):
            for i in range(0, len(self.data), n): yield self.data[i:i + n]
        def close(self): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class Sess:
        def mount(self, *a): pass
        def get(self, url, **k):
            name = urllib.parse.unquote(url.split("/o/", 1)[1]); asked.append(name)
            for p, files in by.items():
                if name.startswith(p):
                    d = files.get(name[len(p):])
                    if isinstance(d, Exception): raise d
                    return Resp(404) if d is None else Resp(200, d)
            return Resp(404)
    orig = X.Reader.__init__
    def init(self, h, uid):
        orig(self, h, uid); self.s = Sess()
    X.Reader.__init__ = init
    X.Reader._headers = lambda self: {}
    return asked
