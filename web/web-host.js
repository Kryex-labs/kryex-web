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
  document.documentElement.dataset.kxMode = MODE;          // web.css: the Chat / Code switch and what each shows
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

  // Like Electron (which sends backend-ready only after did-finish-load): nothing from the machine reaches the app
  // until the page has fully loaded, so every module is listening first. The connection itself opens earlier, so the
  // machine wakes while the page loads.
  let pageLoaded = document.readyState === 'complete';
  const held = [];
  if (!pageLoaded) {
    window.addEventListener('load', () => setTimeout(() => {
      pageLoaded = true;
      held.splice(0).forEach(deliver);
      setTimeout(openFromSnapshot, SNAP_AFTER_MS);
    }, 20), { once: true });
  }

  /* ── Instant start ──────────────────────────────────────────────────────
     A machine that was stopped takes ~13 s to come back (Google attaches its private disk). Rather than a skeleton for
     that long, the app opens at once on the last answers this browser saw to a few READ-ONLY startup calls (sessions,
     models, account, home), with a note that the machine is starting. When the real machine says "ready", every module
     reloads live data (they all listen for backend-ready). Nothing that changes anything is ever answered from here:
     those calls wait for the machine. Kept per account (the page names an opaque account tag; no tag, no copy) and
     wiped on sign-out. */
  const SNAP_AFTER_MS = 800;                     // a running machine is usually ready before this
  const SNAP_MAX_BYTES = 400 * 1024;
  const SNAP_PATHS = new Set(['/code/sessions/list', '/models/list', '/models/version', '/account/state',
    '/code/home/summary', '/code/home/git', '/secrets/status', '/code/usage/dashboard', '/code/artifact/list',
    '/account/rating-config', '/account/reports-unread', '/account/usage-decisions', '/code/processes/list',
    '/code/memory/state', '/code/resume_notifications', '/code/held_calls', '/code/thinking/get', '/gateway/policy']);
  const ACCOUNT = (document.querySelector('meta[name="kx-account"]') || {}).content || '';
  const SNAP_KEY = ACCOUNT ? `snap:${ACCOUNT}` : '';
  let snap = SNAP_KEY ? store.get(SNAP_KEY, {}) : {};
  if (!snap || typeof snap !== 'object') snap = {};
  const snapAsked = new Map();                   // rpc id -> snapshot key, to remember the live answer
  let fromSnapshot = false;                      // the app opened on the copy; the machine isn't ready yet
  const snapKey = (m) => `${m.method || 'POST'} ${m.path} ${JSON.stringify(m.body ?? null)}`.slice(0, 600);
  function remember(key, body) {
    snap[key] = body;
    let text = JSON.stringify(snap);
    while (text.length > SNAP_MAX_BYTES && Object.keys(snap).length > 1) {
      delete snap[Object.keys(snap)[0]];
      text = JSON.stringify(snap);
    }
    if (SNAP_KEY) store.set(SNAP_KEY, snap);
  }
  function forgetAll() {
    try { Object.keys(localStorage).filter((k) => k.startsWith(STORE + 'snap:')).forEach((k) => localStorage.removeItem(k)); } catch { /* ignore */ }
  }

  const stats = { delivered: 0, heldMax: 0, early: 0, readyIn: 0, sent: 0, opens: 0, closes: [], fromSnapshot: 0 };
  Object.defineProperty(window, '__kxWeb', { value: Object.freeze({ get stats() { return { ...stats,
    listeners: listeners.length, held: held.length, pageLoaded, ws: ws ? ws.readyState : -1 }; } }) });

  function deliver(line) {
    if (!pageLoaded) { held.push(line); stats.heldMax = Math.max(stats.heldMax, held.length); return; }
    stats.delivered++;
    if (line.indexOf('backend-ready') !== -1) stats.readyIn++;
    if (!listeners.length) { early.push(line); stats.early++; return; }
    // Every subscriber gets every frame (a later subscriber still gets what arrived before it subscribed: `early`).
    for (const cb of listeners) { try { cb(line); } catch (e) { console.error(e); } }
  }

  function banner(text) {
    if (!document.body) {                       // the connection starts in <head>, before <body> exists
      document.addEventListener('DOMContentLoaded', () => banner(text), { once: true });
      return;
    }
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

  function openFromSnapshot() {
    if (ready || fromSnapshot || !Object.keys(snap).length) return;
    fromSnapshot = true;
    banner('Starting your Kryex cloud machine…');
    deliver(JSON.stringify({ type: 'host_event', event: 'backend-ready' }));   // the app opens; calls below answered from the copy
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
      stats.opens++;
      backoff = 800;
      banner('');
      for (const f of outbox.splice(0)) ws.send(f);
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data !== 'string') return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg && msg.type === 'host_event' && msg.event === 'backend-ready') {
        ready = true;
        if (fromSnapshot) { fromSnapshot = false; banner(''); }   // live now: every module reloads on this event
      }
      if (msg && msg.id && (msg.type === 'response' || msg.type === 'error' || msg.type === 'stream_end')) {
        pending.delete(msg.id);
        const key = snapAsked.get(msg.id);
        if (key) {
          snapAsked.delete(msg.id);
          if (msg.type === 'response' && (msg.status ?? 200) === 200 && ev.data.length < SNAP_MAX_BYTES / 2) remember(key, msg.body);
        }
      }
      deliver(ev.data);
    };
    ws.onclose = (ev) => {
      stats.closes.push(ev.code);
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
          forgetAll();
          fetch('/api/signout', { method: 'POST', credentials: 'same-origin' })
            .finally(() => location.replace('/signin'));
          if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200, body: { ok: true } }));
          return;
        }
        if (/^\/account\/(signin|signin-browser|signup|oauth|verify-otp)$/.test(msg.path || '')) {
          location.href = `/signin?next=${encodeURIComponent(location.pathname)}`;
          return;
        }
        if (SNAP_PATHS.has(msg.path) && msg.id) {
          const key = snapKey(msg);
          if (fromSnapshot && !ready && Object.prototype.hasOwnProperty.call(snap, key)) {
            stats.fromSnapshot++;
            deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200, body: snap[key] }));
            return;                        // the live answer comes when the machine's ready event makes it reload
          }
          snapAsked.set(msg.id, key);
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

  /* ── Chat: the sidebar's "No workspace" group is simply the person's chats ── */
  if (MODE === 'chat') {
    const rename = () => {
      for (const el of document.querySelectorAll('.sess-group-name')) {
        if (el.textContent.trim().toLowerCase() === 'no workspace') el.textContent = 'Chats';
      }
    };
    document.addEventListener('DOMContentLoaded', () => {
      const list = document.querySelector('.session-scroll');
      if (list) new MutationObserver(rename).observe(list, { childList: true, subtree: true });
      rename();
    }, { once: true });
  }

  /* ── Sidebar head + session title ───────────────────────────────────────
     The sidebar's own close button works the title bar's toggle (the app's single owner of that state). The title
     shows only once the session has a real name: no "New session" placeholder over an empty conversation. */
  const narrow = window.matchMedia('(max-width: 760px)');
  const app = () => document.getElementById('app');
  const closeSidebar = () => { if (!app()?.classList.contains('sidebar-collapsed')) document.getElementById('toggle-sidebar')?.click(); };
  document.addEventListener('click', (e) => {
    if (e.target.closest?.('.kxw-side-toggle')) document.getElementById('toggle-sidebar')?.click();
    else if (narrow.matches && (e.target.closest?.('.kxw-scrim') || e.target.closest?.('.kxw-side .sess-item-main'))) {
      setTimeout(closeSidebar, 0);            // a phone: picking a session (or tapping outside) closes the drawer
    }
  });
  // A phone starts with the conversation, the sidebar closed (the drawer opens from the title bar's button).
  const startClosedOnPhones = () => { if (narrow.matches) closeSidebar(); };
  document.addEventListener('DOMContentLoaded', () => {
    const scrim = document.createElement('div');
    scrim.className = 'kxw-scrim';
    scrim.setAttribute('aria-hidden', 'true');
    app()?.appendChild(scrim);
    startClosedOnPhones();
  }, { once: true });
  window.addEventListener('load', startClosedOnPhones, { once: true });
  document.addEventListener('DOMContentLoaded', () => {
    const id = document.getElementById('session-id');
    const name = id?.querySelector('.session-name');
    if (!id || !name) return;
    const sync = () => {
      const t = name.textContent.trim();
      id.toggleAttribute('data-kx-untitled', !t || /^new (session|chat)$/i.test(t));
    };
    new MutationObserver(sync).observe(name, { childList: true, characterData: true, subtree: true });
    sync();
  }, { once: true });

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

  // Connect at once, so the machine wakes and the link is up while the app's scripts load. Nothing it sends reaches the
  // app before the page has loaded (`held` above), so modules that subscribe late still get "backend-ready".
  connect();
})();
