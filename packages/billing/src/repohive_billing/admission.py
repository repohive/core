from __future__ import annotations

from datetime import UTC, datetime
from math import ceil
from uuid import UUID

from pydantic import TypeAdapter
from repohive_contracts.core import AgentName, RunStatus
from repohive_db.models import AgentRun, Repository
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .plans import check_entitlements, self_hosted
from .repository_quota import enforce_repository_scheduling, lock_repository_mutation
from .usage import UsageMeter


async def admit_run(
    session: AsyncSession,
    run_id: UUID,
    *,
    byok: bool,
    is_self_hosted: bool | None = None,
    requested_seconds: int = 1,
) -> AgentRun:
    """Claim a queued run in the caller's tenant transaction; retrying the claim is idempotent."""
    tenant_id: UUID = session.info["tenant_id"]
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": int.from_bytes(tenant_id.bytes[:8], signed=True)},
        )
    tenant = await lock_repository_mutation(session)
    if tenant is None or tenant.suspended:
        raise PermissionError("Tenant suspended")
    run = (
        await session.scalars(
            select(AgentRun)
            .where(AgentRun.id == run_id, AgentRun.tenant_id == tenant_id)
            .with_for_update()
        )
    ).one()
    if run.status == RunStatus.RUNNING:
        return run
    if run.status != RunStatus.QUEUED:
        raise ValueError("Only queued runs can claim a slot")
    await enforce_repository_scheduling(
        session, tenant, is_self_hosted=self_hosted() if is_self_hosted is None else is_self_hosted
    )
    repo = (
        await session.scalars(
            select(Repository).where(
                Repository.id == run.repo_id, Repository.tenant_id == tenant_id
            )
        )
    ).one()
    if not repo.enabled:
        raise PermissionError("Repository disabled")
    if repo.paused:
        raise PermissionError("Repository automation is paused")
    active = (
        select(func.count())
        .select_from(AgentRun)
        .where(
            AgentRun.tenant_id == tenant_id,
            AgentRun.status.in_([RunStatus.RUNNING, RunStatus.VERIFYING, RunStatus.WRITING]),
        )
    )
    if run.agent == "rebase" and await session.scalar(
        active.where(AgentRun.repo_id == run.repo_id, AgentRun.agent == "rebase")
    ):
        raise PermissionError("Another rebase is active for this repository")
    meter, now = UsageMeter(session), datetime.now(UTC)
    total = await meter.monthly_summary(now)
    check_entitlements(
        tenant.plan,
        TypeAdapter(AgentName).validate_python(run.agent),
        private=repo.is_private,
        is_self_hosted=is_self_hosted,
        byok=byok,
        active=(await session.execute(active)).scalar_one(),
        sandbox_seconds=ceil(total.sandbox_seconds),
        requested_seconds=requested_seconds,
    )
    run.status, run.started_at = RunStatus.RUNNING, now
    await session.flush()
    return run
