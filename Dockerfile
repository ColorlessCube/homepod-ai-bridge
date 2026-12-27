# All-in-one image for HomePod AI Bridge:
# bundles HomePod-Proxy, HomePod-Brain (Python + Pi), and the built-in ASR service.

FROM python:3.12-slim-bookworm AS proxy-build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/proxy-venv \
    && /opt/proxy-venv/bin/pip install \
       "mitmproxy @ git+https://github.com/mitmproxy/mitmproxy.git@70c61f8cb4a237e645400471307cbd97f5af0a4a"

FROM python:3.12-slim-bookworm AS brain-build
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/brain-venv
WORKDIR /src/brain
COPY services/brain/pyproject.toml services/brain/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY services/brain/src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM node:22-bookworm-slim AS pi-build
RUN npm install --global --omit=dev @earendil-works/pi-coding-agent@1.11.0

FROM rust:1-bookworm AS voicekey-build
RUN apt-get update \
    && apt-get install -y --no-install-recommends cmake libasound2-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
ARG VOICEKEY_REPO=https://github.com/anyshu/voicekey
ARG VOICEKEY_COMMIT=55a023969d5184af94d31608595e5ff8dc3813df
RUN git init -q voicekey && cd voicekey && git fetch -q --depth 1 "$VOICEKEY_REPO" "$VOICEKEY_COMMIT" && git checkout -q FETCH_HEAD
COPY services/asr-voicekey server
RUN cd server && cargo build --release --locked

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libffi8 libasound2 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=proxy-build /opt/proxy-venv /opt/proxy-venv
COPY --from=brain-build /opt/brain-venv /opt/brain-venv
COPY --from=pi-build /usr/local/bin/node /usr/local/bin/node
COPY --from=pi-build /usr/local/lib/node_modules/@earendil-works/pi-coding-agent /usr/local/lib/node_modules/@earendil-works/pi-coding-agent
RUN ln -s ../lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js /usr/local/bin/pi
COPY --from=voicekey-build /src/server/target/release/asr-voicekey /usr/local/bin/asr-voicekey

WORKDIR /app
COPY services/proxy/src/ /app/proxy/src/
COPY services/proxy/web/ /app/proxy/web/
COPY config/policy.json /app/defaults/policy.json
COPY config/brain.yaml /app/defaults/brain.yaml
COPY docker/entrypoint.py /usr/local/bin/homepod-ai-entrypoint
RUN chmod +x /usr/local/bin/homepod-ai-entrypoint && mkdir -p /data

VOLUME ["/data"]
EXPOSE 8080 8443 8089 8790

# 兼容 Docker 24（如群晖 DSM 与部分 OpenWrt / iStoreOS 环境）
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/healthz', timeout=2); urllib.request.urlopen('http://127.0.0.1:8089/healthz', timeout=2)"]

ENTRYPOINT ["/usr/local/bin/homepod-ai-entrypoint"]
