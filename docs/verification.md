# 验证与测试指南

## 1. 单元测试

- **Proxy 单元测试**（在含 `mitmproxy` 的环境中或挂入镜像运行）：
  ```bash
  docker run --rm -v "$PWD:/repo" -w /repo/services/proxy --entrypoint /opt/proxy-venv/bin/python homepod-ai-bridge:local -m unittest discover -s tests
  ```
- **Brain 单元测试**：
  ```bash
  cd services/brain
  uv run pytest
  ```

## 2. OpenWrt / iStoreOS 插件校验与打包

```bash
sh -n openwrt/luci-app-homepod-ai/root/etc/init.d/homepod-ai
sh -n openwrt/luci-app-homepod-ai/root/usr/libexec/homepod-ai/firewall.sh
sh -n openwrt/luci-app-homepod-ai/root/usr/libexec/homepod-ai/runtime.sh
sh -n openwrt/luci-app-homepod-ai/root/usr/libexec/rpcd/luci.homepod-ai
sh -n openwrt/scripts/install.sh
bash -n openwrt/scripts/build-ipk.sh
bash openwrt/scripts/build-ipk.sh
```

## 3. 单镜像一体化容器冒烟验证

```bash
cp .env.example .env
# 在 .env 填入 ADMIN_TOKEN=smoke-test-token
docker compose up -d --build
curl -fsS http://127.0.0.1:8790/healthz
curl -fsS http://127.0.0.1:8089/healthz
curl -fsS -H "Authorization: Bearer smoke-test-token" http://127.0.0.1:8790/admin/proxy/overview
```
