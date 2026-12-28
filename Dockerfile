# Pinned to an exact release and to its digest, so a rebuild cannot silently pick up
# a different base. To update: choose a newer tag and copy its index digest from
# https://hub.docker.com/_/python/tags (or `docker buildx imagetools inspect <tag>`).
FROM python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GATEWAY_HOST=0.0.0.0 \
    GATEWAY_PORT=8000 \
    GATEWAY_DB_PATH=/data/gateway_usage.db

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# Run as an unprivileged user; /data holds the SQLite usage database.
RUN useradd --create-home --uid 10001 gateway \
    && mkdir /data \
    && chown gateway:gateway /data
USER gateway
VOLUME ["/data"]

# Documentation only: the gateway listens on GATEWAY_PORT, whatever it is set to.
EXPOSE 8000

# The probe reads GATEWAY_PORT at run time, so `-e GATEWAY_PORT=9000` is honoured.
# Failures during the start period do not count against the retries.
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + (os.environ.get('GATEWAY_PORT') or '8000') + '/healthz', timeout=2)"]

CMD ["llm-gateway"]
