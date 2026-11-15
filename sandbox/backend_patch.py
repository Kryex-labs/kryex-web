"""Build-time patch of the upstream Kryex Code backend, for the web machine image only (sandbox/Dockerfile).

Why: on a host without DPAPI the backend gets its data key as the FIRST stdin frame, but its main thread only starts
reading stdin after the startup hooks. A hook that opens a stored secret on the main thread therefore waits the full
15 s key timeout (kryex_secrets._wait_for_key) while the key sits unread in the pipe. On every cold start of a web
machine that was 15 of the ~16 seconds people stared at the loading skeleton (measured 2026-11-16).

Fix: when sandboxd says so (KRYEX_KEY_FRAME_FIRST=1, set only by sandboxd, which always writes the key frame before
anything else), read and install that frame before the startup hooks. The desktop never sets the flag: unchanged.

Fails the image build if the upstream code it anchors on ever changes, instead of silently not applying.
"""
import sys
from pathlib import Path

ANCHOR = '''    if args.mode == "stdio":
        try:
            import kryex_secrets as _sec_boot
            _sec_boot.expect_local_key()
        except Exception:
            pass
'''

PATCH = ANCHOR + '''
    # [kryex-web patch: sandbox/backend_patch.py] the key frame is first on stdin; install it before the startup
    # hooks, so nothing on this thread waits 15 s for a frame only this thread would read.
    if args.mode == "stdio" and os.environ.get("KRYEX_KEY_FRAME_FIRST") == "1":
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        try:
            _first = json.loads(sys.stdin.readline() or "{}")
            if isinstance(_first, dict) and _first.get("type") == "local_key":
                _apply_local_key_frame(_first)
            else:
                _log.error("stdio: expected the key frame first (KRYEX_KEY_FRAME_FIRST); got something else")
        except Exception as _exc:
            _log.warning(f"stdio: early key frame skipped: {_exc}")
'''


def main(backend_dir: str) -> None:
    path = Path(backend_dir) / "http_server.py"
    text = path.read_text(encoding="utf-8")
    if "[kryex-web patch: sandbox/backend_patch.py]" in text:
        print("backend_patch: already applied")
        return
    n = text.count(ANCHOR)
    if n != 1:
        sys.exit(f"backend_patch: expected the startup anchor exactly once in {path}, found {n}: upstream changed")
    path.write_text(text.replace(ANCHOR, PATCH), encoding="utf-8")
    print("backend_patch: key frame read before startup hooks")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/app/backend")
