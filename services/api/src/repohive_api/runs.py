import asyncio
from datetime import UTC, datetime
from math import ceil
from uuid import UUID, uuid4, uuid5

import structlog
from fastapi import HTTPException, Request
from repohive_billing import UsageMeter, check_entitlements
from repohive_contracts import AgentName, RunStatus
from repohive_contracts.workflow import JournalSeq, RunRef
from repohive_db import AgentRun, GithubInstallation, RunStep, Tenant, tenant_has_byok
from sqlalchemy import func, select

from .runtime import scoped


async def queue_run(
    request, s, repo, agent: AgentName, trigger, base_sha, context, delivery=None, task_id=None
):
    tid = s.info["tenant_id"]
    tenant = await s.scalar(select(Tenant).where(Tenant.id == tid).with_for_update(read=True))
    if tenant.suspended:
        raise HTTPException(403, "Tenant suspended")
    installation = await s.scalar(
        scoped(s, GithubInstallation).where(GithubInstallation.id == repo.installation_id)
    )
    if not repo.enabled or installation.suspended_at:
        raise HTTPException(403, "Repository or installation disabled")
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
    run_id = uuid5(tid, f"{delivery.delivery_id}/{agent}") if delivery else uuid4()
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
        delivery_id=delivery.id if delivery else None,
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
            async with asyncio.timeout(10):
                await state.starter.start(run.workflow_id, RunRef(tenant_id, run.id))
        except Exception:
            structlog.get_logger().warning("workflow.dispatch.pending", run_id=str(run_id))
            return False
        step.output = {"started": True}
    return True
