"""The fixed sets of values used across the system.

They live in ``domain`` because they are business vocabulary; the database enforces
the same values with CHECK constraints built from these enums.
"""

from enum import StrEnum


class Role(StrEnum):
    OWNER = "owner"
    DEVELOPER = "developer"
    VIEWER = "viewer"


class ApiKeyScope(StrEnum):
    EVENTS_WRITE = "events:write"
    EVENTS_READ = "events:read"
    ENDPOINTS_READ = "endpoints:read"
    ENDPOINTS_WRITE = "endpoints:write"


class EndpointStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"  # paused by the customer
    DISABLED = "disabled"  # disabled by the system


class DisabledReason(StrEnum):
    HTTP_410_GONE = "http_410_gone"
    PROLONGED_FAILURE = "prolonged_failure"
    DELETED = "deleted"


class BreakerState(StrEnum):
    CLOSED = "closed"  # healthy: deliveries flow
    OPEN = "open"  # failing: deliveries wait
    HALF_OPEN = "half_open"  # cooling down is over: one probe is allowed


class DeliveryStatus(StrEnum):
    PENDING = "pending"  # never attempted
    IN_FLIGHT = "in_flight"  # claimed by a worker
    RETRYING = "retrying"  # failed, waiting for next_attempt_at
    SUCCEEDED = "succeeded"
    DEAD = "dead"  # out of attempts: in the dead-letter queue


class ErrorKind(StrEnum):
    TIMEOUT = "timeout"
    DNS = "dns"
    TLS = "tls"
    CONNECT = "connect"
    HTTP_STATUS = "http_status"
    SSRF_BLOCKED = "ssrf_blocked"
    OTHER = "other"


class ReceiverMode(StrEnum):
    """How a built-in test receiver answers."""

    OK = "ok"  # 200
    ERROR = "error"  # the configured status code (default 500)
    RATE_LIMIT = "rate_limit"  # 429 with Retry-After
    SLOW = "slow"  # waits delay_ms, then 200
    TIMEOUT = "timeout"  # holds the connection until the sender gives up


class PlanTier(StrEnum):
    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class EmailOutboxStatus(StrEnum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
