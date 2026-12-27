# 架构与数据流说明

本文介绍一体化单镜像容器和 OpenWrt / iStoreOS 插件的工作方式。

## 1. 单镜像一体化运行结构

根目录 `Dockerfile` 将三个组件打包进同一个镜像（代理与语音大脑使用各自独立的 Python 虚拟环境，互不冲突），由 `docker/entrypoint.py` 统一引导：

1. `asr-voicekey`：监听 `127.0.0.1:8000`，提供内置本地离线与云端语音识别，数据存放在 `/data/voicekey`。
2. `homepod-brain`：监听 `0.0.0.0:8790`，提供统一网页控制台、语音业务管线、本地笔记与代理管理转发，数据存放在 `/data/brain`。
3. `homepod-proxy`：监听 `0.0.0.0:8080`（标准代理）、`0.0.0.0:8443`（直连 SNI 加密）和 `0.0.0.0:8089`（管理与健康检查），数据存放在 `/data/proxy`。

三者在容器内部通过 `127.0.0.1` 通信，内部桥接令牌每次启动自动生成，无需手动配置；所有用户持久化数据统一放在单个 `/data` 目录中。

## 2. 两种独立部署路径

- **OpenWrt / iStoreOS 插件**：插件自带 `/usr/libexec/homepod-ai/runtime.sh` 与 `/usr/libexec/homepod-ai/firewall.sh`，在路由器本机自动拉起 `homepod-ai-bridge` 容器，并用 `nftables`（fw4）或 `iptables`（fw3）把所选 HomePod MAC 地址的 TCP 443 流量直接重定向到本机 `45674` 端口，同时仅针对这些 MAC 过滤 UDP 443（QUIC）、IPv6 443 与系统更新域名。全程在路由器单机完成，不需要其他主机。
- **独立 Docker 部署**：用户通过 `docker compose up -d` 启动同一镜像，用自己的局域网分流工具（Mihomo / sing-box / Surge 等）把 HomePod 流量送入 `45673` 标准代理端口。

## 3. 直连 SNI 端口与语音桥接流程

1. 代理在 `8443`（映射为 `45674`）上开启按需上游连接的直连 SNI 监听：
   - 命中 `block`（系统更新域名）→ 不连上游，直接关闭；
   - 命中 `passthrough`（Apple Music、iCloud、AirPlay 等）→ 动态按 SNI 直连上游并保持原始加密字节原样转发；
   - 命中 `intercept`（`guzzoni.apple.com` 等）→ 连接上游取得证书链后启用旧版客户端证书链兼容模式，进入 `ACE /ace` 协议解帧和语音大脑桥接。
2. 说话时代理同时向苹果和 `brain`（`GET /v1/stream`）实时发送 Opus 语音包；`brain` 识别、分流、执行动作或问答并边合成边下发语音，代理按回复计划原样放行、替换声音或改用我们的完整回复；任何超时或异常均自动回退放行 Siri。

## 4. 配置与密钥分层存储

- `/data/config/policy.json` 与 `/data/config/brain.yaml`：首次启动自动从镜像内置默认模板初始化。
- `/data/brain/settings.json`：网页前端修改的所有非密钥配置增量。
- `/data/brain/secrets.json`：网页前端填写的外部服务密钥（权限 `0600`），优先级高于环境变量；接口永远只返回脱敏提示。
- `/data/proxy/bridge.json`：网页「代理」页保存的桥接模式、设备白名单、备注和超时设置。
