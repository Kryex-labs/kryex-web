"""Release Kryex web: build both images from a committed tree, push, and roll the service.

    python scripts/sync_upstream.py      # bring the desktop backend + renderer (recorded commit)
    python scripts/release.py            # build web, the broker image, push; deploy broker. No machines (Code is off)
    python scripts/release.py --machines # Code back on the web: also the machines' image, and the warm pool at it

Tag = <kryex-web commit>-<kryex-code-main commit>, so every running image traces to both sources.
Refuses a dirty kryex-web tree. The broker deploy only swaps the image (and SANDBOX_IMAGE with --machines): all other
settings (network, secrets, scaling) stay as configured on the service. Running machines keep their image until they
next start (they stop themselves when idle).

Code on the web is off since 2026-12-16 (broker/app.py WEB_CODE): a plain release never touches the cluster, so it can't
start a server again. To bring Code back: --machines (sets KRYEX_WEB_CODE=on), then scale warm-pool/placeholder to 1.
The service's traffic is pinned to a revision: move it by hand after checking the new one.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGION = "asia-southeast1"
PROJECT = "project-dbd0eb40-650b-4012-9b0"
REPO = f"{REGION}-docker.pkg.dev/{PROJECT}/kryex-web"
EGRESS_ADDRESS = "kryex-web-egress"               # the cluster's Cloud NAT address (the machines' outbound IP)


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
    machines = "--machines" in sys.argv[1:]
    denv = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    images = [("broker/Dockerfile", broker)] + ([("sandbox/Dockerfile", sandbox)] if machines else [])
    for dockerfile, image in images:
        run("docker", "build", "-q", "-f", dockerfile, "-t", image, ".", env=denv)
    for _, image in images:
        run("docker", "push", "-q", image)

    gcloud = "gcloud.cmd" if os.name == "nt" else "gcloud"
    if not machines:
        run(gcloud, "run", "deploy", "kryex-web", f"--region={REGION}", f"--project={PROJECT}", f"--image={broker}",
            "--update-env-vars=KRYEX_WEB_CODE=off", "--quiet")
        print(f"released {tag} (Chat; Code is in the desktop app)")
        return
    # The machines' one outbound address (Cloud NAT): the broker takes a machine's token only from there.
    egress = subprocess.run([gcloud, "compute", "addresses", "describe", EGRESS_ADDRESS, f"--region={REGION}",
                             f"--project={PROJECT}", "--format=value(address)"],
                            cwd=ROOT, capture_output=True, text=True).stdout.strip()
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", egress):
        sys.exit(f"couldn't read the machines' address ({EGRESS_ADDRESS}): not deploying (the broker would refuse them)")
    run(gcloud, "run", "deploy", "kryex-web", f"--region={REGION}", f"--image={broker}",
        f"--update-env-vars=KRYEX_WEB_CODE=on,SANDBOX_IMAGE={sandbox},MACHINE_EGRESS_IPS={egress}", "--quiet")
    kenv = {**os.environ, "USE_GKE_GCLOUD_AUTH_PLUGIN": "True"}
    run("kubectl", "-n", "warm-pool", "set", "image", "deployment/placeholder", f"hold={sandbox}", env=kenv)
    print(f"released {tag}")


if __name__ == "__main__":
    main()
