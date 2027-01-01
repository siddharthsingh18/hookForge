"""Request context middleware.

For every HTTP request it:

1. takes the caller's ``X-Request-ID`` (if well-formed) or generates one,
2. binds it to the logging context so every log line for this request carries it,
3. echoes it back in the response header,
4. writes one access-log line with status and duration,
5. turns any unhandled exception into the standard JSON 500 body, so clients
   never see a stack trace and support can still find the request by its id.

It is a plain ASGI middleware rather than ``BaseHTTPMiddleware`` so that streaming
responses (the SSE live feed) pass through untouched.
"""

import ipaddress
import json
import re
import time
import uuid
from collections.abc import Sequence

import structlog
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from relay.core import metrics
from relay.core.errors import REQUEST_ID_HEADER, error_body
from relay.core.logging import get_logger

log = get_logger("relay.http")

_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_QUIET_PATHS = frozenset({"/healthz", "/readyz", "/metrics"})
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def _parse_ip(raw: str) -> _IPAddress | None:
    value = raw.strip()
    if not value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return None
        value = value[1:end]
    elif value.count(":") == 1:
        host, _, port = value.partition(":")
        if port.isdigit():
            value = host
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_trusted_ip(ip: _IPAddress, networks: tuple[_IPNetwork, ...]) -> bool:
    return any(ip in net for net in networks)


class TrustedProxyMiddleware:
    """Resolve client IP and scheme from forwarded headers only for trusted proxy CIDRs."""

    def __init__(self, app: ASGIApp, *, trusted_cidrs: Sequence[str]) -> None:
        self.app = app
        self._networks: tuple[_IPNetwork, ...] = tuple(
            ipaddress.ip_network(cidr, strict=False) for cidr in trusted_cidrs
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"} or not self._networks:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        peer_ip = _parse_ip(client[0]) if client else None
        if peer_ip is None or not _is_trusted_ip(peer_ip, self._networks):
            await self.app(scope, receive, send)
            return

        xff_values: list[bytes] = []
        forwarded_proto: str | None = None
        for name, value in scope.get("headers", []):
            if name == b"x-forwarded-for":
                xff_values.append(value)
            elif name == b"x-forwarded-proto":
                forwarded_proto = value.decode("latin-1").split(",")[-1].strip().lower()

        if forwarded_proto in {"http", "https", "ws", "wss"}:
            scope["scheme"] = (
                forwarded_proto.replace("http", "ws")
                if scope["type"] == "websocket"
                else forwarded_proto
            )

        if xff_values:
            hops = [part.strip() for part in b",".join(xff_values).decode("latin-1").split(",")]
            resolved: _IPAddress | None = None
            for raw_hop in reversed(hops):
                hop_ip = _parse_ip(raw_hop)
                if hop_ip is None:
                    break
                resolved = hop_ip
                if not _is_trusted_ip(hop_ip, self._networks):
                    break
            if resolved is not None and client is not None:
                scope["client"] = (str(resolved), client[1])

        await self.app(scope, receive, send)


def _incoming_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            candidate = str(value.decode("latin-1"))
            return candidate if _VALID_REQUEST_ID.fullmatch(candidate) else None
    return None


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope) or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        status_code = 500
        response_started = False
        started_at = time.perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        with structlog.contextvars.bound_contextvars(request_id=request_id):
            try:
                await self.app(scope, receive, send_with_request_id)
            except Exception:
                log.exception("http.unhandled_error", method=scope["method"], path=scope["path"])
                if response_started:
                    raise
                await _send_internal_error(send_with_request_id, request_id)
            finally:
                elapsed = time.perf_counter() - started_at
                duration_ms = round(elapsed * 1000, 1)
                _record_metrics(scope, status_code, elapsed)
                log_line = log.debug if scope["path"] in _QUIET_PATHS else log.info
                log_line(
                    "http.request",
                    method=scope["method"],
                    path=scope["path"],
                    status=status_code,
                    duration_ms=duration_ms,
                )


def _route_template(scope: Scope) -> str:
    """ "/v1/endpoints/3f2a..." -> "/v1/endpoints/{endpoint_id}".

    The router's own template lacks the prefix of the router it is mounted under
    ("/endpoints/{endpoint_id}"), so the full template is rebuilt from the real
    path by putting each parameter's name back in place of its value.
    """
    if scope.get("route") is None:
        return "unmatched"  # 404s: one label, however many paths are probed
    template = str(scope["path"])
    for name, value in scope.get("path_params", {}).items():
        template = template.replace(f"/{value}", f"/{{{name}}}", 1)
    return template


def _record_metrics(scope: Scope, status_code: int, elapsed: float) -> None:
    if scope["path"] == "/metrics":
        return  # Prometheus scraping itself is not traffic
    # The route *template* ("/v1/endpoints/{endpoint_id}"), never the real path:
    # real paths contain ids and would create a new time series per request.
    route = _route_template(scope)
    method = scope["method"]
    metrics.HTTP_REQUESTS.labels(method=method, route=route, status=str(status_code)).inc()
    metrics.HTTP_REQUEST_DURATION.labels(method=method, route=route).observe(elapsed)


async def _send_internal_error(send: Send, request_id: str) -> None:
    body = json.dumps(
        error_body("internal_error", "An unexpected error occurred.", None, request_id)
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 500,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
