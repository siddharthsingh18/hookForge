"""Sign-up, login and dashboard sessions.

A session is two tokens:

* an **access token** (JWT, 15 minutes) sent with every request, and
* a **refresh token** (random, 30 days) used only to get a new access token.

Refresh tokens rotate: using one returns a replacement and retires the old one.
If a retired token is ever presented again, someone has a copy they shouldn't,
so every token in that family is revoked and the user must log in again.
"""

import asyncio
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from relay.core import security, totp
from relay.core.config import Settings
from relay.core.crypto import SecretBox
from relay.core.email import EmailMessage, EmailSender
from relay.core.errors import AppError
from relay.core.logging import get_logger
from relay.core.security import AccessClaims
from relay.db.models import (
    EmailVerificationToken,
    Membership,
    MfaRecoveryCode,
    Organization,
    PasswordResetToken,
    RefreshToken,
    RevokedAccessToken,
    User,
)
from relay.domain.enums import Role
from relay.services import audit

log = get_logger("relay.auth")


@dataclass(frozen=True, slots=True)
class SessionTokens:
    access_token: str
    refresh_token: str


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _jti_revoked_key(jti: uuid.UUID) -> str:
    return f"auth:revoked:jti:{jti}"


def _family_revoked_key(family_id: uuid.UUID) -> str:
    return f"auth:revoked:family:{family_id}"


def _invalid_credentials() -> AppError:
    # One message for "no such user" and "wrong password": never reveal which.
    return AppError(401, "invalid_credentials", "The email or password is incorrect.")


def _invalid_session() -> AppError:
    return AppError(401, "invalid_session", "Your session has ended. Please log in again.")


async def register(
    session: AsyncSession, *, email: str, password: str, organization_name: str
) -> User:
    """Create a user, their first organisation, and make them its owner."""
    email = normalize_email(email)
    # Argon2 is CPU-heavy by design; run it off the event loop.
    password_hash = await asyncio.to_thread(security.hash_password, password)

    user = User(email=email, password_hash=password_hash)
    organization = Organization(name=organization_name.strip())
    session.add_all([user, organization])
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        if "uq_users_email" in str(exc.orig):
            raise AppError(
                409, "email_taken", "An account with this email already exists."
            ) from exc
        raise

    session.add(Membership(user_id=user.id, org_id=organization.id, role=Role.OWNER))
    audit.record(
        session,
        org_id=organization.id,
        actor_user_id=user.id,
        action="organization.created",
        target_type="organization",
        target_id=organization.id,
    )
    await session.commit()
    log.info("auth.registered", user_id=str(user.id), org_id=str(organization.id))
    return user


async def authenticate(session: AsyncSession, *, email: str, password: str) -> User:
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    password_hash = user.password_hash if user else security.dummy_password_hash()
    password_ok = await asyncio.to_thread(security.verify_password, password_hash, password)
    if user is None or not password_ok:
        raise _invalid_credentials()
    return user


def _issue(
    session: AsyncSession,
    user: User,
    family_id: uuid.UUID,
    settings: Settings,
    now: datetime,
) -> SessionTokens:
    refresh_token, token_hash = security.new_refresh_token()
    session.add(
        RefreshToken(
            user_id=user.id,
            family_id=family_id,
            token_hash=token_hash,
            expires_at=now + timedelta(days=settings.refresh_token_ttl_days),
        )
    )
    access_token = security.create_access_token(
        user.id,
        secret=settings.jwt_secret.get_secret_value(),
        ttl=timedelta(seconds=settings.access_token_ttl_seconds),
        now=now,
        family_id=family_id,
        token_version=user.token_version,
    )
    return SessionTokens(access_token, refresh_token)


async def start_session(
    session: AsyncSession, user: User, settings: Settings, *, now: datetime
) -> SessionTokens:
    tokens = _issue(session, user, uuid.uuid4(), settings, now)
    await session.commit()
    return tokens


async def rotate_session(
    session: AsyncSession,
    refresh_token: str,
    settings: Settings,
    *,
    now: datetime,
    redis: Redis | None = None,
) -> tuple[User, SessionTokens]:
    """Exchange a refresh token for a new pair. Each token works exactly once."""
    token_hash = security.hash_token(refresh_token)

    # One atomic statement: of two simultaneous requests with the same token,
    # only one can flip used_at from NULL.
    claimed = (
        await session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.token_hash == token_hash,
                RefreshToken.used_at.is_(None),
                RefreshToken.revoked_at.is_(None),
                RefreshToken.expires_at > now,
            )
            .values(used_at=now)
            .returning(RefreshToken.user_id, RefreshToken.family_id)
        )
    ).first()

    if claimed is None:
        existing = await session.scalar(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        if existing is not None and existing.used_at is not None and existing.revoked_at is None:
            await _revoke_family(
                session,
                existing.family_id,
                now,
                redis=redis,
                access_ttl_seconds=settings.access_token_ttl_seconds,
            )
            await session.commit()
            log.warning(
                "auth.refresh_token_reuse",
                user_id=str(existing.user_id),
                family_id=str(existing.family_id),
            )
        raise _invalid_session()

    user = await session.get(User, claimed.user_id)
    if user is None:
        raise _invalid_session()
    tokens = _issue(session, user, claimed.family_id, settings, now)
    await session.commit()
    return user, tokens


async def verify_active_session_user(
    session: AsyncSession, claims: AccessClaims, *, redis: Redis | None = None
) -> User | None:
    """Return the user if the access token's ``jti``, family and version are active."""
    if redis is not None and (claims.jti is not None or claims.family_id is not None):
        try:
            async with redis.pipeline(transaction=False) as pipe:
                if claims.jti is not None:
                    pipe.exists(_jti_revoked_key(claims.jti))
                if claims.family_id is not None:
                    pipe.exists(_family_revoked_key(claims.family_id))
                results = await pipe.execute()
            if any(results):
                return None
        except RedisError as exc:
            log.warning("auth.redis_revocation_check_failed", error=type(exc).__name__)

    user = await session.get(User, claims.user_id)
    if user is None:
        return None

    if claims.token_version is not None:
        if claims.token_version != user.token_version:
            return None
    elif user.token_version > 1:
        return None

    if (
        claims.jti is not None
        and await session.scalar(
            select(RevokedAccessToken.jti).where(RevokedAccessToken.jti == claims.jti)
        )
        is not None
    ):
        return None

    if (
        claims.family_id is not None
        and await session.scalar(
            select(RefreshToken.id)
            .where(
                RefreshToken.family_id == claims.family_id,
                RefreshToken.revoked_at.is_not(None),
            )
            .limit(1)
        )
        is not None
    ):
        return None

    return user


async def _mark_access_revoked_in_redis(
    redis: Redis | None,
    *,
    jti: uuid.UUID | None,
    family_id: uuid.UUID | None,
    jti_ttl_seconds: int,
    family_ttl_seconds: int,
) -> None:
    if redis is None or (jti is None and family_id is None):
        return
    try:
        async with redis.pipeline(transaction=True) as pipe:
            if jti is not None:
                pipe.set(_jti_revoked_key(jti), "1", ex=max(1, jti_ttl_seconds))
            if family_id is not None:
                pipe.set(_family_revoked_key(family_id), "1", ex=max(1, family_ttl_seconds))
            await pipe.execute()
    except RedisError as exc:
        log.warning("auth.redis_revocation_write_failed", error=type(exc).__name__)


async def end_session(
    session: AsyncSession,
    refresh_token: str | None,
    *,
    now: datetime,
    access_token: str | None = None,
    settings: Settings | None = None,
    redis: Redis | None = None,
) -> None:
    """Log out: revoke the session family and immediately blacklist the access token."""
    family_ids: set[uuid.UUID] = set()
    access_ttl = settings.access_token_ttl_seconds if settings is not None else 900

    if refresh_token:
        existing = await session.scalar(
            select(RefreshToken).where(
                RefreshToken.token_hash == security.hash_token(refresh_token)
            )
        )
        if existing is not None:
            family_ids.add(existing.family_id)

    jti: uuid.UUID | None = None
    jti_expires_at = now + timedelta(seconds=access_ttl)
    if access_token and settings is not None:
        try:
            claims = security.decode_access_token_claims(
                access_token, secret=settings.jwt_secret.get_secret_value()
            )
            jti = claims.jti
            jti_expires_at = claims.expires_at
            if claims.family_id is not None:
                family_ids.add(claims.family_id)
        except security.InvalidTokenError:
            pass

    if jti is not None:
        await session.execute(
            pg_insert(RevokedAccessToken)
            .values(jti=jti, expires_at=max(jti_expires_at, now))
            .on_conflict_do_nothing(index_elements=[RevokedAccessToken.jti])
        )
    for family_id in family_ids:
        await _revoke_family(
            session,
            family_id,
            now,
            redis=redis,
            access_ttl_seconds=access_ttl,
        )
    if jti is not None or family_ids:
        await session.commit()

    jti_ttl = int((max(jti_expires_at, now) - datetime.now(UTC)).total_seconds())
    await _mark_access_revoked_in_redis(
        redis,
        jti=jti,
        family_id=next(iter(family_ids), None) if len(family_ids) == 1 else None,
        jti_ttl_seconds=jti_ttl,
        family_ttl_seconds=access_ttl,
    )
    if len(family_ids) > 1:
        for fid in family_ids:
            await _mark_access_revoked_in_redis(
                redis,
                jti=None,
                family_id=fid,
                jti_ttl_seconds=1,
                family_ttl_seconds=access_ttl,
            )


async def revoke_all_sessions(session: AsyncSession, *, user_id: uuid.UUID, now: datetime) -> None:
    """Immediately revoke every access and refresh token held by ``user_id``."""
    await session.execute(
        update(User).where(User.id == user_id).values(token_version=User.token_version + 1)
    )
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await session.commit()


async def _revoke_family(
    session: AsyncSession,
    family_id: uuid.UUID,
    now: datetime,
    *,
    redis: Redis | None = None,
    access_ttl_seconds: int = 900,
) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await _mark_access_revoked_in_redis(
        redis,
        jti=None,
        family_id=family_id,
        jti_ttl_seconds=1,
        family_ttl_seconds=access_ttl_seconds,
    )


async def list_memberships(
    session: AsyncSession, user_id: uuid.UUID
) -> list[tuple[Organization, Role]]:
    rows = await session.execute(
        select(Organization, Membership.role)
        .join(Membership, Membership.org_id == Organization.id)
        .where(Membership.user_id == user_id)
        .order_by(Membership.created_at, Organization.id)
    )
    return [(organization, Role(role)) for organization, role in rows]


def build_verification_email(*, to: str, token: str, settings: Settings) -> EmailMessage:
    base = settings.frontend_base_url.rstrip("/")
    url = f"{base}/verify-email?token={token}"
    return EmailMessage(
        to=to,
        subject="Verify your hookForge email address",
        text_body=(
            "Welcome to hookForge.\n\n"
            f"Verify your email address by visiting:\n{url}\n\n"
            f"This link expires in {settings.email_verification_ttl_hours} hours."
        ),
        tag="auth.verify_email",
    )


def build_password_reset_email(*, to: str, token: str, settings: Settings) -> EmailMessage:
    base = settings.frontend_base_url.rstrip("/")
    url = f"{base}/reset-password?token={token}"
    return EmailMessage(
        to=to,
        subject="Reset your hookForge password",
        text_body=(
            "We received a request to reset your hookForge password.\n\n"
            f"Choose a new password by visiting:\n{url}\n\n"
            f"This link expires in {settings.password_reset_ttl_minutes} minutes. "
            "If you did not request this, you can safely ignore this email."
        ),
        tag="auth.password_reset",
    )


async def dispatch_email_best_effort(sender: EmailSender, message: EmailMessage) -> None:
    try:
        await sender.send(message)
    except Exception as exc:
        log.warning(
            "auth.email_delivery_failed",
            tag=message.tag,
            error=type(exc).__name__,
        )


async def issue_email_verification(
    session: AsyncSession, *, user: User, now: datetime, ttl: timedelta
) -> str:
    await session.execute(
        delete(EmailVerificationToken).where(
            EmailVerificationToken.user_id == user.id,
            EmailVerificationToken.used_at.is_(None),
        )
    )
    token = secrets.token_urlsafe(32)
    session.add(
        EmailVerificationToken(
            user_id=user.id,
            email=normalize_email(user.email),
            token_hash=security.hash_token(token),
            expires_at=now + ttl,
        )
    )
    await session.commit()
    return token


async def verify_email(session: AsyncSession, token: str, *, now: datetime) -> User:
    token_hash = security.hash_token(token)
    claimed = (
        await session.execute(
            update(EmailVerificationToken)
            .where(
                EmailVerificationToken.token_hash == token_hash,
                EmailVerificationToken.used_at.is_(None),
                EmailVerificationToken.expires_at > now,
            )
            .values(used_at=now)
            .returning(EmailVerificationToken.user_id, EmailVerificationToken.email)
        )
    ).first()
    if claimed is None:
        raise AppError(
            404,
            "invalid_verification_token",
            "This verification link is invalid or has expired.",
        )

    user = await session.get(User, claimed.user_id)
    if user is None or user.email != claimed.email:
        raise AppError(
            404,
            "invalid_verification_token",
            "This verification link is invalid or has expired.",
        )
    if user.email_verified_at is None:
        user.email_verified_at = now
    await session.commit()
    log.info("auth.email_verified", user_id=str(user.id))
    return user


async def request_password_reset(
    session: AsyncSession, *, email: str, now: datetime, ttl: timedelta
) -> tuple[User, str] | None:
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None:
        return None
    await session.execute(
        delete(PasswordResetToken).where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
        )
    )
    token = secrets.token_urlsafe(32)
    session.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=security.hash_token(token),
            expires_at=now + ttl,
        )
    )
    await session.commit()
    return user, token


async def reset_password(
    session: AsyncSession, *, token: str, new_password: str, now: datetime
) -> User:
    token_hash = security.hash_token(token)
    claimed = (
        await session.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.token_hash == token_hash,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > now,
            )
            .values(used_at=now)
            .returning(PasswordResetToken.user_id)
        )
    ).first()
    if claimed is None:
        raise AppError(
            404,
            "invalid_reset_token",
            "This password reset link is invalid or has expired.",
        )

    user = await session.get(User, claimed.user_id)
    if user is None:
        raise AppError(
            404,
            "invalid_reset_token",
            "This password reset link is invalid or has expired.",
        )

    password_hash = await asyncio.to_thread(security.hash_password, new_password)
    user.password_hash = password_hash
    user.token_version += 1
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await session.commit()
    log.info("auth.password_reset", user_id=str(user.id))
    return user


async def change_password(
    session: AsyncSession,
    *,
    user: User,
    current_password: str,
    new_password: str,
    now: datetime,
) -> User:
    ok = await asyncio.to_thread(security.verify_password, user.password_hash, current_password)
    if not ok:
        raise _invalid_credentials()
    user.password_hash = await asyncio.to_thread(security.hash_password, new_password)
    user.token_version += 1
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await session.commit()
    await session.refresh(user)
    return user


# ------------------------------------------------------------------------- MFA
def _totp_used_key(user_id: uuid.UUID, step: int) -> str:
    return f"auth:totp:used:{user_id}:{step}"


def _mfa_challenge_used_key(jti: uuid.UUID) -> str:
    return f"auth:mfa:used:{jti}"


async def _verify_totp_or_recovery(
    session: AsyncSession,
    *,
    user: User,
    code: str,
    box: SecretBox,
    now: datetime,
    redis: Redis | None = None,
    allow_recovery: bool = True,
) -> bool:
    stripped = code.strip().replace(" ", "")
    looks_like_totp = (
        len(stripped) == totp.DEFAULT_DIGITS and stripped.isascii() and stripped.isdigit()
    )
    if looks_like_totp and user.mfa_secret_encrypted is not None:
        secret = box.decrypt(user.mfa_secret_encrypted, context=f"mfa:{user.id}")
        matched_step = totp.verify_totp(secret, stripped, now=now)
        if matched_step is not None:
            if redis is not None:
                try:
                    fresh = await redis.set(
                        _totp_used_key(user.id, matched_step), "1", ex=120, nx=True
                    )
                    if not fresh:
                        return False
                except RedisError as exc:
                    log.warning("auth.redis_totp_guard_failed", error=type(exc).__name__)
            return True

    if not allow_recovery:
        return False

    normalized = totp.normalize_recovery_code(code)
    if not normalized:
        return False
    code_hash = security.hash_token(normalized)
    claimed = (
        await session.execute(
            update(MfaRecoveryCode)
            .where(
                MfaRecoveryCode.user_id == user.id,
                MfaRecoveryCode.code_hash == code_hash,
                MfaRecoveryCode.used_at.is_(None),
            )
            .values(used_at=now)
            .returning(MfaRecoveryCode.id)
        )
    ).first()
    return claimed is not None


async def _replace_recovery_codes(session: AsyncSession, user_id: uuid.UUID) -> list[str]:
    await session.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user_id))
    codes = totp.generate_recovery_codes()
    for code in codes:
        session.add(
            MfaRecoveryCode(
                user_id=user_id,
                code_hash=security.hash_token(totp.normalize_recovery_code(code)),
            )
        )
    return codes


async def setup_mfa(
    session: AsyncSession,
    *,
    user: User,
    password: str,
    box: SecretBox,
) -> tuple[str, str]:
    ok = await asyncio.to_thread(security.verify_password, user.password_hash, password)
    if not ok:
        raise _invalid_credentials()
    if user.mfa_enabled:
        raise AppError(409, "mfa_already_enabled", "MFA is already enabled on this account.")
    secret = totp.generate_secret()
    user.mfa_secret_encrypted = box.encrypt(secret, context=f"mfa:{user.id}")
    await session.commit()
    return secret, totp.provisioning_uri(secret_b32=secret, account_email=user.email)


async def enable_mfa(
    session: AsyncSession,
    *,
    user: User,
    code: str,
    box: SecretBox,
    now: datetime,
    redis: Redis | None = None,
) -> tuple[User, list[str]]:
    if user.mfa_enabled:
        raise AppError(409, "mfa_already_enabled", "MFA is already enabled on this account.")
    if user.mfa_secret_encrypted is None:
        raise AppError(400, "mfa_not_initialized", "Start MFA setup before enabling it.")
    valid = await _verify_totp_or_recovery(
        session,
        user=user,
        code=code,
        box=box,
        now=now,
        redis=redis,
        allow_recovery=False,
    )
    if not valid:
        raise AppError(401, "invalid_mfa_code", "The authentication code is invalid.")
    user.mfa_enabled = True
    user.token_version += 1
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    recovery_codes = await _replace_recovery_codes(session, user.id)
    await session.commit()
    await session.refresh(user)
    return user, recovery_codes


async def disable_mfa(
    session: AsyncSession,
    *,
    user: User,
    password: str,
    code: str,
    box: SecretBox,
    now: datetime,
    redis: Redis | None = None,
) -> User:
    ok = await asyncio.to_thread(security.verify_password, user.password_hash, password)
    if not ok:
        raise _invalid_credentials()
    if not user.mfa_enabled:
        raise AppError(400, "mfa_not_enabled", "MFA is not enabled on this account.")
    valid = await _verify_totp_or_recovery(
        session, user=user, code=code, box=box, now=now, redis=redis
    )
    if not valid:
        raise AppError(401, "invalid_mfa_code", "The authentication code is invalid.")
    user.mfa_enabled = False
    user.mfa_secret_encrypted = None
    user.token_version += 1
    await session.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user.id))
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    await session.commit()
    await session.refresh(user)
    return user


async def regenerate_mfa_recovery_codes(
    session: AsyncSession,
    *,
    user: User,
    password: str,
    code: str,
    box: SecretBox,
    now: datetime,
    redis: Redis | None = None,
) -> list[str]:
    ok = await asyncio.to_thread(security.verify_password, user.password_hash, password)
    if not ok:
        raise _invalid_credentials()
    if not user.mfa_enabled:
        raise AppError(400, "mfa_not_enabled", "MFA is not enabled on this account.")
    valid = await _verify_totp_or_recovery(
        session, user=user, code=code, box=box, now=now, redis=redis
    )
    if not valid:
        raise AppError(401, "invalid_mfa_code", "The authentication code is invalid.")
    codes = await _replace_recovery_codes(session, user.id)
    await session.commit()
    return codes


async def verify_user_mfa_code(
    session: AsyncSession,
    *,
    user: User,
    code: str,
    box: SecretBox,
    now: datetime,
    redis: Redis | None = None,
) -> None:
    if not user.mfa_enabled:
        raise AppError(400, "mfa_not_enabled", "MFA is not enabled on this account.")
    valid = await _verify_totp_or_recovery(
        session, user=user, code=code, box=box, now=now, redis=redis
    )
    if not valid:
        raise AppError(401, "invalid_mfa_code", "The authentication code is invalid.")


async def verify_mfa_login_challenge(
    session: AsyncSession,
    *,
    mfa_token: str,
    code: str,
    settings: Settings,
    box: SecretBox,
    now: datetime,
    redis: Redis | None = None,
) -> User:
    try:
        claims = security.decode_mfa_challenge_token(
            mfa_token, secret=settings.jwt_secret.get_secret_value()
        )
    except security.InvalidTokenError as exc:
        raise AppError(401, "invalid_mfa_token", "MFA verification expired. Log in again.") from exc

    if redis is not None:
        try:
            if await redis.exists(_mfa_challenge_used_key(claims.jti)):
                raise AppError(401, "invalid_mfa_token", "MFA verification expired. Log in again.")
        except RedisError as exc:
            log.warning("auth.redis_mfa_challenge_failed", error=type(exc).__name__)

    used_in_db = await session.scalar(
        select(RevokedAccessToken.jti).where(RevokedAccessToken.jti == claims.jti)
    )
    if used_in_db is not None:
        raise AppError(401, "invalid_mfa_token", "MFA verification expired. Log in again.")

    user = await session.get(User, claims.user_id)
    if user is None or not user.mfa_enabled:
        raise AppError(401, "invalid_mfa_token", "MFA verification expired. Log in again.")

    await verify_user_mfa_code(session, user=user, code=code, box=box, now=now, redis=redis)

    # Consume challenge jti atomically so replay is impossible even without Redis.
    inserted = await session.execute(
        pg_insert(RevokedAccessToken)
        .values(jti=claims.jti, expires_at=max(claims.expires_at, now))
        .on_conflict_do_nothing(index_elements=[RevokedAccessToken.jti])
    )
    await session.commit()
    if inserted.rowcount == 0:  # type: ignore[attr-defined]
        raise AppError(401, "invalid_mfa_token", "MFA verification expired. Log in again.")

    if redis is not None:
        ttl = max(1, int((claims.expires_at - now).total_seconds()))
        try:
            await redis.set(_mfa_challenge_used_key(claims.jti), "1", ex=ttl)
        except RedisError as exc:
            log.warning("auth.redis_mfa_challenge_write_failed", error=type(exc).__name__)
    return user
