<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg">
  <img alt="HomePod AI Bridge" src="docs/assets/banner-light.svg" width="820">
</picture>

<br/>

# HomePod AI 桥接

**给家里的 HomePod 接上自己的大模型语音助手、自定义音色与 Home Assistant 智能家居控制**<br/>
**同时原样保留 Siri 擅长的音乐、闹钟、计时和天气**

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-111111?style=flat-square" alt="MIT License"/></a>
  <img src="https://img.shields.io/badge/HomePod_OS-%E2%89%A4%2027.3-2f6feb?style=flat-square" alt="HomePod OS ≤ 27.3"/>
  <img src="https://img.shields.io/badge/Docker-Single_Image-0db7ed?style=flat-square&logo=docker&logoColor=white" alt="Docker Single Image"/>
  <img src="https://img.shields.io/badge/OpenWrt_%2F_iStoreOS-LuCI_Plugin-00b5e2?style=flat-square" alt="OpenWrt / iStoreOS Plugin"/>
</p>

<p>
  <strong>简体中文</strong> · <a href="README.en.md">English</a>
</p>

<p>
  <a href="#部署方式">部署方式</a> ·
  <a href="#核心特性">核心特性</a> ·
  <a href="#工作原理">工作原理</a> ·
  <a href="#方式一openwrt--istoreos-插件">路由器插件</a> ·
  <a href="#方式二独立-docker-部署自行导流">Docker 部署</a> ·
  <a href="#仓库目录">仓库目录</a>
</p>

</div>

---

> [!NOTE]
> **定位说明**：这是一个 Demo，未经充分测试，仅分享整套架构思路和可运行的参考方案。每个人的家庭网络、路由器和模型供应方都不一样，你可能需要根据自己家里的网络情况重新适配和部署，并不存在傻瓜式的方案。

> [!TIP]
> **建议让你的 AI Agent 帮你阅读本项目并帮你部署。**

> [!IMPORTANT]
> **使用前提**：
> - **仅限旧版 HomePod 系统**：代理层使用旧版客户端证书链兼容模式（无需在 HomePod 上安装证书），适用于 **27.3 及以下版本**。
> - **建议开启更新域名过滤**：默认策略和路由器插件均包含针对选中 HomePod 的系统更新域名过滤，避免自动升到高于 27.3 的新版本后失效（不影响家里其他苹果设备更新）。

---

<h2 id="部署方式">两种独立部署形态（二选一，互不依赖）</h2>

| 部署方式 | 适合谁 | 需要几台设备 | 怎么接入 |
|---|---|---|---|
| **方式一：OpenWrt / iStoreOS 插件** | 使用 iStoreOS 或支持 Docker 的 OpenWrt 软路由 | **仅需路由器这一台**（插件在本机运行容器） | 在路由器网页勾选 HomePod 的 MAC 地址，自动分流接入 |
| **方式二：独立 Docker 容器** | 已有 NAS / Mac / Linux 服务器，且自己用 Mihomo、sing-box、Surge 等局域网工具做分流 | 你自己的服务器 + 现有分流工具 | 将 HomePod 流量导向容器 `45673` 代理端口 |

---

<h2 id="核心特性">核心特性</h2>

| 模块 | 能力说明 |
|---|---|
| **内置语音识别** | 开箱即用，支持纯本地离线语音识别或云端识别，也可外接兼容 OpenAI 标准的自定义转写接口。 |
| **保留 Siri 原有能力** | 音乐、播放控制、调音量、定闹钟、问天气原样交给 Apple Siri；家电控制走 Home Assistant（也可按需配置 HomePod 本机控制）；知识问答、实时搜索与闲聊交给大模型助手。 |
| **边想边说与连续对话** | 支持任意兼容 OpenAI 接口的大模型，可自行决定联网搜索（通用接口 / Tavily / Brave / SearXNG）与直接抓取网页正文，带本地家庭笔记本；回答完自动继续听，随时可插话打断或喊“闭嘴”。 |
| **自定义播报声音** | 自带免密钥微软 Edge 朗读，也可在网页填写 Fish Audio 或其他兼容 OpenAI 的语音合成服务；支持把 Siri 原本的语音回复也替换为你喜欢的音色。 |
| **全项前端配置** | 统一网页控制台（`8790` 端口）集中配置大模型、Jev（可选意图分类服务）、语音合成、Home Assistant、设备规则与代理状态，密钥单独存放在 `0600` 受限文件中，接口仅返回脱敏提示。 |

---

<h2 id="工作原理">工作原理</h2>

```mermaid
flowchart LR
    HP["HomePod<br/>(OS ≤ 27.3)"] --> P["协议代理<br/>:45673 标准代理 / :45674 路由器直连"]
    P -->|"音乐 · 闹钟 · 天气"| SIRI["Apple Siri<br/>原样放行 / 可选换声"]
    P -->|"系统更新域名"| FLT["过滤<br/>(仅限选中 HomePod)"]
    P <-->|"实时 Opus 语音流 & 回复计划"| B["语音大脑 + 统一网页控制台 (:8790)"]
    B --> ASR["内置语音识别<br/>本地离线 / 云端 / 自定义"]
    B --> RULE["固定规则 & 设备命令"]
    RULE --> HA["Home Assistant / HomeKit"]
    B --> JEV["Jev 分类器 (可选)<br/>留空走内置规则"]
    B --> LLM["AI 问答助手<br/>兼容 OpenAI + 搜索 / 读网页 / 笔记"]
    B --> TTS["语音合成<br/>Edge / Fish Audio / 自定义"]
```

每一轮语音同时发给苹果服务器和语音大脑：由语音大脑响应时忽略苹果回复并播放我们的回答；任何外部接口未配置、超时或异常都会自动原样放行 Siri，不影响音箱正常使用。详细说明见 [docs/architecture.md](docs/architecture.md)。

---

## 方式一：OpenWrt / iStoreOS 插件

适合 iStoreOS（内置 Docker 环境）或已安装 `dockerd` 的 OpenWrt 软路由（`x86_64` / `arm64`，建议内存 ≥ 1 GB）。

1. **安装插件**（详见 [openwrt/README.md](openwrt/README.md)）：
   - 在电脑运行 `bash openwrt/scripts/build-ipk.sh` 本地打包（或从 GitHub Releases 下载 `.ipk`），上传到 iStoreOS / OpenWrt 后台安装；
   - 或将 `openwrt/` 目录上传到路由器运行 `sh openwrt/scripts/install.sh`。
2. **勾选 HomePod 并启动**：
   - 打开路由器后台 **服务 → HomePod AI 桥接**；
   - 保持运行方式为默认的 **路由器本机一体运行**，按需填写登录令牌与数据目录（iStoreOS 建议选外挂硬盘目录）；
   - 在局域网设备下拉列表里勾选需要接入的 **HomePod MAC 地址**；
   - 开启总开关并点击 **保存并应用**——插件会自动在路由器本机拉起服务，并应用针对所选 MAC 的分流与防自动更新规则（不影响家里手机、电脑的 Siri 与系统升级）。
3. **打开网页后台填密钥**：
   - 点击插件页面里的 **「打开统一网页控制台」**（路由器 `8790` 端口），在「服务」页填入你自己的大模型、Jev（可选的意图分类服务）、语音合成和 Home Assistant 接口地址与密钥即可。

---

## 方式二：独立 Docker 部署（自行导流）

适合已有群晖 NAS、Mac、Linux 服务器，且习惯用 Mihomo、sing-box、Surge 等工具将 HomePod 流量导入代理的用户。

### 1. 启动单容器镜像

```bash
cp .env.example .env
# 在 .env 填一个 ADMIN_TOKEN（留空也会自动生成并打印在容器日志里），其余接口可全部留空到网页里填
docker compose up -d --build
```

启动后开放端口：

| 端口 | 用途 |
|---|---|
| `8790` | 统一网页控制台（配置全部服务、密钥、设备与代理） |
| `45673` | 标准 HTTP 代理端口（供现有分流工具将 HomePod 流量转入） |
| `45674` | 直连 SNI 加密端口（可选） |

### 2. 打开网页后台填写配置

浏览器访问 `http://<主机IP>:8790`，用管理令牌登录：
- **服务页**：填写 AI 问答供应方（地址、密钥、模型、思考强度、提示词）、Jev（可选意图分类服务，填地址、密钥、模型）、语音合成（Edge / Fish Audio / 自定义服务）、语音识别（内置本地离线 / 云端识别 / 自定义）、联网搜索与读网页、Home Assistant 地址与令牌，点「存下」立即生效。
- **流程页 / 设备页 / 代理页 / 记录页**：切换识别与声音、增删家居设备、开关代理桥接与勾选发现的 HomePod、回放录音和在线「试一句」。

### 3. 将 HomePod 流量导向代理端口 `45673`

参考 [docs/routing-templates.md](docs/routing-templates.md) 中提供的 Mihomo、sing-box 与 Surge（Apple TV / Mac 网关模式）参考配置片段，将 HomePod 的流量指向 `<主机IP>:45673`，并对该 HomePod 启用 UDP 443 与更新域名过滤。

---

<h2 id="仓库目录">仓库目录</h2>

<details>
<summary>点击展开完整目录结构</summary>

```text
├── Dockerfile                单镜像一体化构建（代理 + 语音大脑 + 语音识别）
├── docker-compose.yml        独立 Docker 一键启动编排（兼容群晖 Compose 2.20）
├── docker/entrypoint.py      容器内统一进程引导与默认配置初始化
├── .github/workflows/        自动构建发布多架构镜像与 OpenWrt .ipk 安装包
├── .env.example              空密钥示例配置
├── config/                   通用默认策略与示例设备配置
├── services/
│   ├── proxy/                HomePod-Proxy（双模式监听 + 自动发现 + ACE 桥接）
│   ├── brain/                HomePod-Brain（全项前端配置 + 受限密钥存储 + 统一控制台）
│   └── asr-voicekey/         内置语音识别服务（本地离线 / 云端）
├── openwrt/
│   ├── luci-app-homepod-ai/  OpenWrt / iStoreOS 本机一体化插件（托管容器 + MAC 分流）
│   └── scripts/              .ipk 打包脚本与通用安装脚本
└── docs/                     架构说明、分流参考模板、验证步骤与图标资源
```

</details>

---

## 开源协议与免责声明

本项目主代码采用 [MIT License](LICENSE)。所有代码仅用于个人智能家居实验。
