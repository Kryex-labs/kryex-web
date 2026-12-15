"""Chat without a machine, the broker's half (broker/chat.py and the machine rules in app.py) -- test [CH].

    python broker/test_chat.py

  CH1 signed out -> 401; a POST from another origin -> 403; a path that isn't on the list -> 404 (import, admin, ..)
  CH2 a JSON call reaches Kryex Cloud's /v1/chat/<path>, signed for the person (WEB_CLIENT_KEY over method, path, body,
      the machine's device id -- the browser never sends one); the answer comes back as it was
  CH3 a reply (server-sent events) passes through piece by piece as it comes
  CH4 the browser's address is reported first (the free plan's network rules judge it)
  CH5 sizes: an ordinary call over 1 MB -> 413; a message with images up to 40 MB passes; a file up to 15 MB passes
  CH6 a download keeps its file name; the query string is passed on
  CH7 the Chat page never starts a machine; Code does; signing in for Chat starts none (Code's does)
  CH8 earlier chats: a machine's event log folds into its messages (msg, display_msg, replace, state; no duplicates);
      only chats are brought over (not Code sessions), only ones not already there, newest first; once an hour
  CH9 the cloud unreachable -> a plain 502, no stack
"""
import asyncio, hashlib, hmac, json, os, sys
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
os.environ["WEB_CLIENT_KEY"] = "test-web-client-key"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import app as A
import chat as C

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:400]}")


async def main():
    # ── a stand-in Kryex Cloud: records what reached it ─────────────────────────────────────────────────────────────
    seen = []

    async def cloud(request):
        body = await request.read()
        seen.append({"method": request.method, "path": request.path, "qs": request.query_string, "body": body,
                     "sig": request.headers.get("X-Kryex-Broker", ""), "ctype": request.headers.get("Content-Type", "")})
        if request.path == "/v1/chat/rpc/code/chat":
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            for ev in ({"type": "session"}, {"type": "text_chunk", "text": "Hel"}, {"type": "text_chunk", "text": "lo"}, {"type": "done"}):
                await resp.write(("data: " + json.dumps(ev) + "\n\n").encode())
                await asyncio.sleep(0.02)
            return resp
        if request.path.startswith("/v1/chat/raw/"):
            return web.Response(body=b"print(1)\n", headers={"Content-Type": "text/plain", "Content-Disposition": 'attachment; filename="a.py"'})
        if request.path == "/v1/chat/rpc/code/sessions/load":
            return web.json_response({"error": "Conversation not found"}, status=404)
        return web.json_response({"ok": True, "path": request.path, "len": len(body)})
    capp = web.Application(client_max_size=64 * 1024 * 1024)
    capp.router.add_route("*", "/{tail:.*}", cloud)
    csrv = TestServer(capp)
    await csrv.start_server()
    A.KRYEX_CLOUD_URL = str(csrv.make_url("")).rstrip("/")

    who = {"u": {"uid": "11111111-1111-1111-1111-111111111111", "email": "a@example.com"}}
    A.current_user = lambda req: who["u"]
    same = {"v": True}
    A.same_origin = lambda req: same["v"]
    presence = []

    async def fake_presence(uid, dev, ip, force=False):
        presence.append((uid, dev, ip)); return True
    A.report_presence = fake_presence
    A.presence_ip = lambda req: "203.0.113.9"

    class M:
        ensured = []
        async def device_id(self, uid): return "kxdev-test"
        async def ensure(self, uid, *a, **k): M.ensured.append((uid, k.get("size"))); raise RuntimeError("no machines in this test")
    A.machines = M()
    prewarmed = []
    A.prewarm = lambda uid, size="chat": prewarmed.append((uid, size))
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()
    try:
        print("[CH1] who and what")
        who["u"] = None
        r1 = await c.post("/api/chat/rpc/code/sessions/list", json={})
        who["u"] = {"uid": "11111111-1111-1111-1111-111111111111", "email": "a@example.com"}
        same["v"] = False
        r2 = await c.post("/api/chat/rpc/code/sessions/list", json={})
        same["v"] = True
        bad = [(await c.post(p, json={})).status for p in ("/api/chat/import", "/api/chat/admin/users", "/api/chat/rpc/../../v1/x",
                                                         "/api/chat/rpc/code/chat/../../x", "/api/chat/keys/notauuid")]
        check("CH1 signed out 401, other origin 403, paths off the list 404", r1.status == 401 and r2.status == 403
              and all(b == 404 for b in bad) and not seen, (r1.status, r2.status, bad, len(seen)))

        print("[CH2] a JSON call, signed")
        body = json.dumps({"limit": 30, "offset": 0}).encode()
        r = await c.post("/api/chat/rpc/code/sessions/list", data=body, headers={"Content-Type": "application/json"})
        j = await r.json()
        s = seen[-1]
        uid, dev, ts, mac = s["sig"].split(":")
        want = hmac.new(b"test-web-client-key", (f"kryex-web-broker:{uid}:{dev}:{ts}:POST:/v1/chat/rpc/code/sessions/list:"
                                                 f"{hashlib.sha256(body).hexdigest()}").encode(), hashlib.sha256).hexdigest()
        check("CH2 reaches /v1/chat/<path>, signed for the person and their machine's device id; the body unchanged",
              r.status == 200 and j["path"] == "/v1/chat/rpc/code/sessions/list" and s["body"] == body
              and uid == "11111111-1111-1111-1111-111111111111" and dev == "kxdev-test" and mac == want, (s["sig"], j))
        r = await c.post("/api/chat/rpc/code/sessions/load", json={"conv_id": "cx"})
        check("CH2 the cloud's status and answer come back as they were", r.status == 404 and (await r.json())["error"] == "Conversation not found")
        r = await c.get("/api/chat/bootstrap")
        check("CH2 a GET (the startup answers) is signed over its own method and path", r.status == 200 and seen[-1]["method"] == "GET"
              and seen[-1]["path"] == "/v1/chat/bootstrap" and seen[-1]["body"] == b"")

        print("[CH3] a reply streams")
        r = await c.post("/api/chat/rpc/code/chat", json={"task": "hi", "conv_id": "c1"})
        pieces = []
        async for chunk in r.content.iter_any():
            pieces.append(chunk)
        text = b"".join(pieces).decode()
        check("CH3 server-sent events pass through as they come", r.headers.get("Content-Type", "").startswith("text/event-stream")
              and text.count("data: ") == 4 and '"Hel"' in text and len(pieces) >= 2, (r.headers.get("Content-Type"), len(pieces)))

        print("[CH4] presence")
        check("CH4 the browser's address is reported for the person", presence and presence[-1] == ("11111111-1111-1111-1111-111111111111", "kxdev-test", "203.0.113.9"))

        print("[CH5] sizes")
        big = json.dumps({"limit": "x" * (1024 * 1024 + 10)})
        r_big = await c.post("/api/chat/rpc/code/sessions/list", data=big, headers={"Content-Type": "application/json"})
        turn = json.dumps({"task": "look", "conv_id": "c1", "images": [{"data": "data:image/png;base64," + "A" * (12 * 1024 * 1024)}]})
        r_turn = await c.post("/api/chat/rpc/code/chat", data=turn, headers={"Content-Type": "application/json"})
        async for _ in r_turn.content.iter_any():
            pass
        up = json.dumps({"name": "a.txt", "mime": "text/plain", "data": "A" * (11 * 1024 * 1024)})
        r_up = await c.post("/api/chat/files/c1", data=up, headers={"Content-Type": "application/json"})
        check("CH5 an ordinary call over 1 MB 413; a message with a 12 MB image passes; an 11 MB upload passes",
              r_big.status == 413 and r_turn.status == 200 and r_up.status == 200 and (await r_up.json())["len"] == len(up), (r_big.status, r_turn.status, r_up.status))

        print("[CH6] a download")
        r = await c.get("/api/chat/raw/c1", params={"path": "src/a.py"})
        check("CH6 the file name is kept; the query string reaches the cloud", r.status == 200 and await r.read() == b"print(1)\n"
              and "a.py" in r.headers.get("Content-Disposition", "")
              and __import__("urllib.parse").parse.parse_qs(seen[-1]["qs"]).get("path") == ["src/a.py"], (seen[-1]["qs"], r.headers.get("Content-Disposition")))

        print("[CH7] machines")
        prewarmed.clear()
        await c.get("/chat")
        chat_pre = list(prewarmed)
        await c.get("/code")
        check("CH7 opening Chat starts no machine; opening Code does", chat_pre == [] and prewarmed == [("11111111-1111-1111-1111-111111111111", "code")], (chat_pre, prewarmed))
        check("CH7 nothing in Chat asked for a machine", M.ensured == [], M.ensured)
        started = []
        A.start_setup = lambda uid, sb, ip, size="chat": started.append(size)

        class FakeResp:
            def __init__(self, status, data): self.status, self._d = status, data
            async def json(self, content_type=None): return self._d
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class FakeSession:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, url, **k):
                if "/auth/v1/user" in url: return FakeResp(200, {"id": "22222222-2222-2222-2222-222222222222", "email": "b@example.com"})
                return FakeResp(200, {"ok": True, "access_token": "at", "refresh_token": "rt"})
            def post(self, url, **k): return self.get(url)
        real_session = A.aiohttp.ClientSession
        A.aiohttp.ClientSession = FakeSession
        A.INSTANT_SIGNIN = True
        try:
            who["u"] = None
            rc = await c.post("/api/auth/collect", json={"state": "w_" + "s" * 30, "poll_key": "k" * 32, "mode": "chat"})
            rk = await c.post("/api/auth/collect", json={"state": "w_" + "t" * 30, "poll_key": "k" * 32, "mode": "code"})
        finally:
            A.aiohttp.ClientSession = real_session
            who["u"] = {"uid": "11111111-1111-1111-1111-111111111111", "email": "a@example.com"}
        check("CH7 signing in for Chat starts no machine; for Code it does", rc.status == 200 and rk.status == 200 and started == ["code"],
              (rc.status, await rc.text(), rk.status, started))

        print("[CH8] earlier chats")
        events = [
            {"event": "state", "value": {"title": "Budget help", "repo_path": "/data/roaming/Kryex/kryex_local_session", "model_id": "kryex-qwen"}},
            {"event": "msg", "value": {"role": "user", "_id": "u1", "content": [{"type": "text", "text": "plan my budget"}]}},
            {"event": "msg", "value": {"role": "assistant", "_id": "a1", "content": [{"type": "text", "text": "Sure."}]}},
            {"event": "messages_replace", "value": [{"role": "user", "_id": "u1", "content": [{"type": "text", "text": "plan my budget"}]},
                                                    {"role": "user", "content": [{"type": "text", "text": "[COMPRESSED MEMORY] ..."}], "_compressed_marker": True}]},
            {"event": "display_msg", "value": {"role": "assistant", "_display_only": True, "_display_kind": "error", "content": [{"type": "text", "text": "x"}]}},
        ]
        log = ("\n".join(json.dumps(e) for e in events) + "\nnot json").encode()
        f = C.fold(log)
        check("CH8 an event log folds into what the person saw (no duplicates), its title, place and model",
              f["title"] == "Budget help" and f["model_id"] == "kryex-qwen" and [m.get("_id") for m in f["messages"]][:2] == ["u1", "a1"]
              and len(f["messages"]) == 4 and C.is_chat(f) and not C.is_chat({"repo_path": "/data/workspace/me/repo"}), f)

        class FakeStore:
            BUCKET = "b"
            @staticmethod
            def enabled(): return True
            @staticmethod
            def prefix(m): return f"m/{m}/"
            @staticmethod
            async def _source_creds(): return None
        files = {"c_old.jsonl": (log, "2026-11-01"), "c_new.jsonl": (log, "2026-11-20"), "c_code.jsonl": (
            json.dumps({"event": "state", "value": {"repo_path": "/data/workspace/me/r"}}).encode() + b"\n" +
            json.dumps({"event": "msg", "value": {"role": "user", "content": "fix bug"}}).encode(), "2026-11-21"),
            "c_have.jsonl": (log, "2026-11-19")}
        posted, cloud_calls = [], []

        async def fake_cloud_signed(uid, method, path, body=b"", timeout=15):
            cloud_calls.append((method, path))
            if path == "/v1/chat/imported":
                return 200, {"refs": ["c_have"]}
            posted.append(json.loads(body)); return 200, {"ok": True}

        def fake_gcs(h, op, name="", prefix=""):
            if op == "list":
                return [{"name": prefix + n, "size": len(v[0]), "updated": v[1]} for n, v in files.items()]
            return files[name.rsplit("/", 1)[-1]][0]
        real_gcs = C._gcs
        C._gcs = fake_gcs
        h = C.Helpers(store=FakeStore, machine_name=lambda uid: "kxm-" + "0" * 20, cloud_signed=fake_cloud_signed)
        res = await C.import_earlier("u-1", h)
        C._gcs = real_gcs
        check("CH8 only chats not already there come over, newest first, with their title, model and messages",
              res == {"ok": True, "imported": 2} and [p["legacy_ref"] for p in posted] == ["c_new", "c_old"]
              and posted[0]["title"] == "Budget help" and posted[0]["model_id"] == "kryex-qwen" and len(posted[0]["messages"]) == 4, (res, [p.get("legacy_ref") for p in posted]))
        C._import_seen["11111111-1111-1111-1111-111111111111"] = __import__("time").time()
        r = await c.post("/api/chat/import-earlier")
        check("CH8 once an hour per person", (await r.json()).get("reason") == "recent")

        print("[CH9] the cloud unreachable")
        real = A.KRYEX_CLOUD_URL
        A.KRYEX_CLOUD_URL = "http://127.0.0.1:9"
        r = await c.post("/api/chat/rpc/code/sessions/list", json={})
        A.KRYEX_CLOUD_URL = real
        t = await r.text()
        check("CH9 a plain 502 with a sentence, no stack", r.status == 502 and "isn't reachable" in t and "Traceback" not in t, (r.status, t[:200]))
    finally:
        await c.close()
        await csrv.close()
    print(f"\n{PASS} passed, {FAIL} failed")
    return FAIL


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(main()) else 0)
