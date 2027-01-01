from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field
from repohive_billing import FeatureKey
from repohive_contracts.core import Contract
from repohive_db import Tenant, TenantMembership, User, UserSession, WorkspaceInvite
from sqlalchemy import delete, desc, select

from .auth import _set_session_cookie
from .control_plane import record_audit_log, require_feature
from .runtime import Session, is_superadmin, scoped, workspace_access
from .security import hash_session_token, issue_session_token

router = APIRouter(
    prefix="/api/v1/team",
    dependencies=[Depends(workspace_access)],
    tags=["team"],
)
public_router = APIRouter(prefix="/api/v1/team", tags=["team"])

TeamRole = Literal["owner", "maintainer", "viewer"]
INVITE_TTL_DAYS = 7


class TeamMemberDTO(Contract):
    user_id: UUID
    email: str
    name: str
    github_login: str | None = None
    avatar_url: str | None = None
    role: str


class WorkspaceInviteDTO(Contract):
    id: UUID
    email: str | None = None
    role: str
    created_by_email: str
    expires_at: datetime
    accepted_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime
    invite_url: str | None = None


class TeamMembersResponseDTO(Contract):
    members: list[TeamMemberDTO]
    invites: list[WorkspaceInviteDTO]


class CreateInviteInput(Contract):
    email: str | None = Field(default=None, max_length=254)
    role: TeamRole = "maintainer"


class UpdateMemberRoleInput(Contract):
    role: TeamRole


class AcceptInviteResponseDTO(Contract):
    status: str
    tenant_id: UUID
    tenant_slug: str
    role: str


async def _require_owner(request: Request, s: Session) -> tuple[UUID, str]:
    uid = getattr(request.state, "user_id", None)
    if uid is None:
        raise HTTPException(403, "Workspace owner session required")
    user = await s.get(User, uid)
    if user is None:
        raise HTTPException(403, "User not found")
    if is_superadmin(user, request.app.state.settings):
        return user.id, user.email
    membership = await s.scalar(
        scoped(s, TenantMembership).where(TenantMembership.user_id == uid)
    )
    if membership is None or membership.role != "owner":
        raise HTTPException(403, "Only workspace owners can manage team members and invites")
    return user.id, user.email


def _normalize_dt(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


@router.get(
    "/members",
    response_model=TeamMembersResponseDTO,
    dependencies=[require_feature(FeatureKey.GOV_RBAC_ROLES)],
)
async def list_team_members(s: Session):
    rows = (
        await s.execute(
            select(TenantMembership, User)
            .join(User, User.id == TenantMembership.user_id)
            .where(TenantMembership.tenant_id == s.info["tenant_id"])
            .order_by(User.created_at)
        )
    ).all()
    members = [
        TeamMemberDTO(
            user_id=user.id,
            email=user.email,
            name=user.name,
            github_login=user.github_login,
            avatar_url=user.avatar_url,
            role=membership.role,
        )
        for membership, user in rows
    ]

    now = datetime.now(UTC)
    invite_rows = (
        await s.scalars(
            scoped(s, WorkspaceInvite)
            .where(
                WorkspaceInvite.accepted_at.is_(None),
                WorkspaceInvite.revoked_at.is_(None),
            )
            .order_by(desc(WorkspaceInvite.created_at))
        )
    ).all()
    pending_invites = [
        WorkspaceInviteDTO(
            id=inv.id,
            email=inv.email,
            role=inv.role,
            created_by_email=inv.created_by_email,
            expires_at=inv.expires_at,
            accepted_at=inv.accepted_at,
            revoked_at=inv.revoked_at,
            created_at=inv.created_at,
        )
        for inv in invite_rows
        if _normalize_dt(inv.expires_at) > now
    ]
    return TeamMembersResponseDTO(members=members, invites=pending_invites)


@router.post(
    "/invites",
    response_model=WorkspaceInviteDTO,
    status_code=201,
    dependencies=[require_feature(FeatureKey.GOV_RBAC_ROLES)],
)
async def create_team_invite(data: CreateInviteInput, request: Request, s: Session):
    uid, email = await _require_owner(request, s)
    invite_email = data.email.strip().lower() if data.email and data.email.strip() else None
    if invite_email is not None and "@" not in invite_email:
        raise HTTPException(422, "Enter a valid email address")

    raw_token = f"inv_{s.info['tenant_id'].hex}_{secrets.token_urlsafe(24)}"
    token_hash = hash_session_token(raw_token)
    expires_at = datetime.now(UTC) + timedelta(days=INVITE_TTL_DAYS)
    invite = WorkspaceInvite(
        tenant_id=s.info["tenant_id"],
        email=invite_email,
        role=data.role,
        token_hash=token_hash,
        created_by_user_id=uid,
        created_by_email=email,
        expires_at=expires_at,
    )
    s.add(invite)
    await s.flush()
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="team.invite_created",
        resource_type="workspace_invite",
        resource_id=str(invite.id),
        summary=f"Created {data.role} invite" + (f" for {invite_email}" if invite_email else ""),
        metadata={"email": invite_email, "role": data.role},
    )
    await s.flush()

    base = request.app.state.settings.dashboard_url.rstrip("/")
    return WorkspaceInviteDTO(
        id=invite.id,
        email=invite.email,
        role=invite.role,
        created_by_email=invite.created_by_email,
        expires_at=invite.expires_at,
        accepted_at=invite.accepted_at,
        revoked_at=invite.revoked_at,
        created_at=invite.created_at,
        invite_url=f"{base}/invite/{raw_token}",
    )


@router.delete(
    "/invites/{invite_id}",
    status_code=204,
    dependencies=[require_feature(FeatureKey.GOV_RBAC_ROLES)],
)
async def revoke_team_invite(invite_id: UUID, request: Request, s: Session):
    uid, email = await _require_owner(request, s)
    invite = await s.scalar(
        scoped(s, WorkspaceInvite).where(WorkspaceInvite.id == invite_id)
    )
    if invite is None:
        raise HTTPException(404, "Invite not found")
    if invite.accepted_at is not None:
        raise HTTPException(409, "Invite has already been accepted")
    if invite.revoked_at is None:
        invite.revoked_at = datetime.now(UTC)
        await record_audit_log(
            s,
            actor_user_id=uid,
            actor_email=email,
            action="team.invite_revoked",
            resource_type="workspace_invite",
            resource_id=str(invite.id),
            summary=f"Revoked invite {invite.id}",
            metadata={"email": invite.email, "role": invite.role},
        )
        await s.flush()
    return Response(status_code=204)


@router.post("/invites/{token}/accept", response_model=AcceptInviteResponseDTO)
async def accept_team_invite(token: str, request: Request, response: Response):
    uid = getattr(request.state, "user_id", None)
    if uid is None:
        raise HTTPException(401, "Sign in to accept a workspace invite")

    db = request.app.state.db
    settings = request.app.state.settings
    cleaned_token = token.strip()
    token_hash = hash_session_token(cleaned_token)
    now = datetime.now(UTC)

    parsed_tid: UUID | None = None
    if cleaned_token.startswith("inv_"):
        parts = cleaned_token.split("_", 2)
        if len(parts) == 3:
            try:
                parsed_tid = UUID(hex=parts[1])
            except ValueError:
                parsed_tid = None

    async with db.raw_session() as raw:
        user = await raw.get(User, uid)
        if user is None:
            raise HTTPException(401, "User not found")
        user_email_val = user.email

    invite_ctx = db.tenant_session(parsed_tid) if parsed_tid else db.raw_session()
    async with invite_ctx as raw:
        invite = await raw.scalar(
            select(WorkspaceInvite).where(WorkspaceInvite.token_hash == token_hash)
        )
        if invite is None:
            raise HTTPException(404, "Invite link is invalid")
        if invite.revoked_at is not None:
            raise HTTPException(410, "Invite has been revoked")
        if invite.accepted_at is not None:
            raise HTTPException(409, "Invite has already been accepted")
        if _normalize_dt(invite.expires_at) <= now:
            raise HTTPException(410, "Invite has expired")
        if invite.email and invite.email.lower() != user_email_val.lower():
            raise HTTPException(
                403,
                f"This invite is restricted to {invite.email}",
            )
        target_tid = invite.tenant_id
        invite_role = invite.role
        invite_id = invite.id
        user_email = user_email_val

    new_token, new_token_hash, expires_at = issue_session_token(target_tid)
    async with db.tenant_session(target_tid) as ts:
        tenant = await ts.get(Tenant, target_tid)
        if tenant is None:
            raise HTTPException(404, "Target workspace no longer exists")
        target_invite = await ts.get(WorkspaceInvite, invite_id)
        if target_invite is None or target_invite.accepted_at is not None:
            raise HTTPException(409, "Invite has already been accepted")
        existing = await ts.scalar(
            scoped(ts, TenantMembership).where(TenantMembership.user_id == uid)
        )
        if existing is None:
            ts.add(TenantMembership(tenant_id=target_tid, user_id=uid, role=invite_role))
        else:
            existing.role = invite_role
        target_invite.accepted_at = now
        target_invite.accepted_by_user_id = uid

        user_row = await ts.get(User, uid)
        if user_row is not None:
            user_row.default_tenant_id = target_tid

        ts.add(
            UserSession(
                tenant_id=target_tid,
                user_id=uid,
                token_hash=new_token_hash,
                expires_at=expires_at,
            )
        )
        await record_audit_log(
            ts,
            actor_user_id=uid,
            actor_email=user_email,
            action="team.invite_accepted",
            resource_type="workspace_invite",
            resource_id=str(invite_id),
            summary=f"{user_email} joined workspace as {invite_role}",
            metadata={"role": invite_role},
        )
        await ts.flush()
        tenant_slug = tenant.slug

    _set_session_cookie(response, new_token, settings)
    return AcceptInviteResponseDTO(
        status="accepted",
        tenant_id=target_tid,
        tenant_slug=tenant_slug,
        role=invite_role,
    )


@router.patch(
    "/members/{user_id}",
    response_model=TeamMemberDTO,
    dependencies=[require_feature(FeatureKey.GOV_RBAC_ROLES)],
)
async def update_team_member_role(
    user_id: UUID,
    data: UpdateMemberRoleInput,
    request: Request,
    s: Session,
):
    actor_uid, actor_email = await _require_owner(request, s)
    membership = await s.scalar(
        scoped(s, TenantMembership).where(TenantMembership.user_id == user_id)
    )
    if membership is None:
        raise HTTPException(404, "Workspace member not found")

    if membership.role == "owner" and data.role != "owner":
        owners = (
            await s.scalars(
                scoped(s, TenantMembership).where(TenantMembership.role == "owner")
            )
        ).all()
        if len(owners) <= 1:
            raise HTTPException(409, "Cannot demote the last workspace owner")

    prev_role = membership.role
    membership.role = data.role
    user = await s.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")

    await record_audit_log(
        s,
        actor_user_id=actor_uid,
        actor_email=actor_email,
        action="team.member_role_updated",
        resource_type="tenant_membership",
        resource_id=str(user_id),
        summary=f"Changed {user.email} role from {prev_role} to {data.role}",
        metadata={"target_email": user.email, "from_role": prev_role, "to_role": data.role},
    )
    await s.flush()
    return TeamMemberDTO(
        user_id=user.id,
        email=user.email,
        name=user.name,
        github_login=user.github_login,
        avatar_url=user.avatar_url,
        role=membership.role,
    )


@router.delete(
    "/members/{user_id}",
    status_code=204,
    dependencies=[require_feature(FeatureKey.GOV_RBAC_ROLES)],
)
async def remove_team_member(user_id: UUID, request: Request, s: Session):
    actor_uid, actor_email = await _require_owner(request, s)
    membership = await s.scalar(
        scoped(s, TenantMembership).where(TenantMembership.user_id == user_id)
    )
    if membership is None:
        raise HTTPException(404, "Workspace member not found")

    if membership.role == "owner":
        owners = (
            await s.scalars(
                scoped(s, TenantMembership).where(TenantMembership.role == "owner")
            )
        ).all()
        if len(owners) <= 1:
            raise HTTPException(409, "Cannot remove the last workspace owner")

    user = await s.get(User, user_id)
    target_email = user.email if user else str(user_id)
    tid = s.info["tenant_id"]
    await s.execute(
        delete(UserSession).where(
            UserSession.tenant_id == tid,
            UserSession.user_id == user_id,
        )
    )
    if user is not None and user.default_tenant_id == tid:
        user.default_tenant_id = None
    await s.delete(membership)
    await record_audit_log(
        s,
        actor_user_id=actor_uid,
        actor_email=actor_email,
        action="team.member_removed",
        resource_type="tenant_membership",
        resource_id=str(user_id),
        summary=f"Removed {target_email} from workspace",
        metadata={"target_email": target_email},
    )
    await s.flush()
    return Response(status_code=204)


class InvitePreviewDTO(Contract):
    valid: bool = True
    workspace_name: str
    email: str | None = None
    role: str
    expires_at: datetime


@public_router.get("/invites/{token}", response_model=InvitePreviewDTO)
async def preview_team_invite(token: str, request: Request):
    request.app.state.rate_limiter.check(
        request,
        scope="team:invite-preview",
        limit=request.app.state.settings.rate_limit_auth_per_minute,
    )
    db = request.app.state.db
    cleaned_token = token.strip()
    token_hash = hash_session_token(cleaned_token)
    now = datetime.now(UTC)

    parsed_tid: UUID | None = None
    if cleaned_token.startswith("inv_"):
        parts = cleaned_token.split("_", 2)
        if len(parts) == 3:
            try:
                parsed_tid = UUID(hex=parts[1])
            except ValueError:
                parsed_tid = None

    invite_ctx = db.tenant_session(parsed_tid) if parsed_tid else db.raw_session()
    async with invite_ctx as raw:
        invite = await raw.scalar(
            select(WorkspaceInvite).where(WorkspaceInvite.token_hash == token_hash)
        )
        if invite is None:
            raise HTTPException(404, "Invite link is invalid")
        if invite.revoked_at is not None:
            raise HTTPException(410, "Invite has been revoked")
        if invite.accepted_at is not None:
            raise HTTPException(410, "Invite has already been used")
        if _normalize_dt(invite.expires_at) <= now:
            raise HTTPException(410, "Invite link has expired")
        tenant = await raw.get(Tenant, invite.tenant_id)
        ws_name = tenant.slug if tenant else "Workspace"
        return InvitePreviewDTO(
            valid=True,
            workspace_name=ws_name,
            email=invite.email,
            role=invite.role,
            expires_at=invite.expires_at,
        )
