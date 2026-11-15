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

## TRUSTED_PROXY_HOPS (must match what sits in front of the broker)

The broker reads the browser's real address as the entry `TRUSTED_PROXY_HOPS` from the RIGHT of X-Forwarded-For
(broker/security.py). That address is reported to Kryex Cloud as the person's network (presence, free-model rules),
so getting it wrong lets a browser choose its own IP with a forged header.

- Cloud Run directly (today): `TRUSTED_PROXY_HOPS=1`.
- An external HTTPS load balancer in front of Cloud Run: change it to `2` in the same release, then re-check live
  that a request with `X-Forwarded-For: 1.2.3.4` still records the real address in `kryex.web_presence`.
