"""Manage the API keys a customer's backend uses to send events."""

import ipaddress
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from relay.api.deps import EditorDep, OrgDep, RedisDep, SessionDep, SettingsDep, utc_now
from relay.domain.enums import ApiKeyScope
from relay.services import api_keys as api_key_service

router = APIRouter(prefix="/api-keys", tags=["api keys"])

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


def _normalize_cidrs(cidrs: list[str] | None) -> list[str] | None:
    if cidrs is None:
        return None
    normalized: list[str] = []
    for raw in cidrs:
        try:
            net = ipaddress.ip_network(raw.strip(), strict=False)
        except ValueError as exc:
            raise ValueError(f"Invalid CIDR or IP address: {raw!r}") from exc
        normalized.append(str(net))
    return normalized


class CreateApiKeyRequest(BaseModel):
    name: Name
    scopes: list[ApiKeyScope] = Field(
        default_factory=lambda: [ApiKeyScope.EVENTS_WRITE],
        min_length=1,
        max_length=16,
    )
    expires_at: datetime | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    rate_limit_per_sec: int | None = Field(default=None, ge=1, le=100_000)
    allowed_cidrs: list[str] | None = Field(default=None, max_length=50)

    @field_validator("allowed_cidrs")
    @classmethod
    def _validate_cidrs(cls, value: list[str] | None) -> list[str] | None:
        return _normalize_cidrs(value)

    @model_validator(mode="after")
    def _validate_expiry(self) -> "CreateApiKeyRequest":
        if self.expires_at is not None and self.expires_in_days is not None:
            raise PydanticCustomError(
                "expiry_conflict",
                "Specify either expires_at or expires_in_days, not both.",
            )
        if self.expires_at is not None and self.expires_at <= utc_now():
            raise PydanticCustomError("invalid_expiry", "expires_at must be in the future.")
        return self


class UpdateApiKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    scopes: list[ApiKeyScope] | None = Field(default=None, min_length=1, max_length=16)
    expires_at: datetime | None = None
    rate_limit_per_sec: int | None = Field(default=None, ge=1, le=100_000)
    allowed_cidrs: list[str] | None = Field(default=None, max_length=50)

    @field_validator("allowed_cidrs")
    @classmethod
    def _validate_cidrs(cls, value: list[str] | None) -> list[str] | None:
        return _normalize_cidrs(value)

    @model_validator(mode="after")
    def _validate_expiry(self) -> "UpdateApiKeyRequest":
        if self.expires_at is not None and self.expires_at <= utc_now():
            raise PydanticCustomError("invalid_expiry", "expires_at must be in the future.")
        return self


class ApiKeyOut(BaseModel):
    """What the dashboard shows. Never includes the key or its hash."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    expires_at: datetime | None
    rate_limit_per_sec: int | None
    allowed_cidrs: list[str] | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class ApiKeyCreated(ApiKeyOut):
    key: str = Field(description="The full API key. Shown once; store it now.")


@router.get("")
async def list_api_keys(context: OrgDep, session: SessionDep) -> list[ApiKeyOut]:
    keys = await api_key_service.list_api_keys(session, context.org_id)
    return [ApiKeyOut.model_validate(key) for key in keys]


@router.post("", status_code=201)
async def create_api_key(
    body: CreateApiKeyRequest, context: EditorDep, session: SessionDep, settings: SettingsDep
) -> ApiKeyCreated:
    now = utc_now()
    expires_at = (
        body.expires_at
        if body.expires_at is not None
        else (
            now + timedelta(days=body.expires_in_days) if body.expires_in_days is not None else None
        )
    )
    api_key, key = await api_key_service.create_api_key(
        session,
        org_id=context.org_id,
        name=body.name,
        actor_user_id=context.user.id,
        live=settings.environment == "production",
        scopes=[scope.value for scope in body.scopes],
        expires_at=expires_at,
        rate_limit_per_sec=body.rate_limit_per_sec,
        allowed_cidrs=body.allowed_cidrs,
    )
    return ApiKeyCreated(**ApiKeyOut.model_validate(api_key).model_dump(), key=key)


@router.patch("/{key_id}")
async def update_api_key(
    key_id: uuid.UUID,
    body: UpdateApiKeyRequest,
    context: EditorDep,
    session: SessionDep,
    redis: RedisDep,
) -> ApiKeyOut:
    changes = body.model_dump(exclude_unset=True)
    for non_null in ("name", "scopes"):
        if non_null in changes and changes[non_null] is None:
            del changes[non_null]
    if "scopes" in changes and changes["scopes"] is not None:
        changes["scopes"] = [ApiKeyScope(scope).value for scope in changes["scopes"]]
    api_key = await api_key_service.update_api_key(
        session,
        org_id=context.org_id,
        key_id=key_id,
        actor_user_id=context.user.id,
        changes=changes,
        redis=redis,
    )
    return ApiKeyOut.model_validate(api_key)


@router.delete("/{key_id}", status_code=204)
async def revoke_api_key(
    key_id: uuid.UUID,
    context: EditorDep,
    session: SessionDep,
    redis: RedisDep,
    settings: SettingsDep,
) -> None:
    await api_key_service.revoke_api_key(
        session,
        org_id=context.org_id,
        key_id=key_id,
        actor_user_id=context.user.id,
        now=utc_now(),
        redis=redis,
        cache_ttl_seconds=settings.api_key_cache_ttl_seconds,
    )
