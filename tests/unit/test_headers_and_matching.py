import pytest

from relay.domain.headers import InvalidCustomHeaderError, validate_custom_headers
from relay.domain.matching import event_pattern_matches, event_subscribed, is_valid_event_pattern


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Webhook-Signature", "v1,forged"),
        ("webhook-id", "msg_1"),
        ("webhook-timestamp", "123"),
        ("Host", "evil.example"),
        ("Content-Length", "10"),
        ("Content-Type", "text/plain"),
        ("Transfer-Encoding", "chunked"),
        ("Connection", "close"),
        ("Authorization", "Bearer secret"),
        ("Proxy-Authorization", "Basic abc"),
        ("Cookie", "a=b"),
        ("Set-Cookie", "a=b"),
        ("X-Forwarded-For", "127.0.0.1"),
        ("Traceparent", "00-123"),
        ("User-Agent", "spoof"),
        ("X-Relay-Internal", "1"),
        ("Sec-Fetch-Site", "same-origin"),
    ],
)
def test_reserved_and_unsafe_custom_headers_are_blocked(name: str, value: str) -> None:
    with pytest.raises(InvalidCustomHeaderError):
        validate_custom_headers({name: value})


def test_custom_headers_reject_crlf_duplicates_and_oversized_sets() -> None:
    with pytest.raises(InvalidCustomHeaderError):
        validate_custom_headers({"X-Ok": "bad\r\nInjected: 1"})
    with pytest.raises(InvalidCustomHeaderError):
        validate_custom_headers({"X-Foo": "1", "x-foo": "2"})
    too_many = {f"X-H-{i}": "v" for i in range(21)}
    with pytest.raises(InvalidCustomHeaderError):
        validate_custom_headers(too_many)

    cleaned = validate_custom_headers({"  X-Tenant-Tier ": " gold ", "X-Region": "us-east"})
    assert cleaned == {"x-tenant-tier": "gold", "x-region": "us-east"}


@pytest.mark.parametrize(
    ("pattern", "event_type", "expected"),
    [
        ("*", "order.paid", True),
        ("order.*", "order.paid", True),
        ("order.*", "order.item.added", True),
        ("order.*", "orders.paid", False),
        ("order.*", "order", False),
        ("*.paid", "order.paid", True),
        ("*.paid", "invoice.paid", True),
        ("user_created", "userXcreated", False),
        ("user_created", "user_created", True),
        ("order.paid", "order.paid", True),
        ("order.paid", "order.refunded", False),
    ],
)
def test_wildcard_event_matching(pattern: str, event_type: str, expected: bool) -> None:
    assert is_valid_event_pattern(pattern) is True
    assert event_pattern_matches(pattern, event_type) is expected


def test_empty_subscription_matches_all() -> None:
    assert event_subscribed([], "anything.goes") is True
    assert event_subscribed(["order.*", "billing.failed"], "billing.failed") is True
    assert event_subscribed(["order.*", "billing.failed"], "user.created") is False
