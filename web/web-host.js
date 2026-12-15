/* Kryex Code on the web — the browser's stand-in for Electron.

   The page around this script is the REAL Kryex Code renderer (kryex-code-main prototype/, copied in by
   scripts/build_web.py). On the desktop, Electron's preload provides window.kryex and main.js relays the
   renderer's frames to the Python backend. Here this file provides window.kryex and relays the same frames over
   one WebSocket to the broker (same origin, signed-in cookie), which relays them to this person's own cloud
   machine (a sandbox running the same backend).

   /chat  -> a session with no project folder (the desktop's "No workspace"): conversation, research,
             connectors, documents, artifacts.
   /code  -> a session in a GitHub repo cloned into the cloud machine. While Code on the web is off (the broker's
             WEB_CODE; <meta name="kx-code" content="off">) no machine exists: /code shows where Code went, with the
             desktop app's download and the person's own projects to take away (codeMoved below).

   Safety: only `rpc` frames go to the backend; links open in a new tab (http/https only, noopener); nothing
   here can reach anything but this origin. */
(() => {
  'use strict';

  // Chat or Code. Switching between them happens IN this page (switchMode below), never by loading another one: a
  // reload would cut every running answer off from the page that shows it.
  let MODE = location.pathname.startsWith('/code') ? 'code' : 'chat';
  document.documentElement.dataset.kxMode = MODE;          // web.css: the Chat / Code switch and what each shows
  const CODE_OFF = document.querySelector('meta[name="kx-code"]')?.content === 'off';   // broker/app.py WEB_CODE
  if (CODE_OFF) document.documentElement.dataset.kxCode = 'off';
  // This page's own id: if its connection drops and comes back, the machine hands it whatever its running answers
  // said meanwhile (sandbox/sandboxd.py), instead of dropping them.
  const PAGE_ID = (() => { try { return crypto.randomUUID().replace(/-/g, ''); } catch { return String(Math.random()).slice(2) + Date.now(); } })();
  const DATA = '/data';
  const NO_WORKSPACE = `${DATA}/roaming/Kryex/kryex_local_session`;   // the backend's own default sandbox
  const REPOS = `${DATA}/workspace`;
  // Multi-session: a session Kryex starts to EDIT works in its own git worktree of the project, on its own branch, made
  // by the machine's backend under its data folder (multi_session.worktrees_root) -- a Code session like its parent.
  // Until 2026-11-28 those children were counted as "not Code" here and vanished from the Code list.
  const WORKTREES = `${DATA}/roaming/Kryex/worktrees`;
  const inProject = (p) => { const v = String(p || ''); return v === REPOS || v.startsWith(`${REPOS}/`) || v.startsWith(`${WORKTREES}/`); };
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
  // Chat runs on Kryex Cloud's chat service, never on a machine: in Chat the machine is started only when something
  // that only a machine can do is used (see "Chat without a machine" below). Code always has one.
  let machineWanted = MODE === 'code' && !CODE_OFF;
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
      if (!machineWanted) chatOpened(); else setTimeout(openFromSnapshot, SNAP_AFTER_MS);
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
  // What the person sees until their cloud machine answers (instant sign-in: they're signed in already, the machine is
  // being started and signed in as them -- broker/app.py setup_machine). Never a blank wait.
  const SETUP_TEXT = (() => {
    let just = 0;
    try { just = Number(sessionStorage.getItem('kx-just-signed-in')) || 0; sessionStorage.removeItem('kx-just-signed-in'); } catch { /* storage blocked */ }
    return Date.now() - just < 120000 ? 'Signed in. Setting up your workspace — this takes a few seconds…'
                                      : 'Opening your Kryex workspace…';
  })();
  let fromSnapshot = false;                      // the app opened on the copy; the machine isn't ready yet
  const snapKey = (m) => `${MODE} ${m.method || 'POST'} ${m.path} ${JSON.stringify(m.body ?? null)}`.slice(0, 600);

  /* ── Chat and Code keep separate session lists ──────────────────────────
     Same account, same machine, two audiences: Chat is plain conversations (no project), Code is work in a GitHub
     repo cloned under REPOS. The sidebar's list is split by the app itself (chat-code.js, with isCodeSession below);
     only the home page's summary is narrowed here. */
  const isCodeSession = (s) => inProject(s && (s.group_repo_path || s.repo_path || s.work_path))
    || String((s && s.repo_path) || '') === REPOS;
  const MODE_FILTERED = new Set(['/code/home/summary']);
  const modeAsked = new Map();                   // rpc id -> path whose answer is filtered for this tab
  function forThisTab(body) {
    if (!body || !Array.isArray(body.sessions)) return body;
    const want = MODE === 'code';
    return { ...body, sessions: body.sessions.filter((x) => isCodeSession(x) === want) };
  }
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
    try { window.__kryexChatStartForget?.(); } catch { /* ignore */ }   // Chat's asked-before / picks (chat-start.js)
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

  // The cloud machine says it isn't signed in as this person (its sign-in lapsed or was revoked): on the web, signing
  // in is app.kryexlabs.com's own page, never the desktop app's popup. Sign out of the web app (or /signin would send a
  // still-valid cookie straight back here) and sign in again, which signs the machine in. At most once a minute, so a
  // machine that can't be signed in shows a message instead of looping.
  function reauth(reason) {
    // A reason the machine gave (a refused sign-in) is shown on the sign-in page; a plain "sign in again" isn't news.
    const why = String(reason || '');
    if (why && !/^(sign in again|signed out)$/i.test(why)) {
      try { sessionStorage.setItem('kx-signin-msg', why.slice(0, 200)); } catch { /* storage blocked */ }
    }
    let last = 0;
    try { last = Number(localStorage.getItem(STORE + 'reauth')) || 0; } catch { /* storage blocked */ }
    if (Date.now() - last < 60000) {
      banner('Your Kryex cloud machine couldn’t sign in. Reload the page, or sign out and in again.');
      return;
    }
    try { localStorage.setItem(STORE + 'reauth', String(Date.now())); } catch { /* storage blocked */ }
    forgetAll();
    fetch('/api/signout', { method: 'POST', credentials: 'same-origin' })
      .finally(() => location.replace(`/signin?next=${encodeURIComponent(signinNext())}`));
  }
  // Once after the machine was replaced by a newer image (broker/gke.py): say what that meant.
  window.addEventListener('kryex:backend-ready', () => {
    if (fromSnapshot || !machineWanted) return;     // asking would start a machine Chat doesn't need
    fetch('/api/machine', { credentials: 'same-origin' }).then((r) => r.json()).then((j) => {
      const at = Number(j && j.updated_at) || 0;
      let seen = 0;
      try { seen = Number(localStorage.getItem(STORE + 'updated-seen')) || 0; } catch { /* storage blocked */ }
      if (!at || at <= seen || Date.now() / 1000 - at > 6 * 3600) return;
      try { localStorage.setItem(STORE + 'updated-seen', String(at)); } catch { /* storage blocked */ }
      const n = document.createElement('div');
      n.className = 'kxw-note'; n.setAttribute('role', 'status');
      n.innerHTML = '<span>Your cloud machine was updated; anything that was running was stopped. Your files are kept.</span>'
        + '<button type="button" class="btn btn-icon" aria-label="Dismiss">×</button>';
      n.querySelector('button').addEventListener('click', () => n.remove());
      document.body.appendChild(n);
    }).catch(() => {});
  });

  window.addEventListener('kryex:account-state', (e) => {
    const st = (e && e.detail) || {};
    if (ready && !fromSnapshot && st.signed_in === false && !st.locked) reauth();
  });

  // The LATEST wanted text wins: a message deferred until <body> exists must never come back after a later call
  // cleared it (the machine can be ready while the page is still loading -- the setup note then stuck for good).
  let bannerWant = '';
  let bannerQueued = false;
  function banner(text) {
    bannerWant = text || '';
    if (!document.body || document.readyState === 'loading') {   // the connection starts in <head>, before <body> exists
      if (!bannerQueued) {
        bannerQueued = true;
        document.addEventListener('DOMContentLoaded', () => { bannerQueued = false; banner(bannerWant); }, { once: true });
      }
      return;
    }
    text = bannerWant;
    let el = document.getElementById('kx-web-banner');
    if (!text) { el?.remove(); return; }
    if (!el) {
      el = document.createElement('div');
      el.id = 'kx-web-banner';
      el.setAttribute('role', 'status');
      el.style.cssText = 'position:fixed;z-index:99999;left:50%;top:10px;transform:translateX(-50%);padding:8px 14px;'
        + 'border-radius:10px;font:500 12.5px/1.3 Inter,system-ui,sans-serif;color:var(--text-1,#eee);'
        + 'background:var(--surface-2,#1c1c1c);box-shadow:0 8px 30px rgba(0,0,0,.35),0 0 0 1px var(--line-strong,rgba(255,255,255,.12))';
      document.body.appendChild(el);
    }
    el.textContent = text;
  }

  function openFromSnapshot() {
    if (ready || fromSnapshot || !machineWanted || !Object.keys(snap).length) return;
    fromSnapshot = true;
    banner(SETUP_TEXT);
    deliver(JSON.stringify({ type: 'host_event', event: 'backend-ready' }));   // the app opens; calls below answered from the copy
  }

  function failPending(reason) {
    for (const id of pending.keys()) {
      deliver(JSON.stringify({ id, type: 'error', status: 503, error: reason }));
    }
    pending.clear();
  }

  const RECONNECT_WAIT_MS = 150 * 1000;
  let giveUp = 0;

  function connect() {
    const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws?mode=${MODE}`;
    ws = new WebSocket(url, [`kx-page.${PAGE_ID}`]);            // the page id rides in a header, never in logged URLs
    if (!ready) banner(SETUP_TEXT);                  // from the first moment, until the machine says it's ready
    ws.onopen = () => {
      stats.opens++;
      clearTimeout(giveUp); giveUp = 0;               // back in time: the machine kept this page's answers for it
      backoff = 800;
      if (ready) banner('');                          // not yet ready: the setup message stays until backend-ready
      for (const f of outbox.splice(0)) ws.send(f);
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data !== 'string') return;
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg && msg.type === 'kx_browser') { browserEvent(msg); return; }
      if (msg && msg.type === 'kx_term') { termEvent(msg); return; }
      if (msg && msg.type === 'host_event' && msg.event === 'backend-ready') {
        ready = true;
        fromSnapshot = false;
        banner('');                                    // live now: every module reloads on this event
      }
      let line = ev.data;
      if (msg && msg.id && modeAsked.has(msg.id) && msg.type === 'response') {
        modeAsked.delete(msg.id);
        msg.body = forThisTab(msg.body);
        line = JSON.stringify(msg);
      }
      if (msg && msg.id && (msg.type === 'response' || msg.type === 'error' || msg.type === 'stream_end')) {
        pending.delete(msg.id);
        const key = snapAsked.get(msg.id);
        if (key) {
          snapAsked.delete(msg.id);
          if (msg.type === 'response' && (msg.status ?? 200) === 200 && line.length < SNAP_MAX_BYTES / 2) remember(key, msg.body);
        }
      }
      deliver(line);
    };
    ws.onclose = (ev) => {
      stats.closes.push(ev.code);
      ws = null;
      const why = 'The connection to your Kryex cloud machine was interrupted. Try again in a moment.';
      if (ev.code === 4401) { failPending(why); reauth(ev.reason); return; }
      if (ev.code === 4429) { failPending(why); banner(ev.reason || 'Too many open sessions. Close one and reload.'); return; }
      // Don't give up on running answers yet: if the link comes back within RECONNECT_WAIT_MS, the machine hands this
      // page what they said meanwhile (sandboxd keeps it for 3 minutes). Only then are they reported as cut off.
      if (!giveUp) giveUp = setTimeout(() => { giveUp = 0; failPending(why); }, RECONNECT_WAIT_MS);
      banner(ready ? 'Reconnecting to your Kryex cloud…' : SETUP_TEXT);
      setTimeout(connect, backoff);
      backoff = Math.min(backoff * 1.8, 15000);
    };
  }

  /* ── Chat without a machine ──────────────────────────────────────────────
     A Chat session's requests (its list, messages, replies, Stop, Send now, artifacts, files) go to Kryex Cloud's chat
     service: the app's own chat-cloud.js routes them to window.__kryexChatCloudHost below, which goes through this
     site's broker (broker/chat.py signs them for the signed-in person). So in Chat the page never starts a machine:
       * no machine connection at load; the app opens at once (backend-ready from here);
       * the startup requests about the account and models are answered from the cloud (/api/chat/bootstrap), and the
         ones about what only a machine has (its terminals, processes, files on disk, plugins...) get the empty answer
         a machine with nothing would give;
       * anything else -- Code, or a page that needs the machine -- starts it on demand, exactly as before.
     Earlier chats on the person's machine are brought over once (/api/chat/import-earlier) and appear in the list. */
  const BOOT = new Set(['/account/state', '/models/list', '/models/version', '/app/edition', '/secrets/status',
    '/gateway/policy', '/code/thinking/get']);
  const QUIET = new Set(['/health', '/code/sandbox/status', '/code/processes/list', '/kxweb/term/list', '/code/home/summary',
    '/code/home/git', '/code/usage/dashboard', '/code/memory/state', '/code/resume_notifications', '/code/held_calls',
    '/code/family/statuses', '/code/share/inbox', '/code/import/scan', '/plugins/marketplaces', '/plugins/installed',
    '/account/signed-out-notice', '/account/usage-decisions',
    // data.js sends this on every window focus / network back / wake from sleep to renew the DESKTOP's licence; the
    // web's sign-in is the site's own cookie. Unanswered here it started a machine each time a Chat tab got focus back.
    '/account/wake']);
  // Account features a Chat page uses, answered by the cloud in the desktop backend's own shapes (no machine).
  const PROFILE_CHANGES = new Set(['/account/profile', '/account/avatar', '/account/avatar-remove']);
  const CHAT_ACCOUNT = new Set(['/account/rating-config', '/account/rating', '/account/rating-comment',
    '/account/request-access', '/account/limits', '/account/feedback',
    // Settings in Chat, answered by the cloud (app/chat/account_rpc.py) instead of starting a machine: Account (and the
    // photo), My requests, My reports, Usage, the global instructions (kept on the account: the machine's file never
    // reached Chat) and the organization's content.
    '/account/details', '/account/profile', '/account/avatar', '/account/avatar-remove', '/account/refresh',
    '/account/reset-learned', '/account/requests', '/account/requests-withdraw', '/account/reports',
    '/account/reports-unread', '/account/reports-seen', '/account/ratings', '/account/usage', '/account/covered',
    '/code/global_instructions/get', '/code/global_instructions/save', '/code/org/content',
    // Settings > Connectors (the person's connectors, their organization's sign-ins, their own MCP servers). Settings
    // preloads this list the first time it opens, so it was the first thing that started a machine.
    '/connectors/list', '/connectors/version', '/connectors/connect', '/connectors/install', '/connectors/status',
    '/connectors/disconnect', '/personal-mcp/list', '/personal-mcp/add', '/personal-mcp/update', '/personal-mcp/refresh',
    '/personal-mcp/remove',
    // Settings > Skills: the person's own, their organization's and Kryex's built-in skills, kept with the account
    '/code/skills/list', '/code/skills/save', '/code/skills/delete', '/code/skills/toggle', '/code/skills/extract_file',
    '/code/org/suggest_skill']);
  // Code-only lists a Settings page reads (Memory's per-repository rules and instructions, the sandbox retention):
  // nothing to show in Chat, and no reason to start a machine for it.
  const CHAT_EMPTY = {
    '/code/sandbox/retention/get': { days: 30 }, '/code/behavioral_rules/list_repos': { repos: [] },
    '/code/behavioral_rules/list_rules': { rules: [] }, '/code/project_instructions/list_repos': { repos: [] },
    '/code/project_instructions/get': { exists: false, content: '' }, '/plugins/installed': { plugins: [] },
    // Settings > Connections (the organization's MCP connections Code uses): preloaded when Settings opens; hidden in Chat.
    '/mcp/manifest': { granted: [], no_access: [] },
  };
  // Remembered by this browser (a machine kept them in its models.json): the picked model, effort, show-thinking.
  const PREFS = 'chat-prefs';
  const prefs = () => store.get(PREFS, {}) || {};
  const setPref = (k, v) => { const p = prefs(); p[k] = v; store.set(PREFS, p); };
  function answerHere(path, body) {
    const b = body && typeof body === 'object' ? body : {};
    if (path === '/models/set-active') {
      if (b.id && !b.conv_id) setPref('active', String(b.id));      // a conversation's own pick rides with it
      return { ok: true, compressed_now: false };
    }
    if (path === '/models/set-effort') {
      const e = prefs().effort || {};
      if (b.id) e[String(b.id)] = String(b.level || '');
      setPref('effort', e);
      return { ok: true };
    }
    if (path === '/code/thinking/set') { setPref('show_thinking', !!b.show); return { show: !!b.show }; }
    if (path === '/plugins/commands') return { ok: true, commands: [] };
    return null;
  }
  function withPrefs(path, body) {
    const p = prefs();
    if (path === '/models/list' && body && Array.isArray(body.models)) {
      const ids = new Set(body.models.map((m) => m.id));
      const out = { ...body, effort_by_model: { ...(body.effort_by_model || {}), ...(p.effort || {}) } };
      if (p.active && ids.has(p.active)) out.active_code_id = out.active_ask_id = p.active;
      return out;
    }
    if (path === '/code/thinking/get' && typeof p.show_thinking === 'boolean') return { show: p.show_thinking };
    return body;
  }
  const noMachine = () => CODE_OFF || (MODE === 'chat' && !machineWanted);
  let boot = null, bootAt = 0;
  const bootAnswers = () => (boot = boot || (bootAt = Date.now(), fetch('/api/chat/bootstrap', { credentials: 'same-origin' }))
    .then(async (r) => {
      if (r.status === 401) { reauth(); return {}; }
      return r.ok ? r.json() : {};
    }).catch(() => ({})));
  // Another tab (or computer) may have changed the account's models -- a disconnect, a new connection, models added or
  // removed. This tab only re-reads them when it changes something itself, so coming back to it after a while takes a
  // fresh copy: the new /models/version makes models.js reload its list (its 3-second check).
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && (MODE === 'chat' || CODE_OFF) && boot && Date.now() - bootAt > 30000) freshBoot();
  });
  function ensureMachine(why) {
    if (machineWanted || CODE_OFF) return;
    machineWanted = true;
    stats.machineFor = String(why || '').slice(0, 80);
    connect();
  }
  function chatOpened() {
    bootAnswers();                                                    // the startup answers, fetched once
    deliver(JSON.stringify({ type: 'host_event', event: 'backend-ready' }));
    setTimeout(importEarlier, 1500);
  }
  function importEarlier() {
    fetch('/api/chat/import-earlier', { method: 'POST', credentials: 'same-origin' }).then((r) => r.json()).then((j) => {
      if (j && j.imported > 0) window.__kryexReloadSessions?.();
      else if (j && j.pending) setTimeout(importEarlier, 20000);
    }).catch(() => {});
  }
  // The person's own keys saved to the account (/api/chat/keys -> the cloud). Removing one of their models in
  // Settings > Models takes it off that key (the key goes when its last model does) -- in Chat that's the account,
  // never a machine. The startup answers are read again so the model list shows the change.
  // Where sign-in returns to: this page, keeping OpenRouter's ?code=&state= when Connect OpenRouter brought the person
  // back here (signin.js accepts exactly that, nothing else).
  function signinNext() {
    const q = new URLSearchParams(location.search), code = q.get('code') || '', state = q.get('state') || '';
    const safe = (v) => /^[A-Za-z0-9._~-]{1,512}$/.test(v);
    return location.pathname + (safe(code) && safe(state) ? `?code=${code}&state=${state}` : '');
  }
  async function keysFetch(path, method, body) {
    const r = await fetch(`/api/chat/${path}`, { method: method || 'GET', credentials: 'same-origin',
      headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
    let j = {};
    try { j = await r.json(); } catch { j = {}; }
    if (r.status === 401) reauth();
    return { status: r.status, body: j };
  }
  const freshBoot = () => { boot = null; return bootAnswers(); };
  async function removeOwnModel(id) {
    const m = /^own:([0-9a-f-]{36}):(.+)$/.exec(String(id || ''));
    if (!m) return { status: 400, body: { ok: false, error: 'Not a saved-key model.' } };
    const r = await keysFetch(`keys/${m[1]}`, 'PATCH', { remove: [m[2]] });
    await freshBoot();
    if (r.status === 404) return { status: 200, body: { ok: true } };              // already gone
    if (r.status !== 200) {
      const d = r.body && r.body.detail;
      return { status: 200, body: { ok: false, error: (typeof d === 'string' && d) || (d && d.message) || 'Couldn\u2019t remove it.' } };
    }
    return { status: 200, body: { ok: true } };
  }
  // Settings > Models' Add model form in Chat: the key goes to the person's Kryex account (the cloud seals it), for the
  // providers Kryex Chat can call; never to a machine. Several models picked from one key's list share one saved key
  // (remembered for this page only, by provider + key, so the key itself is never stored here). Other kinds (local
  // models, custom endpoints, Azure, Bedrock, Vertex) say plainly that they work in the desktop app.
  const CHAT_KEY_PROVIDERS = {
    anthropic: 'https://api.anthropic.com/v1/messages', openai: 'https://api.openai.com/v1', openrouter: 'https://openrouter.ai/api/v1',
    gemini: 'https://generativelanguage.googleapis.com', mistral: 'https://api.mistral.ai/v1', deepseek: 'https://api.deepseek.com',
    groq: 'https://api.groq.com/openai/v1', together: 'https://api.together.ai/v1', fireworks: 'https://api.fireworks.ai/inference/v1',
    cohere: 'https://api.cohere.ai/compatibility/v1', xai: 'https://api.x.ai/v1', perplexity: 'https://api.perplexity.ai',
    cerebras: 'https://api.cerebras.ai/v1', deepinfra: 'https://api.deepinfra.com/v1/openai', nvidia: 'https://integrate.api.nvidia.com/v1',
    hopscotch: 'https://api.hopscotchlabs.ai/v1',
  };
  const NOT_IN_CHAT = 'On the web, Chat can use keys for Anthropic, OpenAI, OpenRouter, Hopscotch, Google Gemini, Mistral, DeepSeek, Groq, '
    + 'Together AI, Fireworks AI, Cohere, xAI, Perplexity, Cerebras, DeepInfra and NVIDIA at their own addresses. '
    + 'This one works in the Kryex desktop app.';
  const savedThisPage = new Map();                    // provider + key fingerprint -> saved key id (this page only)
  async function keyPrint(provider, key) {
    const d = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(`${provider}\n${key}`));
    return btoa(String.fromCharCode(...new Uint8Array(d))).slice(0, 22);
  }
  const officialBase = (provider, base) => {
    const b = String(base || '').trim().replace(/\/+$/, '');
    return !b || b === CHAT_KEY_PROVIDERS[provider].replace(/\/+$/, '');
  };
  // The desktop's OpenRouter page (models.js) asks its backend for these; in Chat the account answers: the key stays in
  // the cloud, the page works by the account key's id.
  const ACCOUNT_CARD = new Set(['/models/account-key-sync', '/models/account-key-remove', '/models/openrouter-account',
    '/models/list-price']);
  async function accountKeyIdFor(id) {
    const m = /^own:([0-9a-f-]{36}):/.exec(String(id || ''));
    if (m) return m[1];      // any provider's saved key (OpenRouter, Hopscotch): the cloud answers for that key
    const list = await keysFetch('keys');                 // the account's OpenRouter connection (one per account)
    const k = ((list.body && list.body.keys) || []).find((x) => x.provider === 'openrouter');
    return k ? k.id : '';
  }
  async function chatModelsCall(path, body) {
    const b = body && typeof body === 'object' ? body : {};
    if (path === '/models/account-key-sync') {
      const kid = await accountKeyIdFor(b.id);
      if (!kid) return { ok: false, code: 'no_key', error: 'There is no OpenRouter connection on your account.' };
      const list = await keysFetch('keys');
      const k = ((list.body && list.body.keys) || []).find((x) => x.id === kid);
      return { ok: true, account_key_id: kid, models: k ? (k.models || []).length : 0, capped: false };
    }
    if (path === '/models/account-key-remove') {
      const kid = await accountKeyIdFor(b.id);
      if (!kid) return { ok: true, removed: false };
      const r = await keysFetch(`keys/${kid}`, 'DELETE');
      await freshBoot();
      return r.status === 200 ? { ok: true, removed: true } : { ok: false, code: 'cloud_error', error: 'Couldn\u2019t disconnect. Try again.' };
    }
    if (path === '/models/openrouter-account') {
      let kid = await accountKeyIdFor(b.id);
      if (!kid) return { ok: false, error: 'There is no OpenRouter connection on your account.' };
      let r = await keysFetch(`keys/${kid}/account`);
      if (r.status === 404) {
        // This page's list still names a connection that was disconnected (here or in another tab): refresh the list
        // and use the account's current OpenRouter connection, if there is one.
        freshBoot();
        const now = await accountKeyIdFor('');
        if (!now) return { ok: false, error: 'There is no OpenRouter connection on your account.' };
        if (now !== kid) { kid = now; r = await keysFetch(`keys/${kid}/account`); }
      }
      return (r.body && typeof r.body.ok === 'boolean') ? r.body : { ok: false, error: 'Couldn\u2019t reach OpenRouter right now.' };
    }
    if (path === '/models/list-price') return { ok: true, price: null };
    if (path === '/models/discover' && String(b.provider || '').toLowerCase() === 'openrouter') {
      const r = await keysFetch('keys/openrouter/models', 'POST', {});   // OpenRouter's list is public: no key needed or sent
      return r.status === 200 && r.body && r.body.ok ? { ok: true, models: r.body.models || [] }
        : { ok: false, error: 'Couldn\u2019t load OpenRouter\u2019s models. Try again.' };
    }
    if (path === '/models/save' && b.account_key_id) {
      const kid = String(b.account_key_id);
      const m = b.model || {};
      const modelId = String(m.model_id || '').trim();
      if (!/^[0-9a-f-]{36}$/.test(kid) || !modelId) return { ok: false, error: 'Pick a model.' };
      const r = await keysFetch(`keys/${kid}`, 'PATCH', { add: [modelId] });
      await freshBoot();
      if (r.status !== 200) {
        const d = r.body && r.body.detail;
        return { ok: false, error: (typeof d === 'string' && d) || (d && d.message) || 'Couldn\u2019t add the model.' };
      }
      return { ok: true, id: `own:${kid}:${modelId}` };
    }
    if (path === '/models/test') {
      const m = b.model || {};
      const saved = /^own:([0-9a-f-]{36}):/.exec(String(b.id || m.id || ''));
      const provider = String(m.provider || '').toLowerCase();
      const key = String(m.api_key || '');
      let r;
      if (saved && (!key || key === '__MASKED__')) r = await keysFetch('keys/test', 'POST', { key_id: saved[1] });   // saved: checked in the cloud
      else {
        if (!CHAT_KEY_PROVIDERS[provider] || !officialBase(provider, m.base_url)) return { ok: false, error: NOT_IN_CHAT };
        if (!key || key === '__MASKED__') return { ok: false, error: 'Paste the API key to check it.' };
        r = await keysFetch('keys/test', 'POST', { provider, key });
      }
      return (r.body && typeof r.body.ok === 'boolean') ? r.body : { ok: false, error: 'Couldn’t check the key right now.' };
    }
    if (path === '/models/discover') {
      const m = b;
      const provider = String(m.provider || '').toLowerCase();
      if (!CHAT_KEY_PROVIDERS[provider] || !officialBase(provider, m.base_url)) return { ok: false, error: NOT_IN_CHAT };
      const key = String(m.api_key || '');
      const saved = /^own:([0-9a-f-]{36}):/.exec(String(m.id || b.clone_from || ''));
      let r;
      if ((!key || key === '__MASKED__') && saved) r = await keysFetch('keys/models', 'POST', { key_id: saved[1] });   // the account's key, opened in the cloud
      else if (!key || key === '__MASKED__') return { ok: false, error: 'Paste the API key to check it.' };
      else r = await keysFetch('keys/models', 'POST', { provider, key });
      const entries = r.body && Array.isArray(r.body.entries) ? r.body.entries : null;
      const ids = (r.body && r.body.models) || [];
      if (r.status === 200 && provider === 'hopscotch' && !ids.length) return { ok: false, error: 'Hopscotch didn’t accept that key (or listed no models).' };
      return r.status === 200 ? { ok: true, models: entries || ids.map((id) => ({ id, label: id })) }
        : { ok: false, error: (r.body && (r.body.detail || r.body.error)) || 'Couldn’t list the models.' };
    }
    // /models/save
    const m = b.model || {};
    if (String(m.id || '').startsWith('own:')) return { ok: false, error: 'To change a saved key’s models, remove the model and add it again.' };
    const provider = String(m.provider || '').toLowerCase();
    if (!CHAT_KEY_PROVIDERS[provider] || !officialBase(provider, m.base_url)) return { ok: false, error: NOT_IN_CHAT };
    const modelId = String(m.model_id || '').trim();
    if (!modelId) return { ok: false, error: 'Add the model’s name.' };
    const cloneFrom = /^own:([0-9a-f-]{36}):/.exec(String(b.clone_from || ''));
    const key = String(m.api_key || '');
    let kid = cloneFrom ? cloneFrom[1] : '';
    if (!kid) {
      if (!key || key === '__MASKED__') return { ok: false, error: 'Paste the API key.' };
      kid = savedThisPage.get(await keyPrint(provider, key)) || '';
    }
    let r;
    if (kid) {                                         // one more model on a key already saved
      const list = await keysFetch('keys');
      const k = ((list.body && list.body.keys) || []).find((x) => x.id === kid);
      if (!k) return { ok: false, error: 'That saved key isn’t there any more. Add it again.' };
      const models = [...new Set([...(k.models || []), modelId])];
      r = await keysFetch(`keys/${kid}`, 'PATCH', { models });
    } else {
      r = await keysFetch('keys', 'POST', { provider, key, models: [modelId], label: String(m.label || '').slice(0, 80) });
      if (r.status === 200 && r.body && r.body.id) savedThisPage.set(await keyPrint(provider, key), r.body.id);
      kid = (r.body && r.body.id) || '';
    }
    await freshBoot();
    if (r.status !== 200) {
      const d = r.body && r.body.detail;
      return { ok: false, error: (d && typeof d === 'object' && d.message) || (typeof d === 'string' && d) || 'Couldn’t save the key.' };
    }
    return { ok: true, id: `own:${kid}:${modelId}` };
  }
  async function chatFetch(p, body, accept) {        // p: the app's own request path, e.g. "code/sessions/list"
    return fetch(`/api/chat/rpc/${p}`, { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(accept ? { Accept: accept } : {}) }, body: JSON.stringify(body || {}) });
  }
  window.__kryexChatCloudHost = {
    active: () => MODE === 'chat',
    listFromCloud: () => true,
    // Connect OpenRouter (openrouter-connect.js): the one-time code + verifier go to the cloud, which makes and keeps
    // the key; the model list is read again so the new models are there.
    openrouterConnect: async (code, verifier) => {
      const r = await keysFetch('keys/openrouter', 'POST', { code, code_verifier: verifier });
      if (r.status === 200) await freshBoot();
      return r;
    },
    // Connect OpenRouter waiting with the ACCOUNT (a new OpenRouter user may take a while, or finish in another tab):
    // the cloud makes the sign-in, finishes it from any tab, and says on return whether one is still waiting.
    openrouterStart: (b) => keysFetch('keys/openrouter/start', 'POST', b || {}),
    openrouterComplete: async (code, state) => {
      const r = await keysFetch('keys/openrouter/complete', 'POST', { code, state });
      if (r.status === 200) await freshBoot();
      return r;
    },
    openrouterPending: () => keysFetch('keys/openrouter/pending', 'POST', {}),
    openrouterDismiss: () => keysFetch('keys/openrouter/dismiss', 'POST', {}),
    personalKeysAllowed: async () => !!(((await bootAnswers())['/models/list'] || {}).local_models_enabled),
    // The cloud says whether this person gets the once-only note (staff first, then everyone: KRYEX_OPENROUTER_NOTE).
    openrouterNote: async () => !!(((await bootAnswers())['/models/list'] || {}).openrouter_note),
    noWorkspacePath: () => NO_WORKSPACE,
    call: async (p, body) => {
      const r = await chatFetch(p, body);
      let j = {};
      try { j = await r.json(); } catch { j = {}; }
      if (r.status === 401) reauth();
      return { status: r.status, body: j };
    },
    stream: async (p, body, onChunk) => {
      const r = await chatFetch(p, body, 'text/event-stream');
      if (!r.ok || !r.body) {
        let j = {};
        try { j = await r.json(); } catch { j = {}; }
        if (r.status === 401) reauth();
        return { status: r.status, body: { error: (typeof j.detail === 'string' && j.detail) || j.error || `Request failed (${r.status})`, ...j } };
      }
      const rd = r.body.getReader();
      const dec = new TextDecoder();
      for (;;) {
        const { done, value } = await rd.read();
        if (done) break;
        onChunk(dec.decode(value, { stream: true }));
      }
      return { status: 200 };
    },
  };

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
          location.href = `/signin?next=${encodeURIComponent(signinNext())}`;
          return;
        }
        // Preferences that follow the account (prefs-sync.js): the cloud keeps them, in Chat and in Code alike.
        // ...and what Kryex remembers about the person (Settings > Memory; app/chat/memory.py).
        // ...and the mic (stream.js dictation): the browser records, Kryex Cloud transcribes (app/chat/rpc.py
        // code/voice/transcribe_groq, the same Groq call and limits as the desktop app). No machine: dictating in Code
        // never waits for one to start.
        if (msg.path === '/account/prefs' || msg.path === '/account/prefs-set' || /^\/code\/chat_memory\/[a-z]+$/.test(msg.path || '')
            || msg.path === '/code/voice/transcribe_groq') {
          window.__kryexChatCloudHost.call(msg.path.replace(/^[/]/, ''), msg.body || {})
            .then((r) => { if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: r.status, body: r.body })); },
                  () => { if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 502, body: { ok: false } })); });
          return;
        }
        // The desktop app lists the person's cloud sessions beside its own; here the sessions ARE the cloud ones.
        if (msg.path === '/cloud/sessions') {
          // Not "ok": no Kryex Cloud section here (sessions.js cloudOn), no hint either.
          if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200, body: { ok: false, code: 'web', sessions: [] } }));
          return;
        }
        // Chat: what belongs to the ACCOUNT (the model list with the person's saved keys, their model pick, adding /
        // checking / removing keys, the account answers) comes from the cloud whether or not a machine is running. A
        // machine started by something else in the page (a Settings section) answered /models/list from its own
        // models.json -- no saved keys -- and the person's models vanished seconds after connecting OpenRouter.
        if (MODE === 'chat' || CODE_OFF) {
          const id = msg.id;
          const reply = (status, body) => { if (id) deliver(JSON.stringify({ id, type: 'response', status, body })); };
          const here = answerHere(msg.path, msg.body);
          if (here) { reply(200, here); return; }
          if (msg.path === '/models/save' || msg.path === '/models/discover' || msg.path === '/models/test'
              || ACCOUNT_CARD.has(msg.path)) {
            chatModelsCall(msg.path, msg.body).then((body) => reply(200, body),
              () => reply(200, { ok: false, error: 'Kryex isn’t reachable right now. Try again in a moment.' }));
            return;
          }
          if (msg.path === '/models/delete' && /^own:/.test(String((msg.body || {}).id || ''))) {
            removeOwnModel(msg.body.id).then((r) => reply(r.status, r.body),
              () => reply(502, { ok: false, error: 'Kryex isn’t reachable right now. Try again in a moment.' }));
            return;
          }
          if (BOOT.has(msg.path)) {
            bootAnswers().then((b) => withPrefs(msg.path, (b && b[msg.path]) || {})).then((body) => reply(200, body));
            return;
          }
          if (Object.prototype.hasOwnProperty.call(CHAT_EMPTY, msg.path) && noMachine()) { reply(200, CHAT_EMPTY[msg.path]); return; }
          if (CHAT_ACCOUNT.has(msg.path)) {
            // A changed name or photo: the next /account/state (the sidebar chip, the home greeting) reads it fresh.
            const renamed = PROFILE_CHANGES.has(msg.path);
            window.__kryexChatCloudHost.call(msg.path.replace(/^\//, ''), msg.body || {})
              .then(async (r) => { if (renamed && r.status === 200) await freshBoot(); reply(r.status, r.body); },
                    () => reply(502, { ok: false, error: 'Kryex isn’t reachable right now. Try again in a moment.' }));
            return;
          }
        }
        if (noMachine()) {
          if (QUIET.has(msg.path)) {
            if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200, body: {} }));
            return;
          }
          if ((MODE === 'chat' || CODE_OFF) && window.__kxwMachineRoute?.(msg.path)) {
            // A computer-only Settings section opened from Chat: it says "Open in Code" (MACHINE_SECTIONS); nothing starts.
            if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200,
              body: { ok: false, code: 'in_code', error: CODE_OFF ? 'This is in the Kryex Code desktop app.'
                : 'This lives on your Kryex computer: open it in Code.' } }));
            return;
          }
          if (CODE_OFF) {                    // there is none: a plain "not here", at once
            if (msg.id) deliver(JSON.stringify({ id: msg.id, type: 'response', status: 200,
              body: { ok: false, code: 'desktop_app', error: 'This needs the Kryex Code desktop app.' } }));
            return;
          }
          ensureMachine(msg.path);           // something only a machine can answer: start it, as before
        }
        if (MODE_FILTERED.has(msg.path) && msg.id) modeAsked.set(msg.id, msg.path);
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

  /* ── The Code tab's browser: a <webview> backed by Chromium on the cloud machine ─────────────────────
     browser.js (tabs, address bar, every agent browser tool) drives an Electron <webview> on the desktop. Here every
     element created as <webview> gets the few things browser.js uses -- src, executeJavaScript, capturePage, getURL,
     back / forward / reload, getWebContentsId (for window.kryex.browser.cdp) and the load / navigate / title / console
     events -- forwarded to a real headless Chromium on the person's cloud machine (sandbox/kxbrowser.py, rpc
     /kxweb/browser/*). It stays a <webview> tag (browser.js's styles and selectors keep working; a custom element
     can't be named "webview"), shows that browser's live screen, and passes the person's clicks and typing to it. */
  const BROWSER_ON = true;
  const views = new Map();               // key -> element
  const viewsById = new Map();           // webContentsId -> element
  let nextViewId = 1;
  const brpc = (op, body) => (window.__rpc ? window.__rpc('POST', `/kxweb/browser/${op}`, body || {})
    : Promise.reject(new Error('The cloud machine isn’t connected yet.'))).then((r) => {
    if (r.status !== 200 || (r.body && r.body.ok === false)) throw new Error((r.body && r.body.error) || 'The cloud browser didn’t answer.');
    return r.body || {};
  });
  function browserEvent(msg) {
    const el = views.get(msg.key);
    if (el && el._kxEvent) el._kxEvent(msg);
  }

  function makeWebview(el) {
    const key = `t${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
    const id = nextViewId++;
    let url = '', back = false, fwd = false, opened = null, cast = false, size = { w: 0, h: 0 }, img = null, ro = null;
    views.set(key, el); viewsById.set(id, el);
    const setAttr = el.setAttribute.bind(el);
    // The panel reopens its tabs as the app loads -- often before the cloud machine is ready, or after it restarted.
    // Opening (and the page it should show) is retried until the machine answers, instead of failing once and
    // leaving a blank panel with a wrong "can't reach Kryex Cloud" message.
    let want = '', tries = 0, retryTimer = 0, going = false;
    const notReady = (e) => /isn.t connected yet|interrupted|didn.t answer|isn.t open|restarted/i.test(String(e && e.message));
    const retry = () => {
      if (retryTimer || !el.isConnected || tries > 40) return;
      tries++;
      retryTimer = setTimeout(() => { retryTimer = 0; open().catch(() => {}); }, Math.min(700 * tries, 5000));
    };
    const open = () => {
      if (!opened) {
        opened = brpc('open', { key }).catch((e) => { opened = null; throw e; });
        opened.then((r) => {
          tries = 0;
          cast = false; size = { w: 0, h: 0 };          // set its size and stream again
          resize();
          if (want && !going && !(r && r.existing)) brpc('navigate', { key, url: want }).catch(() => {});   // a new tab: load its page
        }, () => retry());
      }
      return opened;
    };
    // The machine (re)started: (re)open this tab there -- opening is idempotent, so a tab it still has just goes on.
    window.addEventListener('kryex:backend-ready', () => { if (el.isConnected && !fromSnapshot) { opened = null; open().catch(() => {}); } });
    // Any request answered "that tab isn't open" (the machine restarted, or the tab was closed while this element
    // was being moved): open it again and load its page, instead of staying blank.
    const call = (op, body) => brpc(op, body).catch((e) => {
      if (/isn.t open/i.test(String(e && e.message)) && el.isConnected) { opened = null; cast = false; size = { w: 0, h: 0 }; open().catch(() => {}); }
      throw e;
    });
    const fail = (u, e) => el.dispatchEvent(Object.assign(new Event('did-fail-load'),
      { errorCode: -2, errorDescription: String(e.message || '').replace(/net::ERR_[A-Z_]+/g, 'the page didn’t load'), validatedURL: u, isMainFrame: true }));
    const go = (u) => {
      if (!u || u === url) return;
      want = u;
      going = true;
      open().then(() => brpc('navigate', { key, url: u })).finally(() => { going = false; }).catch((e) => {
        if (/isn.t open|restarted/i.test(String(e && e.message))) { opened = null; open().catch(() => {}); return; }
        if (notReady(e)) return;                      // opening is being retried; it navigates to `want` once open
        fail(u, e);
      });
    };
    function resize() {
      const r = el.getBoundingClientRect();
      const w = Math.round(r.width), h = Math.round(r.height);
      const visible = w > 40 && h > 40 && el.isConnected;
      if (!opened) return;                                // after the tab is open (mount and open() call back here)
      // The page lays out at the panel's size (like the desktop's webview) and renders at this screen's pixel density,
      // and the live view streams at that real-pixel size: as sharp as the rest of the app, not a blown-up 1x picture.
      const dpr = Math.min(Math.max(window.devicePixelRatio || 1, 1), 2);
      const resized = visible && (Math.abs(w - size.w) > 2 || Math.abs(h - size.h) > 2 || dpr !== size.dpr);
      if (resized) {
        size = { w, h, dpr };
        opened.then(() => call('cdp', { key, method: 'Emulation.setDeviceMetricsOverride',
          params: { width: w, height: h, deviceScaleFactor: dpr, mobile: false } })).catch(() => { size = { w: 0, h: 0 }; });
      }
      if (visible !== cast || (visible && resized)) {
        cast = visible;
        opened.then(() => call('cast', { key, on: visible, w: Math.round(Math.max(w, 320) * dpr), h: Math.round(Math.max(h, 240) * dpr) }))
          .catch(() => { cast = false; });
      }
    }
    function mount() {
      views.set(key, el); viewsById.set(id, el);
      if (!img) {
        img = document.createElement('img');
        img.alt = ''; img.draggable = false; img.tabIndex = 0;
        img.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;object-fit:contain;object-position:top left;'
          + 'background:#fff;user-select:none;outline:none';
        el.appendChild(img);
        wireInput();
        ro = new ResizeObserver(resize);
        ro.observe(el);
      }
      const view = el.parentElement;
      if (view && !view.querySelector('.kxw-br-note')) {
        const note = document.createElement('div');
        note.className = 'kxw-br-note';
        note.textContent = 'This browser runs on your cloud machine. Sign-ins here are temporary: they’re cleared when the browser closes.';
        view.appendChild(note);
      }
      open().catch(() => {});
      resize();
    }
    function unmount() {
      setTimeout(() => {                               // moved, not removed: browser.js re-parents tabs
        if (el.isConnected) return;
        ro?.disconnect();
        views.delete(key); viewsById.delete(id);
        brpc('close', { key }).catch(() => {});
        // If this element is attached again later (the panel restores and re-parents its tabs), it must open a
        // fresh tab on the machine and load its page again, not believe the closed one is still there.
        opened = null; cast = false; size = { w: 0, h: 0 }; ro = null;
        if (img) { img.remove(); img = null; }
      }, 0);
    }
    function wireInput() {
      const at = (e) => {
        const r = img.getBoundingClientRect();
        const sx = (size.w || r.width) / r.width, sy = (size.h || r.height) / r.height;
        return { x: Math.round((e.clientX - r.left) * sx), y: Math.round((e.clientY - r.top) * sy) };
      };
      const mouse = (type, e, extra) => brpc('cdp', { key, method: 'Input.dispatchMouseEvent',
        params: { type, ...at(e), button: 'left', clickCount: 1, ...(extra || {}) } }).catch(() => {});
      img.addEventListener('mousedown', (e) => { img.focus(); mouse('mousePressed', e); e.preventDefault(); });
      img.addEventListener('mouseup', (e) => mouse('mouseReleased', e));
      let last = 0;
      img.addEventListener('mousemove', (e) => { const now = Date.now(); if (now - last > 80) { last = now; mouse('mouseMoved', e, { button: 'none' }); } });
      img.addEventListener('wheel', (e) => { e.preventDefault(); mouse('mouseWheel', e, { button: 'none', deltaX: e.deltaX, deltaY: e.deltaY }); }, { passive: false });
      img.addEventListener('keydown', (e) => {
        if (e.metaKey || (e.ctrlKey && /^[a-z]$/i.test(e.key) && !['a', 'c', 'v', 'x', 'z'].includes(e.key.toLowerCase()))) return;
        e.preventDefault();
        if (e.key.length === 1 && !e.ctrlKey && !e.altKey) {
          brpc('cdp', { key, method: 'Input.insertText', params: { text: e.key } }).catch(() => {});
          return;
        }
        const p = { key: e.key, code: e.code, windowsVirtualKeyCode: e.keyCode, modifiers: (e.altKey ? 1 : 0) | (e.ctrlKey ? 2 : 0) | (e.shiftKey ? 8 : 0) };
        brpc('cdp', { key, method: 'Input.dispatchKeyEvent', params: { type: 'keyDown', ...p } })
          .then(() => brpc('cdp', { key, method: 'Input.dispatchKeyEvent', params: { type: 'keyUp', ...p } })).catch(() => {});
      });
      img.addEventListener('paste', (e) => {
        const t = e.clipboardData?.getData('text'); if (!t) return;
        e.preventDefault(); brpc('cdp', { key, method: 'Input.insertText', params: { text: t } }).catch(() => {});
      });
    }
    Object.defineProperty(el, 'src', { configurable: true, get: () => el.getAttribute('src') || '', set: (v) => el.setAttribute('src', v) });
    el.setAttribute = (name, value) => { setAttr(name, value); if (String(name).toLowerCase() === 'src') go(String(value)); };
    Object.assign(el, {
      _key: key, _open: open, _mount: mount, _unmount: unmount,
      _kxEvent(m) {
        if (m.event === 'frame') { if (m.data && img) img.src = `data:image/jpeg;base64,${m.data}`; return; }
        if ('canGoBack' in m) back = !!m.canGoBack;
        if ('canGoForward' in m) fwd = !!m.canGoForward;
        if (m.url) { url = m.url; want = m.url; if (el.getAttribute('src') !== m.url) setAttr('src', m.url); }
        const ev = new Event(m.event);
        for (const k of ['url', 'title', 'level', 'message', 'line', 'sourceId', 'errorCode', 'errorDescription', 'validatedURL', 'isMainFrame']) {
          if (k in m) ev[k] = m[k];
        }
        el.dispatchEvent(ev);
      },
      // ── the Electron <webview> API browser.js uses ──
      getWebContentsId: () => id,
      getURL: () => url,
      canGoBack: () => back,
      canGoForward: () => fwd,
      goBack: () => { brpc('back', { key }).catch(() => {}); },
      goForward: () => { brpc('forward', { key }).catch(() => {}); },
      reload: () => { brpc('reload', { key }).catch(() => {}); },
      reloadIgnoringCache: () => { brpc('reload', { key, ignore_cache: true }).catch(() => {}); },
      openDevTools: () => { banner('Developer tools for the cloud browser are in Kryex Code desktop.'); setTimeout(() => banner(''), 2600); },
      executeJavaScript: async (code) => { await open(); return (await brpc('eval', { key, code: String(code) })).value; },
      capturePage: async () => {
        await open();
        const r = await brpc('capture', { key });
        const data = r.data || '';
        return { isEmpty: () => !data, getSize: () => ({ width: r.width || 0, height: r.height || 0 }),
                 toDataURL: () => `data:image/png;base64,${data}`, toPNG: () => data };
      },
    });
    return el;
  }

  if (BROWSER_ON) {
    const create = document.createElement.bind(document);
    document.createElement = function (tag, opts) {
      const el = create(tag, opts);
      return String(tag).toLowerCase() === 'webview' ? makeWebview(el) : el;
    };
    // Attach / detach: browser.js inserts, moves and removes tabs; one observer for all of them.
    const walk = (node, fn) => {
      if (node.nodeType !== 1) return;
      if (node.tagName === 'WEBVIEW' && node._mount) fn(node);
      node.querySelectorAll?.('webview').forEach((w) => w._mount && fn(w));
    };
    new MutationObserver((records) => {
      for (const r of records) {
        r.addedNodes.forEach((n) => walk(n, (w) => w._mount()));
        r.removedNodes.forEach((n) => walk(n, (w) => w._unmount()));
      }
    }).observe(document.documentElement, { childList: true, subtree: true });
  }

  /* ── window.kryex: what Electron's preload provides ─────────────────── */
  /* ── Terminal: a shell on the cloud machine (sandbox/kxterm.py) ── */
  const termData = [];
  const termExit = [];
  const trpc = (op, body) => (window.__rpc ? window.__rpc('POST', `/kxweb/term/${op}`, body || {})
    : Promise.reject(new Error('The cloud machine isn’t connected yet.')));
  function termEvent(m) {
    const list = m.event === 'exit' ? termExit : termData;
    const arg = m.event === 'exit' ? { termId: m.termId, exitCode: m.exitCode } : { termId: m.termId, data: m.data || '' };
    for (const cb of list) { try { cb(arg); } catch (e) { console.error(e); } }
  }

  /* ── Attachments: files go up to the cloud machine (sandbox/kxfiles.py, /data/uploads) and are attached by path,
     exactly like a file picked on the desktop, so Kryex reads PDFs, Word, spreadsheets and code the same way. Images
     also ride along as data, as on the desktop. ── */
  const UPLOAD_MAX = 50 * 1024 * 1024;
  const IMAGE_MAX = 8 * 1024 * 1024;
  const CHUNK = 3 * 1024 * 1024;
  const urpc = (op, body) => window.__rpc('POST', `/kxweb/upload/${op}`, body);
  function toB64(buf) {
    const bytes = new Uint8Array(buf);
    let s = '';
    for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(s);
  }
  async function uploadOne(f) {
    if (f.size > UPLOAD_MAX) throw new Error('over 50 MB');
    const b = await urpc('begin', { name: f.name, size: f.size });
    if (b.status !== 200) throw new Error((b.body && b.body.error) || 'upload failed');
    const { id } = b.body;
    try {
      for (let off = 0; off < f.size; off += CHUNK) {
        const buf = await f.slice(off, off + CHUNK).arrayBuffer();
        const r = await urpc('chunk', { id, offset: off, b64: toB64(buf) });
        if (r.status !== 200) throw new Error((r.body && r.body.error) || 'upload failed');
        if (f.size > CHUNK) banner(`Uploading ${f.name}… ${Math.min(100, Math.round(((off + buf.byteLength) / f.size) * 100))}%`);
      }
      const e = await urpc('end', { id });
      if (e.status !== 200) throw new Error((e.body && e.body.error) || 'upload failed');
      return e.body.path;
    } catch (err) {
      urpc('abort', { id }).catch(() => {});
      throw err;
    }
  }
  const CHAT_FILE_MAX = 10 * 1024 * 1024;
  async function uploadToChat(f) {
    const cid = window.__kryexActiveConv?.()?.convId;
    if (!cid) throw new Error('open a chat first');
    if (f.size > CHAT_FILE_MAX) throw new Error('over 10 MB');
    const r = await fetch(`/api/chat/files/${encodeURIComponent(cid)}`, { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: f.name, mime: f.type || '', data: toB64(await f.arrayBuffer()) }) });
    let j = {};
    try { j = await r.json(); } catch { j = {}; }
    if (!r.ok) throw new Error((typeof j.detail === 'string' && j.detail) || j.error || 'upload failed');
    return j.path;
  }
  const dataUrlOf = (f) => new Promise((res) => {
    const r = new FileReader();
    r.onload = () => res(String(r.result || '')); r.onerror = () => res(''); r.readAsDataURL(f);
  });
  async function filesToItems(files) {
    const items = [];
    for (const f of files.slice(0, 10)) {
      const isImg = /^image\//.test(f.type);
      if (isImg) {
        items.push(f.size <= IMAGE_MAX
          ? { kind: 'image', name: f.name, path: '', size: f.size, mime: f.type, dataUrl: await dataUrlOf(f) }
          : { kind: 'image', name: f.name, error: 'too large (max 8MB)' });
        continue;
      }
      banner(`Uploading ${f.name}…`);
      try {
        items.push({ kind: 'file', name: f.name, path: await (noMachine() ? uploadToChat(f) : uploadOne(f)), size: f.size, mime: f.type });
      } catch (e) {
        items.push({ kind: 'file', name: f.name, error: e.message || 'upload failed' });
      }
    }
    banner('');
    return items;
  }
  function pickAndUpload() {
    return new Promise((resolve) => {
      const input = document.createElement('input');
      input.type = 'file';
      input.multiple = true;
      input.addEventListener('change', async () => resolve(await filesToItems([...input.files])), { once: true });
      input.addEventListener('cancel', () => resolve([]), { once: true });
      input.click();
    });
  }
  // Dropped files: the app's own handler only has a path on the desktop. Here they are uploaded first.
  document.addEventListener('drop', async (e) => {
    const wrap = e.target.closest?.('.composer-wrap');
    const files = [...((e.dataTransfer && e.dataTransfer.files) || [])];
    if (!wrap || !files.length) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    wrap.classList.remove('att-dropping');
    const items = await filesToItems(files);
    const cv = window.__kryexActiveConv?.();
    if (cv && items.length) window.__kryexAttachments?.add(cv, items);
  }, true);

  const ok = (v) => Promise.resolve(v);
  const noop = () => {};
  let workspace = MODE === 'chat' ? NO_WORKSPACE : store.get('code-workspace', REPOS);
  const onboarding = { workspaceChoiceMade: true, workspaceChoice: MODE === 'chat' ? 'none' : 'folder', lastWorkspace: workspace };

  window.kryex = {
    platform: 'linux',
    host: 'web',
    // Settings > Models' OpenRouter page calls this like the desktop's preload bridge: on the web the page goes to
    // openrouter.ai and comes back (openrouter-note.js); the cloud keeps the key, never this page.
    openrouter: {
      connect: async () => (window.__kryexOrWebSignIn ? window.__kryexOrWebSignIn()
        : { ok: false, message: 'Signing in to OpenRouter is not available here yet. Reload the page and try again.' }),
      cancel: () => {},
    },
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
        window.dispatchEvent(new CustomEvent('kxw:workspace', { detail: { path: workspace } }));
        return ok(workspace);
      },
    },
    onboarding: { get: () => ok(onboarding), set: (patch) => ok(Object.assign(onboarding, patch || {})) },
    file: { listEditors: () => ok([]), openIn: () => ok(false), revealInExplorer: () => ok(false) },
    attach: { pickFiles: () => pickAndUpload(), pickFolder: () => ok(null), readImage: () => ok(null), saveAs: () => ok(null) },
    browser: {
      cdp: (id, method, params) => {
        const el = viewsById.get(id);
        if (!el) return Promise.reject(new Error('That browser tab is closed.'));
        return el._open().then(() => brpc('cdp', { key: el._key, method, params: params || {} })).then((r) => r.result);
      },
      settings: () => ok({}), setCookieMode: () => ok(true), clearData: () => brpc('clear').then(() => true),
      siteData: () => ok({}), clearSite: () => brpc('clear').then(() => true), extensions: () => ok([]), addExtension: () => ok(null),
      removeExtension: () => ok(true), installFromStore: () => ok(null), setLanguage: () => ok(true),
      zoomFactor: () => ok(1), saveImage: () => ok(null),
    },
    artifact: { export: () => ok(null) },
    feedback: { capture: () => ok(null), logs: () => ok(''), sysinfo: () => ok({ host: 'web' }), openLogs: () => ok(false) },
    term: {
      available: () => ok(true), cwd: () => ok(workspace),
      create: (o) => trpc('create', o).then((r) => (r.status === 200 ? r.body : { error: (r.body && r.body.error) || 'The terminal didn’t start.' })),
      write: (termId, data) => { trpc('write', { termId, data }).catch(() => {}); },
      resize: (termId, cols, rows) => { trpc('resize', { termId, cols, rows }).catch(() => {}); },
      kill: (termId) => trpc('kill', { termId }).then(() => true, () => true),
      list: (convId) => trpc('list', { convId }).then((r) => (r.body && r.body.terms) || [], () => []),
      onData: (cb) => { termData.push(cb); }, onExit: (cb) => { termExit.push(cb); },
      listShells: () => ok([{ path: '/bin/bash', label: 'bash' }]), getDefaultShell: () => ok('/bin/bash'), setDefaultShell: () => ok(true),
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

  /* ── Phones + session title ─────────────────────────────────────────────
     On a phone the sidebar is a drawer (web.css): picking a session or tapping outside closes it. The title shows
     only once the session has a real name: no "New session" placeholder over an empty conversation. */
  const narrow = window.matchMedia('(max-width: 760px)');
  const app = () => document.getElementById('app');
  const closeSidebar = () => { if (!app()?.classList.contains('sidebar-collapsed')) document.getElementById('toggle-sidebar')?.click(); };
  document.addEventListener('click', (e) => {
    if (narrow.matches && (e.target.closest?.('.kxw-scrim') || e.target.closest?.('.app-side .sess-item-main'))) {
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
  // Phones: ONE side pane on screen. Each open pane is the whole screen there (web.css), so with the browser and the
  // artifacts (or the terminal, the file viewer ...) open together they were stacked on top of each other and the one
  // later in the page covered the other -- "the browser is overlapping, artifacts too" (2026-12-10). The pane opened
  // last is in front; the others stay open (the dock layout and each session's saved layout are untouched) but are
  // not drawn (.kxw-behind) until the front one closes. A pane browser.js has parked for an agent action (closed,
  // data-kx-parked) never counts as open. Every screen size keeps the order, so turning a tablet or narrowing the
  // window picks the right one.
  document.addEventListener('DOMContentLoaded', () => {
    const panes = [...document.querySelectorAll('#app .pane[id^="pane-"]')];
    if (!panes.length) return;
    const order = [];                                   // open pane ids, opened last = last
    const isOpen = (p) => p.style.display !== 'none' && !p.hasAttribute('data-kx-parked');
    const sync = () => {
      for (const p of panes) {
        const i = order.indexOf(p.id);
        if (isOpen(p)) { if (i === -1) order.push(p.id); } else if (i !== -1) order.splice(i, 1);
      }
      const front = order[order.length - 1] || '';
      for (const p of panes) p.classList.toggle('kxw-behind', isOpen(p) && p.id !== front);
      document.getElementById('app')?.setAttribute('data-kxw-front', front);
    };
    const mo = new MutationObserver(sync);
    panes.forEach((p) => mo.observe(p, { attributes: true, attributeFilter: ['style', 'data-kx-parked'] }));
    sync();
  }, { once: true });

  /* ── Code tab: a project to work in ──────────────────────────────────────
     The first thing the Code tab offers: START A NEW PROJECT right here (no GitHub: a folder with its own git history on
     this person's cloud machine, /data/workspace/my_projects/<name> -- sandbox/kxgit.py new_project; downloadable as a
     .zip from the Files panel), or WORK ON A GITHUB REPO: connect GitHub (the Kryex GitHub App, the same connection as
     Settings > Connectors), pick a repo, and it is cloned into /data/workspace/<owner>/<repo>. Until 2026-11-26 GitHub
     was the only way in: 31 of 74 people who opened Code never even clicked "Connect GitHub". Git on the machine goes
     through Kryex Cloud's proxy (no GitHub token on the machine), so the agent can also clone a repo it is asked about
     mid-session. The title bar's chip switches project / repo at any time: a NEW session there (an open conversation
     is never moved). */
  let codeReady = false;
  function initCode() {
    if (CODE_OFF) { codeMoved(); return; }
    if (codeReady) return;
    codeReady = true;
    const repoOf = (p) => (p && String(p).startsWith(`${REPOS}/`)) ? String(p).slice(REPOS.length + 1).split('/').slice(0, 2).join('/') : '';
    const rpc = (path, body) => (window.__rpc ? window.__rpc('POST', path, body || {}) : Promise.reject(new Error('not ready')));
    const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    let shown = repoOf(workspace);
    // A project started here (no GitHub) is shown by its name; a repo by owner/repo.
    const PROJ = 'my_projects/';
    const nice = (s) => (String(s || '').startsWith(PROJ) ? String(s).slice(PROJ.length) : String(s || ''));
    const isProject = (s) => String(s || '').startsWith(PROJ);

    function chip() {
      let el = document.getElementById('kxw-repo');
      const bar = document.querySelector('.titlebar .tb-row-1');
      if (!bar) return;
      if (!el) {
        el = document.createElement('button');
        el.type = 'button'; el.id = 'kxw-repo'; el.className = 'kxw-repo';
        el.addEventListener('click', () => startChooser());
        const after = document.getElementById('session-id');
        if (after) after.after(el); else bar.prepend(el);
      }
      el.innerHTML = '<svg class="ico ico-sm" aria-hidden="true"><use href="#i-folder"/></svg>'
        + `<span class="kxw-repo-full">${esc(nice(shown) || 'Start a project')}</span>`
        + `<span class="kxw-repo-short">${esc(shown ? nice(shown).split('/').pop() : 'Project')}</span>`   // phones: just the name
        + '<svg class="ico ico-xs" aria-hidden="true"><use href="#i-chevron-down"/></svg>';
      el.title = !shown ? 'Start a project, or work on a GitHub repo'
        : isProject(shown) ? `Working in ${nice(shown)}, a project on your Kryex cloud machine. Click to switch or start another`
          : `Working in ${shown}. Click to switch`;
      el.classList.toggle('kxw-repo-empty', !shown);
    }
    window.addEventListener('kxw:workspace', (e) => {
      if (MODE !== 'code') return;                    // Chat's "no workspace" doesn't forget the Code tab's repo
      shown = repoOf(e.detail.path); chip();
      if (shown) store.set('last-repo', shown);
    });
    window.addEventListener('kryex:conv-activated', () => {
      const cv = window.__kryexActiveConv?.();
      const r = repoOf(cv?.repoRoot || '');
      if (r && MODE === 'code') { shown = r; chip(); store.set('last-repo', r); }
    });

    // What happened in the GitHub steps goes to the broker's log (broker/app.py /api/events): event names and short
    // errors only, never repo contents or tokens. Best effort: a failed report never affects the page.
    const track = (event, detail) => {
      try {
        fetch('/api/events', { method: 'POST', credentials: 'same-origin', keepalive: true,
          headers: { 'content-type': 'application/json' }, body: JSON.stringify({ event, detail: detail || {} }) }).catch(() => {});
      } catch { /* ignore */ }
    };
    const toChat = () => { track('gh_back_to_chat'); close(); window.__kxwSwitchMode('chat'); };

    let dlg = null;
    function close() { dlg?.remove(); dlg = null; }
    document.addEventListener('keydown', (e) => { if (dlg && e.key === 'Escape' && shown) close(); });
    function frame(inner) {
      if (!dlg) {
        dlg = document.createElement('div');
        dlg.className = 'kxw-gh-backdrop';
        dlg.addEventListener('mousedown', (e) => { if (e.target === dlg && shown) close(); });
        document.body.appendChild(dlg);
      }
      dlg.innerHTML = `<div class="kxw-gh" role="dialog" aria-modal="true" aria-labelledby="kxw-gh-title">${inner}</div>`;
      return dlg.firstElementChild;
    }
    const head = (title, sub) => '<div class="kxw-gh-head"><svg class="ico" aria-hidden="true"><use href="#i-github"/></svg>'
      + `<div><h2 id="kxw-gh-title">${esc(title)}</h2>${sub ? `<p>${esc(sub)}</p>` : ''}</div>`
      + (shown ? '<button type="button" class="btn btn-icon kxw-gh-x" aria-label="Close">×</button>' : '') + '</div>';
    function wireClose(box) { box.querySelector('.kxw-gh-x')?.addEventListener('click', close); }

    function message(title, sub, actions, focus, noBack) {
      if (!shown && !noBack) actions = [...actions, { label: 'Cancel and back to Chat', run: toChat }];
      const box = frame(head(title, sub) + `<div class="kxw-gh-actions">${actions.map((a, i) =>
        `<button type="button" class="btn ${i === 0 ? 'btn-primary' : 'btn-outline'}" data-i="${i}">${esc(a.label)}</button>`).join('')}</div>`);
      wireClose(box);
      box.querySelectorAll('[data-i]').forEach((b) => b.addEventListener('click', () => actions[+b.dataset.i].run(b)));
      if (focus != null) setTimeout(() => box.querySelector(`[data-i="${focus}"]`)?.focus(), 0);
    }

    // The first screen in the Code tab for someone who hasn't connected GitHub: what they get, one big button, and a
    // plain way back to Chat.
    function welcome(reconnect) {
      const perks = [
        ['i-code', 'Build in your real repos', 'Kryex reads, edits, runs and tests your code on your own cloud machine.'],
        ['i-layers', 'Every session under its repo', 'Pick a repo and your sessions stay grouped with it. Switch repos any time.'],
        ['i-shield', 'You decide what it can change', 'Read-only unless you allow pushing. Deleting branches is never allowed.'],
      ];
      const box = frame('<div class="kxw-gh-welcome">'
        + '<svg class="ico kxw-gh-mark" aria-hidden="true"><use href="#i-github"/></svg>'
        + `<h2 id="kxw-gh-title">${reconnect ? 'Reconnect GitHub to keep building' : 'Connect GitHub to start building'}</h2>`
        + `<ul class="kxw-gh-perks">${perks.map(([ic, t, d]) => `<li><svg class="ico" aria-hidden="true"><use href="#${ic}"/></svg>`
          + `<div><b>${esc(t)}</b><span>${esc(d)}</span></div></li>`).join('')}</ul>`
        + `<button type="button" class="btn btn-primary kxw-gh-big" data-go>${reconnect ? 'Reconnect GitHub' : 'Connect GitHub'}</button>`
        + '<button type="button" class="btn btn-outline kxw-gh-big kxw-gh-back" data-new>Start a new project without GitHub</button>'
        + '<button type="button" class="btn btn-outline kxw-gh-big kxw-gh-back" data-back>Cancel and back to Chat</button>'
        + '</div>');
      box.querySelector('[data-go]').addEventListener('click', () => { track('gh_connect_click', { reconnect: !!reconnect }); connectFlow('connect'); });
      box.querySelector('[data-new]').addEventListener('click', () => startChooser());
      box.querySelector('[data-back]').addEventListener('click', toChat);
      setTimeout(() => box.querySelector('[data-go]')?.focus(), 0);
    }

    async function waitFor(check, ms = 180000) {
      const end = Date.now() + ms;
      while (Date.now() < end && dlg) {
        await new Promise((r) => setTimeout(r, 3000));
        try { if (await check()) return true; } catch { /* keep waiting */ }
      }
      return false;
    }
    const githubState = async () => {
      const r = await rpc('/connectors/status', { slug: 'github' });
      return (r.body && r.body.connection && r.body.connection.status) || 'not_connected';
    };

    // The browser (the person's own session, through the broker) lists repos and decides what this machine may use;
    // the machine itself never sees the list and can't allow itself anything (kryex-cloud web_github.py).
    async function api(path, init) {
      const r = await fetch(path, { credentials: 'same-origin', ...(init || {}),
        headers: { 'content-type': 'application/json', ...((init && init.headers) || {}) } });
      let j = {};
      try { j = await r.json(); } catch { /* empty */ }
      if (!r.ok) { const e = new Error(j.error || 'GitHub didn’t answer'); e.status = r.status; throw e; }
      return j;
    }
    let grants = [];
    async function loadRepos() {
      const j = await api('/api/github/repos');
      grants = j.grants || [];
      return j.repos || [];
    }
    const allow = (repo, canPush, allowed = true) => api('/api/github/grants', { method: 'POST',
      body: JSON.stringify({ repo, allowed, can_push: !!canPush }) });

    async function connectFlow(kind) {
      const r = await rpc(kind === 'install' ? '/connectors/install' : '/connectors/connect', { slug: 'github' });
      const url = r.body && (r.body.authorize_url || r.body.install_url);
      if (!url || !/^https:\/\//.test(url)) {
        track('gh_error', { where: kind, status: r.status, error: (r.body && r.body.error) || '' });
        message('GitHub didn’t open', (r.body && r.body.error) || 'Try again in a moment.', [{ label: 'Try again', run: () => openPicker() }]);
        return;
      }
      track(kind === 'install' ? 'gh_install_started' : 'gh_connect_started');
      window.open(url, '_blank', 'noopener,noreferrer');
      message(kind === 'install' ? 'Choose repos on GitHub' : 'Finish on GitHub',
        'A GitHub tab opened. Approve Kryex there and come back: this updates by itself.', [{ label: 'I’m done', run: () => openPicker() }]);
      const done = await waitFor(async () => {
        if (kind === 'install') return (await loadRepos()).length > 0;
        // connected, or connected but the app isn't installed yet: either way GitHub said yes; the picker shows the next step
        return ['connected', 'needs_install'].includes(await githubState());
      });
      track(done ? `gh_${kind}_done` : `gh_${kind}_waiting_gave_up`);
      if (done && dlg) openPicker();
    }

    const githubWho = async () => {
      try {
        const r = await rpc('/connectors/status', { slug: 'github' });
        return (r.body && r.body.connection && r.body.connection.account_label) || '';
      } catch { return ''; }
    };

    // Another GitHub account: disconnect this one (the repos this machine was allowed stay listed in Kryex, but use the
    // new account's access), then sign in again. GitHub signs in as whoever is signed in to github.com in this browser.
    function switchAccount() {
      message('Use a different GitHub account?',
        'Kryex disconnects the GitHub account it uses now, then opens GitHub to connect another. GitHub uses the account '
          + 'you are signed in to on github.com in this browser: sign in to the other account there first, or switch on GitHub’s page.',
        [{ label: 'Disconnect and connect another', run: async (btn) => {
          btn.disabled = true;
          track('gh_switch_account');
          try { await rpc('/connectors/disconnect', { slug: 'github' }); } catch { /* connect replaces it anyway */ }
          connectFlow('connect');
        } },
         { label: 'Keep this account', run: () => openPicker() }], 1);
    }

    async function openPicker() {
      frame(head('Your GitHub repos', 'Loading…') + '<div class="kxw-gh-load" aria-hidden="true"></div>');
      let repos;
      try {
        repos = await loadRepos();
      } catch (e) {
        if (e.status === 403) {
          let st = 'not_connected';
          try { st = await githubState(); } catch { /* treat as not connected */ }
          if (st === 'needs_install') {
            return message('Choose which repos Kryex can use', 'Install the Kryex GitHub App on your account or organization and pick the repos.',
              [{ label: 'Choose repos on GitHub', run: () => connectFlow('install') }]);
          }
          track('gh_welcome', { state: st });
          return welcome(st === 'reauth_required');
        }
        track('gh_error', { where: 'repos', status: e.status || 0, error: e.message });
        return message('Couldn’t load your repos', e.message, [{ label: 'Try again', run: () => openPicker() }]);
      }
      track('gh_repos', { count: repos.length });
      if (!repos.length) {
        return message('No repos shared with Kryex yet', 'Choose the repos Kryex can work on, on GitHub.',
          [{ label: 'Choose repos on GitHub', run: () => connectFlow('install') },
           { label: 'Start a new project instead', run: () => startChooser() }]);
      }
      const box = frame(head('Choose a repo', 'Kryex clones it into your cloud machine. Your sessions are grouped by repo.')
        + '<input class="input kxw-gh-search" type="search" placeholder="Search your repos…" aria-label="Search your repos">'
        + '<div class="kxw-gh-list" role="listbox" aria-label="Your repos"></div>'
        + '<label class="kxw-gh-push"><input type="checkbox" class="kxw-gh-push-box"> Let Kryex push changes to the repo I pick'
        + '<span>Off: Kryex can read and edit it on your cloud machine, but not push. Deleting branches is never allowed. '
        + 'Use GitHub branch protection for force pushes.</span></label>'
        // Picking repos lets Kryex clone and push them; GitHub's own actions (a new repo, a pull request, a fork) come
        // from the GitHub connector -- offered here, so connecting from Code gives Kryex everything (2026-11-28: asked
        // to make a new repo from a Code session, Kryex couldn't, while connecting from Connectors worked).
        + '<div class="kxw-gh-connector"><svg class="ico ico-sm" aria-hidden="true"><use href="#i-git-branch"/></svg>'
        + '<span>To let Kryex create repos and pull requests, also connect GitHub in Connectors.</span>'
        + '<button type="button" class="btn btn-sm btn-outline kxw-gh-connect-connector">Connect in Connectors</button></div>'
        + '<div class="kxw-gh-account"><span class="kxw-gh-who"></span>'
        + '<button type="button" class="kxw-gh-more">Choose which repos Kryex can use</button>'
        + '<button type="button" class="kxw-gh-more kxw-gh-switch">Use a different GitHub account</button></div>');
      wireClose(box);
      const list = box.querySelector('.kxw-gh-list');
      const render = (q) => {
        const want = q.trim().toLowerCase();
        const rows = repos.filter((x) => !want || x.full_name.toLowerCase().includes(want)).slice(0, 200);
        list.innerHTML = rows.map((x) => `<button type="button" class="kxw-gh-row${x.full_name === shown ? ' current' : ''}" data-r="${esc(x.full_name)}" role="option">`
          + `<span class="kxw-gh-name">${esc(x.full_name)}</span>${x.private ? '<span class="kxw-gh-tag">Private</span>' : ''}`
          + `${x.description ? `<span class="kxw-gh-desc">${esc(x.description)}</span>` : ''}</button>`).join('')
          || '<p class="kxw-gh-none">No repo matches.</p>';
        list.querySelectorAll('[data-r]').forEach((b) => b.addEventListener('click', () => pick(b.dataset.r, box.querySelector('.kxw-gh-push-box')?.checked)));
      };
      const search = box.querySelector('.kxw-gh-search');
      search.addEventListener('input', () => render(search.value));
      box.querySelector('.kxw-gh-more:not(.kxw-gh-switch)').addEventListener('click', () => connectFlow('install'));
      box.querySelector('.kxw-gh-switch').addEventListener('click', () => switchAccount());
      box.querySelector('.kxw-gh-connect-connector')?.addEventListener('click', () => { close(); window.__kryexOpenSettings?.('connectors'); });
      githubWho().then((who) => { const el = box.querySelector('.kxw-gh-who'); if (el && who) el.textContent = `Connected as ${who}`; });
      render('');
      setTimeout(() => search.focus(), 0);
    }

    async function pick(fullName, canPush) {
      frame(head(`Getting ${fullName}`, 'Cloning into your cloud machine. Large repos take a minute.') + '<div class="kxw-gh-load" aria-hidden="true"></div>');
      try {
        const had = grants.find((g) => g.repo === fullName.toLowerCase() && g.status === 'allowed');
        await allow(fullName, canPush || (had && had.can_push));          // the browser allows it for this machine first
        const r = await rpc('/kxweb/github/clone', { full_name: fullName });
        if (r.status !== 200 || !r.body || !r.body.path) throw new Error((r.body && r.body.error) || 'Clone failed');
        window.__kryexNewSession?.();                       // a fresh session first: an open conversation never moves
        await window.__kryexSwitchWorkspace?.(r.body.path);
        shown = repoOf(r.body.path); chip(); close();
        track('gh_clone_ok', { push: !!canPush });
      } catch (e) {
        track('gh_clone_failed', { error: e.message });
        message(`Couldn’t get ${fullName}`, e.message,
          [{ label: 'Try again', run: () => pick(fullName, canPush) }, { label: 'Pick another repo', run: () => openPicker() }]);
      }
    }

    // Start building: a new project right here (no GitHub), one of this machine's projects / repos, or a GitHub repo.
    // The first screen of the Code tab when there is nothing yet, and what the title bar's chip opens.
    async function startChooser() {
      track('start_choice_shown', { has: shown ? 1 : 0 });
      frame(head(shown ? 'Switch project' : 'Start building', 'Loading…') + '<div class="kxw-gh-load" aria-hidden="true"></div>');
      let local = [];
      // The machine may still be starting: the screen never waits on it for more than a few seconds (the list is just
      // left out; starting a project waits for the machine like any request).
      try {
        const r = await Promise.race([rpc('/kxweb/github/local', {}), new Promise((res) => setTimeout(() => res(null), 5000))]);
        local = (r && r.body && r.body.repos) || [];
      } catch { /* none listed */ }
      if (!dlg) return;
      const rows = local.slice(0, 12).map((x) => `<button type="button" class="kxw-gh-row${x.full_name === shown ? ' current' : ''}" `
        + `data-p="${esc(x.path)}" data-n="${esc(x.full_name)}" role="option"><span class="kxw-gh-name">${esc(nice(x.full_name))}</span>`
        + `<span class="kxw-gh-tag">${x.local ? 'On your cloud machine' : 'GitHub'}</span></button>`).join('');
      const box = frame(head(shown ? 'Switch project' : 'Start building',
          shown ? '' : 'Start a project right here, or work on one of your GitHub repos.')
        + '<div class="kxw-start">'
        + '<label class="kxw-start-label" for="kxw-pname">New project</label>'
        + '<div class="kxw-start-row"><input id="kxw-pname" class="input" maxlength="60" placeholder="My project" autocomplete="off">'
        + '<button type="button" class="btn btn-primary" data-new>Start a new project</button></div>'
        + '<p class="kxw-start-note">No GitHub needed. It lives on your Kryex cloud machine: download it as a .zip from the Files '
        + 'panel any time.</p>'
        + (rows ? `<div class="kxw-start-label">Your projects and repos</div><div class="kxw-gh-list kxw-start-list" role="listbox" `
          + `aria-label="Your projects and repos">${rows}</div>` : '')
        + '<div class="kxw-start-gh"><button type="button" class="btn btn-outline" data-gh>Work on a GitHub repo</button>'
        + '<span>Recommended for anything you want to keep: your work stays in your own GitHub.</span></div>'
        + (shown ? '' : '<button type="button" class="kxw-gh-more kxw-start-back" data-back>Back to Chat</button>')
        + '</div>');
      wireClose(box);
      const name = box.querySelector('#kxw-pname');
      const go = () => newProject(name.value);
      box.querySelector('[data-new]').addEventListener('click', go);
      name.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); go(); } });
      box.querySelector('[data-gh]').addEventListener('click', () => { track('gh_from_start'); openPicker(); });
      box.querySelector('[data-back]')?.addEventListener('click', toChat);
      box.querySelectorAll('[data-p]').forEach((b) => b.addEventListener('click', () => {
        track('project_switch', { local: isProject(b.dataset.n) ? 1 : 0 });
        switchTo(b.dataset.p, b.dataset.n);
      }));
      setTimeout(() => (rows ? box.querySelector('[data-new]') : name)?.focus(), 0);
    }
    async function switchTo(path, fullName) {
      window.__kryexNewSession?.();                         // a fresh session: an open conversation never moves
      await window.__kryexSwitchWorkspace?.(path);
      shown = fullName || repoOf(path); chip(); close(); store.set('last-repo', shown);
    }
    async function newProject(name) {
      track('project_new_click');
      frame(head('Starting your project', 'Setting it up on your cloud machine…') + '<div class="kxw-gh-load" aria-hidden="true"></div>');
      try {
        const r = await rpc('/kxweb/project/new', { name: String(name || '').trim() });
        if (r.status !== 200 || !r.body || !r.body.path) {
          const e = new Error((r.body && r.body.error) || 'The project couldn’t be created. Try again in a moment.');
          e.limit = r.status === 409;
          throw e;
        }
        await switchTo(r.body.path, r.body.full_name);
        track('project_new_ok');
        window.__kryexToast?.('Your project is ready: tell Kryex what to build.', { level: 'info', icon: 'i-check', duration: 10000,
          detail: 'It lives on your Kryex cloud machine. Download it from the Files panel any time, or connect GitHub to keep it safe.' });
      } catch (e) {
        track('project_new_failed', { error: e.message });
        message('Couldn’t start the project', e.message,
          [{ label: e.limit ? 'Open one of my projects' : 'Try again', run: () => startChooser() },
           { label: 'Work on a GitHub repo', run: () => openPicker() }]);
      }
    }

    // ── "Your cloud machine is asking to use / push to <repo>" ─────────────────────────────────────────────────────
    // A session on the machine tried a repo it may not use yet, or to push to one it may only read (kryex-cloud
    // web_github.py records the ask and holds that git operation ~50 s for the answer). The person decides here, never
    // the machine: say plainly who is asking and what it gets, one repo at a time, "Not now" focused (a prompt-injected
    // session could ask for a repo nobody wanted). "Allow with pushing" (2026-12-01, Deepak: Kryex must be able to push
    // when they want it) lets the waiting `git push` simply finish. When it had already given up (the session ended its
    // reply asking them), Kryex is told to carry on.
    let asking = false;
    const dismissed = new Map();                        // repo -> the ask that was answered "Not now" (its asked_at)
    const isAsk = (g) => (g.status === 'requested' || (g.status === 'allowed' && g.push_requested))
      && dismissed.get(g.repo) !== (g.asked_at || 0);
    const busy = () => { try { return (window.__kryexRunningSessionIds?.() || []).length > 0; } catch { return false; } };
    function carryOn(repo, push) {
      // the git command is still waiting (a running reply) -> it finishes by itself; an ended reply that asked about
      // this repo -> tell Kryex it's allowed now, as the person would
      const cv = window.__kryexActiveConv?.();
      if (!cv || cv.running) return;
      const last = [...document.querySelectorAll('.cell-assistant')].pop()?.innerText || '';
      if (!last.toLowerCase().includes(repo.split('/').pop().toLowerCase())) return;
      window.__kryexSendChat?.(`I allowed ${repo} on the cloud machine${push ? ' with pushing' : ''}. Go ahead.`);
    }
    async function checkRequests() {
      if (asking || dlg || document.hidden || MODE !== 'code') return;
      let list = [];
      try { list = ((await api('/api/github/grants')).grants || []).filter(isAsk); } catch { return; }
      const g = list[0];
      if (!g) return;
      asking = true;
      const done = () => { asking = false; close(); };
      const answer = async (canPush) => {
        try {
          await allow(g.repo, canPush);
          track('gh_request_answered', { push: canPush ? 1 : 0 });
          window.__kryexToast?.(canPush ? `Kryex can push to ${g.repo} now.` : `Kryex can read ${g.repo} now.`,
            { level: 'info', icon: 'i-check', duration: 6000 });
          carryOn(g.repo, canPush);
        } catch (e) {
          window.__kryexToast?.(`Couldn’t allow ${g.repo}: ${e.message}`, { level: 'warn', duration: 8000 });
        } finally { done(); }
      };
      const notNow = async () => {
        dismissed.set(g.repo, g.asked_at || 0);
        // a repo it can already read stays readable (only the push ask is answered); a new ask is removed
        try { await (g.status === 'allowed' ? allow(g.repo, false) : allow(g.repo, false, false)); } catch { /* ignore */ }
        done();
      };
      if (g.status === 'allowed') {
        message(`Your cloud machine is asking to push to ${g.repo}`,
          `Kryex can read ${g.repo} on your cloud machine, and a session there is trying to push changes to it. Allow it only `
            + 'if you asked Kryex to push to that repo. Deleting branches stays off.',
          [{ label: 'Allow pushing', run: () => answer(true) }, { label: 'Not now', run: notNow }], 1, true);
      } else if (g.push_requested) {
        message(`Your cloud machine is asking to push to ${g.repo}`,
          `A Kryex session on your cloud machine is trying to push changes to the GitHub repo ${g.repo}. Allow it only if you `
            + 'asked Kryex to work on that repo. With pushing, the push goes through now (deleting branches stays off); '
            + 'read-only lets it read the code but not push.',
          [{ label: 'Allow with pushing', run: () => answer(true) }, { label: 'Allow read-only', run: () => answer(false) },
           { label: 'Not now', run: notNow }], 2, true);
      } else {
        message(`Your cloud machine is asking to use ${g.repo}`,
          `Something running in a Kryex session on your cloud machine tried to use the GitHub repo ${g.repo}. Allow it only if you `
            + 'asked Kryex to work on that repo. Read-only lets it read the code; with pushing it can also push changes '
            + '(deleting branches stays off).',
          [{ label: 'Allow read-only', run: () => answer(false) }, { label: 'Allow with pushing', run: () => answer(true) },
           { label: 'Not now', run: notNow }], 2, true);
      }
    }
    // Every 15 s; every 4 s while a Kryex session is working (a git push may be waiting for the answer right now).
    let lastCheck = 0;
    setInterval(() => {
      if (Date.now() - lastCheck < (busy() ? 4000 : 15000)) return;
      lastCheck = Date.now();
      checkRequests();
    }, 2000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) checkRequests(); });
    window.__kxwCheckRepoRequests = checkRequests;      // (tests)

    window.__kxwOpenRepoPicker = openPicker;
    window.__kxwStartChooser = startChooser;
    window.__kxwCodeShown = () => { chip(); resumeOrPick(); };
    // Coming back to Code: the repo you used last is simply there (it is already on the machine: nothing is cloned
    // again). The picker opens by itself only the first time, when no repo has been cloned yet; the chip opens it
    // any time.
    async function resumeOrPick() {
      if (shown || dlg || MODE !== 'code' || !ready || fromSnapshot) return;
      let local = [];
      try { const r = await rpc('/kxweb/github/local', {}); local = (r.body && r.body.repos) || []; } catch { /* the picker below */ }
      if (shown || dlg || MODE !== 'code') return;
      const last = store.get('last-repo', '');
      const pick = local.find((x) => x.full_name === last) || local[0];
      if (!pick) { startChooser(); return; }                 // nothing yet: a new project or a GitHub repo
      const cv = window.__kryexActiveConv?.();
      if (!cv || !cv.repoRoot) await window.__kryexSwitchWorkspace?.(pick.path);   // an unsent session follows it
      else window.kryex.workspace.set(pick.path);                                   // never move a session with history
      shown = pick.full_name; chip(); store.set('last-repo', shown);
    }
    window.__kxwCodeHidden = () => { if (!shown) close(); };
    window.__kxwCodeRepo = () => shown;
    // First thing in the Code tab: no repo yet -> connect GitHub / pick one (once the real machine is ready).
    window.addEventListener('kryex:backend-ready', () => {
      chip();
      if (!shown && !fromSnapshot && MODE === 'code') setTimeout(() => resumeOrPick(), 400);
    });
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', chip, { once: true });
    else chip();
  }
  if (MODE === 'code') initCode();

  /* ── The Code tab while Code on the web is off ────────────────────────────
     The tab stays. It says where Code is now, with the one button that gets it, and hands back what the person made
     here: their projects and repos (.zip, git history included) and their conversations -- read from their own storage
     folder by the broker (broker/code_export.py), no machine. Chat is one click away and untouched. */
  function codeMoved() {
    if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', codeMoved, { once: true }); return; }
    const app = document.getElementById('app');
    if (!app || document.getElementById('kxw-moved')) return;
    const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const track = (event, detail) => {
      try {
        fetch('/api/events', { method: 'POST', credentials: 'same-origin', keepalive: true,
          headers: { 'content-type': 'application/json' }, body: JSON.stringify({ event, detail: detail || {} }) }).catch(() => {});
      } catch { /* ignore */ }
    };
    const PAGE = 'https://www.kryexlabs.com/download';
    const ua = navigator.userAgent;
    const phone = /Android|iP(hone|ad|od)/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    const os = phone ? '' : /Windows/.test(ua) ? 'windows' : /Mac/.test(ua) ? 'mac' : '';
    const label = os === 'windows' ? 'Download for Windows' : os === 'mac' ? 'Download for Mac' : 'Download Kryex Code';
    const ico = (n) => `<svg class="ico" aria-hidden="true"><use href="#${n}"/></svg>`;
    const el = document.createElement('section');
    el.id = 'kxw-moved'; el.className = 'kxw-moved'; el.setAttribute('aria-labelledby', 'kxw-moved-title');
    el.innerHTML = '<div class="kxw-moved-in">'
      + '<img src="assets/img/kryex-agent-mark.png" alt="" width="44" height="44">'
      + '<h1 id="kxw-moved-title">Code is in the desktop app</h1>'
      + '<p class="kxw-moved-lead">Kryex Code now works right on your computer, in your own folders, terminal and GitHub repos. '
      + 'It’s free, and you sign in with this same account.</p>'
      + (phone
        ? '<p class="kxw-moved-phone">It runs on Windows and Mac. On your computer, open <b>kryexlabs.com/download</b></p>'
          + '<div class="kxw-moved-go"><button type="button" class="btn btn-primary" data-copy>Copy the link</button>'
        : `<div class="kxw-moved-go"><a class="btn btn-primary" href="${PAGE}${os ? `#${os}` : ''}" target="_blank" rel="noopener noreferrer" data-dl>${esc(label)}</a>`)
      + '<button type="button" class="btn btn-outline" data-chat>Back to Chat</button></div>'
      + (os ? `<a class="kxw-moved-other" href="${PAGE}" target="_blank" rel="noopener noreferrer" data-dl>${os === 'mac' ? 'On Windows?' : 'On a Mac?'} All downloads</a>` : '')
      + '<div class="kxw-moved-work" hidden></div></div>';
    app.appendChild(el);
    el.querySelectorAll('[data-dl]').forEach((a) => a.addEventListener('click', () => track('code_moved_download', { os: os || 'other' })));
    el.querySelector('[data-chat]').addEventListener('click', () => { track('code_moved_chat'); window.__kxwSwitchMode?.('chat'); });
    el.querySelector('[data-copy]')?.addEventListener('click', async (e) => {
      const b = e.currentTarget;
      try { await navigator.clipboard.writeText(PAGE); b.textContent = 'Copied'; } catch { b.textContent = 'kryexlabs.com/download'; }
      track('code_moved_download', { os: 'phone' });
      setTimeout(() => { b.textContent = 'Copy the link'; }, 2500);
    });
    const size = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${Math.round(n / 1e6)} MB` : n >= 1e3 ? `${Math.round(n / 1e3)} KB` : `${n} bytes`);
    const files = (n) => `${n.toLocaleString()} ${n === 1 ? 'file' : 'files'}`;
    const work = el.querySelector('.kxw-moved-work');
    async function loadWork() {
      let j = null;
      try { const r = await fetch('/api/code/work', { credentials: 'same-origin' }); j = r.ok ? await r.json() : null; } catch { j = null; }
      work.hidden = false;
      if (!j) {                                              // never a silent "you have nothing": say it and offer again
        work.innerHTML = '<p>Couldn’t check for projects you made here. <button type="button" class="kxw-gh-more" data-again>Try again</button></p>';
        work.querySelector('[data-again]').addEventListener('click', loadWork);
        return;
      }
      const rows = (j.projects || []).map((p) => ({ id: p.id, name: p.name, meta: `${files(p.files)}, ${size(p.bytes)}`,
        icon: p.kind === 'repo' ? 'i-github' : p.kind === 'project' ? 'i-folder' : 'i-file' }));
      if (j.conversations) rows.push({ id: 'conversations', name: 'Your conversations', icon: 'i-chat',
        meta: `${j.conversations.toLocaleString()} ${j.conversations === 1 ? 'conversation' : 'conversations'}, as text` });
      if (!rows.length) { work.hidden = true; return; }
      work.innerHTML = '<h2>What you made here</h2><p>It’s all still here. Download it, then open the folder in the desktop app.</p>'
        + `<ul>${rows.map((x) => `<li>${ico(x.icon)}<div><b>${esc(x.name)}</b><span>${esc(x.meta)}</span></div>`
          + `<a class="btn btn-outline btn-sm" href="/api/code/work/zip?id=${encodeURIComponent(x.id)}" download aria-label="Download ${esc(x.name)}">Download</a></li>`).join('')}</ul>`;
      work.querySelectorAll('a[download]').forEach((a) => a.addEventListener('click', async (e) => {
        if (a._go) { a._go = false; return; }        // the download itself, after the check below
        e.preventDefault();
        if (a._asking) return;
        a._asking = true;
        const li = a.closest('li');
        li.querySelector('.kxw-moved-no')?.remove();
        let no = '';
        try {
          const r = await fetch(a.getAttribute('href') + '&check=1', { credentials: 'same-origin', cache: 'no-store' });
          if (!r.ok) no = (await r.json().catch(() => null))?.error || 'Couldn’t start that download. Try again in a moment.';
        } catch { no = 'Couldn’t reach Kryex. Check your connection and try again.'; }
        a._asking = false;
        if (no) { li.querySelector('div').insertAdjacentHTML('beforeend', `<span class="kxw-moved-no" role="alert">${esc(no)}</span>`); return; }
        track('code_moved_work');
        a._go = true; a.click();
      }));
    }
    loadWork();
    track('code_moved_shown');
  }

  /* ── Chat <-> Code without leaving the page: the desktop's own implementation (chat-code.js), one design ──────
     The tabs, the switch (a fresh session first, so a running one never moves), each tab's own list, the other tab's
     status dot and the Activity list are all chat-code.js -- the same file the desktop app runs. This page only says
     what Chat and Code mean here: Chat = no project; Code = a GitHub repo cloned on the cloud machine (REPOS), chosen
     with the GitHub picker; and keeps the address (/chat or /code) in step. */
  const isCodeConv = (cv) => !!cv?.repoRoot && inProject(cv.repoRoot);
  try { localStorage.setItem('kryex.sidebarMode', MODE); } catch { /* private window */ }   // the address decides the tab
  // "Use your own API key" (limit card) lists the providers a key works with. On the web, "a model on this computer
  // (Ollama, LM Studio)" would mean the cloud machine, where none runs: leave the on-computer ones out here.
  function webProviderNames() {
    const f = window.__kryexProviderNames;
    if (typeof f !== 'function' || f.__kxwWeb) return;
    const web = () => { const p = f() || {}; return { cloud: p.cloud || [], local: [] }; };
    web.__kxwWeb = true;
    window.__kryexProviderNames = web;
  }
  window.addEventListener('load', webProviderNames);
  window.addEventListener('kryex:backend-ready', webProviderNames);

  // Phones: the file viewer is the whole screen and its file list a drawer over the file (web.css). Picking a file
  // closes the list; the viewer opens on the file itself, not half-covered by the list. The person's own choice
  // (kryexFvExplorer, for wider screens) is left as it was.
  const PHONE = () => matchMedia('(max-width: 760px)').matches;
  function fvCloseTree() {
    const side = document.getElementById('fv-sidebar'), btn = document.getElementById('fv-sidebar-btn');
    if (!PHONE() || !side || !btn || !side.classList.contains('open')) return;
    let keep = null;
    try { keep = localStorage.getItem('kryexFvExplorer'); } catch { /* storage blocked */ }
    btn.click();
    try { if (keep === null) localStorage.removeItem('kryexFvExplorer'); else localStorage.setItem('kryexFvExplorer', keep); } catch { /* blocked */ }
  }
  document.addEventListener('click', (e) => {
    if (e.target.closest?.('#fv-sidebar .fv-tree-file')) setTimeout(fvCloseTree, 0);
  }, true);
  function watchViewer() {             // only the viewer's own pane, only when it goes from hidden to shown
    const pane = document.getElementById('pane-fileviewer');
    if (!pane) return;
    let shown = pane.style.display !== 'none';
    new MutationObserver(() => {
      const now = pane.style.display !== 'none';
      if (now && !shown) setTimeout(() => { if (document.querySelector('#fv-tabs .fv-tab')) fvCloseTree(); }, 250);
      shown = now;
    }).observe(pane, { attributes: true, attributeFilter: ['style'] });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watchViewer, { once: true });
  else watchViewer();

  // Download on the web (chat-files.js hands over the file). iPhone / iPad: the share sheet ("Save to Files"), which
  // also works in the installed app, where a plain download link does nothing. When the sheet needs a fresh tap (the
  // file took a while to come from the machine), a small note offers it. Elsewhere a normal browser download.
  const IOS = /iP(hone|ad|od)/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  function kxwDownload(name, data) {
    const blob = data instanceof Blob ? data : new Blob([data], { type: 'application/octet-stream' });
    let file = null;
    try { file = new File([blob], name, { type: blob.type || 'application/octet-stream' }); } catch { /* old browser */ }
    if (IOS && file && navigator.canShare?.({ files: [file] })) {
      const offer = () => {
        document.querySelector('.kxw-note.kxw-dl-note')?.remove();
        const n = document.createElement('div');
        n.className = 'kxw-note kxw-dl-note'; n.setAttribute('role', 'status');
        n.innerHTML = '<span></span><button type="button" class="btn btn-primary btn-sm">Save</button>'
          + '<button type="button" class="btn btn-icon" aria-label="Dismiss">×</button>';
        n.querySelector('span').textContent = `${name} is ready.`;
        n.querySelector('.btn-primary').addEventListener('click', () => { n.remove(); navigator.share({ files: [file] }).catch(() => {}); });
        n.querySelector('.btn-icon').addEventListener('click', () => n.remove());
        document.body.appendChild(n);
      };
      navigator.share({ files: [file] }).catch((e) => { if (e && e.name === 'NotAllowedError') offer(); });
      return;
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = name; a.rel = 'noopener';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
  window.__kryexChatCodeHost = {
    enabled: () => true,                                    // every web account has Chat | Code
    isCode: (row) => isCodeSession(row),
    isCodeConv,
    chatWorkspace: () => NO_WORKSPACE,
    codeWorkspace: async () => store.get('code-workspace', REPOS),
    // "New session" in Code with no repo open: back to the repo used last if there is one, else the GitHub picker.
    pickCodeWorkspace: () => {
      initCode();
      const last = store.get('code-workspace', '');
      if (last && String(last).startsWith(`${REPOS}/`)) { window.__kryexNewSession?.(); window.__kryexSwitchWorkspace?.(last); return; }
      window.__kxwOpenRepoPicker?.();
    },
    onSwitched: (to) => { if (to === 'code') { initCode(); window.__kxwCodeShown?.(); } },
    // A chat runs in Auto on the web (the cloud machine is isolated); where the org forbids Auto, the person's own mode.
    chatPermMode: (chosen) => ((window.__kryexModeAllowed?.('auto') ?? true) ? 'auto' : chosen),
    downloadFile: (name, data) => kxwDownload(name, data),
  };
  let fromHistory = false;
  window.addEventListener('kryex:mode', (e) => {
    const to = e.detail?.mode;
    if ((to !== 'chat' && to !== 'code') || to === MODE) return;
    MODE = to;
    if (!fromHistory && location.pathname !== `/${to}`) history.pushState({ kxMode: to }, '', `/${to}`);
    document.title = 'Kryex Code';
    window.dispatchEvent(new CustomEvent('kxw:mode', { detail: { mode: to } }));
    if (to === 'code') { ensureMachine('code'); initCode(); }
    else { document.getElementById('kxw-moved')?.remove(); window.__kxwCodeHidden?.(); }
  });
  window.addEventListener('popstate', async () => {
    fromHistory = true;
    try { await window.__kryexSwitchMode?.(location.pathname.startsWith('/code') ? 'code' : 'chat'); } finally { fromHistory = false; }
  });
  window.__kxwSwitchMode = (to) => window.__kryexSwitchMode?.(to);
  // A chat's "Continue in Code…": with Code in the desktop app there is no message box here to carry the chat into.
  if (CODE_OFF) window.addEventListener('load', () => { window.__kryexContinueInCode = () => window.__kryexSwitchMode?.('code'); }, { once: true });
  // A page left open -- an installed phone app resumed from the background, a tab open for days -- keeps the release
  // it loaded (the phone apps missed whole releases this way). Coming back into view, and every 10 minutes, it asks
  // which release is live (/api/web/version). A newer one: back from the background with nothing in progress (no reply
  // running, nothing typed) it reloads at once; otherwise a one-tap "reload" note, so nothing is ever lost.
  (() => {
    const mine = document.querySelector('meta[name="kx-build"]')?.content || '';
    if (!mine) return;
    let last = 0, newer = false, offered = false;
    const busy = () => {
      if (document.getElementById('send-btn')?.classList.contains('stop')) return true;
      if ((document.getElementById('composer-input')?.value || '').trim()) return true;
      const a = document.activeElement;
      return !!(a && /^(INPUT|TEXTAREA)$/.test(a.tagName) && String(a.value || '').trim());
    };
    async function check(resumed) {
      if (!newer) {
        if (Date.now() - last < 60000) return;
        last = Date.now();
        try {
          const r = await fetch('/api/web/version', { cache: 'no-store', credentials: 'same-origin' });
          const j = await r.json();
          newer = !!(j && j.build && j.build !== mine);
        } catch { return; }
        if (!newer) return;
      }
      if (resumed && !busy()) { location.reload(); return; }
      if (!offered) {
        offered = true;
        window.__kryexToast?.('Kryex has been updated. Tap here to load the new version.',
          { level: 'info', duration: 0, onClick: () => location.reload() });
      }
    }
    window.__kxwCheckUpdate = check;
    document.addEventListener('visibilitychange', () => { if (!document.hidden) check(true); });
    window.addEventListener('pageshow', (e) => { if (e.persisted) check(true); });    // restored from the back/forward cache
    setInterval(() => { if (!document.hidden) check(false); }, 10 * 60 * 1000);
  })();
  // Settings sections whose settings live ON the Kryex computer (the Code tab's machine). In Chat they show (never
  // hidden) with one line saying so and Open in Code, which switches to Code (starting the computer) and opens that
  // section. Their calls are answered here meanwhile, so opening one from Chat never starts a computer by itself.
  const MACHINE_SECTIONS = new Set(['websearch', 'connections', 'plugins', 'gateway', 'import']);
  const MACHINE_ROUTES = /^\/(websearch|gateway|plugins)\/|^\/code\/import\/|^\/mcp\/request-access$/;
  window.__kxwMachineRoute = (path) => MACHINE_ROUTES.test(String(path || ''));
  let inCodeWatch = null;
  function showInCode(section) {
    const box = document.getElementById('settings-content');
    if (!box || box.querySelector('#kxw-open-in-code')) return;
    const title = document.querySelector(`.settings-nav-item[data-section="${section}"] span`)?.textContent?.trim() || 'These settings';
    const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
    if (CODE_OFF) {
      box.innerHTML = `<h2>${esc(title)}</h2>
        <div class="set-group kxw-in-code"><div class="set-row">
          <div class="set-label"><div class="set-title">These settings are in the desktop app</div>
            <div class="set-desc">They’re for coding, which runs on your own computer in Kryex Code. It’s free, with this same account.</div></div>
          <a class="btn btn-sm btn-primary" id="kxw-open-in-code" href="https://www.kryexlabs.com/download" target="_blank" rel="noopener noreferrer">Get the desktop app</a>
        </div></div>`;
      return;
    }
    box.innerHTML = `<h2>${esc(title)}</h2>
      <div class="set-group kxw-in-code"><div class="set-row">
        <div class="set-label"><div class="set-title">These settings live on your Kryex computer</div>
          <div class="set-desc">The Code tab runs on it. Open Code to see and change them; your computer starts if it's asleep.</div></div>
        <button type="button" class="btn btn-sm btn-primary" id="kxw-open-in-code">Open in Code</button>
      </div></div>`;
    box.querySelector('#kxw-open-in-code')?.addEventListener('click', async () => {
      inCodeWatch?.disconnect(); inCodeWatch = null;
      try { await window.__kxwSwitchMode('code'); } catch { /* the tab bar still works */ }
      setTimeout(() => window.__kryexOpenSettings?.(section), 300);
    });
  }
  window.addEventListener('kryex:settings-section-shown', (e) => {
    const section = e.detail?.section;
    inCodeWatch?.disconnect(); inCodeWatch = null;
    if ((MODE !== 'chat' && !CODE_OFF) || !noMachine() || !MACHINE_SECTIONS.has(section)) return;
    const box = document.getElementById('settings-content');
    setTimeout(() => showInCode(section), 0);             // after the section's own first paint
    // The section's own code may paint again when its (answered-here) calls come back: keep the line in place.
    if (box && window.MutationObserver) {
      inCodeWatch = new MutationObserver(() => {
        if (window.__kryexCurrentSettingsSection?.() !== section || (MODE !== 'chat' && !CODE_OFF)) { inCodeWatch?.disconnect(); inCodeWatch = null; return; }
        showInCode(section);
      });
      inCodeWatch.observe(box, { childList: true });
    }
  });
  // A new, unsent session belongs to the tab it was opened in. Opening a session from the Activity list switches tabs
  // without switching the folder, so the next "New session" in Chat used to start inside the Code repo (and the
  // reverse). Only a fresh session is ever moved: one with history or still running never is.
  {
    let fixing = false;
    window.addEventListener('kryex:conv-activated', async () => {
      const cv = window.__kryexActiveConv?.();
      if (fixing || !cv || cv.claimed || cv.sidebarCreated || cv.running) return;
      const ws = String(window.__kryexWorkspacePath || '');
      const inRepo = ws === REPOS || ws.startsWith(`${REPOS}/`);
      let want = '';
      if (MODE === 'chat' && inRepo) want = NO_WORKSPACE;
      else if (MODE === 'code' && !inRepo) {
        const last = String(store.get('code-workspace', '') || '');
        if (last.startsWith(`${REPOS}/`)) want = last;
      }
      if (!want) return;
      fixing = true;
      try { await window.__kryexSwitchWorkspace?.(want); } catch { /* the tab still works; the chip shows the folder */ }
      finally { fixing = false; }
    });
  }

  /* ── A link to one session: /chat#session=<id> or /code#session=<id> ───
     Used by the desktop app to open a cloud session. The id stays in the fragment (never sent to a server, never in a
     log), only a plain id is accepted, and the fragment is cleared once read. An unknown id just leaves the tab open. */
  const openFromLink = async () => {
    const m = /^#session=([A-Za-z0-9_-]{1,80})$/.exec(location.hash);
    if (!m) return;
    history.replaceState(history.state, '', location.pathname);
    for (let i = 0; i < 40; i++) {                         // the session list may still be loading
      const row = document.querySelector(`.sess-item-main[data-conv-id="${CSS.escape(m[1])}"]`);
      if (row) { row.click(); return; }
      await new Promise((r) => setTimeout(r, 250));
    }
  };
  window.addEventListener('load', () => setTimeout(openFromLink, 300), { once: true });
  window.addEventListener('hashchange', openFromLink);

  /* ── "Kryex" in the sidebar (web only: a browser tab has no app window) ──
     It opens a new chat, in this page (a reload would cut off an answer being written). The Chat start page, the
     ready prompts and Chat's files are the shared chat-start.js / chat-files.js. */
  document.addEventListener('click', (e) => {
    const a = e.target.closest?.('.kxw-brand');
    if (!a || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey) return;
    e.preventDefault();
    if (MODE !== 'chat') window.__kryexSwitchMode?.('chat');
    else document.getElementById('new-session-btn')?.click();
  });

  /* ── Phones: full screen, like an app, with a small way out ───────────────
     On a phone (Android Chrome and others that allow it) the first tap takes the page full screen, so it feels like
     an app instead of a web page with the browser's bars around it. A small "Exit full screen" pill at the top (it
     shrinks to an icon after a moment) leaves it; once someone leaves, it isn't forced again in this tab. Browsers
     that don't allow it (iPhone Safari) simply stay as they are. */
  {
    const OFF = 'kxw-fs-off';
    const can = () => typeof document.documentElement.requestFullscreen === 'function'
      && window.matchMedia('(pointer: coarse) and (max-width: 820px)').matches
      && !window.matchMedia('(display-mode: standalone), (display-mode: fullscreen)').matches;
    const off = () => { try { return sessionStorage.getItem(OFF) === '1'; } catch { return false; } };
    let pill = null, shrink = 0;
    const sync = () => {
      const on = !!document.fullscreenElement;
      document.documentElement.classList.toggle('kxw-fs', on);
      if (!on) { pill?.remove(); pill = null; return; }
      if (!pill) {
        pill = document.createElement('button');
        pill.type = 'button';
        pill.className = 'kxw-fs-exit';
        pill.setAttribute('aria-label', 'Exit full screen');
        pill.innerHTML = '<svg class="ico ico-xs" aria-hidden="true"><use href="#i-x"/></svg><span>Exit full screen</span>';
        pill.addEventListener('click', () => {
          try { sessionStorage.setItem(OFF, '1'); } catch { /* storage blocked */ }
          document.exitFullscreen?.().catch(() => {});
        });
        document.body.appendChild(pill);
      }
      pill.classList.remove('small');
      clearTimeout(shrink);
      shrink = setTimeout(() => pill?.classList.add('small'), 3500);
    };
    document.addEventListener('fullscreenchange', sync);
    const firstTap = (e) => {
      if (!can() || off() || document.fullscreenElement) return;
      if (e.target.closest?.('a[href], input[type="file"]')) return;     // never swallow a link or a file pick
      document.documentElement.requestFullscreen({ navigationUI: 'hide' }).catch(() => {});
      document.removeEventListener('pointerup', firstTap, true);
    };
    document.addEventListener('pointerup', firstTap, true);
  }

  /* ── Phones: Kryex as an app on the home screen ──────────────────────────
     A browser only goes full screen after a tap, and some (iPhone Safari, in-app browsers) never do. Installed from
     the home screen, Kryex always opens like an app: no address bar, no browser buttons. On a phone that isn't using
     the installed app, a small card offers it once (x hides it for good on this device); "Install app" stays in the
     account menu. Chrome / Edge on Android install in one tap; elsewhere the card says where the browser keeps it. */
  {
    const OFF = 'install-off';
    let deferred = null, card = null;
    const standalone = () => window.matchMedia('(display-mode: standalone), (display-mode: fullscreen)').matches || navigator.standalone === true;
    const phone = () => window.matchMedia('(pointer: coarse) and (max-width: 820px)').matches;
    const ios = /iPhone|iPad|iPod/i.test(navigator.userAgent);
    const how = () => (ios ? 'In Safari, tap Share, then “Add to Home Screen”.'
                           : 'Open your browser’s menu (⋮), then “Install app” or “Add to Home screen”.');
    const install = async () => {
      if (deferred) {
        const d = deferred; deferred = null;
        try { d.prompt(); const r = await d.userChoice; if (r?.outcome === 'accepted') { card?.remove(); card = null; } } catch { /* the browser said no */ }
        return;
      }
      if (card) { card.querySelector('.kxw-inst-text').textContent = how(); card.querySelector('[data-inst="go"]').hidden = true; return; }
      banner(how()); setTimeout(() => banner(''), 6000);
    };
    const showCard = () => {
      if (card || standalone() || !phone() || store.get(OFF, false)) return;
      card = document.createElement('div');
      card.className = 'kxw-install';
      card.setAttribute('role', 'dialog');
      card.setAttribute('aria-label', 'Install Kryex');
      card.innerHTML = '<img src="assets/img/app-icon-192.png" alt="" width="36" height="36">'
        + '<div class="kxw-inst-body"><b>Use Kryex like an app</b><span class="kxw-inst-text">Full screen, straight from your home screen.</span></div>'
        + '<button type="button" class="kxw-inst-go" data-inst="go">Install</button>'
        + '<button type="button" class="kxw-inst-x" data-inst="x" aria-label="Not now"><svg class="ico ico-sm"><use href="#i-x"/></svg></button>';
      card.addEventListener('click', (e) => {
        const b = e.target.closest('[data-inst]');
        if (!b) return;
        if (b.dataset.inst === 'x') { store.set(OFF, true); card.remove(); card = null; return; }
        install();
      });
      document.body.appendChild(card);
    };
    window.addEventListener('beforeinstallprompt', (e) => { e.preventDefault(); deferred = e; });
    window.addEventListener('appinstalled', () => { deferred = null; card?.remove(); card = null; });
    window.addEventListener('load', () => setTimeout(showCard, 4000), { once: true });
    const addItem = () => {
      const lang = document.getElementById('menu-language');
      if (!lang || document.getElementById('menu-install') || standalone()) return;
      const b = document.createElement('button');
      b.className = 'pop-item'; b.id = 'menu-install'; b.type = 'button';
      b.innerHTML = '<svg class="ico ico-sm"><use href="#i-smartphone"/></svg> <span>Install app</span>';
      b.addEventListener('click', () => { document.getElementById('account-menu')?.classList.remove('open'); install(); });
      lang.parentElement.insertBefore(b, lang);
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', addItem, { once: true });
    else addItem();
  }

  /* ── The message box's hint in the chosen language ──────────────────────
     The app keeps its English hint from startup and puts it back whenever a session opens (stream.js
     DEFAULT_PLACEHOLDER), over the translation. Whenever it shows that English default in another language, the
     translated hint goes back in. (A suggested follow-up, which is different text, is left alone.) */
  {
    const fixHint = () => {
      const ta = document.getElementById('composer-input');
      const i18n = window.__kryexI18n;
      if (!ta || !i18n || i18n.lang() === i18n.DEFAULT || !i18n.has('cp.placeholder')) return;
      // The English hints (Code's, and Chat's from chat-start.js) give way to the translation.
      if (ta.placeholder === 'Describe a task, / for attachment…' || ta.placeholder === 'Ask anything, / for attachment…') ta.placeholder = i18n.t('cp.placeholder');
    };
    const watch = () => {
      const ta = document.getElementById('composer-input');
      if (!ta) return;
      new MutationObserver(fixHint).observe(ta, { attributes: true, attributeFilter: ['placeholder'] });
      fixHint();
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', watch, { once: true });
    else watch();
    window.addEventListener('kryex:locale-ready', fixHint);
    window.addEventListener('kryex:locale-changed', fixHint);
    window.addEventListener('kryex:mode', fixHint);
  }


  {
    // Search: a small icon next to "Report a problem", not a wide box in the title bar (Ctrl+K still opens it).
    const moveSearch = () => {
      const btn = document.getElementById('open-palette');
      const bug = document.getElementById('account-report');
      if (!btn || !bug || btn.classList.contains('kxw-search-icon')) return;
      btn.classList.add('kxw-search-icon');
      btn.title = 'Search or run a command (Ctrl+K)';
      btn.setAttribute('aria-label', 'Search or run a command');
      bug.parentElement.insertBefore(btn, bug);
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', moveSearch, { once: true });
    else moveSearch();
  }


  /* ── Allowed computers: which Kryex Code desktops may open this cloud machine ──────────────────────────
     Default: none. A desktop that tries shows up here as "asking"; only this browser can allow it, and Remove closes
     its open connection at once (broker /api/desktop/computers -> kryex-cloud web_desktop). Opened from the account
     menu, and from the link in the "a computer opened your cloud machine" email (#allowed-computers). */
  {
    const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const when = (iso) => { try { return iso ? new Date(iso).toLocaleString() : ''; } catch { return ''; } };
    let box = null;
    const closeBox = () => { box?.remove(); box = null; };
    async function load() {
      const r = await fetch('/api/desktop/computers', { credentials: 'same-origin' });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || 'Couldn’t load your computers.');
      return j.computers || [];
    }
    async function setAllowed(device_id, allowed) {
      const r = await fetch('/api/desktop/computers', { method: 'POST', credentials: 'same-origin',
        headers: { 'content-type': 'application/json' }, body: JSON.stringify({ device_id, allowed }) });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || 'Couldn’t change that computer.');
    }
    async function render() {
      if (!box) return;
      const list = box.querySelector('.kxw-pc-list');
      list.innerHTML = '<div class="kxw-gh-load" aria-hidden="true"></div>';
      let items;
      try { items = await load(); } catch (e) { list.innerHTML = `<p class="kxw-pc-none">${esc(e.message)}</p>`; return; }
      if (!items.length) {
        list.innerHTML = '<p class="kxw-pc-none">No computers yet. When you open a cloud session from Kryex Code on a computer, it asks here first.</p>';
        return;
      }
      const group = (title, rows) => rows.length ? `<h3 class="kxw-pc-sec">${title}</h3>` + rows.join('') : '';
      const row = (c) => {
        const name = c.name || 'A computer';
        const where = [c.last_ip, c.place].filter(Boolean).join(', ');
        const meta = [c.platform, where && `from ${where}`, `first seen ${when(c.requested_at)}`].filter(Boolean).join(' · ');
        if (c.status === 'requested') {
          return `<div class="kxw-pc-row asking"><div class="kxw-pc-info"><b>${esc(name)}</b><span>${esc(meta)}</span>`
            + '<em>Only allow a computer you just signed in on yourself. If you didn’t, someone has your password: deny it and change your password.</em></div>'
            + `<button type="button" class="btn btn-outline" data-remove="${esc(c.device_id)}" data-focus>Deny</button>`
            + `<button type="button" class="btn btn-primary" data-allow="${esc(c.device_id)}">Allow</button></div>`;
        }
        if (c.status === 'allowed') {
          const used = c.last_used_at ? `last used ${when(c.last_used_at)}` : `allowed ${when(c.allowed_at)}`;
          return `<div class="kxw-pc-row"><div class="kxw-pc-info"><b>${esc(name)}</b><span>${esc([meta, used].join(' · '))}</span></div>`
            + `<button type="button" class="btn btn-outline" data-remove="${esc(c.device_id)}">Remove</button></div>`;
        }
        return `<div class="kxw-pc-row denied"><div class="kxw-pc-info"><b>${esc(name)}</b><span>${esc(meta)}</span>`
          + '<em class="kxw-pc-denied">Denied: it can’t open your cloud machine</em></div>'
          + `<button type="button" class="btn btn-outline" data-allow="${esc(c.device_id)}">Allow</button></div>`;
      };
      list.innerHTML = group('Asking to open your cloud machine', items.filter((c) => c.status === 'requested').map(row))
        + group('Allowed', items.filter((c) => c.status === 'allowed').map(row))
        + group('Denied', items.filter((c) => c.status === 'denied').map(row));
      setTimeout(() => list.querySelector('[data-focus]')?.focus(), 0);   // Deny, not Allow, is the default
      list.querySelectorAll('[data-allow]').forEach((b) => b.addEventListener('click', async () => {
        b.disabled = true;
        try { await setAllowed(b.dataset.allow, true); } catch (e) { banner(e.message); setTimeout(() => banner(''), 3000); }
        render();
      }));
      list.querySelectorAll('[data-remove]').forEach((b) => b.addEventListener('click', async () => {
        b.disabled = true;
        try { await setAllowed(b.dataset.remove, false); } catch (e) { banner(e.message); setTimeout(() => banner(''), 3000); }
        render();
      }));
    }
    function openComputers() {
      closeBox();
      box = document.createElement('div');
      box.className = 'kxw-gh-backdrop';
      box.innerHTML = '<div class="kxw-gh kxw-pc" role="dialog" aria-modal="true" aria-labelledby="kxw-pc-title">'
        + '<div class="kxw-gh-head"><svg class="ico" aria-hidden="true"><use href="#i-monitor"/></svg><div>'
        + '<h2 id="kxw-pc-title">Allowed computers</h2><p>Computers running Kryex Code that may open your cloud machine and its '
        + 'sessions. Only allow your own. Removing one disconnects it at once.</p></div>'
        + '<button type="button" class="btn btn-icon kxw-gh-x" aria-label="Close">×</button></div>'
        + '<div class="kxw-pc-list"></div></div>';
      document.body.appendChild(box);
      box.querySelector('.kxw-gh-x').addEventListener('click', closeBox);
      box.addEventListener('mousedown', (e) => { if (e.target === box) closeBox(); });
      render();
    }
    document.addEventListener('keydown', (e) => { if (box && e.key === 'Escape') closeBox(); });
    window.__kxwOpenComputers = openComputers;
    const addMenuItem = () => {
      if (CODE_OFF) return;                                  // no cloud machine for a computer to open
      const lang = document.getElementById('menu-language');
      if (!lang || document.getElementById('menu-computers')) return;
      const b = document.createElement('button');
      b.className = 'pop-item'; b.id = 'menu-computers'; b.type = 'button';
      b.innerHTML = '<svg class="ico ico-sm"><use href="#i-monitor"/></svg> <span>Allowed computers</span>';
      b.addEventListener('click', () => { document.getElementById('account-menu')?.classList.remove('open'); openComputers(); });
      lang.parentElement.insertBefore(b, lang);
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', addMenuItem, { once: true });
    else addMenuItem();
    const fromLink = () => { if (!CODE_OFF && location.hash === '#allowed-computers') { history.replaceState(history.state, '', location.pathname); openComputers(); } };
    window.addEventListener('load', () => setTimeout(fromLink, 300), { once: true });
    window.addEventListener('hashchange', fromLink);
  }

  /* ── Desktop-only areas: a short note instead of an empty screen ────── */
  const DESKTOP_ONLY = [
    ['#toggle-browser', 'The built-in browser is in the Code tab.', () => MODE !== 'code'],
  ];
  document.addEventListener('click', (e) => {
    for (const [sel, text, when] of DESKTOP_ONLY) {
      if (!when()) continue;
      const hit = e.target.closest?.(sel);
      if (hit) { e.preventDefault(); e.stopImmediatePropagation(); banner(text); setTimeout(() => banner(''), 2600); return; }
    }
  }, true);

  // Code: connect at once, so the machine wakes and the link is up while the app's scripts load. Nothing it sends reaches
  // the app before the page has loaded (`held` above), so modules that subscribe late still get "backend-ready".
  // Chat: no machine (chatOpened, once the page has loaded).
  if (machineWanted) connect();
  else if (pageLoaded) chatOpened();
})();
