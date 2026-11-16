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
    csp = swap(csp, " img-src 'self' data: blob: https: http:;", " img-src 'self' data: blob: https:;")
    csp = re.sub(r" connect-src [^;]*;", " connect-src 'self' blob: data:;", csp)
    for bad in ("http://127.0.0.1", "http://localhost", "kryex-artifact:"):
        csp = csp.replace(f" {bad}:*", "").replace(f" {bad}", "")
    assert "localhost" not in csp and "127.0.0.1" not in csp and " http:" not in csp, csp
    html = html.replace(m.group(1), csp)

    srcs = re.findall(r'<script src="([^"]+)"></script>', html)
    preload = "".join(f'\n<link rel="preload" as="script" href="{s}">' for s in srcs)
    # Content-hashed URLs: cached for a week (the broker treats ?v= as immutable), never re-checked on a return visit.
    import hashlib
    def ver(name: str) -> str:
        return hashlib.sha256((HERE / "web" / name).read_bytes()).hexdigest()[:10]
    html = swap(html, "<head>", f"<head>\n<script src=\"web-host.js?v={ver('web-host.js')}\"></script>" + preload)
    html = swap(html, "<title>", "<meta name=\"robots\" content=\"noindex\">\n"
                "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">\n"
                "<link rel=\"icon\" type=\"image/png\" href=\"assets/img/kryex-agent-mark.png\">\n"
                f"<link rel=\"stylesheet\" href=\"web.css?v={ver('web.css')}\">\n<title>")
    # The desktop's window controls (minimise / maximise / close) have no meaning in a browser tab. In their place: a
    # compact Chat / Code switch that shows only while the sidebar is collapsed (web.css).
    def switch(extra: str = "") -> str:
        icon = lambda i: f'<svg class="ico ico-sm" aria-hidden="true"><use href="#i-{i}"/></svg>'
        return (f'<nav class="kxw-tabs{extra}" aria-label="Chat or Code">'
                f'<a href="/chat" data-mode="chat" title="Chat">{icon("chat")}<span>Chat</span></a>'
                f'<a href="/code" data-mode="code" title="Code">{icon("code")}<span>Code</span></a></nav>')
    wc = re.search(r'\n\s*<div class="win-controls">.*?</div>', html, re.S)
    assert wc, "no win-controls in index.html"
    html = html.replace(wc.group(0), "\n      " + switch(" kxw-tabs-bar"), 1)
    # The sidebar opens like claude.ai's: [collapse] Kryex, then a full-width [Chat | Code] switch written in words. Its collapse button works the
    # title bar's own #toggle-sidebar (web-host.js), which shows only while the sidebar is collapsed (web.css).
    brand = ('<div class="kxw-brand">'
             '<button type="button" class="btn btn-icon kxw-side-toggle" title="Close sidebar (Ctrl+B)" '
             'aria-label="Close sidebar"><svg class="ico ico-sm" aria-hidden="true"><use href="#i-panel-left"/></svg></button>'
             '<a class="kxw-logo" href="/chat" aria-label="Kryex Labs">'
             '<img src="assets/img/kryex-agent-mark.png" alt="" width="22" height="22"><span>Kryex</span></a>'
             '</div>' + switch(" kxw-tabs-wide"))
    html = swap(html, '<div class="sidebar-top">', '<div class="sidebar-top">\n        ' + brand)
    # Full-height sidebar (claude.ai): the sidebar and its resize handle leave .main and sit beside the title bar, in
    # their own grid column (web.css lays .app out as  side | titlebar / side | main).
    side = re.search(r'\n\s*<nav class="sidebar">.*?</nav>\s*<div class="sidebar-resizer" id="sidebar-resizer"></div>',
                     html, re.S)
    assert side, "sidebar + resizer not found together in index.html"
    html = html.replace(side.group(0), "", 1)
    html = swap(html, '<header class="titlebar">',
                '<div class="kxw-side">\n      ' + side.group(0).strip() + '\n    </div>\n    <header class="titlebar">')
    (OUT / "index.html").write_text(html, encoding="utf-8")

    artifact_patch.patch(OUT)
    shutil.copy(HERE / "web" / "web-host.js", OUT / "web-host.js")
    shutil.copy(HERE / "web" / "web.css", OUT / "web.css")
    shutil.copy(HERE / "web" / "kryex-agent-mark.png", OUT / "assets" / "img" / "kryex-agent-mark.png")   # the Kryex coding agent mark
    shutil.copy(HERE / "build" / "upstream" / "UPSTREAM.json", OUT / "UPSTREAM.json")
    minify_and_compress(OUT)
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    print(f"built {OUT} ({size / 1e6:.1f} MB on disk incl. .br/.gz); CSP: {csp}")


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
