"""The Code tab's built-in browser on a Kryex web cloud machine: a real headless Chromium on THIS machine.

On the desktop, Kryex Code's browser is an Electron <webview>, and the renderer's browser.js drives it (tabs, address
bar, and every browser_* tool the agent uses). In a web page there is no <webview>, so web-host.js defines a stand-in
<webview> element that forwards the few things browser.js uses (navigate, run a script, capture, back/forward,
reload, 7 DevTools commands, and the load / navigate / title / console events) to this module over the machine
connection (rpc paths /kxweb/browser/*). This module runs Chromium headless and speaks the DevTools protocol to it.
So browser.js -- and every agent browser tool -- runs unchanged, against a real browser, and the person sees its live
screen (screencast) and can click and type in it.

Security (reviewed):
  * DevTools runs over a private PIPE (--remote-debugging-pipe), never a TCP port: only this process can drive the
    browser. Nothing else on the machine (install scripts, the agent's commands) can reach the full protocol.
  * The profile is THROWAWAY: a fresh folder under /tmp, deleted when the browser stops (last tab closed, or the
    machine stops). Headless Linux Chromium has no keyring, so kept sign-ins would be readable by anything on the
    machine; the Code tab says sign-ins here are temporary.
  * Downloads are denied. Only http(s) pages (and about:blank) open; popups a page opens are closed.
  * Raw DevTools from the renderer: a short allow-list (CDP_ALLOWED).
  * Chromium runs as this machine's unprivileged user, inside its gVisor sandbox and network policy (no metadata
    server, no private ranges). Pages run INSIDE the machine, so sandboxd refuses anything carrying a browser Origin
    and requires its token on every connection.
"""
from __future__ import annotations

import kxenv
import asyncio
import base64
import itertools
import json
import os
import re
import shutil
import sys
import time

import tempfile

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MAX_TABS = 12
# The DevTools methods the renderer may send (browser.js's own list, plus input for a person using the live view).
CDP_ALLOWED = {
    "Emulation.setDeviceMetricsOverride", "Emulation.clearDeviceMetricsOverride", "Emulation.setUserAgentOverride",
    "Emulation.setTouchEmulationEnabled", "Page.captureScreenshot", "Page.getLayoutMetrics",
    "Input.dispatchMouseEvent", "Input.dispatchKeyEvent", "Input.insertText",
}
_URL_OK = re.compile(r"^(https?://|about:blank$)", re.I)


def _log(*a):
    print(time.strftime("%H:%M:%S"), "kxbrowser:", *a, file=sys.stderr, flush=True)


_PAGE_ERRORS = {
    "net::ERR_CONNECTION_REFUSED": "nothing is answering at this address yet; if it's your app, start its server first",
    "net::ERR_NAME_NOT_RESOLVED": "this address doesn't exist",
    "net::ERR_ADDRESS_UNREACHABLE": "this address can't be reached from your cloud machine",
    "net::ERR_CONNECTION_TIMED_OUT": "the site took too long to answer",
    "net::ERR_TIMED_OUT": "the site took too long to answer",
    "net::ERR_CONNECTION_RESET": "the site closed the link before the page loaded",
    "net::ERR_CONNECTION_CLOSED": "the site closed the link before the page loaded",
    "net::ERR_EMPTY_RESPONSE": "the site sent back an empty page",
    "net::ERR_INTERNET_DISCONNECTED": "your cloud machine has no internet access right now",
    "net::ERR_BLOCKED_BY_CLIENT": "this page was blocked",
    "net::ERR_ABORTED": "the page load was stopped",
}


def page_error(text: str) -> str:
    """A page's own load error in plain words. The app turns raw network errors ("net::ERR_...") into "Can't reach
    Kryex Cloud", which is wrong here: it is the PAGE that failed (e.g. localhost:3000 before its server starts)."""
    text = str(text or "")
    if text in _PAGE_ERRORS:
        return _PAGE_ERRORS[text]
    if text.startswith("net::ERR_CERT"):
        return "the site's security certificate isn't valid"
    return "the page didn't load (" + text.replace("net::", "").lower().replace("_", " ").replace("connection", "link") + ")"


class Browser:
    def __init__(self, push):
        self.push = push                     # push(dict): send an event frame to every open tab of the person
        self.proc = None
        self.writer = None
        self.profile = None
        self.events: asyncio.Queue = asyncio.Queue()
        self._tasks: set = set()
        self.ids = itertools.count(1)
        self.waiting: dict[int, asyncio.Future] = {}
        self.tabs: dict[str, dict] = {}      # key -> {target, session, url, title, cast}
        self.by_session: dict[str, str] = {}
        self.lock = asyncio.Lock()

    # ── Chromium + the DevTools pipe ──────────────────────────────────────
    async def ensure(self):
        """Chromium running and ANSWERING. A start that stalls (it happens under load) is stopped cleanly -- process
        group killed, profile deleted -- and tried once more, instead of leaving a half-started browser that fails
        every later call."""
        async with self.lock:
            if self.writer is not None and self.proc and self.proc.returncode is None:
                return
            for attempt in (1, 2):
                try:
                    await self._start()
                    return
                except Exception as e:
                    _log(f"chromium start attempt {attempt} failed: {type(e).__name__}")
                    await self.stop()
            raise RuntimeError("The browser didn't start on your cloud machine. Try again in a moment.")

    async def _start(self):
        if True:
            exe = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
            if not exe:
                raise RuntimeError("Chromium isn't installed on this cloud machine.")
            self.profile = tempfile.mkdtemp(prefix="kx-browser-", dir="/tmp")
            cmd_r, cmd_w = os.pipe()          # we write DevTools commands; Chromium reads them on its fd 3
            out_r, out_w = os.pipe()          # Chromium writes results/events on its fd 4; we read them
            args = [exe, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                    "--remote-debugging-pipe", f"--user-data-dir={self.profile}",
                    "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                    "--disable-component-update", "--disable-sync", "--metrics-recording-only", "--mute-audio",
                    "--hide-scrollbars", "--window-size=1280,800", "--password-store=basic", "about:blank"]
            # The pipe ends must be fds 3 and 4 in Chromium: a two-line launcher moves them there and becomes
            # Chromium (only these two fds are passed; nothing else of sandboxd's leaks in). Not /bin/sh: dash only
            # handles single-digit descriptors in redirections.
            launcher = "import os,sys; os.dup2(int(sys.argv[1]),3); os.dup2(int(sys.argv[2]),4); os.execv(sys.argv[3], sys.argv[3:])"
            self.proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", launcher, str(cmd_r), str(out_w), *args, pass_fds=(cmd_r, out_w),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=open(os.path.join(self.profile, "chromium.log"), "wb"),
                start_new_session=True,                 # its own process group: stop() ends every helper process too
                env=kxenv.child_env(self.profile))       # an allow-list: never sandboxd's SANDBOX_* secrets
            os.close(cmd_r)
            os.close(out_w)
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
            await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(out_r, "rb", 0))
            transport, _ = await loop.connect_write_pipe(asyncio.Protocol, os.fdopen(cmd_w, "wb", 0))
            self.writer = transport
            self.events = asyncio.Queue()
            # Keep references: an unreferenced pending task can be garbage-collected mid-flight (it was: the pipe
            # reader vanished and the browser looked "stopped").
            self._keep(self._read(reader))
            self._keep(self._handle_events(self.events))
            await self.call("Browser.getVersion", timeout=20)        # answering, before anything else
            await self.call("Target.setDiscoverTargets", {"discover": True})
            try:
                await self.call("Browser.setDownloadBehavior", {"behavior": "deny"})
            except Exception as e:
                _log("download policy:", e)
            _log("chromium started (DevTools over a pipe, throwaway profile)")

    async def stop(self):
        """Close the browser and delete its profile (sign-ins, cookies, cache)."""
        proc, profile = self.proc, getattr(self, "profile", None)
        self.proc = None
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:
                pass
        self.writer = None
        if proc:
            import signal
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)            # Chromium and all its helper processes
                except ProcessLookupError:
                    break
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                    break
                except asyncio.TimeoutError:
                    continue
        if profile:
            shutil.rmtree(profile, ignore_errors=True)
        self.profile = None

    async def call(self, method: str, params: dict | None = None, session: str | None = None, timeout: float = 30):
        if self.writer is None:
            raise RuntimeError("The browser stopped.")
        mid = next(self.ids)
        fut = asyncio.get_running_loop().create_future()
        self.waiting[mid] = fut
        msg = {"id": mid, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        self.writer.write(json.dumps(msg).encode() + b"\0")
        try:
            res = await asyncio.wait_for(fut, timeout)
        finally:
            self.waiting.pop(mid, None)
        if "error" in res:
            raise RuntimeError(res["error"].get("message") or "browser error")
        return res.get("result") or {}

    async def _read(self, reader: asyncio.StreamReader):
        try:
            while True:
                raw = await reader.readuntil(b"\0")
                msg = json.loads(raw[:-1])
                if "id" in msg:
                    fut = self.waiting.get(msg["id"])
                    if fut and not fut.done():
                        fut.set_result(msg)
                else:
                    # Events are handled by their own worker, in order: handling one may call the browser
                    # (navigation history), and that answer arrives through THIS loop -- awaiting it here would stall.
                    self.events.put_nowait(msg)
        except Exception as e:
            _log("devtools pipe closed:", type(e).__name__)
        finally:
            self.writer = None
            self.events.put_nowait(None)
            for f in self.waiting.values():
                if not f.done():
                    f.set_result({"error": {"message": "The browser stopped."}})
            self.tabs.clear()
            self.by_session.clear()

    def _keep(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _handle_events(self, q: asyncio.Queue):
        while True:
            msg = await q.get()
            if msg is None:
                return
            try:
                await self._event(msg)
            except Exception as e:
                _log("event error:", type(e).__name__, e)

    def _emit(self, key: str, event: str, **data):
        self.push({"type": "kx_browser", "key": key, "event": event, **data})

    async def _event(self, msg: dict):
        method, p = msg.get("method", ""), msg.get("params") or {}
        if method == "Target.targetCreated":
            info = p.get("targetInfo") or {}
            if info.get("type") == "page" and info.get("openerId"):
                opener = next((k for k, t in self.tabs.items() if t["target"] == info["openerId"]), None)
                self._keep(self._close_target(info.get("targetId")))
                if opener:
                    self._emit(opener, "console-message", level=2, line=0, sourceId="",
                               message=f"Kryex blocked a popup window ({(info.get('url') or 'about:blank')[:200]}). "
                                       "Open it in a tab with the address bar instead.")
            return
        if method == "Target.targetInfoChanged":
            info = p.get("targetInfo") or {}
            for key, t in self.tabs.items():
                if t["target"] == info.get("targetId"):
                    if info.get("title") != t.get("title"):
                        t["title"] = info.get("title") or ""
                        self._emit(key, "page-title-updated", title=t["title"])
            return
        key = self.by_session.get(msg.get("sessionId") or "")
        if not key:
            return
        t = self.tabs[key]
        main = lambda frame: not (frame or {}).get("parentId")
        if method == "Page.frameStartedLoading" and p.get("frameId") == t.get("frame"):
            self._emit(key, "did-start-loading")
        elif method == "Page.frameStoppedLoading" and p.get("frameId") == t.get("frame"):
            self._emit(key, "did-stop-loading", **(await self._history(key)))
        elif method == "Page.domContentEventFired":
            self._emit(key, "dom-ready")
        elif method == "Page.loadEventFired":
            self._emit(key, "did-finish-load")
            self._emit(key, "load")
        elif method == "Page.frameNavigated" and main(p.get("frame")):
            fr = p["frame"]
            t["frame"], t["url"] = fr.get("id"), fr.get("url") or ""
            self._emit(key, "did-navigate", url=t["url"], **(await self._history(key)))
        elif method == "Page.navigatedWithinDocument" and p.get("frameId") == t.get("frame"):
            t["url"] = p.get("url") or t["url"]
            self._emit(key, "did-navigate-in-page", url=t["url"], isMainFrame=True, **(await self._history(key)))
        elif method == "Runtime.consoleAPICalled":
            level = {"error": 3, "warning": 2, "info": 1}.get(p.get("type"), 1 if p.get("type") != "debug" else 0)
            text = " ".join(str(a.get("value", a.get("description", ""))) for a in (p.get("args") or []))[:4000]
            frame = ((p.get("stackTrace") or {}).get("callFrames") or [{}])[0]
            self._emit(key, "console-message", level=level, message=text, line=frame.get("lineNumber", 0) + 1 if frame else 0,
                       sourceId=frame.get("url", "") if frame else "")
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails") or {}
            text = ((d.get("exception") or {}).get("description") or d.get("text") or "Uncaught error")[:4000]
            self._emit(key, "console-message", level=3, message=text, line=d.get("lineNumber", 0) + 1, sourceId=d.get("url", ""))
        elif method == "Page.screencastFrame":
            self._keep(self._ack(t["session"], p.get("sessionId")))
            meta = p.get("metadata") or {}
            self._emit(key, "frame", data=p.get("data"), w=meta.get("deviceWidth"), h=meta.get("deviceHeight"))

    async def _ack(self, session, frame_session):
        try:
            await self.call("Page.screencastFrameAck", {"sessionId": frame_session}, session=session, timeout=5)
        except Exception:
            pass

    async def _history(self, key: str) -> dict:
        try:
            h = await self.call("Page.getNavigationHistory", session=self.tabs[key]["session"], timeout=5)
            i, n = h.get("currentIndex", 0), len(h.get("entries") or [])
            return {"canGoBack": i > 0, "canGoForward": i < n - 1}
        except Exception:
            return {}

    # ── tabs ───────────────────────────────────────────────────────────────
    async def open(self, key: str, url: str = "") -> dict:
        await self.ensure()
        if key in self.tabs:
            return {"ok": True, "existing": True}          # the page reconnected: the tab and its page are still here
        if len(self.tabs) >= MAX_TABS:
            return {"ok": False, "error": f"At most {MAX_TABS} browser tabs on a cloud machine."}
        target = (await self.call("Target.createTarget", {"url": "about:blank"}))["targetId"]
        session = (await self.call("Target.attachToTarget", {"targetId": target, "flatten": True}))["sessionId"]
        self.tabs[key] = {"target": target, "session": session, "url": "about:blank", "title": "", "frame": None}
        self.by_session[session] = key
        for m in ("Page.enable", "Runtime.enable"):
            await self.call(m, session=session)
        tree = await self.call("Page.getFrameTree", session=session)
        self.tabs[key]["frame"] = ((tree.get("frameTree") or {}).get("frame") or {}).get("id")
        if url:
            await self.navigate(key, url)
        return {"ok": True}

    def _tab(self, key: str) -> dict:
        t = self.tabs.get(key)
        if not t:
            raise RuntimeError("That browser tab isn't open (the cloud machine may have restarted). Reload the tab.")
        return t

    async def navigate(self, key: str, url: str) -> dict:
        t = self._tab(key)
        if not _URL_OK.match(url or ""):
            return {"ok": False, "error": "Only http:// and https:// pages can be opened."}
        res = await self.call("Page.navigate", {"url": url}, session=t["session"])
        if res.get("errorText"):
            # ERR_ABORTED: superseded by a newer navigation, not a failure (the app ignores errorCode -3, like Electron).
            code = -3 if res["errorText"] == "net::ERR_ABORTED" else -2
            self._emit(key, "did-fail-load", errorCode=code, errorDescription=page_error(res["errorText"]), validatedURL=url,
                       isMainFrame=True)
        return {"ok": True}

    async def evaluate(self, key: str, code: str):
        t = self._tab(key)
        res = await self.call("Runtime.evaluate", {"expression": code, "awaitPromise": True, "returnByValue": True,
                                                   "userGesture": True, "replMode": False}, session=t["session"], timeout=60)
        if res.get("exceptionDetails"):
            d = res["exceptionDetails"]
            raise RuntimeError(((d.get("exception") or {}).get("description") or d.get("text") or "Script error")[:2000])
        return (res.get("result") or {}).get("value")

    async def capture(self, key: str) -> dict:
        t = self._tab(key)
        shot = await self.call("Page.captureScreenshot", {"format": "png"}, session=t["session"], timeout=60)
        m = await self.call("Page.getLayoutMetrics", session=t["session"])
        vp = m.get("cssVisualViewport") or m.get("visualViewport") or {}
        return {"data": shot.get("data") or "", "width": int(vp.get("clientWidth") or 0), "height": int(vp.get("clientHeight") or 0)}

    async def history(self, key: str, step: int) -> dict:
        t = self._tab(key)
        h = await self.call("Page.getNavigationHistory", session=t["session"])
        i, entries = h.get("currentIndex", 0) + step, h.get("entries") or []
        if 0 <= i < len(entries):
            await self.call("Page.navigateToHistoryEntry", {"entryId": entries[i]["id"]}, session=t["session"])
        return {"ok": True}

    async def reload(self, key: str, ignore_cache: bool) -> dict:
        await self.call("Page.reload", {"ignoreCache": bool(ignore_cache)}, session=self._tab(key)["session"])
        return {"ok": True}

    async def cdp(self, key: str, method: str, params: dict):
        if method not in CDP_ALLOWED:
            raise RuntimeError(f"{method} isn't available.")
        return await self.call(method, params or {}, session=self._tab(key)["session"], timeout=60)

    async def cast(self, key: str, on: bool, w: int = 1280, h: int = 800) -> dict:
        """The live view, at the size the panel shows it in real pixels (the page sends width x devicePixelRatio), so
        it is as sharp as the rest of the app. A new size restarts the stream at that size."""
        t = self._tab(key)
        lock = t.setdefault("cast_lock", asyncio.Lock())   # two resizes at once must not both start a stream
        async with lock:
            return await self._cast(t, key, on, w, h)

    async def _cast(self, t: dict, key: str, on: bool, w: int, h: int) -> dict:
        dims = (int(min(max(w, 320), 3840)), int(min(max(h, 240), 2400)))
        if on and t.get("cast") and t.get("cast_dims") != dims:
            await self.call("Page.stopScreencast", session=t["session"])
            t["cast"] = False
        if on and not t.get("cast"):
            try:
                await self.call("Page.startScreencast", {"format": "jpeg", "quality": 82, "maxWidth": dims[0],
                                                         "maxHeight": dims[1], "everyNthFrame": 1}, session=t["session"])
            except RuntimeError as e:
                if "already active" not in str(e):
                    raise
            t["cast"] = True
            t["cast_dims"] = dims
            # A page that is already drawn sends no screencast frame until something on it changes: send one picture
            # now, so the panel never sits blank (or on an old, wrong-size frame) after opening or resizing.
            try:
                shot = await self.call("Page.captureScreenshot", {"format": "jpeg", "quality": 82,
                                                                  "optimizeForSpeed": True}, session=t["session"], timeout=15)
                if shot.get("data"):
                    self._emit(key, "frame", data=shot["data"])
            except Exception:
                pass
        elif not on and t.get("cast"):
            await self.call("Page.stopScreencast", session=t["session"])
            t["cast"] = False
        return {"ok": True}

    async def _close_target(self, target: str | None):
        if target:
            try:
                await self.call("Target.closeTarget", {"targetId": target}, timeout=10)
            except Exception:
                pass

    async def close(self, key: str) -> dict:
        t = self.tabs.pop(key, None)
        if t:
            self.by_session.pop(t["session"], None)
            await self._close_target(t["target"])
        if not self.tabs:
            await self.stop()          # last tab closed: the browser and its throwaway profile go with it
        return {"ok": True}

    async def clear_site_data(self) -> dict:
        await self.ensure()
        # Cookies + caches for every site this browser has seen (the desktop clears the browser partition the same way).
        for t in list(self.tabs.values()):
            try:
                await self.call("Network.enable", session=t["session"])
                await self.call("Network.clearBrowserCookies", session=t["session"])
                await self.call("Network.clearBrowserCache", session=t["session"])
            except Exception:
                pass
        return {"ok": True}


async def handle(b: Browser, path: str, body: dict):
    """One /kxweb/browser/<op> call. Returns (status, body)."""
    op = path.rsplit("/", 1)[-1]
    key = str(body.get("key") or "")[:40]
    if op != "clear" and not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", key):
        return 400, {"error": "bad tab"}
    try:
        if op == "open":
            return 200, await b.open(key, str(body.get("url") or ""))
        await b.ensure()
        if op == "navigate":
            return 200, await b.navigate(key, str(body.get("url") or ""))
        if op == "eval":
            return 200, {"ok": True, "value": await b.evaluate(key, str(body.get("code") or ""))}
        if op == "capture":
            return 200, {"ok": True, **(await b.capture(key))}
        if op == "back":
            return 200, await b.history(key, -1)
        if op == "forward":
            return 200, await b.history(key, 1)
        if op == "reload":
            return 200, await b.reload(key, bool(body.get("ignore_cache")))
        if op == "cdp":
            return 200, {"ok": True, "result": await b.cdp(key, str(body.get("method") or ""), body.get("params") or {})}
        if op == "cast":
            return 200, await b.cast(key, bool(body.get("on")), int(body.get("w") or 1280), int(body.get("h") or 800))
        if op == "close":
            return 200, await b.close(key)
        if op == "clear":
            return 200, await b.clear_site_data()
        return 404, {"error": "unknown"}
    except Exception as e:
        return 500, {"ok": False, "error": str(e)[:500] or type(e).__name__}
