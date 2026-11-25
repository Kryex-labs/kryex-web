"""Back from OpenRouter while signed out of Kryex -- test [OR] (app.py app_page, static/signin.js).

    python broker/test_or_return.py

  OR1 /chat?code=&state= signed out -> sign-in, with next keeping exactly code and state (the code lasts 10 minutes and
      the cloud keeps the rest of the sign-in); anything unsafe in them -> plain /chat
  OR2 signin.js accepts that next (and only our own pages with exactly code + state): no open redirect
"""
import asyncio, os, re, sys
from urllib.parse import unquote
os.environ.setdefault("BROKER_MODE", "dev")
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
