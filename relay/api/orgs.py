"""Organisations the caller belongs to, and who else is in the current one."""

import uuid
from datetime import date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Request
from pydantic import BaseModel, EmailStr, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from relay.api.auth import OrganizationOut
from relay.api.deps import (
    CurrentUser,
    EmailSenderDep,
    OrgDep,
    OwnerDep,
    RedisDep,
    SessionDep,
    SettingsDep,
    utc_now,
)
from relay.db.models import Membership, User
from relay.domain.enums import PlanTier, Role
from relay.services import auth as auth_service
from relay.services import members as member_service
from relay.services import notifications
from relay.services import usage as usage_service

router = APIRouter(prefix="/orgs", tags=["organisations"])


class MemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    role: Role
    joined_at: datetime


@router.get("")
async def list_my_organizations(user: CurrentUser, session: SessionDep) -> list[OrganizationOut]:
    memberships = await auth_service.list_memberships(session, user.id)
    return [
        OrganizationOut(id=organization.id, name=organization.name, role=role)
        for organization, role in memberships
    ]


class UsageLimitsOut(BaseModel):
    monthly_events: int
    max_endpoints: int
    retention_days: int
    audit_retention_days: int


class UsageCountersOut(BaseModel):
    events_ingested: int
    deliveries_created: int
    deliveries_succeeded: int
    deliveries_failed: int
    attempts_made: int
    active_endpoints: int


class MonthlyUsageOut(BaseModel):
    plan: PlanTier
    period_start: date
    period_end: date
    limits: UsageLimitsOut
    usage: UsageCountersOut


@router.get("/current/usage")
async def get_usage(
    context: OrgDep, session: SessionDep, redis: RedisDep, settings: SettingsDep
) -> MonthlyUsageOut:
    """Current billing period usage counters and active plan quotas."""
    snapshot = await usage_service.get_monthly_usage(
        session, redis, org_id=context.org_id, settings=settings, now=utc_now()
    )
    return MonthlyUsageOut(
        plan=snapshot.plan,
        period_start=snapshot.period_start,
        period_end=snapshot.period_end,
        limits=UsageLimitsOut(
            monthly_events=snapshot.limits.monthly_events,
            max_endpoints=snapshot.limits.max_endpoints,
            retention_days=snapshot.limits.retention_days,
            audit_retention_days=snapshot.limits.audit_retention_days,
        ),
        usage=UsageCountersOut(
            events_ingested=snapshot.events_ingested,
            deliveries_created=snapshot.deliveries_created,
            deliveries_succeeded=snapshot.deliveries_succeeded,
            deliveries_failed=snapshot.deliveries_failed,
            attempts_made=snapshot.attempts_made,
            active_endpoints=snapshot.active_endpoints,
        ),
    )


@router.get("/current/members")
async def list_members(context: OrgDep, session: SessionDep) -> list[MemberOut]:
    """Members of the organisation selected by ``X-Org-ID`` (or your first one)."""
    rows = await session.execute(
        select(User.id, User.email, Membership.role, Membership.created_at)
        .join(Membership, Membership.user_id == User.id)
        .where(Membership.org_id == context.org_id)
        .order_by(Membership.created_at, User.id)
    )
    return [
        MemberOut(user_id=user_id, email=email, role=Role(role), joined_at=joined_at)
        for user_id, email, role, joined_at in rows
    ]


# ----------------------------------------------------------- owner-only routes
class RenameOrganizationRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class ChangeRoleRequest(BaseModel):
    role: Role


class CreateInvitationRequest(BaseModel):
    email: EmailStr
    role: Role = Role.DEVELOPER


class InvitationOut(BaseModel):
    id: uuid.UUID
    email: str
    role: Role
    expires_at: datetime
    created_at: datetime


class InvitationCreated(InvitationOut):
    token: str = Field(
        description="Goes in the invitation link. Shown once; it cannot be recovered."
    )


@router.patch("/current")
async def rename_organization(
    body: RenameOrganizationRequest, context: OwnerDep, session: SessionDep
) -> OrganizationOut:
    organization = await member_service.rename_organization(
        session, org_id=context.org_id, name=body.name, actor_user_id=context.user.id
    )
    return OrganizationOut(id=organization.id, name=organization.name, role=context.role)


@router.patch("/current/members/{user_id}")
async def change_member_role(
    user_id: uuid.UUID, body: ChangeRoleRequest, context: OwnerDep, session: SessionDep
) -> MemberOut:
    membership = await member_service.change_role(
        session,
        org_id=context.org_id,
        user_id=user_id,
        role=body.role,
        actor_user_id=context.user.id,
    )
    user = await session.get_one(User, user_id)
    return MemberOut(
        user_id=user.id,
        email=user.email,
        role=Role(membership.role),
        joined_at=membership.created_at,
    )


@router.delete("/current/members/{user_id}", status_code=204)
async def remove_member(user_id: uuid.UUID, context: OwnerDep, session: SessionDep) -> None:
    await member_service.remove_member(
        session, org_id=context.org_id, user_id=user_id, actor_user_id=context.user.id
    )


@router.get("/current/invitations")
async def list_invitations(context: OwnerDep, session: SessionDep) -> list[InvitationOut]:
    invitations = await member_service.list_invitations(session, context.org_id, now=utc_now())
    return [
        InvitationOut(
            id=invitation.id,
            email=invitation.email,
            role=Role(invitation.role),
            expires_at=invitation.expires_at,
            created_at=invitation.created_at,
        )
        for invitation in invitations
    ]


@router.post("/current/invitations", status_code=201)
async def create_invitation(
    body: CreateInvitationRequest,
    background_tasks: BackgroundTasks,
    request: Request,
    context: OwnerDep,
    session: SessionDep,
    settings: SettingsDep,
    email_sender: EmailSenderDep,
) -> InvitationCreated:
    """Invite someone by email address and asynchronously queue their invitation email."""
    outbox_ids: list[uuid.UUID] = []
    invitation, token = await member_service.create_invitation(
        session,
        org_id=context.org_id,
        email=body.email,
        role=body.role,
        actor_user_id=context.user.id,
        now=utc_now(),
        ttl=timedelta(days=settings.invitation_ttl_days),
        frontend_base_url=settings.frontend_base_url,
        outbox_ids_out=outbox_ids,
    )
    if outbox_ids:
        sessions = request.app.state.session_factory
        assert isinstance(sessions, async_sessionmaker)  # noqa: S101
        background_tasks.add_task(
            notifications.dispatch_outbox_email,
            sessions,
            email_sender,
            outbox_ids[0],
            max_attempts=settings.email_outbox_max_attempts,
        )
    return InvitationCreated(
        id=invitation.id,
        email=invitation.email,
        role=Role(invitation.role),
        expires_at=invitation.expires_at,
        created_at=invitation.created_at,
        token=token,
    )


@router.delete("/current/invitations/{invitation_id}", status_code=204)
async def revoke_invitation(
    invitation_id: uuid.UUID, context: OwnerDep, session: SessionDep
) -> None:
    await member_service.revoke_invitation(
        session,
        org_id=context.org_id,
        invitation_id=invitation_id,
        actor_user_id=context.user.id,
        now=utc_now(),
    )
