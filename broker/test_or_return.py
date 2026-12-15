"""Back from OpenRouter while signed out of Kryex -- test [OR] (app.py app_page, static/signin.js).

    python broker/test_or_return.py

  OR1 /chat?code=&state= signed out -> sign-in, with next keeping exactly code and state (the code lasts 10 minutes and
      the cloud keeps the rest of the sign-in); anything unsafe in them -> plain /chat
  OR2 signin.js accepts that next (and only our own pages with exactly code + state): no open redirect
  OR3 utm tags kept through the signed-out redirect (and nothing else)
  OR4 signin.js / signin.css named by content hash on the sign-in page (a week-long cache never serves an old one)
"""
import asyncio, os, re, sys
from urllib.parse import unquote
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
os.environ.setdefault("SANDBOX_IMAGE", "img:new")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


async def main():
    import app as A
    from aiohttp.test_utils import TestClient, TestServer
    cl = TestClient(TestServer(A.build_app()))
    await cl.start_server()
    try:
        r = await cl.get("/chat?code=abc_DEF-123.x~&state=StAtE-9_z", allow_redirects=False)
        loc = r.headers.get("Location", "")
        r2 = await cl.get('/chat?code=<script>&state=x"y', allow_redirects=False)
        loc2 = r2.headers.get("Location", "")
        r3 = await cl.get("/code?code=onlycode", allow_redirects=False)
        loc3 = r3.headers.get("Location", "")
        check("OR1 signed out, back from OpenRouter: sign-in keeps exactly code and state for the way back",
              r.status == 302 and loc.startswith("/signin?next=") and unquote(loc.split("next=", 1)[1]) == "/chat?code=abc_DEF-123.x~&state=StAtE-9_z",
              loc)
        check("OR1 unsafe characters, or a code without its state: just the page", unquote(loc2.split("next=", 1)[1]) == "/chat"
              and unquote(loc3.split("next=", 1)[1]) == "/code", (loc2, loc3))
        # A campaign link straight to the app (signed out): its utm tags reach the sign-in page's first-visit note.
        r4 = await cl.get("/chat?utm_source=chatgpt.com&utm_medium=referral&utm_campaign=ai%20answers&ref=x", allow_redirects=False)
        loc4 = r4.headers.get("Location", "")
        q4 = dict(x.split("=", 1) for x in loc4.split("?", 1)[1].split("&"))
        r5 = await cl.get('/chat?utm_source=<script>&utm_campaign=' + "x" * 200 + "&utm_medium=a%26next%3D%2F%2Fevil", allow_redirects=False)
        loc5 = r5.headers.get("Location", "")
        check("OR3 a campaign link to the app, signed out: sign-in keeps utm_source / medium / campaign, nothing else",
              unquote(q4.get("next", "")) == "/chat" and unquote(q4.get("utm_source", "")) == "chatgpt.com"
              and unquote(q4.get("utm_medium", "")) == "referral" and unquote(q4.get("utm_campaign", "")) == "ai answers"
              and "ref" not in q4, loc4)
        check("OR3 markup, overlong or smuggling tags are dropped (never a second next)",
              unquote(loc5) == "/signin?next=/chat", loc5)
        # The sign-in page's own files are cached for a week when versioned: their ?v= is their content hash, so a
        # changed signin.js is never answered from a returning visitor's old copy.
        import hashlib
        page = await (await cl.get("/signin")).text()
        want = {n: hashlib.sha256(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", n), "rb").read()).hexdigest()[:12]
                for n in ("signin.js", "signin.css")}
        got = dict(re.findall(r'/static/(signin\.(?:js|css))\?v=([A-Za-z0-9._-]+)', page))
        r6 = await cl.get(f"/static/signin.js?v={got.get('signin.js')}")
        check("OR4 the sign-in page names signin.js / signin.css by their content hash (never a stale week-long copy)",
              got == want and r6.status == 200 and "immutable" in r6.headers.get("Cache-Control", "")
              and "sourceNote" in await r6.text(), (got, want))
    finally:
        await cl.close()
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "signin.js"), encoding="utf-8").read()
    m = re.search(r"return (/\^.*?\$/)\.test\(n\)", src)
    pat = re.compile(m.group(1)[1:-1].replace("\\/", "/")) if m else None
    ok = ["/chat", "/code", "/chat?code=abc_DEF-123.x~&state=StAtE-9_z"]
    bad = ["https://evil.example", "//evil.example", "/chat?code=a&state=b&next=x", "/chat?state=b&code=a", "/settings", "/chat?code=<x>&state=y"]
    check("OR2 signin.js goes back only to our own pages, with exactly OpenRouter's code + state", pat is not None
          and all(pat.fullmatch(x) for x in ok) and not any(pat.fullmatch(x) for x in bad), [x for x in ok + bad if pat and (bool(pat.fullmatch(x)) != (x in ok))])


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
