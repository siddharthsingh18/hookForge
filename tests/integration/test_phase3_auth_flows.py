"""Phase 3 tests: immediate JWT revocation, email verification, password reset, and MFA."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import cast
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from relay.core import totp
from relay.core.crypto import SecretBox
from relay.core.email import InMemoryEmailSender
from relay.db.models import EmailVerificationToken, PasswordResetToken, User
from relay.db.session import create_session_factory
from relay.main import create_app
from relay.services.reencrypt import reencrypt_mfa_secrets
from tests.conftest import TEST_REDIS_URL, make_settings
from tests.integration.helpers import PASSWORD, login, register

pytestmark = pytest.mark.integration

_TOKEN_RE = re.compile(r"token=([A-Za-z0-9_-]+)")


def _sent_emails(app: object) -> InMemoryEmailSender:
    sender = app.state.email_sender  # type: ignore[attr-defined]
    assert isinstance(sender, InMemoryEmailSender)
    return sender


def _extract_token(text_body: str) -> str:
    match = _TOKEN_RE.search(text_body)
    assert match is not None, text_body
    return match.group(1)


async def test_immediate_access_token_revocation_on_logout_and_redis_outage(
    app: object, client: AsyncClient, other_client: AsyncClient
) -> None:
    await register(client, "alice@example.com")
    copied_access = client.cookies["relay_access"]

    # Copied Bearer token works before logout.
    assert (
        await other_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {copied_access}"})
    ).status_code == 200

    assert (await client.post("/v1/auth/logout")).status_code == 204

    # Stolen Bearer token fails immediately after logout (Redis path).
    assert (
        await other_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {copied_access}"})
    ).status_code == 401

    # Flush Redis to simulate a Redis restart/miss: PostgreSQL fallback still rejects it!
    redis = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        await redis.flushdb()
    finally:
        await redis.aclose()

    assert (
        await other_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {copied_access}"})
    ).status_code == 401


async def test_refresh_reuse_theft_kills_active_access_token_and_logout_all_revokes_devices(
    client: AsyncClient, other_client: AsyncClient
) -> None:
    await register(client, "bob@example.com")
    stolen_refresh = client.cookies["relay_refresh"]
    legit_access = client.cookies["relay_access"]

    # Real user rotates refresh token cleanly.
    assert (await client.post("/v1/auth/refresh")).status_code == 200
    rotated_access = client.cookies["relay_access"]

    # Thief replays the old refresh token -> whole family (including new access tokens) dies.
    reuse = await other_client.post(
        "/v1/auth/refresh", headers={"Cookie": f"relay_refresh={stolen_refresh}"}
    )
    assert reuse.status_code == 401
    assert (
        await other_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {legit_access}"})
    ).status_code == 401
    assert (
        await other_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {rotated_access}"})
    ).status_code == 401

    # Re-login on two devices, then logout-all kills both via token_version bump.
    await login(client, "bob@example.com")
    await login(other_client, "bob@example.com")
    device2_access = other_client.cookies["relay_access"]
    assert (await client.post("/v1/auth/logout-all")).status_code == 204
    assert (
        await other_client.get("/v1/auth/me", headers={"Authorization": f"Bearer {device2_access}"})
    ).status_code == 401


async def test_email_verification_flow_and_optional_enforcement(
    session: AsyncSession,
) -> None:
    app = create_app(make_settings(require_verified_email=True))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        reg = await register(client, "verify@example.com")
        assert reg["user"]["email_verified"] is False

        # While unverified and require_verified_email=True, org routes require verification.
        blocked = await client.post("/v1/api-keys", json={"name": "k"})
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "email_not_verified"

        sent = _sent_emails(app).sent
        assert len(sent) == 1
        assert sent[0].tag == "auth.verify_email"
        assert sent[0].subject == "Verify your hookForge email address"
        token1 = _extract_token(sent[0].text_body)

        # Resend invalidates previous token and sends a new one.
        resend = await client.post("/v1/auth/verify-email/resend")
        assert resend.status_code == 202
        assert resend.json() == {"status": "sent"}
        token2 = _extract_token(_sent_emails(app).sent[1].text_body)
        assert token2 != token1

        assert (await client.post("/v1/auth/verify-email", json={"token": token1})).status_code == (
            404
        )
        ok = await client.post("/v1/auth/verify-email", json={"token": token2})
        assert ok.status_code == 204

        # Single-use: repeating token2 fails.
        assert (await client.post("/v1/auth/verify-email", json={"token": token2})).status_code == (
            404
        )

        me = (await client.get("/v1/auth/me")).json()
        assert me["user"]["email_verified"] is True
        assert (await client.post("/v1/api-keys", json={"name": "k"})).status_code == 201

        # Expired verification token is rejected cleanly.
        from relay.core import security

        session.add(
            EmailVerificationToken(
                user_id=uuid.UUID(reg["user"]["id"]),
                email="verify@example.com",
                token_hash=security.hash_token("expired-token-value"),
                expires_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
        await session.commit()
        assert (
            await client.post("/v1/auth/verify-email", json={"token": "expired-token-value"})
        ).status_code == 404


async def test_password_reset_does_not_leak_emails_and_revokes_all_sessions(
    session: AsyncSession,
) -> None:
    app = create_app(make_settings())
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c1,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c2,
    ):
        await register(c1, "reset@example.com")
        await login(c2, "reset@example.com")
        c2_access = c2.cookies["relay_access"]

        unknown = await c1.post(
            "/v1/auth/password-reset/request", json={"email": "nobody@example.com"}
        )
        known = await c1.post(
            "/v1/auth/password-reset/request", json={"email": "RESET@example.com"}
        )
        assert unknown.status_code == known.status_code == 202
        assert unknown.json() == known.json()

        reset_emails = [m for m in _sent_emails(app).sent if m.tag == "auth.password_reset"]
        assert len(reset_emails) == 1
        assert reset_emails[0].subject == "Reset your hookForge password"
        reset_token = _extract_token(reset_emails[0].text_body)

        new_pw = "a much stronger new passphrase 2027"
        confirm = await c1.post(
            "/v1/auth/password-reset/confirm",
            json={"token": reset_token, "new_password": new_pw},
        )
        assert confirm.status_code == 204
        # Single-use reset token.
        assert (
            await c1.post(
                "/v1/auth/password-reset/confirm",
                json={"token": reset_token, "new_password": "another password long"},
            )
        ).status_code == 404

        # Previously active sessions and tokens on all devices are invalidated immediately.
        assert (
            await c2.get("/v1/auth/me", headers={"Authorization": f"Bearer {c2_access}"})
        ).status_code == 401
        assert (await c2.post("/v1/auth/refresh")).status_code == 401

        # Old password fails; new password works.
        assert (
            await c1.post(
                "/v1/auth/login", json={"email": "reset@example.com", "password": PASSWORD}
            )
        ).status_code == 401
        await login(c1, "reset@example.com", new_pw)

        stored_tokens = list(await session.scalars(select(PasswordResetToken.used_at)))
        assert len(stored_tokens) == 1
        assert stored_tokens[0] is not None


async def test_mfa_totp_enrollment_login_replay_guard_recovery_and_reencryption(
    engine: AsyncEngine,
    session: AsyncSession,
) -> None:
    app = create_app(make_settings())
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c1,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c2,
    ):
        reg = await register(c1, "mfa@example.com")
        user_id = uuid.UUID(reg["user"]["id"])

        # Setup requires correct password.
        assert (
            await c1.post("/v1/auth/mfa/setup", json={"password": "wrong-password"})
        ).status_code == 401
        setup = (await c1.post("/v1/auth/mfa/setup", json={"password": PASSWORD})).json()
        secret = setup["secret"]
        parsed_uri = urlparse(setup["otpauth_uri"])
        assert parsed_uri.scheme == "otpauth"
        assert parsed_uri.path.startswith("/hookForge:")
        assert parse_qs(parsed_uri.query)["issuer"] == ["hookForge"]
        assert parse_qs(parsed_uri.query)["secret"] == [secret]

        # Secret stored encrypted at rest bound to mfa:{user_id}.
        encrypted = await session.scalar(
            select(User.mfa_secret_encrypted).where(User.id == user_id)
        )
        assert encrypted is not None
        assert encrypted.startswith("v1:")
        assert secret not in encrypted

        # Enable MFA with current TOTP code.
        code1 = totp.totp_code(secret, now=datetime.now(UTC) - timedelta(seconds=30))
        assert (await c1.post("/v1/auth/mfa/enable", json={"code": "000000"})).status_code == 401
        enabled = await c1.post("/v1/auth/mfa/enable", json={"code": code1})
        assert enabled.status_code == 200
        recovery_codes = cast(list[str], enabled.json()["recovery_codes"])
        assert len(recovery_codes) == 8

        # Logging in without mfa_code returns 202 challenge token and sets no cookies.
        challenge_resp = await c2.post(
            "/v1/auth/login", json={"email": "mfa@example.com", "password": PASSWORD}
        )
        assert challenge_resp.status_code == 202
        challenge = challenge_resp.json()
        assert challenge["mfa_required"] is True
        assert "relay_access" not in c2.cookies

        # Replay of exact same TOTP code (same time step) used to enable is blocked!
        assert (
            await c2.post(
                "/v1/auth/mfa/verify",
                json={"mfa_token": challenge["mfa_token"], "code": code1},
            )
        ).status_code == 401

        # Current step TOTP completes login.
        code2 = totp.totp_code(secret, now=datetime.now(UTC))
        if code2 == code1:
            code2 = totp.totp_code(secret, now=datetime.now(UTC) + timedelta(seconds=30))
        verified = await c2.post(
            "/v1/auth/mfa/verify",
            json={"mfa_token": challenge["mfa_token"], "code": code2},
        )
        assert verified.status_code == 200
        assert verified.json()["user"]["mfa_enabled"] is True

        # Single-use MFA challenge token cannot be replayed.
        assert (
            await c2.post(
                "/v1/auth/mfa/verify",
                json={"mfa_token": challenge["mfa_token"], "code": recovery_codes[0]},
            )
        ).status_code == 401

        # Re-encrypt MFA secret with rotated key ring while staying valid under new app keys.
        import base64

        from relay.core.config import DEV_ENCRYPTION_KEY

        new_key = base64.b64encode(b"m" * 32).decode()
        box_k2 = SecretBox(
            new_key, primary_key_id="k2", keys={"v1": DEV_ENCRYPTION_KEY, "k2": new_key}
        )
        rep = await reencrypt_mfa_secrets(create_session_factory(engine), box_k2)
        assert rep.reencrypted == 1
        session.expire_all()
        reencrypted_secret = await session.scalar(
            select(User.mfa_secret_encrypted).where(User.id == user_id)
        )
        assert reencrypted_secret is not None
        assert reencrypted_secret.startswith("v2:k2:")
        assert box_k2.decrypt(reencrypted_secret, context=f"mfa:{user_id}") == secret

    # Rotated app reading the re-encrypted k2 MFA secret works with recovery codes.
    rotated_app = create_app(
        make_settings(
            encryption_key=new_key,
            encryption_primary_key_id="k2",
            encryption_keys={"v1": DEV_ENCRYPTION_KEY, "k2": new_key},
        )
    )
    async with (
        rotated_app.router.lifespan_context(rotated_app),
        AsyncClient(transport=ASGITransport(app=rotated_app), base_url="http://test") as rc,
    ):
        # Recovery code works once for login and fails on second attempt.
        one_shot = await rc.post(
            "/v1/auth/login",
            json={
                "email": "mfa@example.com",
                "password": PASSWORD,
                "mfa_code": recovery_codes[0],
            },
        )
        assert one_shot.status_code == 200
        assert (
            await rc.post(
                "/v1/auth/login",
                json={
                    "email": "mfa@example.com",
                    "password": PASSWORD,
                    "mfa_code": recovery_codes[0],
                },
            )
        ).status_code == 401

        # Disable MFA cleanly using another recovery code.
        disabled = await rc.post(
            "/v1/auth/mfa/disable",
            json={"password": PASSWORD, "code": recovery_codes[1]},
        )
        assert disabled.status_code == 204
        assert (await rc.get("/v1/auth/me")).json()["user"]["mfa_enabled"] is False
