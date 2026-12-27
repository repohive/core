import asyncio
from datetime import UTC, datetime
from math import ceil
from uuid import UUID, uuid4, uuid5

import structlog
from fastapi import HTTPException, Request
from repohive_billing import UsageMeter, check_entitlements
from repohive_billing.repository_quota import (
    RepositoryLimitReached,
    enforce_repository_scheduling,
    lock_repository_scheduling,
)
from repohive_contracts import AgentName, RunStatus
from repohive_contracts.workflow import JournalSeq, RunRef
from repohive_db import AgentRun, GithubInstallation, Repository, RunStep, Tenant, tenant_has_byok
from sqlalchemy import func, select

from .repo_activation import limit_rejection
from .runtime import scoped


async def repository_available(s, repo_id: UUID) -> bool:
    return bool(await s.scalar(
        scoped(s, Repository)
        .join(GithubInstallation, GithubInstallation.id == Repository.installation_id)
        .where(
            Repository.id == repo_id,
            Repository.enabled.is_(True),
            Repository.paused.is_(False),
            GithubInstallation.tenant_id == s.info["tenant_id"],
            GithubInstallation.suspended_at.is_(None),
        )
        .with_only_columns(Repository.id)
    ))


async def _check_repository_capacity(request: Request, s, tenant: Tenant) -> None:
    try:
        await enforce_repository_scheduling(s, tenant, is_self_hosted=request.app.state.settings.self_hosted)
    except RepositoryLimitReached as exc:
        raise limit_rejection(exc) from exc


async def preflight_new_repository_run(request: Request, s) -> None:
    """Avoid external metadata reads for a clearly closed quota; never grants admission."""
    tenant = await s.get(Tenant, s.info["tenant_id"], populate_existing=True)
    if tenant is None or tenant.suspended:
        raise HTTPException(403, "Tenant suspended")
    await _check_repository_capacity(request, s, tenant)


async def queue_run(
    request,
    s,
    repo,
    agent: AgentName,
    trigger,
    base_sha,
    context,
    delivery=None,
    task_id=None,
    *,
    replay: bool = False,
):
    tid = s.info["tenant_id"]
    tenant = await lock_repository_scheduling(s)
    if tenant is None or tenant.suspended:
        raise HTTPException(403, "Tenant suspended")
    if not await repository_available(s, repo.id):
        raise HTTPException(403, "Repository or installation disabled")
    await _check_repository_capacity(request, s, tenant)
    now = datetime.now(UTC)
    meter = UsageMeter(s)
    total = await meter.monthly_summary(now)
    active = await s.scalar(
        select(func.count())
        .select_from(AgentRun)
        .where(
            AgentRun.tenant_id == tid,
            AgentRun.status.in_([RunStatus.RUNNING, RunStatus.WRITING, RunStatus.VERIFYING]),
        )
    )
    try:
        check_entitlements(
            tenant.plan,
            agent,
            private=repo.is_private,
            byok=await tenant_has_byok(s),
            active=active,
            sandbox_seconds=ceil(total.sandbox_seconds),
            is_self_hosted=request.app.state.settings.self_hosted,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    run_id = uuid5(tid, f"{delivery.delivery_id}/{agent}") if (delivery and not replay) else uuid4()
    run = AgentRun(
        id=run_id,
        tenant_id=tid,
        repo_id=repo.id,
        agent=agent,
        trigger=trigger,
        queued_at=now,
        workflow_id=f"repohive/{tid}/{run_id}",
        base_sha=base_sha,
        task_id=task_id,
        delivery_id=delivery.id if (delivery and not replay) else None,
    )
    s.add(run)
    await s.flush()
    s.add(
        RunStep(
            tenant_id=tid, run_id=run.id, seq=JournalSeq.DISPATCH, kind="dispatch", input=context
        )
    )
    return run


async def dispatch(request: Request, run_id: UUID, tenant_id: UUID) -> bool:
    """Start the workflow for a committed run, in the tenant that owns it.

    Returns False when the workflow could not be started; the run stays pending and
    ``dispatch_pending`` retries it later.
    """
    state = request.app.state
    async with state.db.tenant_session(tenant_id) as s:
        # Keep the tenant-before-run lock order also used by quota writers and the worker.
        tenant = await lock_repository_scheduling(s)
        run = await s.scalar(scoped(s, AgentRun).where(AgentRun.id == run_id).with_for_update())
        step = await s.scalar(
            scoped(s, RunStep)
            .where(RunStep.run_id == run_id, RunStep.seq == JournalSeq.DISPATCH)
            .with_for_update()
        )
        if step is None or run is None:
            # Nothing committed for this run in this tenant; never crash the caller.
            structlog.get_logger().warning(
                "workflow.dispatch.missing", run_id=str(run_id), tenant_id=str(tenant_id)
            )
            return False
        if step.output is not None:
            return True
        if run.status == RunStatus.CANCELED:
            step.output = {"canceled": True}
            return True
        try:
            if tenant is None or tenant.suspended or not await repository_available(s, run.repo_id):
                return False
            await enforce_repository_scheduling(s, tenant, is_self_hosted=state.settings.self_hosted)
        except RepositoryLimitReached:
            return False
        try:
            async with asyncio.timeout(10):
                await state.starter.start(run.workflow_id, RunRef(tenant_id, run.id))
        except Exception:
            structlog.get_logger().warning("workflow.dispatch.pending", run_id=str(run_id))
            return False
        step.output = {"started": True}
    return True
