"""Copy the desktop app's backend and renderer into build/upstream/ for the web images.

The web version runs the SAME Kryex Code: the backend (app/backend) inside each sandbox, the renderer
(prototype/) in the browser. They are copied from a kryex-code-main checkout at a recorded commit, never
forked or edited here — fixes go to kryex-code-main, then this script brings them over.

    python scripts/sync_upstream.py [path-to-kryex-code-main]

Writes build/upstream/{backend,prototype} and build/upstream/UPSTREAM.json (commit, branch, dirty flag).
Refuses a checkout with uncommitted changes to the copied folders unless --allow-dirty, so every image can
be traced to an exact upstream commit.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
DEFAULT_SRC = Path(r"C:\Users\deepa\Downloads\Kryex_labs_development_sprint\kryex-desktop (4)\kryex-desktop")
args = [a for a in sys.argv[1:] if not a.startswith("--")]
SRC = Path(args[0]) if args else DEFAULT_SRC
OUT = HERE / "build" / "upstream"

# Never shipped: the Windows Python runtime, caches, logs, local state.
SKIP = shutil.ignore_patterns("python", "__pycache__", "*.pyc", "logs", "*.log", ".pytest_cache", "*.map",
                              "node_modules", ".git")


def git(*a: str) -> str:
    return subprocess.run(["git", *a], cwd=SRC, capture_output=True, text=True, check=True).stdout.strip()


def main():
    commit, branch = git("rev-parse", "HEAD"), git("rev-parse", "--abbrev-ref", "HEAD")
    dirty = git("status", "--porcelain", "--", "app/backend", "prototype")
    if dirty and "--allow-dirty" not in sys.argv:
        sys.exit(f"{SRC} has uncommitted changes in app/backend or prototype:\n{dirty}\n"
                 "Commit them in kryex-code-main first (or pass --allow-dirty for a local test build).")
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    shutil.copytree(SRC / "app" / "backend", OUT / "backend", ignore=SKIP)
    shutil.copytree(SRC / "prototype", OUT / "prototype", ignore=SKIP)
    meta = {"repo": "Kryex-labs/kryex-code-main", "commit": commit, "branch": branch, "dirty": bool(dirty)}
    (OUT / "UPSTREAM.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file())
    print(f"upstream {commit[:8]} ({branch}){' DIRTY' if dirty else ''} -> {OUT} ({size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
