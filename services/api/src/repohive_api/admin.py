"""Instance administration. Global tables are unscoped, workspace data always uses tenant RLS."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AfterValidator, Field
from repohive_billing import UsageMeter
from repohive_contracts import AgentName, Mode, Plan, RunStatus
from repohive_contracts.core import Contract
from repohive_contracts.workflow import JournalSeq
from repohive_db import (
    AdminAuditLog,
    AgentRun,
    ContactSubmission,
    Repository,
    RunStep,
    Tenant,
    TenantMembership,
    User,
    WebhookDelivery,
)
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from temporalio.service import RPCError, RPCStatusCode

from .repo_activation import (
    check_activation,
    locked_repository,
    locked_repository_grant,
    locked_workspace,
)
from .runtime import require_superadmin, scoped, tenant_ids

router = APIRouter(
    prefix="/api/v1/admin", dependencies=[Depends(require_superadmin)], tags=["admin"]
)
ACTIVE = (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.VERIFYING, RunStatus.WRITING)
type ContactStatus = Literal["new", "in_progress", "resolved", "spam"]
Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def utc(value: datetime | None) -> datetime | None:
    # SQLite returns naive UTC timestamps.
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


Timestamp = Annotated[datetime, AfterValidator(utc)]


class Page[T](Contract):
    items: list[T]
    total: int


class Contact(Contract):
    id: UUID
    name: str
    email: str
    company: str | None
    topic: str
    message: str
    status: ContactStatus
    admin_notes: str | None
    created_at: Timestamp
    updated_at: Timestamp | None


class AuditEntry(Contract):
    id: UUID
    actor_user_id: UUID | None
    actor_login: str
    action: str
    target_type: str
    target_id: str | None
    details_json: dict[str, Any]
    created_at: Timestamp


class Member(Contract):
    id: UUID
    email: str
    name: str
    github_login: str | None
    role: str


class Repo(Contract):
    id: UUID
    full_name: str
    is_private: bool
    enabled: bool
    paused: bool


class Run(Contract):
    id: UUID
    tenant_id: UUID
    tenant_slug: str
    repo_full_name: str
    agent: str
    trigger: str
    status: RunStatus
    created_at: Timestamp | None
    queued_at: Timestamp | None
    started_at: Timestamp | None
    finished_at: Timestamp | None
    duration_seconds: float | None
    summary: str | None


class TenantSummary(Contract):
    id: UUID
    slug: str
    mode: Mode
    plan: Plan
    suspended: bool
    suspended_at: Timestamp | None
    suspended_reason: str | None
    created_at: Timestamp
    users: list[Member]
    repo_count: int
    enabled_repo_count: int
    runs_count: int
    runs_30d: int
    sandbox_minutes_month: float
    stripe_customer_id: bool


class TenantUsage(Contract):
    sandbox_minutes_month: float
    runs: int


class TenantDetail(TenantSummary):
    repos: list[Repo]
    recent_runs: list[Run]
    usage: TenantUsage


class Overview(Contract):
    total_tenants: int = 0
    active_tenants: int = 0
    suspended_tenants: int = 0
    total_users: int = 0
    total_repos: int = 0
    enabled_repos: int = 0
    runs_24h: dict[RunStatus, int] = Field(default_factory=dict)
    runs_30d: dict[RunStatus, int] = Field(default_factory=dict)
    active_runs: int = 0
    sandbox_minutes_month: float = 0
    contacts: dict[str, int]
    health: dict[str, str]
    self_hosted: bool


class TenantPatch(Contract):
    plan: Plan | None = None
    suspended: bool | None = None
    suspended_reason: str | None = None


class RepoPatch(Contract):
    enabled: bool


class ContactPatch(Contract):
    status: ContactStatus | None = None
    admin_notes: str | None = None


def audit(s, request, action, target_type, target_id, details):
    actor = request.state.admin_user
    s.add(
        AdminAuditLog(
            actor_user_id=actor.id,
            actor_login=actor.github_login or actor.email,
            action=action,
            target_type=target_type,
            target_id=str(target_id),
            details_json=details,
            created_at=datetime.now(UTC),
        )
    )


async def all_tenants(request):
    state = request.app.state
    return await tenant_ids(state.db, state.settings.default_tenant_id)


# Older webhook runs carry a delivery timestamp. For older manual runs, the first
# recorded lifecycle timestamp is the closest available indication of creation.
queue_time = func.coalesce(AgentRun.queued_at, WebhookDelivery.received_at)
creation_time = func.coalesce(queue_time, AgentRun.started_at, AgentRun.finished_at)


def run_query(s, *columns):
    return (
        select(*columns)
        .select_from(AgentRun)
        .outerjoin(WebhookDelivery, WebhookDelivery.id == AgentRun.delivery_id)
        .where(AgentRun.tenant_id == s.info["tenant_id"])
    )


async def run_counts(s, now):
    count = func.count()
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (
        await s.execute(
            run_query(
                s,
                AgentRun.status,
                count.label("total"),
                count.filter(creation_time >= now - timedelta(days=1)).label("day"),
                count.filter(creation_time >= now - timedelta(days=30)).label("recent"),
                count.filter(creation_time >= month).label("month"),
            ).group_by(AgentRun.status)
        )
    ).all()


async def repo_counts(s):
    return (
        await s.execute(
            select(func.count(), func.count().filter(Repository.enabled))
            .select_from(Repository)
            .where(Repository.tenant_id == s.info["tenant_id"])
        )
    ).one()


async def sandbox_minutes(s, now):
    return float((await UsageMeter(s).monthly_summary(now)).sandbox_seconds / 60)


async def members(s):
    rows = await s.execute(
        select(User.id, User.email, User.name, User.github_login, TenantMembership.role)
        .join(TenantMembership, TenantMembership.user_id == User.id)
        .where(TenantMembership.tenant_id == s.info["tenant_id"])
        .order_by(User.email)
    )
    return [Member.model_validate(row) for row in rows]


async def tenant_summary(s, tenant, users, counts, now):
    repos, enabled = await repo_counts(s)
    return TenantSummary(
        id=tenant.id,
        slug=tenant.slug,
        mode=tenant.mode,
        plan=tenant.plan,
        suspended=tenant.suspended,
        suspended_at=tenant.suspended_at,
        suspended_reason=tenant.suspended_reason,
        created_at=tenant.created_at,
        users=users,
        repo_count=repos,
        enabled_repo_count=enabled,
        runs_count=sum(row.total for row in counts),
        runs_30d=sum(row.recent for row in counts),
        sandbox_minutes_month=await sandbox_minutes(s, now),
        stripe_customer_id=bool(tenant.stripe_customer_id),
    )


async def run_items(s, tenant, now, limit, *filters):
    # Reports may contain entire patches. Only fetch the excerpt displayed in the admin UI.
    excerpt = func.coalesce(
        AgentRun.report["summary"].as_string(), AgentRun.report["error"].as_string()
    )
    query = (
        run_query(
            s,
            AgentRun.id,
            AgentRun.tenant_id,
            Repository.full_name.label("repo_full_name"),
            AgentRun.agent,
            AgentRun.trigger,
            AgentRun.status,
            AgentRun.started_at,
            AgentRun.finished_at,
            queue_time.label("queued_at"),
            creation_time.label("created_at"),
            func.substr(excerpt, 1, 300).label("summary"),
        )
        .join(Repository, Repository.id == AgentRun.repo_id)
        .where(*filters)
    )
    rows = await s.execute(
        query.order_by(creation_time.desc().nulls_last(), AgentRun.id.desc()).limit(limit)
    )
    items = []
    for row in rows.mappings():
        start, finish = utc(row["started_at"]), utc(row["finished_at"])
        duration = ((finish or now) - start).total_seconds() if start else None
        items.append(Run(**row, tenant_slug=tenant.slug, duration_seconds=duration))
    return items


async def detail(s, tenant):
    now = datetime.now(UTC)
    counts = await run_counts(s, now)
    summary = await tenant_summary(s, tenant, await members(s), counts, now)
    repos = await s.scalars(scoped(s, Repository).order_by(Repository.full_name))
    return TenantDetail(
        **summary.model_dump(),
        repos=list(repos),
        recent_runs=await run_items(s, tenant, now, 20),
        usage=TenantUsage(
            sandbox_minutes_month=summary.sandbox_minutes_month,
            runs=sum(row.month for row in counts),
        ),
    )


async def temporal_health(state):
    if state.temporal is None:
        return "unavailable" if state.settings.temporal_host else "disabled"
    try:
        async with asyncio.timeout(2):
            ok = await state.temporal.service_client.check_health(timeout=timedelta(seconds=2))
        return "ok" if ok else "unavailable"
    except Exception:
        return "unavailable"


@router.get("/overview")
async def overview(request: Request) -> Overview:
    now = datetime.now(UTC)
    state = request.app.state
    health = {"temporal": await temporal_health(state), "database": "ok"}
    try:
        async with state.db.raw_session() as s:
            users = await s.scalar(select(func.count()).select_from(User))
            contact_counts = dict(
                (
                    await s.execute(
                        select(ContactSubmission.status, func.count()).group_by(
                            ContactSubmission.status
                        )
                    )
                ).all()
            )
        contacts = {
            key: contact_counts.get(key, 0) for key in ("new", "in_progress", "resolved", "spam")
        }
        contacts["open"] = contacts["new"] + contacts["in_progress"]
        result = Overview(
            contacts=contacts,
            health=health,
            self_hosted=state.settings.self_hosted,
            total_users=users,
        )
        for tid in await all_tenants(request):
            async with state.db.tenant_session(tid) as s:
                tenant = await s.get(Tenant, tid)
                if tenant is None:
                    continue
                result.total_tenants += 1
                result.suspended_tenants += int(tenant.suspended)
                repos, enabled = await repo_counts(s)
                result.total_repos += repos
                result.enabled_repos += enabled
                result.sandbox_minutes_month += await sandbox_minutes(s, now)
                for row in await run_counts(s, now):
                    if row.day:
                        result.runs_24h[row.status] = result.runs_24h.get(row.status, 0) + row.day
                    if row.recent:
                        result.runs_30d[row.status] = (
                            result.runs_30d.get(row.status, 0) + row.recent
                        )
                    if row.status in ACTIVE:
                        result.active_runs += row.total
        result.active_tenants = result.total_tenants - result.suspended_tenants
        return result
    except SQLAlchemyError as exc:
        raise HTTPException(503, {"health": {**health, "database": "error"}}) from exc


@router.get("/tenants")
async def list_tenants(
    request: Request,
    q: str = "",
    plan: Plan | None = None,
    status: Literal["active", "suspended"] | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[TenantSummary]:
    now = datetime.now(UTC)
    query = q.strip().lower()
    matches = []
    db = request.app.state.db
    for tid in await all_tenants(request):
        async with db.tenant_session(tid) as s:
            tenant = await s.get(Tenant, tid)
            if not tenant or (plan and tenant.plan != plan):
                continue
            if status and tenant.suspended != (status == "suspended"):
                continue
            if query and query not in tenant.slug.lower() and query not in str(tid):
                member_match = (
                    select(User.id)
                    .join(TenantMembership)
                    .where(
                        TenantMembership.tenant_id == tid,
                        or_(
                            *(
                                col.icontains(query, autoescape=True)
                                for col in (User.name, User.email, User.github_login)
                            )
                        ),
                    )
                    .limit(1)
                )
                if await s.scalar(member_match) is None:
                    continue
            matches.append(tenant)
    matches.sort(key=lambda tenant: (tenant.created_at, tenant.id), reverse=True)
    items = []
    for tenant in matches[offset : offset + limit]:
        async with db.tenant_session(tenant.id) as s:
            items.append(
                await tenant_summary(s, tenant, await members(s), await run_counts(s, now), now)
            )
    return Page(items=items, total=len(matches))


@router.get("/tenants/{tenant_id}")
async def get_tenant(request: Request, tenant_id: UUID) -> TenantDetail:
    async with request.app.state.db.tenant_session(tenant_id) as s:
        tenant = await s.get(Tenant, tenant_id)
        if tenant is None:
            raise HTTPException(404, "Tenant not found")
        return await detail(s, tenant)


async def cancel_run(s, request, run, *, suspending=False):
    """Caller holds the run lock, also used by dispatch before starting a workflow."""
    if run.status not in ACTIVE:
        raise HTTPException(409, "Run is no longer active")
    details = {"previous_status": run.status, "tenant_id": str(run.tenant_id)}
    client = request.app.state.temporal
    if client is not None:
        try:
            async with asyncio.timeout(5):
                await client.get_workflow_handle(run.workflow_id).cancel(
                    rpc_timeout=timedelta(seconds=5)
                )
        except Exception as exc:
            if isinstance(exc, RPCError) and exc.status == RPCStatusCode.NOT_FOUND:
                pass  # A queued run may never have reached Temporal.
            elif suspending:
                structlog.get_logger().warning("admin.cancel.unavailable", run_id=str(run.id))
                details["temporal"] = "unavailable"
            else:
                raise HTTPException(503, "Temporal cancellation unavailable") from exc
    run.status, run.finished_at = RunStatus.CANCELED, datetime.now(UTC)
    step = await s.scalar(
        scoped(s, RunStep).where(RunStep.run_id == run.id, RunStep.seq == JournalSeq.DISPATCH)
    )
    if step:
        step.output = {**(step.output or {}), "canceled": True}
    audit(s, request, "run.cancel", "run", run.id, details)


@router.patch("/tenants/{tenant_id}")
async def update_tenant(request: Request, tenant_id: UUID, data: TenantPatch) -> TenantDetail:
    async with request.app.state.db.tenant_session(tenant_id) as s:
        tenant = await s.get(Tenant, tenant_id, with_for_update={"key_share": True})
        if tenant is None:
            raise HTTPException(404, "Tenant not found")
        reason_set = "suspended_reason" in data.model_fields_set
        if data.plan is None and data.suspended is None and not reason_set:
            raise HTTPException(422, "Specify a tenant change")
        if reason_set and data.suspended is None and not tenant.suspended:
            raise HTTPException(422, "A suspension reason requires a suspended workspace")
        if data.plan is not None:
            audit(
                s,
                request,
                "tenant.plan_override",
                "tenant",
                tenant_id,
                {"previous_plan": tenant.plan, "plan": data.plan},
            )
            tenant.plan = data.plan
        if data.suspended is False:
            tenant.suspended_at = tenant.suspended_reason = None
            audit(s, request, "tenant.unsuspend", "tenant", tenant_id, {"suspended": False})
        elif data.suspended or reason_set:
            tenant.suspended_at = tenant.suspended_at or datetime.now(UTC)
            if reason_set:
                tenant.suspended_reason = data.suspended_reason
            audit(
                s,
                request,
                "tenant.suspend",
                "tenant",
                tenant_id,
                {"suspended_reason": tenant.suspended_reason},
            )
            active = await s.scalars(
                scoped(s, AgentRun)
                .where(AgentRun.status.in_(ACTIVE))
                .order_by(AgentRun.id)
                .with_for_update()
            )
            for run in active:
                await cancel_run(s, request, run, suspending=True)
        return await detail(s, tenant)


@router.patch("/repos/{repo_id}")
async def update_repo(request: Request, repo_id: UUID, data: RepoPatch) -> Repo:
    for tid in await all_tenants(request):
        async with request.app.state.db.tenant_session(tid) as s:
            repo_id_in_scope = await s.scalar(
                scoped(s, Repository).where(Repository.id == repo_id).with_only_columns(Repository.id)
            )
            if repo_id_in_scope is not None:
                tenant = await locked_workspace(s)
                if data.enabled:
                    repo, installation = await locked_repository_grant(s, repo_id)
                    await check_activation(request, s, tenant, repo, installation)
                else:
                    repo = await locked_repository(s, repo_id)
                audit(
                    s,
                    request,
                    "repo.enable" if data.enabled else "repo.disable",
                    "repo",
                    repo.id,
                    {
                        "tenant_id": str(tid),
                        "previous_enabled": repo.enabled,
                        "enabled": data.enabled,
                    },
                )
                repo.enabled = data.enabled
                return Repo.model_validate(repo)
    raise HTTPException(404, "Repository not found")


async def global_page(s, stmt, model, limit, offset):
    total = await s.scalar(select(func.count()).select_from(stmt.subquery()))
    items = await s.scalars(
        stmt.order_by(model.created_at.desc(), model.id.desc()).offset(offset).limit(limit)
    )
    return Page(items=list(items), total=total)


@router.get("/contacts")
async def contacts(
    request: Request,
    status: ContactStatus | None = None,
    q: str = "",
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[Contact]:
    stmt = select(ContactSubmission)
    if status:
        stmt = stmt.where(ContactSubmission.status == status)
    if q.strip():
        fields = (
            ContactSubmission.name,
            ContactSubmission.email,
            ContactSubmission.company,
            ContactSubmission.topic,
            ContactSubmission.message,
            ContactSubmission.admin_notes,
        )
        stmt = stmt.where(or_(*(col.icontains(q.strip(), autoescape=True) for col in fields)))
    async with request.app.state.db.raw_session() as s:
        return await global_page(s, stmt, ContactSubmission, limit, offset)


@router.patch("/contacts/{contact_id}")
async def update_contact(request: Request, contact_id: UUID, data: ContactPatch) -> Contact:
    changes = data.model_dump(exclude_unset=True)
    if not changes or ("status" in changes and data.status is None):
        raise HTTPException(422, "Specify a contact status or notes")
    async with request.app.state.db.raw_session() as s:
        contact = await s.get(ContactSubmission, contact_id, with_for_update=True)
        if contact is None:
            raise HTTPException(404, "Contact not found")
        for key, value in changes.items():
            setattr(contact, key, value)
        contact.updated_at = datetime.now(UTC)
        audit(s, request, "contact.update", "contact", contact_id, changes)
        return Contact.model_validate(contact)


@router.get("/runs")
async def list_runs(
    request: Request,
    tenant_id: UUID | None = None,
    status: RunStatus | None = None,
    agent: AgentName | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[Run]:
    filters = []
    if agent:
        filters.append(AgentRun.agent == agent)
    if status:
        filters.append(AgentRun.status == status)
    now = datetime.now(UTC)
    items = []
    total = 0
    for tid in [tenant_id] if tenant_id else await all_tenants(request):
        async with request.app.state.db.tenant_session(tid) as s:
            tenant = await s.get(Tenant, tid)
            if tenant:
                total += await s.scalar(
                    scoped(s, AgentRun).where(*filters).with_only_columns(func.count())
                )
                items.extend(await run_items(s, tenant, now, offset + limit, *filters))
    oldest = datetime.min.replace(tzinfo=UTC)
    items.sort(key=lambda item: (item.created_at or oldest, item.id), reverse=True)
    return Page(items=items[offset : offset + limit], total=total)


@router.post("/runs/{run_id}/cancel")
async def cancel(request: Request, run_id: UUID) -> Run:
    for tid in await all_tenants(request):
        async with request.app.state.db.tenant_session(tid) as s:
            run = await s.scalar(scoped(s, AgentRun).where(AgentRun.id == run_id).with_for_update())
            if run:
                await cancel_run(s, request, run)
                return (
                    await run_items(
                        s, await s.get(Tenant, tid), datetime.now(UTC), 1, AgentRun.id == run_id
                    )
                )[0]
    raise HTTPException(404, "Run not found")


@router.get("/audit-logs")
async def audit_logs(
    request: Request,
    action: str | None = None,
    actor: str | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
) -> Page[AuditEntry]:
    stmt = select(AdminAuditLog)
    if action:
        stmt = stmt.where(AdminAuditLog.action == action)
    if actor:
        stmt = stmt.where(AdminAuditLog.actor_login.icontains(actor.strip(), autoescape=True))
    async with request.app.state.db.raw_session() as s:
        return await global_page(s, stmt, AdminAuditLog, limit, offset)
