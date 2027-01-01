"""Validation for customer-configured endpoint delivery headers."""

import re
from collections.abc import Mapping

MAX_CUSTOM_HEADERS = 20
MAX_HEADER_VALUE_LENGTH = 1024

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_UNSAFE_VALUE_RE = re.compile(r"[\r\n\x00]")

BLOCKED_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "baggage",
        "cf-connecting-ip",
        "connection",
        "content-encoding",
        "content-length",
        "content-md5",
        "content-type",
        "cookie",
        "expect",
        "forwarded",
        "host",
        "keep-alive",
        "origin",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "referer",
        "set-cookie",
        "te",
        "traceparent",
        "tracestate",
        "trailer",
        "transfer-encoding",
        "true-client-ip",
        "upgrade",
        "user-agent",
        "via",
        "webhook-id",
        "webhook-signature",
        "webhook-timestamp",
        "x-real-ip",
    }
)

BLOCKED_HEADER_PREFIXES: tuple[str, ...] = (
    "proxy-",
    "sec-",
    "webhook-",
    "x-forwarded-",
    "x-relay-",
)


class InvalidCustomHeaderError(ValueError):
    """Raised when a custom header name or value is unsafe or reserved."""


def is_blocked_header(name: str) -> bool:
    lowered = name.lower()
    return lowered in BLOCKED_HEADER_NAMES or lowered.startswith(BLOCKED_HEADER_PREFIXES)


def validate_custom_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Validate and normalize endpoint custom headers, blocking unsafe/reserved ones."""
    if len(headers) > MAX_CUSTOM_HEADERS:
        raise InvalidCustomHeaderError(
            f"At most {MAX_CUSTOM_HEADERS} custom headers may be configured per endpoint."
        )

    cleaned: dict[str, str] = {}
    seen_lower: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        name = raw_name.strip()
        if not _HEADER_NAME_RE.fullmatch(name):
            raise InvalidCustomHeaderError(
                f"Header name {raw_name!r} may only contain letters, numbers, '-' and '_'."
            )
        lowered = name.lower()
        if is_blocked_header(lowered):
            raise InvalidCustomHeaderError(
                f"Header {raw_name!r} is reserved or unsafe and cannot be overridden."
            )
        if lowered in seen_lower:
            raise InvalidCustomHeaderError(
                f"Duplicate header name {raw_name!r} conflicts with {seen_lower[lowered]!r}."
            )

        value = raw_value.strip()
        if _UNSAFE_VALUE_RE.search(value):
            raise InvalidCustomHeaderError(
                f"Header {raw_name!r} must not contain control or newline characters."
            )
        if len(value) > MAX_HEADER_VALUE_LENGTH:
            raise InvalidCustomHeaderError(
                f"Header {raw_name!r} exceeds the maximum length of "
                f"{MAX_HEADER_VALUE_LENGTH} characters."
            )
        seen_lower[lowered] = name
        cleaned[lowered] = value
    return cleaned
