# Docker 流量导入参考模板

如果你不使用仓库里的 OpenWrt 插件，而是用自己现有的局域网分流或代理工具，可以把指定 HomePod 的流量导向 Docker 代理端口（默认 `45673`）。

> 下面模板中的 `192.168.1.50` 替换为你的 **HomePod 局域网固定 IP**，`192.168.1.10` 替换为运行 **Docker 容器的主机 IP**。
> 建议先在路由器里给 HomePod 绑定静态 DHCP IP，并且**只针对 HomePod 的 IP 生效**，不要影响手机和电脑的 Siri 与系统更新。

## 1. Mihomo 参考片段

```yaml
proxies:
  - name: HomePod-Proxy
    type: http
    server: 192.168.1.10
    port: 45673

rules:
  # 1. 仅对 HomePod 过滤苹果系统更新域名
  - AND,((SRC-IP-CIDR,192.168.1.50/32),(DOMAIN-REGEX,(^|[.-])(gdmf|mesu)|(^|\.)(updates(?:-http)?\.cdn-apple\.com|gg\.apple\.com|gs\.apple\.com|gsra\.apple\.com|appldnld\.apple\.com)$)),REJECT
  # 2. 仅对 HomePod 禁用 QUIC (UDP 443)，确保走 TCP 443 进入代理
  - AND,((SRC-IP-CIDR,192.168.1.50/32),(NETWORK,udp),(DST-PORT,443)),REJECT
  # 3. 仅将 HomePod 的 Siri 域名送入 HomePod-Proxy
  - AND,((SRC-IP-CIDR,192.168.1.50/32),(DOMAIN-SUFFIX,guzzoni.apple.com)),HomePod-Proxy
  - AND,((SRC-IP-CIDR,192.168.1.50/32),(DOMAIN,guzzoni-apple-com.v.aaplimg.com)),HomePod-Proxy
```

## 2. sing-box 参考片段

```json
{
  "outbounds": [
    {
      "type": "http",
      "tag": "homepod-proxy",
      "server": "192.168.1.10",
      "server_port": 45673
    }
  ],
  "route": {
    "rules": [
      {
        "source_ip_cidr": ["192.168.1.50/32"],
        "domain_regex": [
          "(^|[.-])(gdmf|mesu)",
          "(^|\\.)(updates(?:-http)?\\.cdn-apple\\.com|gg\\.apple\\.com|gs\\.apple\\.com|gsra\\.apple\\.com|appldnld\\.apple\\.com)$"
        ],
        "action": "reject"
      },
      {
        "source_ip_cidr": ["192.168.1.50/32"],
        "network": "udp",
        "port": 443,
        "action": "reject"
      },
      {
        "source_ip_cidr": ["192.168.1.50/32"],
        "domain": ["guzzoni.apple.com", "guzzoni-apple-com.v.aaplimg.com"],
        "outbound": "homepod-proxy"
      }
    ]
  }
}
```

## 3. Surge（Apple TV / Mac 网关模式）参考片段

```ini
[Proxy]
HomePod-Proxy = http, 192.168.1.10, 45673

[Rule]
AND,((SRC-IP,192.168.1.50),(PROTOCOL,UDP),(DEST-PORT,443)),REJECT
AND,((SRC-IP,192.168.1.50),(DOMAIN-KEYWORD,gdmf)),REJECT
AND,((SRC-IP,192.168.1.50),(DOMAIN-KEYWORD,mesu)),REJECT
AND,((SRC-IP,192.168.1.50),(DOMAIN-SUFFIX,updates.cdn-apple.com)),REJECT
AND,((SRC-IP,192.168.1.50),(DOMAIN-SUFFIX,updates-http.cdn-apple.com)),REJECT
AND,((SRC-IP,192.168.1.50),(DOMAIN,guzzoni.apple.com)),HomePod-Proxy
AND,((SRC-IP,192.168.1.50),(DOMAIN,guzzoni-apple-com.v.aaplimg.com)),HomePod-Proxy
```

## 注意事项

- 请不要误过滤 `gsa.apple.com`、`gsas.apple.com`（Apple ID 身份验证）。
- 如果局域网开启了 IPv6，请确保 HomePod 不会通过 IPv6 跳过上述规则（可以对该 HomePod 限制 IPv6 443 或仅保留 IPv4）。
