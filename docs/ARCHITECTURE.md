# Kryex Code on the web — architecture

`app.kryexlabs.com` runs the same Kryex Code app as the desktop, in a browser.
Two tabs: **Chat** (conversation, web research, connectors, artifacts) and
**Code** (a GitHub repo in a private sandbox: read, edit, run, commit, pull
request). Cloud sessions also appear in Kryex Code desktop under **Cloud**.

Enterprise is untouched: web and cloud sessions are off for Enterprise orgs
and self-hosted builds. Nothing here changes the "inside your walls" story.

## Pieces

```
 browser ── HTTPS/WSS ──▶  broker (Cloud Run, app.kryexlabs.com)
                              │  sign-in (Kryex / Supabase accounts)
                              │  sessions: create · list · resume · delete
                              │  quotas, rate limits, origin checks
                              │  WebSocket relay to the session's sandbox
                              ▼
                      sandbox pod (GKE Autopilot, gVisor), one per session
                        sandboxd  ── stdio ──▶  Kryex backend (http_server.py --mode stdio)
                        /data: workspace, sessions, artifacts (kept until the user deletes)

 artifacts / previews ── served from a *.run.app origin, never from kryexlabs.com
 desktop app ── same broker API ── "Cloud" section in the sidebar
```

* **web/** — the desktop renderer (`kryex-code-main/prototype`) plus
  `web-host.js`, which replaces Electron's preload (`window.kryex`) and speaks
  the backend's bridge protocol over the broker's WebSocket. The renderer is
  copied in at build time from a pinned commit (`scripts/sync_upstream.py`);
  it is not forked.
* **sandbox/** — the image each session runs: the desktop backend unchanged,
  started in stdio mode by `sandboxd.py`, which relays frames to and from the
  broker. Data lives under `/data` (APPDATA / LOCALAPPDATA point there).
* **broker/** — the only public service. Authenticates the person, owns the
  session records, starts/stops sandbox pods, and relays each session's
  WebSocket. Sandboxes are never reachable from the internet.

## Identity and models

The person signs in with their Kryex account (Supabase), as on the desktop.
Their sandbox gets **their own** Kryex licence, exactly like a desktop install,
so the same model catalogue, free-model rules, bring-your-own-model and
governance apply. Kryex Cloud recognises web sandboxes as their own client type
("web"), accepted only with the broker's signature — never by imitating the
desktop.

## Lifecycle

* A session's sandbox starts on open and stops when idle (cost); its `/data`
  is kept and restored on the next open. Nothing is deleted until the person
  deletes the session.
* Code sessions: the repo is cloned with a GitHub App installation token for
  that person; Kryex works on a branch and opens a pull request.

## Stages

1. Chat tab live on app.kryexlabs.com.
2. Code tab: GitHub, repo sandboxes, pull requests.
3. Cloud sessions in Kryex Code desktop.
4. Hardening and launch: quotas, abuse limits, cost alerts.
