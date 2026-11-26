"""How a person found the web app, sent with the sign-in's start -- test [SN] (static/signin.js sourceNote; Kryex Cloud
app/signup_sources.py keeps it for a NEW account). Runs the real signin.js in Node with a tiny stand-in page.

    python broker/test_signin_source.py

  SN1 straight from a ChatGPT answer (?utm_source=chatgpt.com, referrer chatgpt.com): the start of the sign-in carries
      r=chatgpt.com, s=chatgpt.com, the page and the time -- one ?src= on /auth/session/init?client=web&bind=1
  SN2 a search result (referrer google.com, no tags): r=google.com
  SN3 our own pages (app.kryexlabs.com, the website kryexlabs.com -- its own cookie carries that) are never a referrer
  SN4 /signin?next=/chat&utm_...: the tags kept by the redirect, landing /signin, next untouched
  SN5 overlong tags are capped (80 / 80 / 120), and nothing else from the address goes along
"""
import json, os, shutil, subprocess, sys
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
SIGNIN = os.path.join(HERE, "static", "signin.js")
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:400]}")


# A stand-in page: the sign-in buttons, #status / #err, the kryex-cloud meta tag, window.open, fetch (records the URL).
SHIM = r"""
const vm = require('vm'), fs = require('fs');
const code = fs.readFileSync(process.argv[1], 'utf8');
const [href, referrer] = JSON.parse(process.argv[2]);
const calls = [];
const btn = { dataset: { provider: 'google' }, disabled: false, addEventListener(ev, fn) { btn.fire = fn; } };
const box = () => ({ textContent: '', hidden: true, appendChild() {} });
const status = box(), err = box();
const document = {
  querySelector: (s) => s === '#status' ? status : s === '#err' ? err : s.startsWith('meta') ? { content: 'https://auth.example.test' } : null,
  querySelectorAll: () => [btn], referrer, createElement: () => ({}) };
const popup = { closed: false, close() { this.closed = true; }, location: '' };
const ctx = { document, location: new URL(href), window: { open: () => popup }, URL, URLSearchParams, Date, Math, String,
  sessionStorage: { getItem: () => null, removeItem() {}, setItem() {} }, setInterval: () => 0, clearInterval() {},
  setTimeout: () => 0, console,
  fetch: async (u) => { calls.push(String(u)); if (calls.length === 1) return { ok: true, json: async () => ({ state: 'w_x', poll_key: 'k' }) };
                        throw new Error('done'); } };
vm.createContext(ctx);
vm.runInContext(code, ctx);
btn.fire();
setImmediate(() => setImmediate(() => setImmediate(() => { console.log(JSON.stringify({ calls, next: popup.location })); })));
"""


def run(href, referrer=""):
    out = subprocess.run([shutil.which("node") or "node", "-e", SHIM, SIGNIN, json.dumps([href, referrer])],
                         capture_output=True, text=True, timeout=30)
    try:
        res = json.loads(out.stdout.strip().splitlines()[-1])
    except Exception:
        return {"err": out.stderr[-600:] or out.stdout[-600:]}
    first = res["calls"][0] if res["calls"] else ""
    u = urlsplit(first)
    q = parse_qs(u.query, keep_blank_values=True)
    note = {k: v[0] for k, v in parse_qs((q.get("src") or [""])[0], keep_blank_values=True).items()}
    return {"url": first, "path": u.path, "q": {k: v[0] for k, v in q.items()}, "note": note, "popup": res.get("next", "")}


if not shutil.which("node"):
    print("FAIL node is needed for this test"); sys.exit(1)

a = run("https://app.kryexlabs.com/?utm_source=chatgpt.com", "https://chatgpt.com/")
n = a.get("note", {})
check("SN1 from a ChatGPT answer: the sign-in start carries r/s, the page and the time (one ?src=)",
      a.get("path") == "/auth/session/init" and a["q"].get("client") == "web" and a["q"].get("bind") == "1"
      and n.get("r") == "chatgpt.com" and n.get("s") == "chatgpt.com" and n.get("l") == "/" and n.get("t", "").isdigit()
      and n.get("m") == "" and n.get("c") == "" and a["url"].count("src=") == 1, a)

b = run("https://app.kryexlabs.com/", "https://www.google.com/search?q=kryex")
check("SN2 a search result: r=google.com (host only, never the search words)", b.get("note", {}).get("r") == "google.com"
      and "kryex" not in json.dumps(b.get("note")), b)

c1 = run("https://app.kryexlabs.com/signin?next=%2Fchat", "https://app.kryexlabs.com/chat")
c2 = run("https://app.kryexlabs.com/", "https://kryexlabs.com/download")
c3 = run("https://app.kryexlabs.com/", "https://www.kryexlabs.com/pricing")
check("SN3 our own pages are never the referrer", all(x.get("note", {}).get("r") == "" and "l" in x.get("note", {})
                                                     for x in (c1, c2, c3)), [c1, c2, c3])

d = run("https://app.kryexlabs.com/signin?next=%2Fchat&utm_source=newsletter&utm_medium=email&utm_campaign=nov-launch", "")
dn = d.get("note", {})
check("SN4 through /chat -> /signin: tags and landing /signin; the popup still goes to Kryex's sign-in page",
      dn.get("s") == "newsletter" and dn.get("m") == "email" and dn.get("c") == "nov-launch" and dn.get("l") == "/signin"
      and str(d.get("popup", "")).startswith("https://auth.example.test/auth/login?state=w_x"), d)

e = run("https://app.kryexlabs.com/?utm_source=" + "s" * 300 + "&utm_medium=" + "m" * 300 + "&utm_campaign=" + "c" * 300
        + "&email=someone%40example.com&gclid=abc", "")
en = e.get("note", {})
check("SN5 tags capped (80 / 80 / 120); nothing else from the address goes along",
      len(en.get("s", "")) == 80 and len(en.get("m", "")) == 80 and len(en.get("c", "")) == 120
      and set(en) == {"r", "s", "m", "c", "l", "t"} and "example.com" not in e.get("url", "") and "gclid" not in e.get("url", ""), e)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
