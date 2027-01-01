"""Dashboard sign-up, login and session routes.

Tokens travel in ``HttpOnly`` cookies, so JavaScript (and therefore any XSS bug)
can never read them. The refresh cookie is only sent to ``/v1/auth``.
"""

import hashlib
import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from pydantic import BaseModel, EmailStr, Field, StringConstraints, model_validator
from pydantic_core import PydanticCustomError
from sqlalchemy.ext.asyncio import AsyncSession

from relay.api.deps import (
    ACCESS_COOKIE,
    REFRESH_COOKIE,
    CurrentUser,
    EmailSenderDep,
    RedisDep,
    SecretBoxDep,
    SessionDep,
    SettingsDep,
    extract_access_token,
    utc_now,
    verify_origin,
)
from relay.core import security
from relay.core.config import Settings
from relay.core.errors import AppError
from relay.core.throttle import throttle
from relay.db.models import User
from relay.domain.enums import Role
from relay.services import auth as auth_service
from relay.services import members as member_service
from relay.services.auth import SessionTokens

router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(verify_origin)])

_REFRESH_COOKIE_PATH = "/v1/auth"

# Long enough to resist guessing; capped because Argon2 cost grows with length.
Password = Annotated[str, Field(min_length=10, max_length=128)]


class RegisterRequest(BaseModel):
    email: EmailStr
    password: Password
    # Stripped first, so a name made only of spaces counts as empty.
    organization_name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    ) = None
    # Someone who was invited joins that organisation instead of creating one.
    invitation_token: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _organisation_or_invitation(self) -> "RegisterRequest":
        if (self.organization_name is None) == (self.invitation_token is None):
            raise PydanticCustomError(
                "organization_or_invitation",
                "Give an organisation name, or an invitation, but not both.",
            )
        return self


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)
    mfa_code: str | None = Field(default=None, min_length=6, max_length=32)


class MfaChallengeOut(BaseModel):
    mfa_required: bool = True
    mfa_token: str


class MfaVerifyRequest(BaseModel):
    mfa_token: Annotated[str, StringConstraints(min_length=1, max_length=2000)]
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=6, max_length=32)]


class MfaPasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)


class MfaCodeRequest(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=6, max_length=32)]


class MfaPasswordAndCodeRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=6, max_length=32)]


class MfaSetupOut(BaseModel):
    secret: str
    otpauth_uri: str


class MfaRecoveryCodesOut(BaseModel):
    recovery_codes: list[str]


class VerifyEmailRequest(BaseModel):
    token: Annotated[str, StringConstraints(min_length=1, max_length=500)]


class PasswordResetRequest(BaseModel):
    email: EmailStr


class PasswordResetConfirmRequest(BaseModel):
    token: Annotated[str, StringConstraints(min_length=1, max_length=500)]
    new_password: Password


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password


class StatusOut(BaseModel):
    status: str


class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    email_verified: bool = False
    mfa_enabled: bool = False


class OrganizationOut(BaseModel):
    id: uuid.UUID
    name: str
    role: Role


class SessionOut(BaseModel):
    user: UserOut
    organizations: list[OrganizationOut]


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _set_session_cookies(response: Response, tokens: SessionTokens, settings: Settings) -> None:
    secure = settings.cookies_are_secure
    response.set_cookie(
        ACCESS_COOKIE,
        tokens.access_token,
        max_age=settings.access_token_ttl_seconds,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )
    response.set_cookie(
        REFRESH_COOKIE,
        tokens.refresh_token,
        max_age=settings.refresh_token_ttl_days * 86400,
        httponly=True,
        secure=secure,
        samesite="lax",
        path=_REFRESH_COOKIE_PATH,
    )


def _clear_session_cookies(response: Response, settings: Settings) -> None:
    secure = settings.cookies_are_secure
    response.delete_cookie(ACCESS_COOKIE, path="/", httponly=True, secure=secure, samesite="lax")
    response.delete_cookie(
        REFRESH_COOKIE, path=_REFRESH_COOKIE_PATH, httponly=True, secure=secure, samesite="lax"
    )


async def _session_out(session: AsyncSession, user: User) -> SessionOut:
    memberships = await auth_service.list_memberships(session, user.id)
    return SessionOut(
        user=UserOut(
            id=user.id,
            email=user.email,
            email_verified=user.email_verified_at is not None,
            mfa_enabled=user.mfa_enabled,
        ),
        organizations=[
            OrganizationOut(id=organization.id, name=organization.name, role=role)
            for organization, role in memberships
        ],
    )


@router.post("/register", status_code=201)
async def register(
    body: RegisterRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    redis: RedisDep,
    email_sender: EmailSenderDep,
) -> SessionOut:
    """Create an account and its first organisation, and log in."""
    await throttle(
        redis,
        f"register:{_client_ip(request)}",
        limit=settings.registrations_per_hour,
        window_seconds=3600,
    )
    now = utc_now()
    if body.invitation_token is not None:
        user = await member_service.register_with_invitation(
            session,
            token=body.invitation_token,
            email=body.email,
            password=body.password,
            now=now,
        )
    else:
        assert body.organization_name is not None  # noqa: S101 - guaranteed by the model
        user = await auth_service.register(
            session,
            email=body.email,
            password=body.password,
            organization_name=body.organization_name,
        )
    verification_token = await auth_service.issue_email_verification(
        session,
        user=user,
        now=now,
        ttl=timedelta(hours=settings.email_verification_ttl_hours),
    )
    background_tasks.add_task(
        auth_service.dispatch_email_best_effort,
        email_sender,
        auth_service.build_verification_email(
            to=user.email, token=verification_token, settings=settings
        ),
    )
    tokens = await auth_service.start_session(session, user, settings, now=now)
    _set_session_cookies(response, tokens, settings)
    return await _session_out(session, user)


@router.post(
    "/login",
    response_model=SessionOut | MfaChallengeOut,
    responses={200: {"model": SessionOut}, 202: {"model": MfaChallengeOut}},
)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    redis: RedisDep,
    box: SecretBoxDep,
) -> SessionOut | MfaChallengeOut:
    # Per IP and per account, so one attacker can't lock everyone out and can't
    # hammer one account from a single address.
    email_digest = hashlib.sha256(auth_service.normalize_email(body.email).encode()).hexdigest()
    await throttle(
        redis,
        f"login:{_client_ip(request)}:{email_digest[:16]}",
        limit=settings.login_attempts_per_minute,
        window_seconds=60,
    )
    now = utc_now()
    user = await auth_service.authenticate(session, email=body.email, password=body.password)
    if user.mfa_enabled:
        if body.mfa_code is None:
            mfa_token = security.create_mfa_challenge_token(
                user.id,
                secret=settings.jwt_secret.get_secret_value(),
                ttl=timedelta(seconds=settings.mfa_challenge_ttl_seconds),
                now=now,
            )
            response.status_code = 202
            return MfaChallengeOut(mfa_token=mfa_token)
        await auth_service.verify_user_mfa_code(
            session, user=user, code=body.mfa_code, box=box, now=now, redis=redis
        )
    tokens = await auth_service.start_session(session, user, settings, now=now)
    _set_session_cookies(response, tokens, settings)
    return await _session_out(session, user)


@router.post("/mfa/verify")
async def verify_mfa_login(
    body: MfaVerifyRequest,
    request: Request,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
    redis: RedisDep,
    box: SecretBoxDep,
) -> SessionOut:
    token_digest = hashlib.sha256(body.mfa_token.encode()).hexdigest()[:16]
    await throttle(
        redis,
        f"mfa_verify:{_client_ip(request)}:{token_digest}",
        limit=10,
        window_seconds=300,
    )
    now = utc_now()
    user = await auth_service.verify_mfa_login_challenge(
        session,
        mfa_token=body.mfa_token,
        code=body.code,
        settings=settings,
        box=box,
        now=now,
        redis=redis,
    )
    tokens = await auth_service.start_session(session, user, settings, now=now)
    _set_session_cookies(response, tokens, settings)
    return await _session_out(session, user)


@router.post("/refresh")
async def refresh(
    request: Request,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> SessionOut:
    """Swap the refresh cookie for a fresh pair of tokens."""
    refresh_token = request.cookies.get(REFRESH_COOKIE)
    if not refresh_token:
        raise AppError(401, "invalid_session", "Your session has ended. Please log in again.")
    user, tokens = await auth_service.rotate_session(
        session, refresh_token, settings, now=utc_now(), redis=redis
    )
    _set_session_cookies(response, tokens, settings)
    return await _session_out(session, user)


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> None:
    await auth_service.end_session(
        session,
        request.cookies.get(REFRESH_COOKIE),
        now=utc_now(),
        access_token=extract_access_token(request),
        settings=settings,
        redis=redis,
    )
    _clear_session_cookies(response, settings)


@router.post("/logout-all", status_code=204)
async def logout_all(
    user: CurrentUser,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> None:
    """Invalidate every active session and access token for the current user."""
    await auth_service.revoke_all_sessions(session, user_id=user.id, now=utc_now())
    _clear_session_cookies(response, settings)


@router.get("/me")
async def me(user: CurrentUser, session: SessionDep) -> SessionOut:
    """Who am I, and which organisations can I act in?"""
    return await _session_out(session, user)


@router.post("/verify-email", status_code=204)
async def verify_email(body: VerifyEmailRequest, session: SessionDep) -> None:
    """Confirm ownership of the account's email address with a single-use token."""
    await auth_service.verify_email(session, body.token, now=utc_now())


@router.post("/verify-email/resend", status_code=202)
async def resend_verification_email(
    user: CurrentUser,
    background_tasks: BackgroundTasks,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    email_sender: EmailSenderDep,
) -> StatusOut:
    if user.email_verified_at is not None:
        return StatusOut(status="already_verified")
    await throttle(redis, f"verify_resend:{user.id}", limit=3, window_seconds=900)
    token = await auth_service.issue_email_verification(
        session,
        user=user,
        now=utc_now(),
        ttl=timedelta(hours=settings.email_verification_ttl_hours),
    )
    background_tasks.add_task(
        auth_service.dispatch_email_best_effort,
        email_sender,
        auth_service.build_verification_email(to=user.email, token=token, settings=settings),
    )
    return StatusOut(status="sent")


@router.post("/password-reset/request", status_code=202)
async def request_password_reset(
    body: PasswordResetRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    email_sender: EmailSenderDep,
) -> StatusOut:
    """Send a password-reset link if an account exists for ``email``."""
    email_digest = hashlib.sha256(auth_service.normalize_email(body.email).encode()).hexdigest()
    await throttle(
        redis,
        f"pwreset:{_client_ip(request)}:{email_digest[:16]}",
        limit=5,
        window_seconds=900,
    )
    issued = await auth_service.request_password_reset(
        session,
        email=body.email,
        now=utc_now(),
        ttl=timedelta(minutes=settings.password_reset_ttl_minutes),
    )
    if issued is not None:
        user, token = issued
        background_tasks.add_task(
            auth_service.dispatch_email_best_effort,
            email_sender,
            auth_service.build_password_reset_email(to=user.email, token=token, settings=settings),
        )
    return StatusOut(status="accepted")


@router.post("/password-reset/confirm", status_code=204)
async def confirm_password_reset(
    body: PasswordResetConfirmRequest,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> None:
    """Consume a reset token, update the password, and revoke all existing sessions."""
    await auth_service.reset_password(
        session, token=body.token, new_password=body.new_password, now=utc_now()
    )
    _clear_session_cookies(response, settings)


@router.post("/change-password")
async def change_password(
    body: ChangePasswordRequest,
    user: CurrentUser,
    response: Response,
    session: SessionDep,
    settings: SettingsDep,
) -> SessionOut:
    """Verify the current password, rotate credentials, and replace the active session."""
    now = utc_now()
    updated = await auth_service.change_password(
        session,
        user=user,
        current_password=body.current_password,
        new_password=body.new_password,
        now=now,
    )
    tokens = await auth_service.start_session(session, updated, settings, now=now)
    _set_session_cookies(response, tokens, settings)
    return await _session_out(session, updated)


@router.post("/mfa/setup")
async def setup_mfa(
    body: MfaPasswordRequest,
    user: CurrentUser,
    session: SessionDep,
    box: SecretBoxDep,
) -> MfaSetupOut:
    secret, uri = await auth_service.setup_mfa(session, user=user, password=body.password, box=box)
    return MfaSetupOut(secret=secret, otpauth_uri=uri)


@router.post("/mfa/enable")
async def enable_mfa(
    body: MfaCodeRequest,
    user: CurrentUser,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    box: SecretBoxDep,
) -> MfaRecoveryCodesOut:
    now = utc_now()
    updated, codes = await auth_service.enable_mfa(
        session, user=user, code=body.code, box=box, now=now, redis=redis
    )
    tokens = await auth_service.start_session(session, updated, settings, now=now)
    _set_session_cookies(response, tokens, settings)
    return MfaRecoveryCodesOut(recovery_codes=codes)


@router.post("/mfa/disable", status_code=204)
async def disable_mfa(
    body: MfaPasswordAndCodeRequest,
    user: CurrentUser,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
    box: SecretBoxDep,
) -> None:
    now = utc_now()
    updated = await auth_service.disable_mfa(
        session,
        user=user,
        password=body.password,
        code=body.code,
        box=box,
        now=now,
        redis=redis,
    )
    tokens = await auth_service.start_session(session, updated, settings, now=now)
    _set_session_cookies(response, tokens, settings)


@router.post("/mfa/recovery-codes/regenerate")
async def regenerate_recovery_codes(
    body: MfaPasswordAndCodeRequest,
    user: CurrentUser,
    session: SessionDep,
    redis: RedisDep,
    box: SecretBoxDep,
) -> MfaRecoveryCodesOut:
    codes = await auth_service.regenerate_mfa_recovery_codes(
        session,
        user=user,
        password=body.password,
        code=body.code,
        box=box,
        now=utc_now(),
        redis=redis,
    )
    return MfaRecoveryCodesOut(recovery_codes=codes)
