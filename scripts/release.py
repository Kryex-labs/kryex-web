"""Release Kryex web: build both images from a committed tree, push, and roll the service.

    python scripts/sync_upstream.py      # bring the desktop backend + renderer (recorded commit)
    python scripts/release.py            # build web, images, push; deploy broker; point machines + warm pool at the image

Tag = <kryex-web commit>-<kryex-code-main commit>, so every running image traces to both sources.
Refuses a dirty kryex-web tree. The broker deploy only swaps the image and SANDBOX_IMAGE: all other settings
(network, secrets, scaling) stay as configured on the service. Running machines keep their image until they next
start (they stop themselves when idle).
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGION = "asia-southeast1"
PROJECT = "project-dbd0eb40-650b-4012-9b0"
REPO = f"{REGION}-docker.pkg.dev/{PROJECT}/kryex-web"


def run(*args, env=None, **kw):
    print("+", " ".join(args[:6]), "…" if len(args) > 6 else "")
    return subprocess.run(args, check=True, cwd=ROOT, env=env, **kw)


def main():
    if subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout.strip():
        sys.exit("kryex-web has uncommitted changes: commit them first (every image must match a commit)")
    web = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    up = json.loads((ROOT / "build" / "upstream" / "UPSTREAM.json").read_text())
    if up.get("dirty"):
        sys.exit("build/upstream was copied from a dirty kryex-code-main checkout: re-sync from a clean commit")
    tag = f"{web}-{up['commit'][:8]}"
    sandbox, broker = f"{REPO}/sandbox:{tag}", f"{REPO}/broker:{tag}"

    run(sys.executable, "scripts/build_web.py")
    denv = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    run("docker", "build", "-q", "-f", "sandbox/Dockerfile", "-t", sandbox, ".", env=denv)
    run("docker", "build", "-q", "-f", "broker/Dockerfile", "-t", broker, ".", env=denv)
    run("docker", "push", "-q", sandbox)
    run("docker", "push", "-q", broker)

    gcloud = "gcloud.cmd" if os.name == "nt" else "gcloud"
    run(gcloud, "run", "deploy", "kryex-web", f"--region={REGION}", f"--image={broker}",
        f"--update-env-vars=SANDBOX_IMAGE={sandbox}", "--quiet")
    kenv = {**os.environ, "USE_GKE_GCLOUD_AUTH_PLUGIN": "True"}
    run("kubectl", "-n", "warm-pool", "set", "image", "deployment/placeholder", f"hold={sandbox}", env=kenv)
    print(f"released {tag}")


if __name__ == "__main__":
    main()
