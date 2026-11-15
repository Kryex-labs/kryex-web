"""Artifacts in a browser (used by build_web.py; same patch as the website demo, kryex-dev-tools/site-demo).

In Electron the artifact frame loads kryex-artifact://app/shell.html. On the website it loads
artifact-kit/shell.html from the same folder instead: the app page's CSP (frame-src 'self') allows it, and
the shell's relative kit.css / kit.js / edit.js links resolve next to it. (A srcdoc frame would not work:
it inherits the page's script-src 'self' and its inline scripts never run.)

Fix 1: shell.js shows a finished page with document.open()/write(). Inside a sandboxed frame on a web
page Chrome stops the script at document.open() (no error, nothing rendered: the pane stayed on
"Building…"). The website copy renders it the way the live preview already does -- into #kx-root, then
kx.render(). Kit pages need no script of their own (charts, sorting, filters, tabs are the kit's).

Fix 2: a finished artifact reloads the shell twice in quick succession (the render, then the version
it shows), and the queued page went to whichever shell said "ready" first -- often the one being replaced,
so the pane stayed on "Building…". Each load now carries an id; the shell echoes it in kx-ready and only
the newest shell gets the page.
Fix 3: since the website shell renders a finished page in place (fix 1), a shell that is already loaded
just receives it -- no reload -- so back-to-back renders can't race at all.
Only the website copy changes; the desktop app is untouched.
"""
from pathlib import Path


def _swap(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, f"expected exactly one: {old!r}"
    return text.replace(old, new)


def patch(out: Path) -> None:
    art = (out / "js" / "artifacts.js").read_text(encoding="utf-8")
    art = _swap(art, "const SHELL = 'kryex-artifact://app/shell.html';", "const SHELL = 'artifact-kit/shell.html';")
    art = _swap(art, "  let frameReady = false;", "  let frameReady = false;\n  let shellGen = '';            // id of the newest shell load")
    art = _swap(art, "    frame.src = SHELL + '?t=' + Date.now();",
                "    shellGen = Date.now().toString(36) + Math.random().toString(36).slice(2, 6);\n"
                "    frame.src = SHELL + '?t=' + shellGen;")
    art = _swap(art, "    if (e.data.type === 'kx-ready') {",
                "    if (e.data.type === 'kx-ready') {\n      if (e.data.gen !== shellGen) return;   // a shell that was already replaced")
    art = _swap(art, """  function showHtml(html) {
    loadShell('full');
    frameQueue = { type: 'kx-full', html, theme: theme() };
  }""", """  function showHtml(html) {
    const msg = { type: 'kx-full', html, theme: theme() };
    if (frameReady) {                 // already loaded: render in place
      frame.hidden = false;
      empty.hidden = true;
      frameMode = 'full';
      post(msg);
      return;
    }
    loadShell('full');
    frameQueue = msg;
  }""")
    (out / "js" / "artifacts.js").write_text(art, encoding="utf-8")

    sh = (out / "artifact-kit" / "shell.js").read_text(encoding="utf-8")
    sh = _swap(sh, """      try { delete window.kx; } catch (_) { window.kx = undefined; }
      document.open();
      document.write(fullDocument(m.html, m.theme));
      document.close();
      window.scrollTo(0, 0);""", """      cancelAnimationFrame(pending);       // a live-preview paint still queued would overwrite the page
      setTheme(m.theme);
      root.innerHTML = partialBody(m.html);
      try { window.kx && window.kx.render(); } catch (_) {}
      follow = false;
      window.scrollTo(0, 0);
      requestAnimationFrame(() => window.scrollTo(0, 0));""")
    sh = _swap(sh, "  window.parent.postMessage({ type: 'kx-ready' }, '*');",
               "  window.parent.postMessage({ type: 'kx-ready', gen: new URLSearchParams(location.search).get('t') || '' }, '*');")
    (out / "artifact-kit" / "shell.js").write_text(sh, encoding="utf-8")
