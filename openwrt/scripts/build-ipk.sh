#!/usr/bin/env bash
# Build an architecture-independent OpenWrt/iStoreOS .ipk package without requiring the OpenWrt SDK.
# Optional: DEFAULT_IMAGE=ghcr.io/<owner>/homepod-ai-bridge:latest bash openwrt/scripts/build-ipk.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OPENWRT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PKG_SRC="$OPENWRT_DIR/luci-app-homepod-ai"
OUT_DIR="${1:-$OPENWRT_DIR/dist}"

PKG_NAME="luci-app-homepod-ai"
PKG_VERSION="${PKG_VERSION:-1.0.0-1}"
PKG_ARCH="all"
IPK_FILE="$OUT_DIR/${PKG_NAME}_${PKG_VERSION}_${PKG_ARCH}.ipk"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$WORK/data" "$WORK/control" "$OUT_DIR"

cp -R "$PKG_SRC/root/." "$WORK/data/"
mkdir -p "$WORK/data/www/luci-static/resources/view/homepod-ai"
cp -R "$PKG_SRC/htdocs/luci-static/resources/view/homepod-ai/." \
  "$WORK/data/www/luci-static/resources/view/homepod-ai/"

# Optionally inject the published container image name into default UCI config
if [ -n "${DEFAULT_IMAGE:-}" ]; then
  sed "s|option image '.*'|option image '${DEFAULT_IMAGE}'|" \
    "$WORK/data/etc/config/homepod-ai" > "$WORK/data/etc/config/homepod-ai.tmp"
  mv "$WORK/data/etc/config/homepod-ai.tmp" "$WORK/data/etc/config/homepod-ai"
fi

chmod 0644 "$WORK/data/etc/config/homepod-ai"
chmod 0755 "$WORK/data/etc/init.d/homepod-ai"
chmod 0755 "$WORK/data/usr/libexec/homepod-ai/firewall.sh"
chmod 0755 "$WORK/data/usr/libexec/homepod-ai/runtime.sh"
chmod 0755 "$WORK/data/usr/libexec/rpcd/luci.homepod-ai"
chmod 0644 "$WORK/data/usr/share/luci/menu.d/luci-app-homepod-ai.json"
chmod 0644 "$WORK/data/usr/share/rpcd/acl.d/luci-app-homepod-ai.json"
chmod 0644 "$WORK/data/www/luci-static/resources/view/homepod-ai/"*.js

find "$WORK" -name '.DS_Store' -delete

INSTALLED_SIZE="$(du -sk "$WORK/data" | awk '{print $1}')"

cat > "$WORK/control/control" <<EOF
Package: ${PKG_NAME}
Version: ${PKG_VERSION}
Depends: luci-base
Section: luci
Architecture: ${PKG_ARCH}
Installed-Size: ${INSTALLED_SIZE}
Maintainer: HomePod AI Bridge Contributors
License: MIT
Description: All-in-one LuCI app for HomePod AI Bridge - runs the integrated proxy/brain/ASR engine right on OpenWrt/iStoreOS and transparently redirects selected HomePod MAC addresses.
EOF

cat > "$WORK/control/conffiles" <<'EOF'
/etc/config/homepod-ai
EOF

cat > "$WORK/control/postinst" <<'EOF'
#!/bin/sh
[ -n "${IPKG_INSTROOT}" ] || {
	/etc/init.d/homepod-ai enable >/dev/null 2>&1 || true
	/etc/init.d/rpcd restart >/dev/null 2>&1 || true
	rm -rf /tmp/luci-indexcache /tmp/luci-modulecache/* 2>/dev/null || true
}
exit 0
EOF

cat > "$WORK/control/prerm" <<'EOF'
#!/bin/sh
[ -n "${IPKG_INSTROOT}" ] || {
	/etc/init.d/homepod-ai stop >/dev/null 2>&1 || true
	/etc/init.d/homepod-ai disable >/dev/null 2>&1 || true
}
exit 0
EOF

chmod 0644 "$WORK/control/control" "$WORK/control/conffiles"
chmod 0755 "$WORK/control/postinst" "$WORK/control/prerm"

printf '2.0\n' > "$WORK/debian-binary"

export COPYFILE_DISABLE=1
TAR_OPTS=(--format=ustar)
if tar --version 2>/dev/null | grep -qi gnu; then
  TAR_OPTS+=(--owner=0 --group=0 --numeric-owner)
else
  TAR_OPTS+=(--uid 0 --gid 0 --uname root --gname root)
fi

(cd "$WORK/control" && tar "${TAR_OPTS[@]}" -czf "$WORK/control.tar.gz" .)
(cd "$WORK/data" && tar "${TAR_OPTS[@]}" -czf "$WORK/data.tar.gz" .)
(cd "$WORK" && tar "${TAR_OPTS[@]}" -czf "$IPK_FILE" ./debian-binary ./control.tar.gz ./data.tar.gz)

echo "Built: $IPK_FILE"
