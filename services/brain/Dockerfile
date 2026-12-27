FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

# 问答助手跑的 Pi，版本固定为 1.11.0
FROM node:22-bookworm-slim AS pi
RUN npm install --global --omit=dev @earendil-works/pi-coding-agent@1.11.0

FROM python:3.12-slim-bookworm
COPY --from=pi /usr/local/bin/node /usr/local/bin/node
COPY --from=pi /usr/local/lib/node_modules/@earendil-works/pi-coding-agent /usr/local/lib/node_modules/@earendil-works/pi-coding-agent
RUN ln -s ../lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js /usr/local/bin/pi
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 BRAIN_CONFIG=/config/brain.yaml
RUN mkdir -p /config /data && chown -R 1000:1000 /config /data
USER 1000:1000
EXPOSE 8790
# 兼容 Docker 24（如群晖 DSM）
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["homepod-brain", "healthcheck"]
CMD ["homepod-brain", "serve"]
