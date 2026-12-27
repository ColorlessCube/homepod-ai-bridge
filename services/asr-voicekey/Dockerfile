# Built-in ASR service built against upstream voicekey source at image build time (not vendored).
FROM rust:1-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends cmake libasound2-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /src
ARG VOICEKEY_REPO=https://github.com/anyshu/voicekey
ARG VOICEKEY_COMMIT=55a023969d5184af94d31608595e5ff8dc3813df
RUN git init -q voicekey && cd voicekey && git fetch -q --depth 1 "$VOICEKEY_REPO" "$VOICEKEY_COMMIT" && git checkout -q FETCH_HEAD
COPY . server
RUN cd server && cargo build --release --locked

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl libasound2 && rm -rf /var/lib/apt/lists/* \
    && install -d -o 1000 -g 1000 /data
COPY --from=build /src/server/target/release/asr-voicekey /usr/local/bin/
USER 1000:1000
VOLUME /data
EXPOSE 8000
# 群晖的 Docker 24.0.2 不认 --start-interval（25 才有），启动后约 30 秒才显示健康
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD ["curl", "-fsS", "http://127.0.0.1:8000/healthz"]
CMD ["asr-voicekey"]
