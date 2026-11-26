/* Sign-in for app.kryexlabs.com — the same hardened Kryex sign-in the desktop app uses (Cloudflare check,
   Google, GitHub, email), on Kryex Cloud's own page.

   1. This browser starts the sign-in at Kryex Cloud (so it is tied to the visitor's own network) and asks for a
      collect key (bind=1): only whoever holds it can collect the result.
   2. Kryex Cloud's sign-in page opens in a popup; it closes itself when done.
   3. Our server collects the session with the key (it never passes through this page), verifies it, starts the
      person's cloud machine, and sets an HttpOnly cookie. Then we go to the app. */
(() => {
  'use strict';
  // Kryex Cloud's address, from the broker's own settings (the same one its CSP allows); never from the URL.
  const KRYEX = (() => {
    const v = (document.querySelector('meta[name="kryex-cloud"]') || {}).content || '';
    return /^https?:\/\/[^\s"'<>]+$/.test(v) ? v.replace(/\/+$/, '') : 'https://auth.kryexlabs.com';
  })();
  const $ = (s) => document.querySelector(s);
  const buttons = [...document.querySelectorAll('[data-provider]')], status = $('#status'), err = $('#err');
  const next = (() => {
    const n = new URLSearchParams(location.search).get('next') || '/chat';
    // only our own pages (no open redirect) -- with OpenRouter's code and state when Connect OpenRouter came back here
    return /^\/(chat|code)(\?code=[A-Za-z0-9._~-]{1,512}&state=[A-Za-z0-9._~-]{1,512})?$/.test(n) ? n : '/chat';
  })();
  let busy = false;
  // How this person found us, for Kryex staff's Sign-ups page (kryex-cloud app/signup_sources.py): the same small note
  // the website keeps in its kx_src cookie -- the referring site's name, the utm tags on this page's address, the page,
  // the time. No ids, nothing personal, nothing stored on this device: it goes only with the sign-in's start, and Kryex
  // Cloud keeps it only for a NEW account (the website's own note, from an earlier visit, wins).
  const sourceNote = (() => {
    try {
      const q = new URLSearchParams(location.search);
      let r = '';
      try {
        const h = document.referrer ? new URL(document.referrer).hostname.toLowerCase().replace(/^www\./, '') : '';
        if (h && !/(^|\.)kryexlabs\.com$/.test(h) && h !== location.hostname) r = h.slice(0, 120);
      } catch { r = ''; }
      return new URLSearchParams({ r, s: (q.get('utm_source') || '').slice(0, 80), m: (q.get('utm_medium') || '').slice(0, 80),
        c: (q.get('utm_campaign') || '').slice(0, 120), l: location.pathname.slice(0, 200),
        t: String(Math.floor(Date.now() / 1000)) }).toString();
    } catch { return ''; }
  })();

  function say(text) { status.textContent = text; status.hidden = !text; }
  function fail(text) {
    err.textContent = text; err.hidden = !text;
    if (text) { say(''); buttons.forEach((b) => { b.disabled = false; }); busy = false; }
  }

  // A sign-in that couldn't finish on the app's side (its machine refused it) comes back here with the reason.
  try {
    const why = sessionStorage.getItem('kx-signin-msg');
    if (why) { sessionStorage.removeItem('kx-signin-msg'); err.textContent = why; err.hidden = false; }
  } catch { /* storage blocked */ }

  // Every button runs the same sign-in; it only tells Kryex's sign-in page which way the person chose
  // (provider: google | github | email; mode: signin | signup). The page may use the hint or show all choices.
  buttons.forEach((btn) => btn.addEventListener('click', () => start(btn.dataset.provider, btn.dataset.mode || 'signin')));

  async function start(provider, mode) {
    if (busy) return;
    busy = true; buttons.forEach((b) => { b.disabled = true; }); fail('');
    // Open the window now, inside the click, so pop-up blockers allow it; point it at the sign-in page next.
    const w = window.open('about:blank', 'kryex-signin', 'popup,width=480,height=720');
    let init;
    try {
      const src = sourceNote ? `&src=${encodeURIComponent(sourceNote)}` : '';
      const r = await fetch(`${KRYEX}/auth/session/init?client=web&bind=1${src}`, { method: 'POST', body: '' });
      init = await r.json();
      if (!r.ok || !init.state || !init.poll_key) throw new Error(init.detail || 'start failed');
    } catch {
      try { w && w.close(); } catch { /* */ }
      fail("Couldn't reach Kryex sign-in. Check your connection and try again.");
      return;
    }
    const hint = new URLSearchParams({ state: init.state, ...(mode === 'signup' ? { mode: 'signup' } : {}),
      ...(/^(google|github|email)$/.test(provider || '') ? { provider } : {}) });
    const url = `${KRYEX}/auth/login?${hint}`;
    // Google / GitHub open their own sign-in straight away (Kryex Cloud forwards there); email stays on Kryex's page.
    const where = provider === 'google' ? 'with Google' : provider === 'github' ? 'with GitHub' : '';
    if (w && !w.closed) {
      w.location = url;
      say(where ? `Finish signing in ${where} in the window that opened…` : 'Finish signing in in the Kryex window that opened…');
    } else {
      say('Your browser blocked the sign-in window. ');
      const a = document.createElement('a');
      a.href = url; a.target = '_blank'; a.rel = 'noopener'; a.textContent = 'Open the sign-in page';
      status.appendChild(a);
    }

    const until = Date.now() + 10 * 60 * 1000;                 // a sign-in may take a while (email codes)
    let closedAt = 0;
    // The window closing is the moment the person is done: say so at once (the collect below long-polls ~20 s, so it
    // can't be the one to notice).
    const watch = w ? setInterval(() => { if (w.closed) { clearInterval(watch); if (busy) say('Signing you in…'); } }, 300) : 0;
    while (Date.now() < until) {
      // The sign-in window closed and nothing arrived: don't wait forever (a finished sign-in arrives within seconds).
      if (w && w.closed) {
        if (!closedAt) say('Signing you in…');                  // the window closed: say what's happening, never a blank
        closedAt = closedAt || Date.now();
        if (Date.now() - closedAt > 30000) { fail("The sign-in didn't come through. Please try again."); return; }
      }
      let r, j;
      try {
        r = await fetch('/api/auth/collect', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin', body: JSON.stringify({ state: init.state, poll_key: init.poll_key,
            mode: next.startsWith('/code') ? 'code' : 'chat' }) });    // the machine starts at the size that page needs
        j = await r.json().catch(() => ({}));
      } catch { await new Promise((ok) => setTimeout(ok, 2000)); continue; }
      if (r.ok && j.ok) {
        // Signed in (instant): the app opens now and sets up the workspace while it shows (web-host.js says so).
        say('Signed in. Opening Kryex…');
        try { sessionStorage.setItem('kx-just-signed-in', String(Date.now())); } catch { /* storage blocked */ }
        location.replace(next);
        return;
      }
      if (j.pending) { if (w && w.closed && !j.ok) say('Signing you in…'); continue; }
      fail(j.error || 'Sign-in failed. Please try again.');
      return;
    }
    fail('The sign-in timed out. Please try again.');
  }
})();
