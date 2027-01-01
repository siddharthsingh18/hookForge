"""Plan definitions for usage quotas and data retention."""

from dataclasses import dataclass

from relay.domain.enums import PlanTier


@dataclass(frozen=True, slots=True)
class PlanLimits:
    """Quotas and retention policy for an organisation tier (0 = unlimited quota)."""

    tier: PlanTier
    monthly_events: int
    max_endpoints: int
    retention_days: int
    audit_retention_days: int
