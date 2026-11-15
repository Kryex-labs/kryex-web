/* Kryex Code on the web — the browser's stand-in for Electron.

   The page around this script is the REAL Kryex Code renderer (kryex-code-main prototype/, copied in by
   scripts/build_web.py). On the desktop, Electron's preload provides window.kryex and main.js relays the
   renderer's frames to the Python backend. Here this file provides window.kryex and relays the same frames over
   one WebSocket to the broker (same origin, signed-in cookie), which relays them to this person's own cloud
   machine (a sandbox running the same backend).

   /chat  -> a session with no project folder (the desktop's "No workspace"): conversation, research,
             connectors, documents, artifacts.
   /code  -> a session in a GitHub repo cloned into the cloud machine.

   Safety: only `rpc` frames go to the backend; links open in a new tab (http/https only, noopener); nothing
   here can reach anything but this origin. */
(() => {
  'use strict';

  const MODE = location.pathname.startsWith('/code') ? 'code' : 'chat';
  const DATA = '/data';
  const NO_WORKSPACE = `${DATA}/roaming/Kryex/kryex_local_session`;   // the backend's own default sandbox
  const REPOS = `${DATA}/workspace`;
  const STORE = 'kryex-web:';

  const store = {
    get(k, d) { try { const v = localStorage.getItem(STORE + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem(STORE + k, JSON.stringify(v)); } catch { /* private mode */ } },
  };

  /* ── The connection ─────────────────────────────────────────────────── */
  const listeners = [];
  const early = [];
  const pending = new Map();          // rpc id -> true while unanswered (answered as an error if the link drops)
  let ws = null;
  let backoff = 800;
  let ready = false;
  const outbox = [];

  function deliver(line) {
    if (!listeners.length) { early.push(line); return; }
    for (const cb of listeners) { try { cb(line); } catch (e) { console.error(e); } }
  }

  function banner(text) {
    let el = document.getElementById('kx-web-banner');
    if (!text) { el?.remove(); return; }
    if (!el) {
      el = document.createElement('div');
      el.id = 'kx-web-banner';
      el.setAttribute('role', 'status');
      el.style.cssText = 'position:fixed;z-index:99999;left:50%;top:10px;transform:translateX(-50%);padding:8px 14px;'
        + 'border-radius:999px;font:500 12.5px/1.3 Inter,system-ui,sans-serif;color:var(--text-1,#eee);'
        + 'background:var(--surface-2,#1c1c1c);box-shadow:0 8px 30px rgba(0,0,0,.35),0 0 0 1px var(--line-strong,rgba(255,255,255,.12))';
      document.body.appendChild(el);
    }
    el.textContent = text;
  }

  function failPending(reason) {
    for (const id of pending.keys()) {
      deliver(JSON.stringify({ id, type: 'error', status: 503, error: reason }));
    }
    pending.clear();
  }

  function connect() {
    const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws?mode=${MODE}`;
    ws = new WebSocket(url);
    ws.onopen = () => {
      backoff = 800;
      banner('');
      for (const f of outbox.splice(0)) ws.send(f);
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data !== 'string') return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg && msg.type === 'host_event' && msg.event === 'backend-ready') ready = true;
      if (msg && msg.id && (msg.type === 'response' || msg.type === 'error' || msg.type === 'stream_end')) pending.delete(msg.id);
      deliver(ev.data);
    };
    ws.onclose = (ev) => {
      ws = null;
      failPending('The connection to your Kryex cloud machine was interrupted. Try again in a moment.');
      if (ev.code === 4401) { location.href = `/signin?next=${encodeURIComponent(location.pathname)}`; return; }
      if (ev.code === 4429) { banner(ev.reason || 'Too many open sessions. Close one and reload.'); return; }
      banner(ready ? 'Reconnecting to your Kryex cloud…' : 'Starting your Kryex cloud machine…');
      setTimeout(connect, backoff);
      backoff = Math.min(backoff * 1.8, 15000);
    };
  }

  function send(json) {
    let msg;
    try { msg = JSON.parse(json); } catch { return; }
    switch (msg && msg.command) {
      case 'rpc':
        // Identity lives with the web sign-in, not inside the cloud machine (sandboxd refuses these there):
        // signing out from anywhere in the app signs out of app.kryexlabs.com; signing in goes to /signin.
        if (msg.path === '/account/signout' || msg.path === '/account/sessions-signout') {
          fetch('/api/signout', { method: 'POST', credentials: 'same-origin' })
            .finally(() => location.replace('/signin'));
          if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200, body: { ok: true } }));
          return;
        }
        if (/^\/account\/(signin|signin-browser|signup|oauth|verify-otp)$/.test(msg.path || '')) {
          location.href = `/signin?next=${encodeURIComponent(location.pathname)}`;
          return;
        }
        if (msg.id) pending.set(msg.id, true);
        if (ws && ws.readyState === WebSocket.OPEN) ws.send(json); else outbox.push(json);
        return;
      case 'openExternalUrl':
        if (typeof msg.url === 'string' && /^https?:\/\//i.test(msg.url)) window.open(msg.url, '_blank', 'noopener,noreferrer');
        return;
      default:
        return;   // retryLocalKey, openMacSettingsPane, openFile, restartBackend, client-log: desktop-only
    }
  }

  /* ── window.kryex: what Electron's preload provides ─────────────────── */
  const ok = (v) => Promise.resolve(v);
  const noop = () => {};
  let workspace = MODE === 'chat' ? NO_WORKSPACE : store.get('code-workspace', REPOS);
  const onboarding = { workspaceChoiceMade: true, workspaceChoice: MODE === 'chat' ? 'none' : 'folder', lastWorkspace: workspace };

  window.kryex = {
    platform: 'linux',
    host: 'web',
    postToHost: send,
    onHostMessage: (cb) => { listeners.push(cb); early.splice(0).forEach((d) => cb(d)); },
    window: { minimize: noop, maximize: noop, close: noop },
    log: noop,
    workspace: {
      get: () => ok(workspace),
      pick: () => ok(workspace),                       // repos are chosen from GitHub in the Code tab
      reveal: () => ok(''),
      set: (p) => {
        const want = (p && String(p).trim()) || (MODE === 'chat' ? NO_WORKSPACE : REPOS);
        // Only places inside this person's own cloud machine data folder.
        if (!want.startsWith(`${DATA}/`)) return ok(workspace);
        workspace = want;
        if (MODE === 'code') store.set('code-workspace', workspace);
        return ok(workspace);
      },
    },
    onboarding: { get: () => ok(onboarding), set: (patch) => ok(Object.assign(onboarding, patch || {})) },
    file: { listEditors: () => ok([]), openIn: () => ok(false), revealInExplorer: () => ok(false) },
    attach: { pickFiles: () => ok([]), pickFolder: () => ok(null), readImage: () => ok(null), saveAs: () => ok(null) },
    browser: {
      cdp: () => ok(null), settings: () => ok({}), setCookieMode: () => ok(true), clearData: () => ok(true),
      siteData: () => ok({}), clearSite: () => ok(true), extensions: () => ok([]), addExtension: () => ok(null),
      removeExtension: () => ok(true), installFromStore: () => ok(null), setLanguage: () => ok(true),
      zoomFactor: () => ok(1), saveImage: () => ok(null),
    },
    artifact: { export: () => ok(null) },
    feedback: { capture: () => ok(null), logs: () => ok(''), sysinfo: () => ok({ host: 'web' }), openLogs: () => ok(false) },
    term: {
      available: () => ok(false), cwd: () => ok(workspace), create: () => ok(null), write: noop, resize: noop,
      kill: () => ok(true), list: () => ok([]), onData: noop, onExit: noop,
      listShells: () => ok([]), getDefaultShell: () => ok(''), setDefaultShell: () => ok(true),
    },
    notify: noop,
    update: {
      state: () => ok({ status: 'idle' }), check: () => ok(null), download: () => ok(null), install: () => ok(null),
      seenUpdated: () => ok(null), dismiss: () => ok(null), open: () => ok(null), onStatus: noop,
    },
    micAccess: () => ok(false),
    onNotificationClicked: noop,
    app: {
      info: () => ok({ name: 'Kryex Code', version: 'web', platform: 'web', arch: '' }),
      zoom: noop, edit: noop, find: noop, onFound: noop, showLogs: noop, copyInstallId: noop, diagnostic: () => ok(null),
      netLog: () => ok(null), clearCacheRestart: () => location.reload(), resetAppData: () => ok(null),
      setNativeMenu: noop, onMenuAction: noop,
    },
  };

  /* ── Desktop-only areas: a short note instead of an empty screen ────── */
  const DESKTOP_ONLY = [
    ['#toggle-browser', 'The built-in browser runs in Kryex Code desktop.'],
    ['#mic-btn', 'Voice input is in Kryex Code desktop.'],
  ];
  document.addEventListener('click', (e) => {
    for (const [sel, text] of DESKTOP_ONLY) {
      const hit = e.target.closest?.(sel);
      if (hit) { e.preventDefault(); e.stopImmediatePropagation(); banner(text); setTimeout(() => banner(''), 2600); return; }
    }
  }, true);

  connect();
})();
