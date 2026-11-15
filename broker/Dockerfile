# Kryex web broker (Cloud Run). Build from the repo root after sync_upstream.py + build_web.py:
#   docker build -f broker/Dockerfile -t kryex-broker .
FROM python:3.12-slim-bookworm
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin broker
COPY broker/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY broker/*.py /app/broker/
COPY broker/static /app/broker/static
COPY build/web /app/build/web
ENV BROKER_MODE=prod HOST=0.0.0.0 PORT=8080 TRUSTED_PROXY_HOPS=1 SANDBOX_PROVIDER=gke PYTHONUNBUFFERED=1 \
    WEB_DIR=/app/build/web
USER 10001
WORKDIR /app
CMD ["python", "/app/broker/app.py"]
