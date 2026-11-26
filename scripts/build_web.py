"""Assemble the browser app (build/web) from the upstream renderer + web/.

    python scripts/sync_upstream.py      # first: copy kryex-code-main at a recorded commit
    python scripts/build_web.py

What changes from the desktop renderer, and only in this copy:
  * web-host.js loads first and provides window.kryex (what Electron's preload does on the desktop).
  * The Content-Security-Policy is tightened for a public site: no http: images, no localhost / 127.0.0.1
    connections (a page touching the visitor's own network makes Chrome ask for local-network access),
    WebSocket only to this same origin.
  * Artifacts load artifact-kit/shell.html by URL (no kryex-artifact:// in a browser), in the same
    sandbox="allow-scripts" frame the desktop uses: an opaque origin with no access to this site's cookies.
  * Only the English locale; scripts preloaded from <head> so they download in parallel.
"""
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "scripts"))
import artifact_patch  # noqa: E402

SRC = HERE / "build" / "upstream" / "prototype"
OUT = HERE / "build" / "web"


def swap(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"expected exactly one: {old[:80]!r}"
    return text.replace(old, new)


def main():
    if not SRC.exists():
        sys.exit("run scripts/sync_upstream.py first")
    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(SRC, OUT)
    # Every interface language ships (each is loaded only when chosen: prototype/js/i18n.js).

    html = (OUT / "index.html").read_text(encoding="utf-8")
    m = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]*)"', html)
    assert m, "no CSP in index.html"
    csp = m.group(1)
    csp = re.sub(r" img-src [^;]*;", " img-src 'self' data: blob: https:;", csp)
    csp = re.sub(r" connect-src [^;]*;", " connect-src 'self' blob: data:;", csp)
    for bad in ("http://127.0.0.1", "http://localhost", "kryex-artifact:"):
        csp = csp.replace(f" {bad}:*", "").replace(f" {bad}", "")
    assert "localhost" not in csp and "127.0.0.1" not in csp and " http:" not in csp, csp
    html = html.replace(m.group(1), csp)

    srcs = re.findall(r'<script src="([^"]+)"></script>', html)
    preload = "".join(f'\n<link rel="preload" as="script" href="{s}">' for s in srcs)
    # Module scripts too (ambient.js, companion.js): fetched with everything else instead of after the page is parsed.
    preload += "".join(f'\n<link rel="modulepreload" href="{s}">'
                       for s in re.findall(r'<script type="module" src="([^"]+)"></script>', html))
    # Content-hashed URLs: cached for a week (the broker treats ?v= as immutable), never re-checked on a return visit.
    import hashlib
    def ver(name: str) -> str:
        return hashlib.sha256((HERE / "web" / name).read_bytes()).hexdigest()[:10]
    html = swap(html, "<head>", f"<head>\n<script src=\"web-host.js?v={ver('web-host.js')}\"></script>" + preload)
    html = swap(html, "<title>", "<meta name=\"robots\" content=\"noindex\">\n"
                "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">\n"
                "<link rel=\"icon\" type=\"image/png\" href=\"assets/img/kryex-agent-mark.png\">\n"
                # A phone can install it as an app (home-screen icon, opens without the browser's bars).
                "<link rel=\"manifest\" href=\"/assets/manifest.json\">\n"
                "<meta name=\"theme-color\" content=\"#0b0b0d\">\n"
                "<meta name=\"mobile-web-app-capable\" content=\"yes\">\n"
                "<meta name=\"apple-mobile-web-app-capable\" content=\"yes\">\n"
                "<meta name=\"apple-mobile-web-app-status-bar-style\" content=\"black\">\n"
                "<meta name=\"apple-mobile-web-app-title\" content=\"Kryex\">\n"
                "<link rel=\"apple-touch-icon\" href=\"/assets/img/app-icon-192.png\">\n"
                f"<link rel=\"stylesheet\" href=\"web.css?v={ver('web.css')}\">\n<title>")
    # The desktop's window controls (minimise / maximise / close) have no meaning in a browser tab. Chat | Code, the
    # full-height sidebar and its top row are the desktop's own now (chat-code.js, .app-side, .side-head): one design.
    wc = re.search(r'\n\s*<div class="win-controls">.*?</div>', html, re.S)
    assert wc, "no win-controls in index.html"
    html = html.replace(wc.group(0), "", 1)
    assert '<div class="side-head">' in html and 'js/chat-code.js' in html, "upstream without .side-head / chat-code.js"
    # In a browser tab there is no app window around it: the sidebar's top row names it -- [sidebar] Kryex [Chat | Code].
    html = swap(html, '<div class="side-head"><div class="side-head-btns"></div>',
                '<div class="side-head"><div class="side-head-btns"></div>'
                '<a class="kxw-brand" href="/chat" aria-label="Kryex: new chat">'
                '<img src="assets/img/kryex-agent-mark.png" alt="" width="20" height="20"><span>Kryex</span></a>')
    (OUT / "index.html").write_text(html, encoding="utf-8")

    artifact_patch.patch(OUT)
    shutil.copy(HERE / "web" / "web-host.js", OUT / "web-host.js")
    shutil.copy(HERE / "web" / "web.css", OUT / "web.css")
    shutil.copy(HERE / "web" / "kryex-agent-mark.png", OUT / "assets" / "img" / "kryex-agent-mark.png")   # the Kryex coding agent mark
    for icon in ("app-icon-192.png", "app-icon-512.png", "app-icon-maskable-512.png"):   # the installed app's icon
        shutil.copy(HERE / "web" / icon, OUT / "assets" / "img" / icon)
    shutil.copy(HERE / "web" / "manifest.json", OUT / "assets" / "manifest.json")
    shutil.copy(HERE / "build" / "upstream" / "UPSTREAM.json", OUT / "UPSTREAM.json")
    n = fingerprint(OUT)
    print(f"fingerprinted {n} script / stylesheet URLs in index.html")
    minify_and_compress(OUT)
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    print(f"built {OUT} ({size / 1e6:.1f} MB on disk incl. .br/.gz); CSP: {csp}")


def fingerprint(out: Path) -> int:
    """Every js/ and css/ file index.html loads gets ?v=<its own content hash> (preload links too). The broker caches a
    ?v= URL for a week as immutable, and the desktop's hand-bumped numbers (stream.js?v=307) were missed for several
    changes on 2026-11-25: browsers kept running week-old copies after a release. Hashed here, after every web patch
    and before minifying (deterministic), a changed file always has a new URL and an unchanged one stays cached."""
    import hashlib
    page = out / "index.html"
    html = page.read_text(encoding="utf-8")
    seen = {}

    def stamp(m):
        attr, path = m.group(1), m.group(2)
        f = out / path
        if not f.is_file():
            return m.group(0)
        if path not in seen:
            seen[path] = hashlib.sha256(f.read_bytes()).hexdigest()[:10]
        return f'{attr}="{path}?v={seen[path]}"'
    html = re.sub(r'\b(src|href)="((?:js|css)/[^"?#]+\.(?:js|css))(?:\?v=[^"]*)?"', stamp, html)
    left = [u for u, v in re.findall(r'(?:src|href)="((?:js|css)/[^"?]+)\?v=([^"]*)"', html) if not re.fullmatch(r"[0-9a-f]{10}", v)]
    assert not left, f"hand-numbered URLs left: {left[:5]}"
    page.write_text(html, encoding="utf-8")
    return len(seen)


def minify_and_compress(out: Path) -> None:
    """A smaller, faster first load: minify JS/CSS (esbuild, scripts/minify.js) and write .br/.gz next to every text
    asset; the broker serves the sidecar the browser accepts."""
    import gzip
    import subprocess
    subprocess.run(["node", str(HERE / "scripts" / "minify.js"), str(out)], check=True, cwd=HERE / "scripts")
    try:
        import brotli
    except ImportError:
        brotli = None
        print("brotli not installed (pip install brotli): gzip only")
    raw = gz = br = 0
    for p in list(out.rglob("*")):
        if p.is_file() and p.suffix in (".js", ".css", ".html", ".svg", ".json", ".txt"):
            data = p.read_bytes()
            raw += len(data)
            z = gzip.compress(data, 9)
            gz += len(z)
            p.with_name(p.name + ".gz").write_bytes(z)
            if brotli:
                b = brotli.compress(data, quality=11)
                br += len(b)
                p.with_name(p.name + ".br").write_bytes(b)
    print(f"text assets: {raw / 1e6:.2f} MB minified -> {gz / 1e6:.2f} MB gzip, {br / 1e6:.2f} MB brotli")


if __name__ == "__main__":
    main()
