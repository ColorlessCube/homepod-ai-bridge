# OpenWrt / iStoreOS 一体化插件（luci-app-homepod-ai）

本插件直接在 **OpenWrt / iStoreOS 路由器本机**托管运行完整的 HomePod AI 桥接服务（内置协议代理、语音大脑、统一网页控制台与内置语音识别），并通过路由器防火墙按局域网 **HomePod MAC 地址**将对应流量分流至本机服务。

**装好这一个路由器插件即可完成部署，不需要在局域网其他 NAS 或电脑上另行部署 Docker。**

## 运行前提与兼容说明

- **路由器要求**：iStoreOS（默认自带 Docker 环境）或已安装 `dockerd` + `docker` 的 OpenWrt 软路由（支持 `x86_64` 与 `arm64`，建议内存 ≥ 1 GB、可用存储 ≥ 2 GB，用于运行完整语音大脑与本地离线语音模型）。
- **双防火墙后端自动适配**：自动适配 `nftables`（OpenWrt 22.03 / 23.05 / 24.10 / iStoreOS 默认 `fw4`）与旧版 `iptables`（OpenWrt 21.02 `fw3`），所有规则位于独立表/链中，关闭或卸载时干净移除。
- **不依赖 `dnsmasq-full`**：默认将所选 HomePod 的 TCP 443 重定向至路由器本机内置服务端口（`45674`），由内置代理按握手时的 SNI 自动分流：
  - `guzzoni.apple.com` / `guzzoni-apple-com.v.aaplimg.com` → 经本地代理接入语音大脑；
  - 苹果系统更新域名 → 过滤限制访问；
  - 其他所有域名（Apple Music、AirPlay、iCloud 等）→ 原始加密字节原样转发。
- **仅对选中的 HomePod 生效**：QUIC（UDP 443）、IPv6 443 和系统更新域名过滤仅匹配选中的 HomePod MAC 地址，不影响家里手机、电脑等其他设备的 Siri 与系统升级。

## 安装方式

### 方式一：安装 `.ipk` 包（推荐，iStoreOS / OpenWrt opkg 通用）

在电脑上直接打包（无需 OpenWrt SDK），或从 GitHub Releases 下载预构建的 `.ipk`：

```bash
# 可通过 DEFAULT_IMAGE 预填自己发布的镜像地址
DEFAULT_IMAGE=ghcr.io/aha-duoduoduo/homepod-ai-bridge:latest bash openwrt/scripts/build-ipk.sh
# 产物位于 openwrt/dist/luci-app-homepod-ai_1.0.0-1_all.ipk
```

在 iStoreOS 后台可通过 **iStore → 手动安装** 或 **系统 → 软件包 → 上传软件包** 安装，也可以通过 SSH 安装：

```bash
scp openwrt/dist/luci-app-homepod-ai_1.0.0-1_all.ipk root@192.168.1.1:/tmp/
ssh root@192.168.1.1 "opkg install /tmp/luci-app-homepod-ai_1.0.0-1_all.ipk"
```

### 方式二：通用脚本安装（兼容 OpenWrt 25+ apk 及所有版本）

将 `openwrt/` 目录上传到路由器后运行：

```bash
sh openwrt/scripts/install.sh
# 卸载：sh openwrt/scripts/install.sh uninstall
```

## 使用步骤（路由器单机完成全部流程）

1. 刷新路由器后台，打开 **服务 → HomePod AI 桥接**。
2. 保持运行方式为默认的 **路由器本机一体运行**：
   - 设置一个 **网页控制台登录令牌**（留空也会自动生成并打印在「状态与日志」页）；
   - 设置 **数据存放目录**（iStoreOS 建议选外挂盘或大容量分区，例如 `/mnt/sata1/homepod-ai`）；
   - 确认 **内置一体化镜像地址**（支持 GHCR、镜像加速或本机导入的镜像名）。
3. 在 **已选 HomePod MAC 列表** 下拉菜单中直接勾选局域网里的 HomePod。
4. 勾选 **启用 HomePod AI 桥接**，点击 **保存并应用**——插件会自动在本机拉取并启动服务，然后自动生效 MAC 分流规则。
5. 点击页面顶部的 **「打开统一网页控制台」** 按钮（默认跳转路由器 `8790` 端口），在网页里填写你的 AI 供应方、Jev、语音合成与 Home Assistant 接口地址和密钥即可开始使用。

> **进阶选项**：如果你更希望把服务跑在局域网另一台主机上、只让路由器做 MAC 分流转发，也可以把「运行方式」切换为 **外部主机转发** 并填入该主机 IP（会自动开启发夹 NAT）。

## 注意事项

- 如果路由器防火墙开启了 **硬件流量卸载（Hardware Flow Offloading）**，转发规则可能会被硬件加速跳过；若「状态与日志」页累计转发包数始终为 0，请在「网络 → 防火墙」中关闭硬件卸载后再试。
- 请确保 HomePod 与运行本插件的路由器处于同一局域网网桥（`br-lan`）下，不要隔着带 NAT 的二级路由。
