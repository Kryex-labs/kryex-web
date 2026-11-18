# Kryex web sandbox: one per session (docs/ARCHITECTURE.md, docs/SECURITY.md).
# Build from the repo root after `python scripts/sync_upstream.py`:
#   docker build -f sandbox/Dockerfile -t kryex-sandbox .
FROM python:3.12-slim-bookworm

# Tools the agent's run_command uses on a repo. No compilers for the image itself; no SSH server.
# Chromium (+ fonts for Indic, Arabic and most scripts) is the Code tab's browser (sandbox/kxbrowser.py).
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl ripgrep procps \
    chromium fonts-liberation fonts-noto-core fonts-noto-color-emoji tini \
 && rm -rf /var/lib/apt/lists/*

# Unprivileged user; the pod runs it with a read-only root filesystem (only /data and /tmp writable).
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin kryex

COPY build/upstream/backend/requirements.txt /tmp/backend-requirements.txt
COPY sandbox/requirements.txt /tmp/sandbox-requirements.txt
RUN pip install --no-cache-dir -r /tmp/backend-requirements.txt -r /tmp/sandbox-requirements.txt \
 && rm /tmp/*-requirements.txt

COPY build/upstream/backend /app/backend
COPY build/upstream/UPSTREAM.json /app/UPSTREAM.json
COPY sandbox/sandboxd.py sandbox/adopt.py sandbox/backend_patch.py sandbox/kxgit.py sandbox/kxbrowser.py sandbox/kxfiles.py sandbox/kxterm.py sandbox/kxsummary.py sandbox/kxstore.py sandbox/kxenv.py /app/
# Web-only fix to the copied backend (cold start waited 15 s for its key): see sandbox/backend_patch.py.
RUN python /app/backend_patch.py /app/backend
RUN python -m compileall -q /app/backend /app/sandboxd.py || true

ENV DATA_DIR=/data BACKEND_DIR=/app/backend PORT=8080 PYTHONDONTWRITEBYTECODE=1
# One person per machine: every process here keeps the backend's files in the flat layout (code_agent _one_account_machine)
ENV KRYEX_ONE_ACCOUNT=1
RUN mkdir -p /data && chown kryex:kryex /data
USER 10001
WORKDIR /data
EXPOSE 8080
# tini as PID 1 reaps orphaned helper processes (Chromium's) so they never pile up as zombies.
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "/app/sandboxd.py"]
