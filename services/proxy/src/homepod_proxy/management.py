from __future__ import annotations

import hmac
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .bridge_control import BridgeControl
from .config import Settings
from .homekit import delete_template, extract_parses_from_events, list_templates, save_template
from .policy import PolicyError, PolicyStore
from .sessions import SessionStore

logger = logging.getLogger(__name__)
MAX_BODY_BYTES = 1024 * 1024
STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".woff2": "font/woff2",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".txt": "text/plain; charset=utf-8",
}


class ApiServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        policy: PolicyStore,
        sessions: SessionStore,
        settings: Settings,
        bridge: BridgeControl | None = None,
    ) -> None:
        self.api_bridge = bridge or BridgeControl.from_settings(settings)
        self.api_policy = policy
        self.api_sessions = sessions
        self.api_settings = settings
        self.started_at = time.time()
        super().__init__(address, ApiHandler)


class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ApiServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("management %s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _auth_ok(self) -> bool:
        token = self.server.api_settings.mgmt_token
        if not token:
            return True
        supplied = self.headers.get("X-Api-Token", "")
        if not supplied:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        return hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8"))

    def _require_auth(self) -> bool:
        if self._auth_ok():
            return True
        self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
        return False

    def _read_json_body(self) -> Any:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("request body too large")
        body = self.rfile.read(length)
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid JSON body: {exc}") from exc

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _serve_static(self, raw_path: str) -> None:
        root = Path(self.server.api_settings.web_dir).resolve()
        index = root / "index.html"
        if not index.is_file():
            self._send_bytes(404, b"UI files not found\n", "text/plain; charset=utf-8")
            return
        target: Path | None = None
        if raw_path in ("", "/"):
            target = index
        else:
            rel = unquote(raw_path.lstrip("/"))
            if "\x00" in rel:
                self._send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
                return
            try:
                candidate = (root / rel).resolve()
                candidate.relative_to(root)
            except (OSError, ValueError):
                self._send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
                return
            if candidate.is_dir():
                candidate = candidate / "index.html"
            if candidate.is_file():
                target = candidate
            elif raw_path.startswith(("/assets/", "/css/", "/js/")) or candidate.suffix:
                self._send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
                return
            else:
                target = index
        try:
            body = target.read_bytes()
        except OSError:
            self._send_bytes(404, b"Not found\n", "text/plain; charset=utf-8")
            return
        content_type = STATIC_MIME.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(200, body, content_type)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if path == "/healthz":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "version": __version__,
                    "uptime_seconds": round(time.time() - self.server.started_at, 1),
                    "proxy_port": self.server.api_settings.proxy_port,
                    "direct_tls_port": self.server.api_settings.direct_tls_port,
                },
            )
            return
        api_path = path == "/v1" or path.startswith("/v1/")
        if not api_path:
            self._serve_static(parsed.path)
            return
        if not self._require_auth():
            return

        if path == "/v1/policy":
            self._send_json(200, self.server.api_policy.snapshot())
            return
        if path == "/v1/bridge":
            self._send_json(200, self.server.api_bridge.public())
            return
        if path == "/v1/devices":
            self._send_json(200, self.server.api_bridge.devices_view())
            return
        if path == "/v1/homekit/templates":
            self._send_json(200, {"templates": list_templates()})
            return
        if path == "/v1/sessions":
            try:
                limit = int(query.get("limit", ["50"])[0])
            except ValueError:
                self._send_json(400, {"error": "limit must be an integer"})
                return
            limit = max(1, min(limit, self.server.api_settings.max_sessions))
            self._send_json(200, {"sessions": self.server.api_sessions.list_summaries(limit)})
            return

        parts = [part for part in path.split("/") if part]
        if len(parts) in (3, 4) and parts[0] == "v1" and parts[1] == "sessions":
            session_id = parts[2]
            if len(parts) == 3:
                summary = self.server.api_sessions.summary(session_id)
                if summary is None:
                    self._send_json(404, {"error": "session not found"})
                else:
                    self._send_json(200, summary)
                return
            if parts[3] == "events":
                self._handle_session_events(session_id, query)
                return

        self._send_json(404, {"error": "not found"})

    def _handle_session_events(self, session_id: str, query: dict[str, list[str]]) -> None:
        direction = query.get("direction", [None])[0]
        if direction is not None and direction not in ("request", "response"):
            self._send_json(400, {"error": "direction must be request or response"})
            return
        frame_type = None
        if "type" in query:
            try:
                frame_type = int(query["type"][0])
            except ValueError:
                self._send_json(400, {"error": "type must be an integer"})
                return
        try:
            offset = int(query.get("offset", ["0"])[0])
            limit = int(query["limit"][0]) if "limit" in query else None
        except ValueError:
            self._send_json(400, {"error": "offset/limit must be integers"})
            return
        if offset < 0 or (limit is not None and limit < 0):
            self._send_json(400, {"error": "offset/limit must be non-negative"})
            return
        if limit is not None:
            limit = min(limit, self.server.api_settings.max_events_per_session)
        result = self.server.api_sessions.events(
            session_id,
            direction=direction,
            frame_type=frame_type,
            offset=offset,
            limit=limit,
        )
        if result is None:
            self._send_json(404, {"error": "session not found"})
            return
        summary, total, events = result
        self._send_json(
            200,
            {
                "session": summary,
                "total": total,
                "offset": offset,
                "events": events,
            },
        )

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if not self._require_auth():
            return
        if path == "/v1/bridge":
            try:
                self.server.api_bridge.update(self._read_json_body())
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, self.server.api_bridge.public())
            return
        if path == "/v1/devices/label":
            try:
                body = self._read_json_body()
                if not isinstance(body, dict) or not isinstance(body.get("id"), str) or not isinstance(body.get("label"), str):
                    raise ValueError("id and label strings are required")
                self.server.api_bridge.set_device_label(body["id"], body["label"])
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, self.server.api_bridge.devices_view())
            return
        if path != "/v1/policy":
            self._send_json(404, {"error": "not found"})
            return
        try:
            body = self._read_json_body()
            updated = self.server.api_policy.replace(body)
        except (ValueError, PolicyError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._send_json(500, {"error": f"policy save failed: {exc}"})
            return
        self._send_json(200, updated)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if not self._require_auth():
            return
        if path == "/v1/policy/reload":
            try:
                updated = self.server.api_policy.reload()
            except (ValueError, PolicyError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except OSError as exc:
                self._send_json(500, {"error": f"policy reload failed: {exc}"})
                return
            self._send_json(200, updated)
            return
        if path == "/v1/homekit/templates/extract":
            try:
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
                session_id = str(body.get("session_id") or "")
                turn = int(body.get("turn") or 0)
                name = str(body.get("name") or "")
                action = str(body.get("action") or "")
                found = self.server.api_sessions.events(session_id)
                if found is None:
                    self._send_json(404, {"error": "session not found"})
                    return
                _, _, events = found
                parses = extract_parses_from_events(events, turn)
                item = save_template(name, action, parses)
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except OSError as exc:
                self._send_json(500, {"error": f"template save failed: {exc}"})
                return
            self._send_json(200, {"saved": item, "templates": list_templates()})
            return
        self._send_json(404, {"error": "not found"})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if not self._require_auth():
            return
        if path == "/v1/homekit/templates":
            try:
                body = self._read_json_body()
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
                delete_template(str(body.get("name") or ""), str(body.get("action") or ""))
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"templates": list_templates()})
            return
        self._send_json(404, {"error": "not found"})
