"""Sending one webhook over HTTP, safely.

Two rules matter here:

* **Connect to the IP that passed the SSRF check, not to the hostname.** The URL's
  host is swapped for the vetted IP, while the original name is still sent as the
  ``Host`` header and used for TLS (SNI and certificate check). If we let the HTTP
  client resolve the name again, an attacker's DNS could answer with a private
  address the second time.
* **Never follow redirects.** A public URL may redirect to an internal one.

Whatever the receiver does (hang, reset, send gigabytes, send garbage), ``send``
returns a ``SendResult`` describing it. It never raises for a delivery failure.
"""

import asyncio
import ipaddress
import socket
import ssl
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

import httpx

from relay.domain.enums import ErrorKind
from relay.domain.ssrf import ResolvedTarget, UnresolvableHostError

_MAX_STORED_HEADERS = 40
_MAX_HEADER_VALUE = 300
_SENSITIVE_HEADERS = frozenset({"set-cookie", "authorization", "proxy-authorization", "cookie"})
_PoolKey = tuple[str, str, int, str]


@dataclass(frozen=True, slots=True)
class SendResult:
    duration_ms: int
    status_code: int | None = None
    error_kind: ErrorKind | None = None
    error_message: str | None = None
    response_snippet: str | None = None
    response_headers: dict[str, str] | None = None
    retry_after: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.error_kind is None


def clean_text(value: str, limit: int | None = None) -> str:
    """Make arbitrary receiver output safe to store: PostgreSQL text cannot hold
    NUL characters, and we never keep more than ``limit`` characters."""
    value = value.replace("\x00", "")
    return value if limit is None else value[:limit]


def mask_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Headers as stored in the delivery log: bounded, with secrets hidden."""
    stored: dict[str, str] = {}
    for name, value in list(headers.items())[:_MAX_STORED_HEADERS]:
        lowered = name.lower()
        if lowered in _SENSITIVE_HEADERS:
            stored[lowered] = "****"
        elif lowered == "webhook-signature":
            # Keep the version and a few characters so signatures can be told
            # apart in the log, without storing a reusable signature.
            stored[lowered] = " ".join(f"{part[:9]}****" for part in value.split(" "))
        else:
            stored[lowered] = clean_text(value, _MAX_HEADER_VALUE)
    return stored


async def system_resolver(host: str, port: int) -> Sequence[str]:
    """Resolve ``host`` with the operating system's resolver."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError) as exc:
        raise UnresolvableHostError(f"{host} could not be resolved") from exc
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _caused_by_tls(exc: BaseException) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, ssl.SSLError):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


class _PinnedPoolingTransport(httpx.AsyncBaseTransport):
    """Per-(scheme, hostname, port, vetted_ip) HTTP connection pools.

    Keying pools by both the original hostname and the vetted IP ensures two
    hostnames sharing an IP (such as CDN virtual hosts) never share a TLS
    session or skip SNI/certificate validation for each other.
    """

    def __init__(
        self,
        *,
        max_keepalive_connections: int,
        keepalive_expiry: float,
        max_hosts: int = 128,
    ) -> None:
        self._limits = httpx.Limits(
            max_connections=200,
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
        )
        self._max_hosts = max(max_hosts, 1)
        self._pools: OrderedDict[_PoolKey, httpx.AsyncHTTPTransport] = OrderedDict()
        self._active: dict[_PoolKey, int] = {}

    def _acquire(
        self, key: _PoolKey
    ) -> tuple[httpx.AsyncHTTPTransport, list[httpx.AsyncHTTPTransport]]:
        evicted: list[httpx.AsyncHTTPTransport] = []
        transport = self._pools.get(key)
        if transport is not None:
            self._pools.move_to_end(key)
        else:
            transport = httpx.AsyncHTTPTransport(limits=self._limits, trust_env=False)
            self._pools[key] = transport
            for old_key in list(self._pools):
                if len(self._pools) <= self._max_hosts:
                    break
                if old_key != key and self._active.get(old_key, 0) == 0:
                    evicted.append(self._pools.pop(old_key))
                    self._active.pop(old_key, None)
        self._active[key] = self._active.get(key, 0) + 1
        return transport, evicted

    def _release(self, key: _PoolKey) -> None:
        remaining = self._active.get(key, 0) - 1
        if remaining > 0:
            self._active[key] = remaining
        else:
            self._active.pop(key, None)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raw_key = request.extensions.get("relay_pool_key")
        if isinstance(raw_key, tuple) and len(raw_key) == 4:
            key = cast(_PoolKey, raw_key)
        else:
            port = request.url.port or (443 if request.url.scheme == "https" else 80)
            key = (request.url.scheme, request.url.host, port, request.url.host)

        transport, evicted = self._acquire(key)
        for old in evicted:
            await old.aclose()
        try:
            return await transport.handle_async_request(request)
        finally:
            self._release(key)

    async def aclose(self) -> None:
        pools = list(self._pools.values())
        self._pools.clear()
        self._active.clear()
        for transport in pools:
            await transport.aclose()


class Sender:
    def __init__(
        self,
        *,
        connect_timeout: float,
        total_timeout: float,
        snippet_bytes: int,
        max_keepalive_connections: int = 20,
        keepalive_expiry: float = 30.0,
        max_pool_hosts: int = 128,
    ) -> None:
        self._connect_timeout = connect_timeout
        self._total_timeout = total_timeout
        self._snippet_bytes = snippet_bytes
        self._transport = _PinnedPoolingTransport(
            max_keepalive_connections=max_keepalive_connections,
            keepalive_expiry=keepalive_expiry,
            max_hosts=max_pool_hosts,
        )
        self._client = httpx.AsyncClient(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,  # ignore HTTP(S)_PROXY: a proxy would bypass IP pinning
            timeout=httpx.Timeout(total_timeout, connect=connect_timeout),
        )

    @property
    def client(self) -> httpx.AsyncClient:
        """The underlying client, exposed so tracing can be attached to it."""
        return self._client

    async def aclose(self) -> None:
        await self._client.aclose()

    async def send(
        self, url: str, target: ResolvedTarget, headers: Mapping[str, str], body: bytes
    ) -> SendResult:
        return await self.send_many(url, (target,), headers, body)

    async def send_many(
        self, url: str, targets: Sequence[ResolvedTarget], headers: Mapping[str, str], body: bytes
    ) -> SendResult:
        if not targets:
            return SendResult(0, error_kind=ErrorKind.DNS, error_message="no vetted addresses")

        original = httpx.URL(url)
        request_headers = {**headers, "host": original.netloc.decode("ascii")}
        started = time.perf_counter()
        deadline = started + self._total_timeout

        def elapsed_ms() -> int:
            return int((time.perf_counter() - started) * 1000)

        def failed(kind: ErrorKind, message: str) -> SendResult:
            return SendResult(elapsed_ms(), error_kind=kind, error_message=clean_text(message, 500))

        for index, target in enumerate(targets):
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return failed(ErrorKind.TIMEOUT, "the receiver did not respond in time")

            pinned = original.copy_with(host=target.ip)
            extensions: dict[str, object] = {
                "relay_pool_key": (target.scheme, target.host, target.port, target.ip)
            }
            if target.scheme == "https" and not _is_ip_literal(target.host):
                # Present and verify the certificate for the real hostname, even
                # though the TCP connection goes to the pinned IP.
                extensions["sni_hostname"] = target.host

            has_more = index + 1 < len(targets)
            try:
                async with (
                    asyncio.timeout(remaining),
                    self._client.stream(
                        "POST",
                        pinned,
                        headers=request_headers,
                        content=body,
                        extensions=extensions,
                    ) as response,
                ):
                    snippet = await self._read_snippet(response)
                    response_headers = mask_headers(response.headers)
                    status = response.status_code
            except httpx.ConnectTimeout:
                if has_more and deadline - time.perf_counter() > 0:
                    continue
                return failed(ErrorKind.TIMEOUT, "the receiver did not respond in time")
            except (TimeoutError, httpx.TimeoutException):
                return failed(ErrorKind.TIMEOUT, "the receiver did not respond in time")
            except httpx.ConnectError as exc:
                if _caused_by_tls(exc):
                    return failed(ErrorKind.TLS, f"TLS handshake failed: {exc}")
                if has_more and deadline - time.perf_counter() > 0:
                    continue
                return failed(ErrorKind.CONNECT, f"could not connect: {exc}")
            except httpx.HTTPError as exc:
                if _caused_by_tls(exc):
                    return failed(ErrorKind.TLS, f"TLS error: {exc}")
                return failed(ErrorKind.OTHER, f"{type(exc).__name__}: {exc}")

            ok = 200 <= status < 300
            return SendResult(
                elapsed_ms(),
                status_code=status,
                error_kind=None if ok else ErrorKind.HTTP_STATUS,
                error_message=None if ok else f"the receiver answered HTTP {status}",
                response_snippet=snippet,
                response_headers=response_headers,
                retry_after=response.headers.get("retry-after"),
            )

        return failed(ErrorKind.CONNECT, "could not connect to any vetted address")

    async def _read_snippet(self, response: httpx.Response) -> str:
        """Read at most ``snippet_bytes`` of the body and ignore the rest."""
        collected = bytearray()
        if self._snippet_bytes > 0:
            async for chunk in response.aiter_bytes():
                collected.extend(chunk)
                if len(collected) >= self._snippet_bytes:
                    break
        return clean_text(bytes(collected[: self._snippet_bytes]).decode("utf-8", "replace"))
