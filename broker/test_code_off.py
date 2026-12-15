"""Code on the web is off (app.py WEB_CODE, the default): no machine is ever started, and people take their work home
(code_export.py) -- test [CO].

    python broker/test_code_off.py

  CO1 the /code and /chat pages open with <meta name="kx-code" content="off">; no machine is asked for
  CO2 signing in from the Code page is Chat's sign-in (the cloud's), not a machine's; no sealed machine sign-in is kept
  CO3 /api/machine, wake, GitHub repos / grants: a plain answer, no machine
  CO4 the live connection: a desktop up to 0.2.45 is closed with 4403 and the reason (it stops and shows it), a page
      left open with 4429 (the same); no machine, no "a computer opened your machine" check or email
  CO5 a machine still running may finish saving: its storage key and boot routes are still there
  CO6 the list: projects, repos, other files, conversations, with counts and sizes; signed out -> 401
  CO7 a project's .zip opens, holds exactly its files (git history, exec bit, a 3 MB file whole) and nothing else;
      a listed file that is gone is named, not hidden
  CO8 names that climb out of the folder never reach the .zip; the machine's own settings are never offered by any id
  CO9 conversations as Markdown: what was said and which steps ran, never a tool's output; same titles don't collide
  CO10 one person's id never reaches another's files; another site can't start a download; unknown ids -> 404
  CO11 storage failing halfway through a big file: the download is cut off (a failed download), never a broken .zip
  CO12 the reader leaving early frees the place; a third download at once is told to wait
"""
import asyncio, base64, hashlib, hmac, io, json, os, sys, time, uuid, zipfile
os.environ.setdefault("BROKER_MODE", "dev")
os.environ.pop("KRYEX_WEB_CODE", None)
KEY = "k" * 40
os.environ["DESKTOP_BROKER_KEY"] = KEY
os.environ["WEB_CLIENT_KEY"] = "test-web-client-key"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aiohttp.test_utils import TestClient, TestServer
import app as A
import code_export as X
import testing_storage as T

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:400]}")

ME, OTHER, NEW = (str(uuid.uuid4()) for _ in range(3))


def desktop_pass(uid):
    p = base64.urlsafe_b64encode(json.dumps({"u": uid, "d": "dev-1", "e": time.time() + 200}).encode()).decode().rstrip("=")
    return f"kxd1.{p}." + hmac.new(KEY.encode(), f"kryex-desktop-broker:{p}".encode(), hashlib.sha256).hexdigest()


async def main():
    asked = T.install(A, {ME: T.person(), OTHER: {"_manifest.json": json.dumps({"files": {}}).encode()}})
    try:
        await A.machines.ensure(ME, None)
        check("CO1 the provider itself refuses to start a machine", False)
    except RuntimeError as e:
        check("CO1 the provider itself refuses to start a machine", "off" in str(e), e)
    started, checked, chat_in = [], [], []

    async def ensure(uid, *a, **k): started.append(uid); raise RuntimeError("asked for a machine")
    async def device_id(uid): return "kxdev-test"
    A.machines.ensure, A.machines.device_id = ensure, device_id

    async def allowed(u, event, ip=""): checked.append(event); return True
    A.desktop_allowed = allowed
    who = {"uid": ME, "email": "a@example.com"}
    A.current_user = lambda r: dict(who) if who["uid"] else None
    A.same_origin = lambda r: True
    async with TestClient(TestServer(A.build_app())) as c:
        for path in ("/code", "/chat"):
            t = await (await c.get(path)).text()
            check(f"CO1 {path} opens and says Code is off", '<meta name="kx-code" content="off">' in t and "web-host.js" in t, t[:200])

        # CO2: the sign-in, from the Code page
        async def chat_signin(uid, tok, ip): chat_in.append(uid); return None
        A.chat_signin = chat_signin
        class R:
            def __init__(self, j): self.j, self.status = j, 200
            async def json(self, **k): return self.j
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
        class S:
            def __init__(self, *a, **k): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            def get(self, url, **k):
                return R({"ok": True, "access_token": "at", "refresh_token": "rt"}) if "/auth/oauth/poll" in url else R({"id": ME, "email": "a@example.com"})
        real, A.aiohttp.ClientSession = A.aiohttp.ClientSession, S
        try:
            r = await c.post("/api/auth/collect", json={"state": "w_" + "s" * 30, "poll_key": "p" * 40, "mode": "code"})
        finally:
            A.aiohttp.ClientSession = real
        jar = r.headers.getall("Set-Cookie", [])
        check("CO2 signing in from Code: the cloud's chat sign-in, a session cookie, nothing kept for a machine",
              r.status == 200 and chat_in == [ME] and any(A.SESSION_COOKIE in x for x in jar)
              and not any(A.setup_cookie.SETUP_COOKIE in x for x in jar) and not A._setup_tasks, (r.status, chat_in, jar))

        # CO3
        r1, r2 = await c.get("/api/machine"), await c.post("/api/machine/wake", json={})
        r3, r4 = await c.get("/api/github/repos"), await c.post("/api/github/grants", json={"repo": "a/b"})
        j2 = await r2.json()
        check("CO3 machine / wake / GitHub answer plainly", (await r1.json()) == {"updated_at": 0} and r2.status == r3.status == r4.status == 410
              and "desktop app" in j2["error"], (r1.status, r2.status, r3.status, r4.status, j2))

        # CO4  (a desktop has no browser cookie: a pass together with one is refused)
        c.session.cookie_jar.clear()
        ws = await c.ws_connect("/ws?mode=code", headers={"Authorization": "Bearer " + desktop_pass(ME)})
        m = await ws.receive(timeout=5)
        check("CO4 a desktop: closed 4403 with the reason, in a WebSocket's 123 bytes",
              m.data == 4403 and "Cloud sessions have ended" in (m.extra or "") and len(A.DESKTOP_CODE_OFF) <= 123, m)
        ws = await c.ws_connect("/ws?mode=code")
        m = await ws.receive(timeout=5)
        check("CO4 a page left open: closed 4429 with the reason (it stops asking)", m.data == 4429 and "Reload this page" in (m.extra or ""), m)
        check("CO4 no 'a computer opened your machine' check", checked == [], checked)

        # CO5
        async def key(name, tok): return {"token": "storage-key", "expires_in": 3000} if tok == "t" * 20 else None
        A.machines.storage_key_for, A.MACHINE_EGRESS_IPS = key, set()
        r = await c.post("/api/machine/store-token", json={}, headers={"Authorization": "Bearer " + "t" * 20, "X-Kryex-Machine": A.machine_name(ME)})
        check("CO5 a machine still running gets its storage key, so it can finish saving", r.status == 200 and (await r.json())["token"] == "storage-key", (r.status, await r.text()))

        # CO6
        j = await (await c.get("/api/code/work")).json()
        rows = {p["id"]: p for p in j["projects"]}
        check("CO6 the list", set(rows) == {"my_projects/yoga-booking", "acme/shop", "other", "uploads", "sessions", "parallel"}
              and rows["my_projects/yoga-booking"]["name"] == "yoga-booking" and rows["my_projects/yoga-booking"]["files"] == 4
              and rows["acme/shop"]["bytes"] > 3_000_000 and j["conversations"] == 2 and j["projects"][0]["kind"] == "project", j)
        who["uid"] = ""
        check("CO6 signed out -> 401", (await c.get("/api/code/work")).status == 401 and (await c.get("/api/code/work/zip?id=acme/shop")).status == 401)
        who["uid"] = ME

        # CO7
        r = await c.get("/api/code/work/zip", params={"id": "my_projects/yoga-booking"})
        z = zipfile.ZipFile(io.BytesIO(await r.read()))
        names = set(z.namelist())
        check("CO7 the project, its git history and the exec bit", z.testzip() is None and names == {f"yoga-booking/{n}" for n in (
              "index.html", "src/app.js", ".git/HEAD", "run.sh")} and z.read("yoga-booking/index.html") == b"<h1>Sunrise Yoga</h1>"
              and (z.getinfo("yoga-booking/run.sh").external_attr >> 16) & 0o111 and 'filename="yoga-booking.zip"' in r.headers["Content-Disposition"], names)
        r = await c.get("/api/code/work/zip", params={"id": "acme/shop"})
        z = zipfile.ZipFile(io.BytesIO(await r.read()))
        check("CO7 a 3 MB file arrives whole; a file gone from storage is named", z.read("acme-shop/data.bin") == bytes(range(256)) * 4096 * 3
              and "1 of 3 files" in z.read("acme-shop/_FILES NOT INCLUDED.txt").decode(), z.namelist())

        # CO8
        every = []
        for gid in rows:
            zz = zipfile.ZipFile(io.BytesIO(await (await c.get("/api/code/work/zip", params={"id": gid})).read()))
            every += zz.namelist()
        check("CO8 nothing climbs out of its folder", not any(".." in n or "\\" in n or n.startswith("/") for n in every), every)
        check("CO8 the machine's own settings are never read", not any(x in n for n in asked for x in ("models.json", "home/", "notes.md")), asked)
        bad = [(await c.get("/api/code/work/zip", params={"id": g})).status for g in ("roaming/Kryex", "home/.config", "../x", "", "acme")]
        check("CO10 an id that isn't in the list -> 404", bad == [404] * 5, bad)

        # CO9
        z = zipfile.ZipFile(io.BytesIO(await (await c.get("/api/code/work/zip?id=conversations")).read()))
        texts = {n: z.read(n).decode() for n in z.namelist()}
        one = next((t for t in texts.values() if "npm init" in t), "")
        check("CO9 conversations to read: both, distinct names, what was said, the steps, no tool output",
              sorted(texts) == ["Kryex conversations/Booking page (2).md", "Kryex conversations/Booking page.md"] and "# Booking page" in one
              and "Project: yoga-booking" in one and "## You\n\nBuild a booking page" in one and "`npm init -y`" in one
              and "it books classes" in one and "SECRET-RESULT" not in one, texts)

        # CO10
        who["uid"] = OTHER; n = len(asked)
        r = await c.get("/api/code/work/zip", params={"id": "acme/shop"})
        mine = A.user_store.prefix(A.machine_name(ME))
        check("CO10 another person: 404, and this person's folder is never touched", r.status == 404 and not any(x.startswith(mine) for x in asked[n:]), (r.status, asked[n:]))
        who["uid"] = NEW
        r = await c.get("/api/code/work")
        check("CO10 someone who never used Code: an empty list, not an error", r.status == 200 and (await r.json())["projects"] == [], r.status)
        who["uid"] = ME
        r = await c.get("/api/code/work/zip?id=acme/shop", headers={"Sec-Fetch-Site": "cross-site"})
        check("CO10 another site can't start a download", r.status == 403, r.status)

        # CO11
        class Cut(bytes):
            pass
        orig = X.Reader.open
        def broken(self, rel):
            r = orig(self, rel)
            if rel.endswith("data.bin"):
                real_iter = r.iter_content
                def it(n):
                    for i, b in enumerate(real_iter(n)):
                        if i == 4: raise OSError("connection lost")
                        yield b
                r.iter_content = it
            return r
        X.Reader.open = broken
        try:
            r = await c.get("/api/code/work/zip?id=acme/shop")
            try:
                data = await r.read()
                try:
                    zipfile.ZipFile(io.BytesIO(data)); cut = False
                except zipfile.BadZipFile:
                    cut = False if r.status == 200 else True
            except Exception as e:
                cut = type(e).__name__
            check("CO11 a lost connection in a big file: the download fails", r.status == 503 or isinstance(cut, str), (r.status, cut))
        finally:
            X.Reader.open = orig
        check("CO11 the place is free again", X._busy == 0, X._busy)

        # CO12
        gate = __import__("threading").Event()
        def slow(self, rel):
            gate.wait(8); return orig(self, rel)
        X.Reader.open = slow
        try:
            a = asyncio.create_task(c.get("/api/code/work/zip?id=acme/shop"))
            b = asyncio.create_task(c.get("/api/code/work/zip?id=acme/shop"))
            await asyncio.sleep(0.5)
            third = await c.get("/api/code/work/zip?id=acme/shop")
            check("CO12 a third at once: told to try again in a minute", third.status == 429 and "minute" in (await third.json())["error"], third.status)
            asked2 = await c.get("/api/code/work/zip?id=acme/shop&check=1")
            check("CO12 the page's check before a download says the same", asked2.status == 429 and "minute" in (await asked2.json())["error"], asked2.status)
            a.cancel(); b.cancel()
            await asyncio.gather(a, b, return_exceptions=True)
            gate.set()
        finally:
            X.Reader.open = orig
        for _ in range(60):
            if X._busy == 0: break
            await asyncio.sleep(0.2)
        r = await c.get("/api/code/work/zip?id=acme/shop")
        check("CO12 after people leave early the next download works", X._busy <= 1 and r.status == 200 and len(await r.read()) > 5_000, (X._busy, r.status))
        r = await c.get("/api/code/work/zip?id=acme/shop&check=1")
        check("CO12 free again: the check says go, without preparing anything", r.status == 200 and (await r.json()) == {"ok": True} and X._busy == 0, r.status)
        check("CO1 nothing in all of this asked for a machine", started == [], started)
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


asyncio.run(main())
