"""Wildcard event-type pattern matching for endpoint subscriptions."""

import re
from collections.abc import Sequence

EVENT_TYPE_PATTERN = r"^[A-Za-z0-9_.\-]{1,200}$"
ENDPOINT_EVENT_PATTERN = r"^[A-Za-z0-9_.\-*]{1,200}$"

_ENDPOINT_PATTERN_RE = re.compile(ENDPOINT_EVENT_PATTERN)


def is_valid_event_pattern(pattern: str) -> bool:
    return bool(_ENDPOINT_PATTERN_RE.fullmatch(pattern))


def pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a subscription pattern supporting ``*`` wildcards into a regex."""
    parts = [re.escape(segment) for segment in pattern.split("*")]
    return re.compile("^" + ".*".join(parts) + "$")


def event_pattern_matches(pattern: str, event_type: str) -> bool:
    return bool(pattern_to_regex(pattern).fullmatch(event_type))


def event_subscribed(patterns: Sequence[str], event_type: str) -> bool:
    """Empty pattern list subscribes to all events; otherwise match any wildcard pattern."""
    if not patterns:
        return True
    return any(event_pattern_matches(pattern, event_type) for pattern in patterns)
