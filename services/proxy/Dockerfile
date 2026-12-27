FROM python:3.12-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Pinned mitmproxy commit providing legacy client certificate compatibility helpers.
RUN pip install --prefix=/install \
    "mitmproxy @ git+https://github.com/mitmproxy/mitmproxy.git@70c61f8cb4a237e645400471307cbd97f5af0a4a"


FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/src \
    WEB_DIR=/app/web

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libffi8 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /install /usr/local
WORKDIR /app
COPY src/ /app/src/
COPY web/ /app/web/

RUN mkdir -p /config /data

EXPOSE 8080 8443 8089

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8089/healthz', timeout=2)"]

ENTRYPOINT ["python", "-m", "homepod_proxy"]
