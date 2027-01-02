"""Application settings, read from environment variables prefixed with ``RELAY_``."""

import base64
import hashlib
import ipaddress
import json
from functools import lru_cache
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from relay.core.crypto import SecretBox
from relay.domain.enums import PlanTier
from relay.domain.plans import PlanLimits

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

Environment = Literal["development", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

# Only for local development and tests. Production refuses to start with it.
DEV_JWT_SECRET = "dev-only-jwt-secret-change-me-in-production"  # noqa: S105
# Derived from a public phrase rather than written out, so nobody mistakes it for
# a real key (and secret scanners don't either). Also refused in production.
DEV_ENCRYPTION_KEY = base64.b64encode(
    hashlib.sha256(b"relay development-only encryption key").digest()
).decode()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RELAY_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: Environment = "development"

    # Host port 5433 (not 5432) so it never clashes with a locally installed Postgres.
    database_url: str = "postgresql+asyncpg://relay:relay@localhost:5433/relay"
    database_pool_size: int = Field(default=10, ge=1, le=100)
    migration_lock_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)

    redis_url: str = "redis://localhost:6379/0"

    log_level: LogLevel = "INFO"
    # Where to send traces (an OTLP/HTTP collector such as Jaeger or Tempo),
    # e.g. http://jaeger:4318. Leave unset to turn tracing off.
    otlp_endpoint: str | None = None
    log_json: bool = True

    # Dashboard sessions
    jwt_secret: SecretStr = SecretStr(DEV_JWT_SECRET)
    access_token_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    refresh_token_ttl_days: int = Field(default=30, ge=1, le=90)
    # None means "secure cookies in production, plain in development and tests".
    cookie_secure: bool | None = None
    # Browser origins allowed to call the API with cookies (JSON list in the env var).
    allowed_origins: list[str] = [
        "http://localhost:5173",  # Vite dev server
        "http://localhost:8080",  # dashboard container
        "http://localhost:8000",
    ]
    # CIDRs allowed to supply X-Forwarded-For / X-Forwarded-Proto headers.
    trusted_proxy_cidrs: list[str] = ["127.0.0.1/32", "::1/128"]

    # Production endpoint visibility controls.
    # None means enabled in dev/test and disabled in production.
    docs_enabled: bool | None = None
    metrics_public: bool | None = None
    metrics_auth_token: SecretStr | None = None
    metrics_allow_cidrs: list[str] = []
    # When None: inline queue gauges on API /metrics only in environment="test".
    metrics_include_queue_gauges: bool | None = None
    prometheus_multiproc_dir: str | None = None

    # API server process configuration (used by `python -m relay.api`)
    api_host: str = "0.0.0.0"  # noqa: S104
    api_port: int = Field(default=8000, ge=1, le=65535)
    api_workers: int = Field(default=1, ge=1, le=32)

    # Standalone queue metrics collector (`python -m relay.collector`)
    collector_host: str = "0.0.0.0"  # noqa: S104
    collector_port: int = Field(default=9101, ge=1, le=65535)
    collector_cache_seconds: float = Field(default=2.0, ge=0, le=60)

    # Endpoints and events
    # Encrypts endpoint signing secrets (and MFA seeds) at rest: base64 of 32 random bytes.
    encryption_key: SecretStr = SecretStr(DEV_ENCRYPTION_KEY)
    # Optional key ring: JSON object mapping key ID -> base64 32-byte key
    # (e.g. '{"k1":"...","k2":"..."}'). When primary_key_id is set, new values are
    # encrypted as v2:<key_id>:... while existing v1 and older v2 values remain readable.
    encryption_primary_key_id: str | None = None
    encryption_keys: SecretStr | None = None
    # None means "https only in production, http allowed in development and tests".
    endpoints_require_https: bool | None = None
    # Only for local development, where the receiver runs on a private address.
    endpoints_allow_private_networks: bool = False
    max_event_bytes: int = Field(default=256 * 1024, ge=1024)
    # How long the old signing secret keeps working after a rotation.
    secret_rotation_overlap_hours: int = Field(default=24, ge=0, le=168)

    # Built-in test receiver
    # The API's address as the *workers* reach it. Endpoint URLs that start with
    # "<this>/receiver/" are our own receiver and are always deliverable.
    receiver_base_url: str = "http://localhost:8000"
    # Public demo safety: when on, deliveries go ONLY to the built-in receiver, so
    # nobody can use a public demo to send requests to arbitrary servers.
    delivery_only_to_receiver: bool = False
    # How long a "timeout" receiver holds the connection. None = just past the
    # delivery timeout.
    receiver_hold_seconds: float | None = Field(default=None, gt=0, le=120)

    # How long an invitation link stays valid.
    invitation_ttl_days: int = Field(default=7, ge=1, le=30)

    # Retention: events older than this are deleted, with their deliveries and
    # attempts, once none of their deliveries is still waiting to be sent.
    retention_days: int = Field(default=30, ge=1, le=3650)
    refresh_token_retention_days: int = Field(default=7, ge=0, le=3650)
    invitation_retention_days: int = Field(default=30, ge=0, le=3650)
    audit_log_retention_days: int = Field(default=90, ge=1, le=3650)
    # Rows deleted per transaction, so a big clean-up never holds locks for long.
    retention_batch_size: int = Field(default=1000, ge=1, le=100_000)
    # How often the worker runs its housekeeping (retention, demo reset).
    maintenance_interval_seconds: float = Field(default=300, gt=0, le=86_400)

    # Plan tiers, usage quotas, and per-plan retention
    enforce_plan_quotas: bool = True
    plan_free_monthly_events: int = Field(default=100_000, ge=0)
    plan_pro_monthly_events: int = Field(default=2_000_000, ge=0)
    plan_enterprise_monthly_events: int = Field(default=0, ge=0)
    plan_free_max_endpoints: int = Field(default=10, ge=0)
    plan_pro_max_endpoints: int = Field(default=100, ge=0)
    plan_enterprise_max_endpoints: int = Field(default=0, ge=0)
    plan_free_retention_days: int | None = Field(default=None, ge=1, le=3650)
    plan_pro_retention_days: int | None = Field(default=None, ge=1, le=3650)
    plan_enterprise_retention_days: int | None = Field(default=None, ge=1, le=3650)
    plan_free_audit_retention_days: int | None = Field(default=None, ge=1, le=3650)
    plan_pro_audit_retention_days: int | None = Field(default=None, ge=1, le=3650)
    plan_enterprise_audit_retention_days: int | None = Field(default=None, ge=1, le=3650)
    usage_flush_interval_seconds: float = Field(default=15.0, gt=0, le=3600)

    # Transactional email (verification, password reset, alerts, invitations)
    email_transport: Literal["memory", "log", "smtp"] | None = None
    email_from: str = "noreply@relay.local"
    email_smtp_host: str | None = None
    email_smtp_port: int = Field(default=587, ge=1, le=65535)
    email_smtp_username: str | None = None
    email_smtp_password: SecretStr | None = None
    email_smtp_use_tls: bool = True
    email_smtp_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    frontend_base_url: str = "http://localhost:8080"
    email_verification_ttl_hours: int = Field(default=24, ge=1, le=168)
    password_reset_ttl_minutes: int = Field(default=60, ge=5, le=1440)
    mfa_challenge_ttl_seconds: int = Field(default=300, ge=60, le=900)
    require_verified_email: bool = False
    notification_alert_cooldown_seconds: int = Field(default=3600, ge=0, le=86_400)
    email_outbox_batch_size: int = Field(default=50, ge=1, le=500)
    email_outbox_poll_interval_seconds: float = Field(default=5.0, gt=0, le=300)
    email_outbox_max_attempts: int = Field(default=5, ge=1, le=20)
    email_outbox_retention_days: int = Field(default=14, ge=1, le=365)

    # Demo data (python -m relay.seed). The demo account's password is meant to
    # be shared with visitors, so it is not a secret; change it all the same.
    demo_organization_name: str = Field(default="hookForge Demo", min_length=1, max_length=200)
    demo_email: str = "demo@example.com"
    demo_password: SecretStr = SecretStr("relay-demo-account")
    # Public demo only: wipe ALL data once a day and seed the demo again.
    demo_mode: bool = False
    demo_reset_hour_utc: int = Field(default=3, ge=0, le=23)

    # Abuse limits, per client IP
    login_attempts_per_minute: int = Field(default=10, ge=1)
    registrations_per_hour: int = Field(default=10, ge=1)

    # Event ingestion limits (0 disables the corresponding limit)
    ingest_org_rate_limit_per_sec: float = Field(default=500.0, ge=0)
    ingest_key_rate_limit_per_sec: float = Field(default=250.0, ge=0)
    max_queued_deliveries_per_org: int = Field(default=100_000, ge=0)
    max_batch_events: int = Field(default=100, ge=1, le=500)

    # Bulk replay pacing
    replay_chunk_size: int = Field(default=500, ge=1, le=5000)
    replay_stagger_per_second: int = Field(default=50, ge=1, le=5000)

    # API key auth cache
    api_key_cache_ttl_seconds: int = Field(default=60, ge=0, le=3600)
    api_key_last_used_flush_interval_seconds: float = Field(default=30.0, gt=0, le=3600)
    # Dashboard and endpoint-health cache
    stats_cache_ttl_seconds: int = Field(default=15, ge=0, le=300)

    # Worker
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    worker_batch_size: int = Field(default=50, ge=1, le=500)
    # How many deliveries one worker sends at the same time.
    worker_concurrency: int = Field(default=20, ge=1, le=200)
    # A claim is a lease. It must comfortably exceed the delivery timeout, so a
    # healthy worker always finishes before its lease runs out.
    worker_lock_seconds: int = Field(default=60, ge=5, le=600)
    # How often one worker sweeps expired in-flight leases across the cluster.
    worker_sweep_interval_seconds: float = Field(default=10.0, ge=0, le=3600)
    # Maximum recovery probe deliveries claimed per batch across all endpoints.
    worker_max_probes_per_batch: int = Field(default=5, ge=1, le=100)
    # Where the worker serves /metrics for Prometheus. 0 turns it off.
    worker_metrics_port: int = Field(default=9100, ge=0, le=65535)

    # Outbound delivery
    delivery_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    delivery_total_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    delivery_response_snippet_bytes: int = Field(default=2048, ge=0, le=65536)
    delivery_max_keepalive_connections: int = Field(default=20, ge=0, le=200)
    delivery_keepalive_expiry_seconds: float = Field(default=30.0, gt=0, le=300)
    # Seconds to wait before each attempt (JSON list in the env var). The first
    # is the delay before attempt 1; when the list runs out the delivery is dead.
    # Shorten it for demos, e.g. [0, 2, 2].
    retry_schedule_seconds: list[float] = Field(
        default=[0, 30, 120, 600, 3600, 21600, 86400], min_length=1, max_length=20
    )
    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_cooldown_seconds: int = Field(default=60, ge=1)
    endpoint_auto_disable_hours: float = Field(default=72.0, ge=0, le=8760)
    endpoint_auto_disable_max_failures: int = Field(default=0, ge=0, le=100_000)
    event_max_deliver_at_days: int = Field(default=30, ge=1, le=365)

    @property
    def cookies_are_secure(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.environment == "production"

    @property
    def receiver_url_prefix(self) -> str:
        return self.receiver_base_url.rstrip("/") + "/receiver/"

    @property
    def receiver_hold(self) -> float:
        if self.receiver_hold_seconds is not None:
            return self.receiver_hold_seconds
        return self.delivery_total_timeout_seconds + 5

    @property
    def endpoints_must_use_https(self) -> bool:
        if self.endpoints_require_https is not None:
            return self.endpoints_require_https
        return self.environment == "production"

    @property
    def docs_are_enabled(self) -> bool:
        if self.docs_enabled is not None:
            return self.docs_enabled
        return self.environment != "production"

    @property
    def metrics_are_public(self) -> bool:
        if self.environment == "production":
            return False
        if self.metrics_public is not None:
            return self.metrics_public
        return True

    @property
    def metrics_should_include_queue_gauges(self) -> bool:
        if self.metrics_include_queue_gauges is not None:
            return self.metrics_include_queue_gauges
        return self.environment == "test"

    @property
    def trusted_proxy_networks(self) -> tuple[IPNetwork, ...]:
        return tuple(ipaddress.ip_network(cidr, strict=False) for cidr in self.trusted_proxy_cidrs)

    @property
    def metrics_allow_networks(self) -> tuple[IPNetwork, ...]:
        return tuple(ipaddress.ip_network(cidr, strict=False) for cidr in self.metrics_allow_cidrs)

    @property
    def effective_email_transport(self) -> Literal["memory", "log", "smtp"]:
        if self.email_transport is not None:
            return self.email_transport
        if self.environment == "test":
            return "memory"
        return "log"

    def limits_for_plan(self, plan: PlanTier | str) -> PlanLimits:
        tier = PlanTier(plan)
        if tier is PlanTier.PRO:
            return PlanLimits(
                tier=tier,
                monthly_events=self.plan_pro_monthly_events,
                max_endpoints=self.plan_pro_max_endpoints,
                retention_days=(
                    self.plan_pro_retention_days
                    if self.plan_pro_retention_days is not None
                    else max(self.retention_days, 90)
                ),
                audit_retention_days=(
                    self.plan_pro_audit_retention_days
                    if self.plan_pro_audit_retention_days is not None
                    else max(self.audit_log_retention_days, 365)
                ),
            )
        if tier is PlanTier.ENTERPRISE:
            return PlanLimits(
                tier=tier,
                monthly_events=self.plan_enterprise_monthly_events,
                max_endpoints=self.plan_enterprise_max_endpoints,
                retention_days=(
                    self.plan_enterprise_retention_days
                    if self.plan_enterprise_retention_days is not None
                    else max(self.retention_days, 365)
                ),
                audit_retention_days=(
                    self.plan_enterprise_audit_retention_days
                    if self.plan_enterprise_audit_retention_days is not None
                    else max(self.audit_log_retention_days, 730)
                ),
            )
        return PlanLimits(
            tier=PlanTier.FREE,
            monthly_events=self.plan_free_monthly_events,
            max_endpoints=self.plan_free_max_endpoints,
            retention_days=(
                self.plan_free_retention_days
                if self.plan_free_retention_days is not None
                else self.retention_days
            ),
            audit_retention_days=(
                self.plan_free_audit_retention_days
                if self.plan_free_audit_retention_days is not None
                else self.audit_log_retention_days
            ),
        )

    @field_validator("allowed_origins")
    @classmethod
    def _reject_wildcard_origin(cls, value: list[str]) -> list[str]:
        if "*" in value:
            raise ValueError("RELAY_ALLOWED_ORIGINS cannot contain '*' when credentials are used")
        return value

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def _validate_trusted_proxy_cidrs(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for entry in value:
            net = ipaddress.ip_network(entry, strict=False)
            if net.prefixlen == 0:
                raise ValueError("RELAY_TRUSTED_PROXY_CIDRS cannot contain catch-all /0 networks")
            normalized.append(str(net))
        return normalized

    @field_validator("metrics_auth_token")
    @classmethod
    def _validate_metrics_auth_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        if not value.get_secret_value().strip():
            raise ValueError("RELAY_METRICS_AUTH_TOKEN cannot be empty or whitespace")
        return value

    @field_validator("metrics_allow_cidrs")
    @classmethod
    def _validate_metrics_allow_cidrs(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for entry in value:
            net = ipaddress.ip_network(entry, strict=False)
            if net.prefixlen == 0:
                raise ValueError("RELAY_METRICS_ALLOW_CIDRS cannot contain catch-all /0 networks")
            normalized.append(str(net))
        return normalized

    @field_validator("encryption_keys", mode="before")
    @classmethod
    def _coerce_encryption_keys(cls, value: Any) -> Any:
        if isinstance(value, dict):
            return SecretStr(json.dumps(value))
        return value

    def parsed_encryption_keys(self) -> dict[str, str] | None:
        if self.encryption_keys is None:
            return None
        try:
            loaded = json.loads(self.encryption_keys.get_secret_value())
        except json.JSONDecodeError as exc:
            raise ValueError("RELAY_ENCRYPTION_KEYS must be valid JSON") from exc
        if not isinstance(loaded, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in loaded.items()
        ):
            raise ValueError("RELAY_ENCRYPTION_KEYS must map string key IDs to base64 strings")
        return dict(loaded)

    def build_secret_box(self) -> SecretBox:
        ring = self.parsed_encryption_keys()
        raw_primary = self.encryption_key.get_secret_value()
        key_base64: str | None = raw_primary
        if (
            self.encryption_primary_key_id is not None
            and ring is not None
            and self.encryption_primary_key_id in ring
            and raw_primary == DEV_ENCRYPTION_KEY
        ):
            # When using the key ring with an explicit primary key ID and without overriding
            # RELAY_ENCRYPTION_KEY, do not add DEV_ENCRYPTION_KEY to the decrypt ring.
            key_base64 = None
        return SecretBox(
            key_base64,
            primary_key_id=self.encryption_primary_key_id,
            keys=ring,
        )

    @model_validator(mode="after")
    def _production_needs_real_secrets(self) -> "Settings":
        ring = self.parsed_encryption_keys()
        # Validate the encryption key ring eagerly in all environments so typos fail fast.
        if self.encryption_primary_key_id is not None or ring is not None:
            self.build_secret_box()

        if self.environment == "production":
            secret = self.jwt_secret.get_secret_value()
            if secret == DEV_JWT_SECRET or len(secret) < 32:
                raise ValueError(
                    "RELAY_JWT_SECRET must be set to a random value of at least "
                    "32 characters in production"
                )
            primary_secret = (
                ring.get(self.encryption_primary_key_id, self.encryption_key.get_secret_value())
                if (ring is not None and self.encryption_primary_key_id is not None)
                else self.encryption_key.get_secret_value()
            )
            if primary_secret == DEV_ENCRYPTION_KEY or (
                ring is not None and DEV_ENCRYPTION_KEY in ring.values()
            ):
                raise ValueError(
                    "RELAY_ENCRYPTION_KEY must be set to base64 of 32 random bytes in production"
                )
            if self.endpoints_allow_private_networks:
                raise ValueError("RELAY_ENDPOINTS_ALLOW_PRIVATE_NETWORKS must be off in production")
            if self.metrics_public is True:
                raise ValueError(
                    "RELAY_METRICS_PUBLIC cannot be enabled in production; "
                    "configure RELAY_METRICS_AUTH_TOKEN or RELAY_METRICS_ALLOW_CIDRS"
                )
            if (
                self.metrics_auth_token is not None
                and len(self.metrics_auth_token.get_secret_value().strip()) < 16
            ):
                raise ValueError(
                    "RELAY_METRICS_AUTH_TOKEN must be at least 16 characters in production"
                )
        if len(self.demo_password.get_secret_value()) < 10:
            raise ValueError("RELAY_DEMO_PASSWORD must be at least 10 characters")
        if any(delay < 0 for delay in self.retry_schedule_seconds):
            raise ValueError("RELAY_RETRY_SCHEDULE_SECONDS cannot contain negative delays")
        if self.worker_lock_seconds <= self.delivery_total_timeout_seconds * 2:
            raise ValueError(
                "RELAY_WORKER_LOCK_SECONDS must be more than twice the delivery timeout, "
                "or a slow delivery could be claimed by a second worker"
            )
        if self.effective_email_transport == "smtp" and not self.email_smtp_host:
            raise ValueError("RELAY_EMAIL_SMTP_HOST must be set when RELAY_EMAIL_TRANSPORT=smtp")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
