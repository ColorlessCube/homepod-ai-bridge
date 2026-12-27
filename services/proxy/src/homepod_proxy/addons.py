from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from mitmproxy import ctx, http
from mitmproxy import tls as mtls
from mitmproxy.addons import boringfail_cert
from mitmproxy.addons import tlsconfig as tlsconfig_addon
from mitmproxy.net import tls as net_tls
from mitmproxy.proxy.layers import modes
from OpenSSL import SSL

from .ace import AceFormatError, decode_plist_frame
from .bridge_control import BridgeControl
from .bridge_host import BridgeHost, FlowBridge
from .config import Settings
from .homekit import configure_templates_file
from .management import ApiServer
from .policy import Decision, PolicyStore, normalize_host
from .sessions import RawCapture, SessionStore
from .stream_control import CLOSE_CLIENT_ON_END, WAKE

logger = logging.getLogger(__name__)


def _address_host(context: Any) -> str:
    server = getattr(context, "server", None)
    address = getattr(server, "address", None) if server is not None else None
    if address:
        try:
            if address[0]:
                return normalize_host(str(address[0]))
        except (IndexError, TypeError):
            pass
    return ""


def _is_reverse_mode(context: Any) -> bool:
    layers = getattr(context, "layers", ())
    return bool(layers) and isinstance(layers[0], modes.ReverseProxy)


def _host_from_clienthello(data: mtls.ClientHelloData) -> str:
    candidates = [
        data.client_hello.sni,
        _address_host(data.context),
    ]
    for candidate in candidates:
        host = normalize_host(candidate)
        if host:
            return host
    return ""


def _host_from_tlsdata(tls_start: mtls.TlsData) -> str:
    conn = tls_start.conn
    server = tls_start.context.server
    candidates: list[Any] = [getattr(conn, "sni", None)]
    if server is not None:
        candidates.append(getattr(server, "sni", None))
        address = getattr(server, "address", None)
        if address:
            try:
                candidates.append(address[0])
            except (IndexError, TypeError):
                pass
    for candidate in candidates:
        host = normalize_host(candidate)
        if host:
            return host
    return ""


class PolicyAddon:
    """Rejects block-listed hosts before any upstream connection is made."""

    def __init__(self, policy: PolicyStore) -> None:
        self.policy = policy

    def _block(self, flow: http.HTTPFlow) -> bool:
        host = normalize_host(flow.request.host)
        decision = self.policy.match(host)
        if decision.action != "block":
            return False
        logger.info("policy block host=%s rule=%s", host, decision.rule)
        flow.response = http.Response.make(
            403,
            f"Blocked by proxy policy: {host}\n".encode("utf-8"),
            {
                "Content-Type": "text/plain; charset=utf-8",
                "Connection": "close",
            },
        )
        return True

    def http_connect(self, flow: http.HTTPFlow) -> None:
        self._block(flow)

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        if flow.request.method != "CONNECT":
            self._block(flow)


class SelectiveBoringfail:
    """Applies legacy-client certificate-chain compatibility only to policy-selected hosts.

    Also supports SNI-aware routing on the direct TLS (ReverseProxy) port so routers like
    OpenWrt can redirect HomePod TCP/443 traffic without requiring dnsmasq-full: blocked
    hosts are closed before connecting, passthrough hosts are forwarded transparently by SNI,
    and intercepted hosts use boringfail/mitmproxy as configured in policy.json.
    """

    def __init__(self, policy: PolicyStore, confdir: str) -> None:
        self.policy = policy
        self.cache_dir = Path(confdir).expanduser() / "boringfail"
        self._client_key = boringfail_cert.generate_attacker_key()
        self._client_key_pem = self._client_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self._chain_files: dict[tuple[str, int], Path | None] = {}
        self._chain_locks: dict[tuple[str, int], asyncio.Lock] = {}

    def _decision(self, host: str) -> Decision:
        return self.policy.match(host)

    async def _chain_file(self, host: str, port: int, server: Any) -> Path | None:
        """Builds a host's chain file once per host/port (atomic across concurrent HomePods)."""
        key = (host, port)
        async with self._chain_locks.setdefault(key, asyncio.Lock()):
            if key in self._chain_files:
                return self._chain_files[key]
            upstream_chain = None
            if server is not None and getattr(server, "certificate_list", None):
                upstream_chain = b"".join(cert.to_pem() for cert in server.certificate_list) or None
            try:
                chain_file: Path | None = await asyncio.to_thread(
                    boringfail_cert.build_chain_file,
                    host,
                    self._client_key,
                    self.cache_dir,
                    genuine_chain=upstream_chain,
                    port=port,
                )
            except Exception as exc:  # fall back to normal mitmproxy CA if setup fails
                logger.warning("selective boringfail setup failed for %s: %r", host, exc)
                chain_file = None
            self._chain_files[key] = chain_file
            return chain_file

    def tls_clienthello(self, data: mtls.ClientHelloData) -> None:
        reverse = _is_reverse_mode(data.context)
        if reverse:
            sni = normalize_host(data.client_hello.sni)
            if not sni:
                logger.warning("direct-tls connection missing SNI, closing")
                data.context.server.address = None
                data.ignore_connection = True
                return
            decision = self._decision(sni)
            if decision.action == "block":
                logger.info("policy block (direct-tls) host=%s rule=%s", sni, decision.rule)
                data.context.server.address = None
                data.ignore_connection = True
                return
            data.context.server.address = (sni, 443)
            data.context.server.sni = sni
            if decision.action == "passthrough":
                data.ignore_connection = True
                logger.debug("policy passthrough (direct-tls) host=%s rule=%s", sni, decision.rule)
            elif decision.action == "intercept" and decision.tls == "boringfail":
                data.establish_server_tls_first = True
            return

        host = _host_from_clienthello(data)
        if not host:
            return
        decision = self._decision(host)
        if decision.action == "passthrough":
            data.ignore_connection = True
            logger.debug("policy passthrough host=%s rule=%s", host, decision.rule)
        elif decision.action == "intercept" and decision.tls == "boringfail":
            data.establish_server_tls_first = True
        elif decision.action == "block":
            logger.warning(
                "policy block reached TLS stage without HTTP CONNECT rejection host=%s",
                host,
            )

    async def tls_start_client(self, tls_start: mtls.TlsData) -> None:
        host = _host_from_tlsdata(tls_start)
        if not host:
            return
        decision = self._decision(host)
        if decision.action != "intercept" or decision.tls != "boringfail":
            return

        server = tls_start.context.server
        port = 443
        if server is not None and getattr(server, "address", None):
            try:
                port = int(server.address[1])
            except (IndexError, TypeError, ValueError):
                port = 443
        chain_file = await self._chain_file(host, port, server)
        if chain_file is None:
            return

        client = tls_start.conn
        if not getattr(client, "cipher_list", None) and ctx.options.ciphers_client:
            client.cipher_list = ctx.options.ciphers_client.split(":")
        cipher_list = getattr(client, "cipher_list", None) or (
            tlsconfig_addon._default_ciphers(
                net_tls.Version[ctx.options.tls_version_client_min]
            )
        )
        try:
            ssl_ctx = net_tls.create_client_proxy_context(
                method=net_tls.Method.TLS_SERVER_METHOD,
                min_version=net_tls.Version[ctx.options.tls_version_client_min],
                max_version=net_tls.Version[ctx.options.tls_version_client_max],
                cipher_list=tuple(cipher_list),
                ecdh_curve=net_tls.get_curve(ctx.options.tls_ecdh_curve_client),
                chain_file=None,
                alpn_select_callback=tlsconfig_addon.alpn_select_callback,
                request_client_cert=ctx.options.request_client_cert,
                extra_chain_certs=(),
                dhparams=None,
                server_chain_file=chain_file,
                server_private_key=self._client_key_pem,
            )
            ssl_conn = SSL.Connection(ssl_ctx)
        except Exception as exc:
            logger.warning("selective boringfail TLS context failed for %s: %r", host, exc)
            return

        context = tls_start.context
        context_layers = getattr(context, "layers", [])
        if (
            len(context_layers) >= 2
            and isinstance(context_layers[0], (modes.HttpProxy, modes.ReverseProxy))
            and decision.protocol == "ace"
        ):
            client_alpn: bytes | None = b"http/1.1"
        elif (
            len(context_layers) == 2
            and isinstance(context_layers[0], modes.HttpProxy)
        ):
            client_alpn = b"http/1.1"
        else:
            client_alpn = getattr(client, "alpn", None)
        ssl_conn.set_app_data(
            tlsconfig_addon.AppData(
                client_alpn=client_alpn,
                server_alpn=getattr(server, "alpn", None) if server else None,
                http2=ctx.options.http2,
            )
        )
        ssl_conn.set_accept_state()
        tls_start.ssl_conn = ssl_conn
        logger.info("selective boringfail active host=%s rule=%s", host, decision.rule)


class AceTapAddon:
    """Decodes and stores intercepted ACE sessions; discovers HomePods and runs the bridge."""

    def __init__(
        self,
        policy: PolicyStore,
        sessions: SessionStore,
        settings: Settings,
        bridge: BridgeHost | None = None,
        bridge_control: BridgeControl | None = None,
    ) -> None:
        self.policy = policy
        self.sessions = sessions
        self.capture = RawCapture(settings.capture_dir, settings.capture_raw)
        self.bridge = bridge
        self.bridge_control = bridge_control or (bridge.control if bridge is not None else None)
        self._bridges: dict[str, FlowBridge] = {}
        self._closed_logged: set[str] = set()

    def running(self) -> None:
        if self.bridge is not None:
            self.bridge.running()

    def _is_ace(self, flow: http.HTTPFlow) -> bool:
        if flow.request.method != "ACE":
            return False
        path = flow.request.path.split("?", 1)[0]
        if path != "/ace":
            return False
        host = normalize_host(flow.request.host)
        decision = self.policy.match(host)
        return decision.action == "intercept" and decision.protocol == "ace"

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        if not self._is_ace(flow):
            return
        host = normalize_host(flow.request.host)
        try:
            peer = flow.client_conn.peername
            client = ":".join(str(part) for part in peer) if peer else ""
        except Exception:
            client = ""
        self.sessions.create(flow.id, host, flow.request.path, client)
        logger.info("ACE tap session=%s host=%s client=%s", flow.id, host, client)
        # mitmproxy closes only once the request ends too, and an ACE request never does
        # (Content-Length 2000000000): without this the HomePod side stays half open.
        flow.metadata[CLOSE_CLIENT_ON_END] = True
        bridge = self.bridge.open(flow) if self.bridge is not None else None
        if bridge is not None:
            self._bridges[flow.id] = bridge

        def stream_request(chunk: bytes) -> bytes:
            if not chunk:
                return chunk
            try:
                self.capture.write(flow.id, "request", chunk)
                frames = self.sessions.feed(flow.id, "request", chunk)
                if self.bridge_control is not None:
                    for frame in frames:
                        if frame.type == 2:
                            try:
                                obj = decode_plist_frame(frame)
                            except AceFormatError:
                                continue
                            if isinstance(obj, dict) and obj.get("$class") == "LoadAssistant":
                                self.bridge_control.record_device(
                                    obj.get("speechId"),
                                    obj.get("assistantId"),
                                    client=client,
                                    host=host,
                                    language=obj.get("language") if isinstance(obj.get("language"), str) else "",
                                )
            except Exception:
                logger.exception("ACE request tap failed session=%s", flow.id)
            if bridge is not None:
                bridge.request_chunk(chunk)
            return chunk

        flow.request.stream = stream_request

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        if flow.response is None or not self._is_ace(flow):
            return
        bridge = self._bridges.get(flow.id)
        if bridge is not None and (
            flow.response.status_code != 200
            # An empty chunk would end a chunked body; Apple's ACE replies are read-until-close.
            or "chunked" in flow.response.headers.get("transfer-encoding", "").lower()
        ):
            bridge.detach()
            self._bridges.pop(flow.id, None)
            bridge = None

        def stream_response(chunk: bytes) -> bytes:
            if chunk is WAKE:
                return bridge.response_chunk(chunk) if bridge is not None else b""
            if not chunk:
                self.sessions.mark_closed(flow.id)
                if flow.id not in self._closed_logged:
                    self._closed_logged.add(flow.id)
                    summary = self.sessions.summary(flow.id)
                    if summary:
                        logger.info(
                            "ACE session closed id=%s req_frames=%s resp_frames=%s classes=%s",
                            flow.id,
                            summary["request_frames"],
                            summary["response_frames"],
                            ",".join(sorted(summary["classes"].keys())),
                        )
                if bridge is None:
                    return chunk
                self._bridges.pop(flow.id, None)
                return bridge.response_chunk(chunk)
            try:
                self.capture.write(flow.id, "response", chunk)
                self.sessions.feed(flow.id, "response", chunk)
            except Exception:
                logger.exception("ACE response tap failed session=%s", flow.id)
            return bridge.response_chunk(chunk) if bridge is not None else chunk

        flow.response.stream = stream_response

    def error(self, flow: http.HTTPFlow) -> None:
        bridge = self._bridges.pop(flow.id, None)
        if bridge is not None:
            bridge.detach()
        if self.sessions.get(flow.id) is None:
            return
        message = f"flow error: {flow.error}"
        self.sessions.mark_error(flow.id, message)
        logger.info("ACE tap error session=%s %s", flow.id, message)


class ManagementAddon:
    def __init__(
        self,
        policy: PolicyStore,
        sessions: SessionStore,
        settings: Settings,
        bridge_control: BridgeControl | None = None,
    ) -> None:
        self.policy = policy
        self.sessions = sessions
        self.settings = settings
        self.bridge_control = bridge_control
        self._server: ApiServer | None = None
        self._thread: threading.Thread | None = None

    def running(self) -> None:
        if self._server is not None:
            return
        try:
            self._server = ApiServer(
                (self.settings.mgmt_host, self.settings.mgmt_port),
                self.policy,
                self.sessions,
                self.settings,
                self.bridge_control,
            )
        except OSError as exc:
            logger.error(
                "management API failed to bind %s:%s: %s",
                self.settings.mgmt_host,
                self.settings.mgmt_port,
                exc,
            )
            self._server = None
            return
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="homepod-mgmt",
            daemon=True,
        )
        self._thread.start()
        auth = "enabled" if self.settings.mgmt_token else "disabled"
        logger.info(
            "management API listening on %s:%s (token auth %s)",
            self.settings.mgmt_host,
            self.settings.mgmt_port,
            auth,
        )

    def done(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.shutdown()
            server.server_close()


def build_addons() -> list[Any]:
    settings = Settings.from_env()
    if settings.homekit_templates_file:
        configure_templates_file(settings.homekit_templates_file)
    policy = PolicyStore(settings.policy_file)
    policy.load()
    sessions = SessionStore(
        max_sessions=settings.max_sessions,
        max_events=settings.max_events_per_session,
        max_event_bytes=settings.max_event_bytes_per_session,
    )
    bridge_control = BridgeControl.from_settings(settings)
    bridge = BridgeHost(bridge_control, settings)
    return [
        PolicyAddon(policy),
        SelectiveBoringfail(policy, settings.confdir),
        AceTapAddon(policy, sessions, settings, bridge, bridge_control),
        ManagementAddon(policy, sessions, settings, bridge_control),
    ]
