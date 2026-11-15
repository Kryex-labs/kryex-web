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
    for loc in (OUT / "locales").glob("*.js"):
        if loc.name != "en-US.js":
            loc.unlink()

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
                f"<link rel=\"stylesheet\" href=\"web.css?v={ver('web.css')}\">\n<title>")
    # The desktop's window controls (minimise / maximise / close) become the Chat / Code switch.
    wc = re.search(r'\n\s*<div class="win-controls">.*?</div>', html, re.S)
    assert wc, "no win-controls in index.html"
    html = html.replace(wc.group(0), '\n      <nav class="kxw-tabs" aria-label="Kryex">'
                        '<a href="/chat" data-mode="chat">Chat</a><a href="/code" data-mode="code">Code</a></nav>', 1)
    (OUT / "index.html").write_text(html, encoding="utf-8")

    artifact_patch.patch(OUT)
    shutil.copy(HERE / "web" / "web-host.js", OUT / "web-host.js")
    shutil.copy(HERE / "web" / "web.css", OUT / "web.css")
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
