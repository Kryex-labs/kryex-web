/* Sign-in for app.kryexlabs.com. Talks only to this origin's /api/*; the session lives in an HttpOnly cookie
   this script never sees. */
(() => {
  'use strict';
  const $ = (s) => document.querySelector(s);
  const err = $('#err');
  let pendingEmail = '';

  const next = (() => {
    const n = new URLSearchParams(location.search).get('next') || '/chat';
    return /^\/(chat|code)$/.test(n) ? n : '/chat';             // only our own pages (no open redirect)
  })();

  function show(id) {
    document.querySelectorAll('.step').forEach((f) => { f.hidden = f.id !== id; });
    err.hidden = true;
    document.querySelector(`#${id} input`)?.focus();
  }
  function fail(text) { err.textContent = text; err.hidden = false; }

  async function post(path, body) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 45000);              // the first sign-in starts a cloud machine
    try {
      const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body), credentials: 'same-origin', signal: ctl.signal });
      const j = await r.json().catch(() => ({}));
      return { ok: r.ok && j.ok, status: r.status, j };
    } catch {
      return { ok: false, status: 0, j: { error: ctl.signal.aborted ? 'That took too long. Please try again.' : "Couldn't reach Kryex. Check your connection." } };
    } finally { clearTimeout(t); }
  }

  function busy(form, on, label) {
    const b = form.querySelector('button[type=submit]');
    b.disabled = on;
    if (on) { b.dataset.label = b.textContent; b.textContent = label; } else if (b.dataset.label) b.textContent = b.dataset.label;
  }

  document.querySelectorAll('[data-go]').forEach((b) => b.addEventListener('click', () => show(b.dataset.go)));

  $('#f-signin').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.currentTarget;
    busy(f, true, 'Starting your cloud machine…');
    const r = await post('/api/signin', { email: f.email.value, password: f.password.value });
    busy(f, false);
    if (r.ok) location.replace(next); else fail(r.j.error || 'Sign-in failed. Please try again.');
  });

  $('#f-signup').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.currentTarget;
    busy(f, true, 'Creating…');
    const r = await post('/api/signup', { email: f.email.value, password: f.password.value });
    busy(f, false);
    if (!r.ok) { fail(r.j.error || "Couldn't create the account."); return; }
    pendingEmail = f.email.value.trim();
    $('#v-email').textContent = pendingEmail;
    show('f-verify');
  });

  $('#f-verify').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.currentTarget;
    busy(f, true, 'Starting your cloud machine…');
    const r = await post('/api/verify', { email: pendingEmail, code: f.code.value });
    busy(f, false);
    if (r.ok) location.replace(next); else fail(r.j.error || "That code didn't work.");
  });
})();
