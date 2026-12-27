#!/bin/sh
# Self-hosted all-in-one engine manager for luci-app-homepod-ai on OpenWrt / iStoreOS.
# Runs the bundled HomePod AI Bridge container right on the router (no external Docker host needed).

set -u

CONTAINER_NAME="homepod-ai-bridge"

log_msg() {
	logger -t homepod-ai "$1" 2>/dev/null || true
}

uci_get() {
	uci -q get "homepod-ai.config.$1" 2>/dev/null || echo "$2"
}

docker_available() {
	command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

container_running() {
	[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null || true)" = "true" ]
}

config_signature() {
	local image="$1" data_dir="$2" console_port="$3" tls_port="$4" http_port="$5" mgmt_port="$6" admin_token="$7"
	printf '%s|%s|%s|%s|%s|%s|%s' "$image" "$data_dir" "$console_port" "$tls_port" "$http_port" "$mgmt_port" "$admin_token"
}

start_engine() {
	local image data_dir console_port tls_port http_port mgmt_port admin_token sig cur_sig
	if ! docker_available; then
		log_msg "local docker daemon not ready; install dockerd or use iStoreOS"
		echo "路由器本机未检测到运行中的 Docker 服务（iStoreOS 默认内置；普通 OpenWrt 请安装 dockerd 与 docker 后重试）。" >&2
		return 1
	fi

	image="$(uci_get image ghcr.io/aha-duoduoduo/homepod-ai-bridge:latest)"
	data_dir="$(uci_get data_dir /opt/homepod-ai)"
	console_port="$(uci_get console_port 8790)"
	tls_port="$(uci_get proxy_tls_port 45674)"
	http_port="$(uci_get proxy_http_port 45673)"
	mgmt_port="$(uci_get proxy_mgmt_port 8089)"
	admin_token="$(uci_get admin_token '')"

	mkdir -p "$data_dir"

	if ! docker image inspect "$image" >/dev/null 2>&1; then
		log_msg "pulling image $image..."
		if ! docker pull "$image" >/dev/null 2>&1; then
			log_msg "failed to pull image $image"
			echo "拉取镜像失败：$image（请检查网络、镜像加速地址，或先在本地导入镜像）。" >&2
			return 1
		fi
	fi

	sig="$(config_signature "$image" "$data_dir" "$console_port" "$tls_port" "$http_port" "$mgmt_port" "$admin_token")"
	cur_sig="$(docker inspect -f '{{index .Config.Labels "homepod_ai.sig"}}' "$CONTAINER_NAME" 2>/dev/null || true)"

	if container_running && [ "$cur_sig" = "$sig" ]; then
		return 0
	fi

	docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true

	# Bind 0.0.0.0:$tls_port so nftables/iptables REDIRECT on br-lan delivers directly to the router IP.
	docker run -d \
		--name "$CONTAINER_NAME" \
		--restart unless-stopped \
		--label "homepod_ai.sig=$sig" \
		--dns 223.5.5.5 \
		--dns 1.1.1.1 \
		-p "0.0.0.0:${console_port}:8790" \
		-p "0.0.0.0:${tls_port}:8443" \
		-p "0.0.0.0:${http_port}:8080" \
		-p "127.0.0.1:${mgmt_port}:8089" \
		-e "ADMIN_TOKEN=${admin_token}" \
		-e "BRAIN_MODE=on" \
		-e "BRAIN_ALLOW_ALL=true" \
		-e "TZ=Asia/Shanghai" \
		-v "${data_dir}:/data" \
		"$image" >/dev/null

	log_msg "started local container $CONTAINER_NAME (image=$image console=:$console_port tls=:$tls_port)"
	return 0
}

stop_engine() {
	if docker_available; then
		docker stop -t 8 "$CONTAINER_NAME" >/dev/null 2>&1 || true
		log_msg "stopped local container $CONTAINER_NAME"
	fi
	return 0
}

pull_engine() {
	local image enabled run_mode
	if ! docker_available; then
		echo "路由器本机未检测到运行中的 Docker 服务。" >&2
		return 1
	fi
	image="$(uci_get image ghcr.io/aha-duoduoduo/homepod-ai-bridge:latest)"
	docker pull "$image" || return 1
	enabled="$(uci_get enabled 0)"
	run_mode="$(uci_get run_mode builtin)"
	if [ "$enabled" = "1" ] && [ "$run_mode" = "builtin" ]; then
		docker rm -f "$CONTAINER_NAME" >/dev/null 2>&1 || true
		start_engine
	fi
}

show_logs() {
	if docker_available; then
		docker logs --tail 80 "$CONTAINER_NAME" 2>&1 || true
	fi
}

case "${1:-}" in
	start) start_engine ;;
	stop) stop_engine ;;
	restart) stop_engine; start_engine ;;
	pull) pull_engine ;;
	logs) show_logs ;;
	running) container_running ;;
	docker_ok) docker_available ;;
	*) echo "Usage: $0 {start|stop|restart|pull|logs|running|docker_ok}" >&2; exit 2 ;;
esac
