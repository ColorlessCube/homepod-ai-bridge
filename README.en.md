<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg">
  <img alt="HomePod AI Bridge" src="docs/assets/banner-light.svg" width="820">
</picture>

<br/>

# HomePod AI Bridge

**Connect your HomePod to your own LLM voice assistant, custom TTS voices, and Home Assistant**<br/>
**while preserving native Apple Siri for music, timers, alarms, and weather**

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-111111?style=flat-square" alt="MIT License"/></a>
  <img src="https://img.shields.io/badge/HomePod_OS-%E2%89%A4%2027.3-2f6feb?style=flat-square" alt="HomePod OS ≤ 27.3"/>
  <img src="https://img.shields.io/badge/Docker-Single_Image-0db7ed?style=flat-square&logo=docker&logoColor=white" alt="Docker Single Image"/>
  <img src="https://img.shields.io/badge/OpenWrt_%2F_iStoreOS-LuCI_Plugin-00b5e2?style=flat-square" alt="OpenWrt / iStoreOS Plugin"/>
</p>

<p>
  <a href="README.md">简体中文</a> · <strong>English</strong>
</p>

<p>
  <a href="#deployment-options">Deployment Options</a> ·
  <a href="#features">Features</a> ·
  <a href="#how-it-works">How It Works</a> ·
  <a href="#option-1-openwrt--istoreos-plugin">Router Plugin</a> ·
  <a href="#option-2-standalone-docker-container">Docker</a> ·
  <a href="#repository-structure">Structure</a>
</p>

</div>

---

> [!NOTE]
> **Project Scope**: This repository is an experimental demo that has not been exhaustively tested, intended only to share the end-to-end architecture and a runnable reference implementation. Because every home network, router setup, and AI provider differs, there is no one-click universal setup—you will likely need to adapt the network routing and API settings to your own environment.

> [!TIP]
> **We recommend having your AI Agent read this repository and handle the deployment for you.**

> [!IMPORTANT]
> **Requirements & Compatibility**:
> - **Legacy HomePod OS only**: The local protocol proxy uses a legacy client certificate-chain compatibility mode (no profile installation needed on the HomePod) and applies to HomePod OS **27.3 and earlier**.
> - **Keep update filtering enabled**: Both the default proxy policy and the router plugin include software-update domain filtering scoped to selected HomePods so they do not auto-upgrade to versions newer than 27.3 (other Apple devices on your LAN remain unaffected).

---

<h2 id="deployment-options">Two Independent Deployment Options</h2>

| Option | Best For | Hardware Needed | Traffic Routing |
|---|---|---|---|
| **Option 1: OpenWrt / iStoreOS Plugin** | iStoreOS or Docker-capable OpenWrt routers | **Router only** (the plugin runs the container locally on the router) | Pick your HomePod MAC addresses directly in LuCI |
| **Option 2: Standalone Docker Container** | Existing NAS / Mac / Linux server with Mihomo, sing-box, Surge, or custom LAN routing | Your server + your existing router/proxy rules | Route HomePod traffic to port `45673` |

---

<h2 id="features">Features</h2>

| Area | Capabilities |
|---|---|
| **Built-in Speech Recognition** | Ready out of the box with built-in local offline and cloud speech recognition, plus support for any custom OpenAI-compatible transcription endpoint. |
| **Native Siri Preserved** | Music, playback controls, volume, alarms, timers, and weather pass directly to Apple Siri; smart-home commands run via Home Assistant (or optional HomePod native HomeKit templates); general Q&A, web search, and conversation go to your LLM assistant. |
| **Live Web Search & Continuous Dialogue** | Works with any OpenAI-compatible chat completions provider, supports autonomous web search (generic JSON / Tavily / Brave / SearXNG), direct webpage text fetching, and a local family notebook (`notes.md`); HomePod listens for follow-ups automatically and supports mid-sentence barge-in or stop phrases. |
| **Custom Voices (TTS)** | Ships with keyless Microsoft Edge TTS and supports Fish Audio or any OpenAI-compatible speech endpoint; optionally replaces Apple Siri's spoken voice with your chosen TTS voice while keeping Siri's reply text. |
| **Unified Web Console** | Single web UI on port `8790` to configure every API URL, key, model, system prompt, voice, device, routing rule, and proxy bridge toggle at runtime. Keys entered in the UI are stored in a restricted `0600` file and only masked hints are returned to the browser. |

---

<h2 id="how-it-works">How It Works</h2>

```mermaid
flowchart LR
    HP["HomePod<br/>(OS ≤ 27.3)"] --> P["Protocol Proxy<br/>:45673 HTTP Proxy / :45674 Direct TLS"]
    P -->|"Music · Alarms · Weather"| SIRI["Apple Siri<br/>Pass-through / Optional Voice Swap"]
    P -->|"Update Domains"| FLT["Filtered<br/>(Selected HomePods Only)"]
    P <-->|"Live Opus Audio & Reply Plan"| B["Voice Brain + Web Console (:8790)"]
    B --> ASR["Built-in ASR<br/>Offline / Cloud / Custom"]
    B --> RULE["Rules & Device Commands"]
    RULE --> HA["Home Assistant / HomeKit"]
    B --> JEV["Jev Classifier (Optional)<br/>Falls Back to Built-in Rules"]
    B --> LLM["AI Assistant<br/>OpenAI-Compatible + Search / Fetch / Notes"]
    B --> TTS["TTS Synthesis<br/>Edge / Fish Audio / Custom"]
```

Every utterance streams simultaneously to Apple and to the local Voice Brain. When the Brain decides to handle a turn, the proxy discards Apple's reply frames and streams our synthesized response instead. If any external service is unconfigured, times out, or fails, the proxy falls back cleanly to Apple Siri so basic speaker functionality is never disrupted. See [docs/architecture.md](docs/architecture.md) for deeper technical details.

---

## Option 1: OpenWrt / iStoreOS Plugin

Designed for iStoreOS (includes Docker out of the box) or OpenWrt routers with `dockerd` (`x86_64` / `arm64`, 1 GB+ RAM recommended). **No external Docker host is needed.**

1. **Install the plugin** (see [openwrt/README.md](openwrt/README.md)):
   - Build the architecture-independent `.ipk` locally via `bash openwrt/scripts/build-ipk.sh` (or download from GitHub Releases) and install it through iStoreOS / OpenWrt LuCI;
   - Or upload `openwrt/` to your router and run `sh openwrt/scripts/install.sh`.
2. **Select HomePod MACs & Enable**:
   - Open **Services → HomePod AI Bridge** in LuCI;
   - Keep the default **Router Built-in All-in-One** mode, optionally set a console login token and persistent data directory (e.g., an external disk path on iStoreOS);
   - Pick your **HomePod MAC addresses** from the scanned LAN device dropdown;
   - Enable the service and click **Save & Apply**—the plugin starts the local all-in-one container and applies MAC-scoped routing & update-filtering rules (iPhones and Macs on the same LAN keep normal Siri and OS updates).
3. **Configure Providers in the Web Console**:
   - Click **Open Unified Web Console** (`http://<router-ip>:8790`) and enter your LLM provider, optional Jev classifier, TTS, and Home Assistant URLs and API keys in the **Services** tab.

---

## Option 2: Standalone Docker Container

Ideal if you already run a Synology NAS, Mac, or Linux server and prefer routing HomePod traffic yourself via Mihomo, sing-box, Surge, or custom gateway rules.

### 1. Start the Single All-in-One Container

```bash
cp .env.example .env
# Set ADMIN_TOKEN in .env (if left blank, one is auto-generated and printed in container logs).
# All external API URLs and keys can remain blank and be configured directly in the Web UI.
docker compose up -d --build
```

Exposed ports:

| Port | Purpose |
|---|---|
| `8790` | Unified Web Console (configure all providers, keys, devices, rules, and proxy) |
| `45673` | Standard HTTP proxy port (route HomePod traffic here from your gateway/proxy) |
| `45674` | Direct SNI TLS port (optional) |

### 2. Configure Everything in the Web Console

Open `http://<host-ip>:8790` and sign in with your `ADMIN_TOKEN`:
- **Services**: Enter your OpenAI-compatible LLM provider (base URL, API key, model, thinking level, system prompt), optional Jev classifier (URL, API key, model), TTS backends (Edge / Fish Audio / custom OpenAI-compatible TTS), ASR order (offline / cloud / custom), web search & page fetch, and Home Assistant URL/token, then click Save.
- **Flow / Devices / Proxy / Log**: Adjust routing thresholds and voices, manage smart-home devices, toggle discovered HomePods and bridge settings, replay recordings, or test utterances live.

### 3. Route HomePod Traffic to Port `45673`

See [docs/routing-templates.md](docs/routing-templates.md) for ready-to-adapt Mihomo, sing-box, and Surge (Apple TV / Mac gateway) rules targeting `<host-ip>:45673` along with UDP 443 and update-domain filtering scoped to your HomePod's LAN IP.

---

<h2 id="repository-structure">Repository Structure</h2>

<details>
<summary>Expand full directory tree</summary>

```text
├── Dockerfile                Single all-in-one image (proxy + brain + built-in ASR)
├── docker-compose.yml        Standalone Docker Compose setup (compatible with DSM Compose 2.20)
├── docker/entrypoint.py      Container supervisor and first-run default config initializer
├── .github/workflows/        Multi-arch GHCR image & OpenWrt .ipk release workflow
├── .env.example              Blank-key environment template
├── config/                   Default proxy policy and example device config
├── services/
│   ├── proxy/                HomePod-Proxy (HTTP + direct SNI TLS, auto discovery, ACE bridge)
│   ├── brain/                HomePod-Brain (full Web UI config, 0600 secrets store, voice pipeline)
│   └── asr-voicekey/         Built-in speech recognition service (offline / cloud)
├── openwrt/
│   ├── luci-app-homepod-ai/  Self-hosted OpenWrt / iStoreOS LuCI plugin (local container + MAC routing)
│   └── scripts/              Architecture-independent .ipk builder & universal installer
└── docs/                     Architecture guide, routing templates, verification notes, assets
```

</details>

---

## License & Disclaimer

The main codebase is licensed under the [MIT License](LICENSE). Intended for personal smart-home experimentation only.
