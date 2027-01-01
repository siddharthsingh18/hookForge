import pytest
from pydantic import ValidationError

from relay.core.config import Settings


def test_reads_prefixed_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAY_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("RELAY_DATABASE_POOL_SIZE", "25")

    settings = Settings(_env_file=None)

    assert settings.log_level == "DEBUG"
    assert settings.database_pool_size == 25


def test_rejects_out_of_range_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAY_DATABASE_POOL_SIZE", "0")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_rejects_unknown_environment_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RELAY_ENVIRONMENT", "prod")  # must be "production"

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_retry_schedule_defaults_to_the_documented_one_and_can_be_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings(_env_file=None).retry_schedule_seconds == [0, 30, 120, 600, 3600, 21600, 86400]

    monkeypatch.setenv("RELAY_RETRY_SCHEDULE_SECONDS", "[0, 2, 2]")
    assert Settings(_env_file=None).retry_schedule_seconds == [0, 2, 2]


@pytest.mark.parametrize("value", ["[]", "[0, -1]", "not json"])
def test_invalid_retry_schedules_are_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("RELAY_RETRY_SCHEDULE_SECONDS", value)

    with pytest.raises(ValueError):  # noqa: PT011 - pydantic and settings errors both derive from it
        Settings(_env_file=None)


def test_the_lease_must_outlast_the_delivery_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise a slow but healthy delivery could be handed to a second worker."""
    monkeypatch.setenv("RELAY_WORKER_LOCK_SECONDS", "20")
    monkeypatch.setenv("RELAY_DELIVERY_TOTAL_TIMEOUT_SECONDS", "15")

    with pytest.raises(ValidationError, match="RELAY_WORKER_LOCK_SECONDS"):
        Settings(_env_file=None)


def test_keyring_settings_build_secret_box_and_reject_dev_key_in_production() -> None:
    import base64

    from relay.core.config import DEV_ENCRYPTION_KEY

    k1 = base64.b64encode(b"a" * 32).decode()
    k2 = base64.b64encode(b"b" * 32).decode()

    settings = Settings.model_validate(
        {
            "environment": "production",
            "jwt_secret": "x" * 40,
            "encryption_primary_key_id": "k2",
            "encryption_keys": {"k1": k1, "k2": k2},
        }
    )
    box = settings.build_secret_box()
    token = box.encrypt("secret", context="ep-1")
    assert token.startswith("v2:k2:")
    # Dev key should NOT be trusted when k1+k2 ring is explicitly configured.
    legacy_dev_token = Settings.model_validate({}).build_secret_box().encrypt("s", context="ep-1")
    assert DEV_ENCRYPTION_KEY not in (settings.parsed_encryption_keys() or {}).values()
    from relay.core.crypto import DecryptionError

    with pytest.raises(DecryptionError):
        box.decrypt(legacy_dev_token, context="ep-1")


def test_metrics_settings_fail_closed_validation() -> None:
    with pytest.raises(ValidationError, match="RELAY_METRICS_AUTH_TOKEN"):
        Settings.model_validate({"metrics_auth_token": "   "})

    with pytest.raises(ValidationError, match="RELAY_METRICS_ALLOW_CIDRS"):
        Settings.model_validate({"metrics_allow_cidrs": ["0.0.0.0/0"]})

    with pytest.raises(ValidationError, match="RELAY_METRICS_ALLOW_CIDRS"):
        Settings.model_validate({"metrics_allow_cidrs": ["::/0"]})

    with pytest.raises(ValidationError, match="RELAY_METRICS_PUBLIC"):
        Settings.model_validate(
            {
                "environment": "production",
                "jwt_secret": "x" * 40,
                "encryption_key": base64_key(),
                "metrics_public": True,
            }
        )

    with pytest.raises(ValidationError, match="RELAY_METRICS_AUTH_TOKEN"):
        Settings.model_validate(
            {
                "environment": "production",
                "jwt_secret": "x" * 40,
                "encryption_key": base64_key(),
                "metrics_auth_token": "short-token",
            }
        )


def base64_key() -> str:
    import base64

    return base64.b64encode(b"k" * 32).decode()
