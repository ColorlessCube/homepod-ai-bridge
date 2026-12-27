"""Reaching into a live mitmproxy HTTP stream from outside its stream function.

mitmproxy (pinned commit 70c61f8, 2026-12) only runs a response stream function when the
server sends bytes, and an HTTP/1 connection closes only once both request and response
are done. ACE breaks both assumptions: held frames must go out the moment a plan
arrives, and the HomePod's request body never ends (Content-Length 2000000000), so when
Apple closes its side the HomePod side stayed open until the HomePod gave up (10.8 s in
the 2026-12-24 device test). This module patches mitmproxy to:

- turn an injected WAKE into a call of the flow's stream function with WAKE as data,
  only while the response is still streaming; a wake that arrives later (after the
  response ended, the stream was dropped or the connection closed) is ignored. Before
  this, such a late wake hit HttpStream.state_done and crashed the connection handler;
- on an injected ABORT, fail the stream as a server error: mitmproxy runs the error
  hook, closes the HomePod side and the Apple side;
- for flows marked with CLOSE_CLIENT_ON_END, close the HomePod side as soon as Apple's
  response ends, so the HomePod reconnects at once.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

# Passed through mitmproxy as the "data" of a response chunk; compared by identity.
WAKE = bytes(b"\x00ace-bridge-wake\x00")
CLOSE_CLIENT_ON_END = "ace_close_client_on_end"


class StreamControl:
    def __init__(self, inject: Callable[[Any, str], None]) -> None:
        self._inject = inject

    def wake(self, flow: Any) -> None:
        self._send(flow, "wake")

    def abort(self, flow: Any) -> None:
        self._send(flow, "abort")

    def _send(self, flow: Any, kind: str) -> None:
        try:
            self._inject(flow, kind)
        except Exception as exc:  # the connection is already gone
            logger.debug("bridge %s not delivered: %r", kind, exc)


def install() -> StreamControl:
    from mitmproxy import ctx
    from mitmproxy.proxy import commands
    from mitmproxy.proxy.events import MessageInjected
    from mitmproxy.proxy.layers.http import HttpLayer, HttpStream, ResponseData
    from mitmproxy.proxy.layers.http._base import HttpEvent
    from mitmproxy.proxy.layers.http._events import (
        ErrorCode,
        ResponseEndOfMessage,
        ResponseProtocolError,
    )
    from mitmproxy.proxy.layers.http._http1 import Http1Connection

    # HttpEvent so HttpStream accepts it; not ResponseData, so a CONNECT tunnel's stream
    # passes it on unchanged instead of treating it as tunnel bytes.
    class BridgeEvent(MessageInjected, HttpEvent):
        def __init__(self, flow: Any, kind: str) -> None:
            self.flow = flow
            self.kind = kind
            self.message = None
            self.stream_id = 0

    if getattr(HttpStream, "_bridge_event", None) is None:
        layer_handle = HttpLayer._handle_event
        stream_handle = HttpStream._handle_event
        stream_body = HttpStream.state_stream_response_body

        def find_stream(layer: Any, flow: Any) -> Any:
            """HttpLayer's own routing for injected events, without its assertions. Through a
            CONNECT tunnel this finds the tunnel's stream, which passes the event inward."""
            conn = layer.connections.get(flow.server_conn) or layer.connections.get(flow.client_conn)
            if conn is None:
                return None
            if isinstance(conn, HttpStream):
                return layer.streams.get(conn.stream_id)
            child = conn.context.layers[-1] if conn.context.layers else None
            if not isinstance(child, Http1Connection) or not child.stream_id:
                return None
            return layer.streams.get(child.stream_id)

        def patched_layer(self: Any, event: Any) -> Any:
            if isinstance(event, BridgeEvent):
                stream = find_stream(self, event.flow)
                if stream is not None:
                    yield from self.event_to_child(stream, event)
                return
            yield from layer_handle(self, event)

        def patched_stream(self: Any, event: Any) -> Any:
            if isinstance(event, BridgeEvent):
                if event.flow is not self.flow:
                    return
                streaming = getattr(self.server_state, "__func__", None) is HttpStream.state_stream_response_body
                if event.kind == "wake" and streaming:
                    yield from self.server_state(ResponseData(self.stream_id, WAKE))
                elif event.kind == "abort" and self.server_state not in (self.state_done, self.state_errored):
                    yield from self.handle_protocol_error(ResponseProtocolError(
                        self.stream_id, "bridge aborted the connection", ErrorCode.GENERIC_SERVER_ERROR))
                    yield commands.CloseConnection(self.context.server)
                return
            yield from stream_handle(self, event)

        def patched_body(self: Any, event: Any) -> Any:
            yield from stream_body(self, event)
            if isinstance(event, ResponseEndOfMessage) and self.flow.metadata.get(CLOSE_CLIENT_ON_END):
                yield commands.CloseConnection(self.context.client)

        patched_body.__wrapped__ = stream_body  # type: ignore[attr-defined]
        HttpLayer._handle_event = patched_layer
        HttpStream._handle_event = patched_stream
        HttpStream.state_stream_response_body = patched_body
        HttpStream._bridge_event = BridgeEvent  # type: ignore[attr-defined]
    event_cls = HttpStream._bridge_event  # type: ignore[attr-defined]
    proxyserver = ctx.master.addons.get("proxyserver")

    def inject(flow: Any, kind: str) -> None:
        proxyserver.inject_event(event_cls(flow, kind))

    return StreamControl(inject)
