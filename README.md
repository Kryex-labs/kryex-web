# kryex-web

Kryex Code on the web — **app.kryexlabs.com**. Chat and Code tabs, the same Kryex Code app as the desktop,
with each session in its own sandbox on GCP. Cloud sessions also show up in Kryex Code desktop.

* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — the pieces and how they fit
* [docs/SECURITY.md](docs/SECURITY.md) — the rules every piece is held to (public internet, hostile input)

| Folder | What |
|---|---|
| `sandbox/` | the per-session image: the desktop backend (unchanged) + `sandboxd.py` |
| `broker/` | the public service: sign-in, sessions, quotas, WebSocket relay to sandboxes |
| `web/` | the desktop renderer + `web-host.js` (the browser's stand-in for Electron) |
| `scripts/sync_upstream.py` | copies backend + renderer from kryex-code-main at a recorded commit |

Local sandbox test:

```
python scripts/sync_upstream.py
docker build -f sandbox/Dockerfile -t kryex-sandbox:dev .
docker run --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
  -v kx-data:/data -p 127.0.0.1:18080:8080 -e SANDBOX_TOKEN=test-token-123 -e SANDBOX_DATA_KEY=<base64 32 bytes> kryex-sandbox:dev
python sandbox/test_sandboxd.py
```

## Client IP behind Google's proxies (broker/security.py)

The broker takes the browser's address as the right-most X-Forwarded-For entry that is NOT our own infrastructure
(`TRUSTED_PROXIES`: the external load balancer 34.107.225.42 in front of app.kryexlabs.com and auth.kryexlabs.com, plus
Google's front-end ranges). That address is reported to Kryex Cloud as the person's network (presence, free-model
rules), so a forged header must never choose it: `python broker/test_security.py` covers direct Cloud Run, the load
balancer, forged entries and forged load-balancer entries. `TRUSTED_PROXY_HOPS=0` (local dev) uses the socket peer.

If the load balancer's address changes, update `TRUSTED_PROXIES` in the same release, then re-check live that a
request with `X-Forwarded-For: 1.2.3.4` still records the real address in `kryex.web_presence`.
