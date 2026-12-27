#!/bin/sh
# Universal installer / uninstaller for luci-app-homepod-ai on OpenWrt / iStoreOS
# Works on both opkg (21.02/22.03/23.05/24.10/iStoreOS) and apk (25.x+) routers.

set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PKG_DIR="$(cd "$SCRIPT_DIR/../luci-app-homepod-ai" && pwd)"

uninstall() {
	/etc/init.d/homepod-ai stop >/dev/null 2>&1 || true
	/etc/init.d/homepod-ai disable >/dev/null 2>&1 || true
	rm -f /etc/init.d/homepod-ai
	rm -rf /usr/libexec/homepod-ai
	rm -f /usr/libexec/rpcd/luci.homepod-ai
	rm -f /usr/share/luci/menu.d/luci-app-homepod-ai.json
	rm -f /usr/share/rpcd/acl.d/luci-app-homepod-ai.json
	rm -rf /www/luci-static/resources/view/homepod-ai
	rm -rf /tmp/luci-indexcache /tmp/luci-modulecache/* 2>/dev/null || true
	/etc/init.d/rpcd restart >/dev/null 2>&1 || true
	echo "已卸载 luci-app-homepod-ai（/etc/config/homepod-ai 与数据目录已保留）。"
}

install_files() {
	mkdir -p /etc/config /etc/init.d /usr/libexec/homepod-ai /usr/libexec/rpcd \
		/usr/share/luci/menu.d /usr/share/rpcd/acl.d \
		/www/luci-static/resources/view/homepod-ai

	[ -f /etc/config/homepod-ai ] || cp "$PKG_DIR/root/etc/config/homepod-ai" /etc/config/homepod-ai
	cp "$PKG_DIR/root/etc/init.d/homepod-ai" /etc/init.d/homepod-ai
	cp "$PKG_DIR/root/usr/libexec/homepod-ai/firewall.sh" /usr/libexec/homepod-ai/firewall.sh
	cp "$PKG_DIR/root/usr/libexec/homepod-ai/runtime.sh" /usr/libexec/homepod-ai/runtime.sh
	cp "$PKG_DIR/root/usr/libexec/rpcd/luci.homepod-ai" /usr/libexec/rpcd/luci.homepod-ai
	cp "$PKG_DIR/root/usr/share/luci/menu.d/luci-app-homepod-ai.json" /usr/share/luci/menu.d/luci-app-homepod-ai.json
	cp "$PKG_DIR/root/usr/share/rpcd/acl.d/luci-app-homepod-ai.json" /usr/share/rpcd/acl.d/luci-app-homepod-ai.json
	cp "$PKG_DIR/htdocs/luci-static/resources/view/homepod-ai/"*.js /www/luci-static/resources/view/homepod-ai/

	chmod 0644 /etc/config/homepod-ai
	chmod 0755 /etc/init.d/homepod-ai /usr/libexec/homepod-ai/firewall.sh /usr/libexec/homepod-ai/runtime.sh /usr/libexec/rpcd/luci.homepod-ai
	chmod 0644 /usr/share/luci/menu.d/luci-app-homepod-ai.json /usr/share/rpcd/acl.d/luci-app-homepod-ai.json
	chmod 0644 /www/luci-static/resources/view/homepod-ai/*.js

	/etc/init.d/homepod-ai enable
	/etc/init.d/rpcd restart >/dev/null 2>&1 || true
	rm -rf /tmp/luci-indexcache /tmp/luci-modulecache/* 2>/dev/null || true

	echo "安装完成！请刷新 OpenWrt / iStoreOS 网页，在「服务 -> HomePod AI 桥接」中勾选 HomePod MAC 地址并一键启动。"
}

case "${1:-install}" in
	install) install_files ;;
	uninstall|--uninstall) uninstall ;;
	*) echo "用法: $0 [install|uninstall]" >&2; exit 2 ;;
esac
