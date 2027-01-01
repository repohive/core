from __future__ import annotations

import asyncio
import csv
import io
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field
from repohive_billing import (
    PLAN_LIMITS,
    FeatureKey,
    UsageMeter,
    resolve_all_entitlements,
)
from repohive_billing.repository_quota import enabled_repository_count
from repohive_contracts import (
    AgentEntitlementDTO,
    AgentName,
    ApprovalItemDTO,
    AuditLogDTO,
    EntitlementsResponseDTO,
    KillSwitchStateDTO,
    LogEntryDTO,
    Plan,
    PolicySnapshotDTO,
    RepoPolicy,
    RepositoryDTO,
    ResolvedFeatureDTO,
    RunStatus,
    WebhookDeliveryDTO,
    WriteActionReceiptDTO,
)
from repohive_contracts.core import Contract
from repohive_contracts.workflow import JournalSeq
from repohive_db import (
    AgentRun,
    AuditLog,
    GithubInstallation,
    PolicySnapshot,
    RepoConfig,
    Repository,
    RunStep,
    Tenant,
    TenantBetaEnrollment,
    User,
    WebhookDelivery,
    WorkspaceSettings,
    WriteActionReceipt,
)
from repohive_db.alerts import send_incident_alert
from sqlalchemy import desc, func, select

from .mobile_push import send_tenant_push
from .repo_activation import locked_repository, locked_workspace, require_repo_manager
from .runs import dispatch
from .runtime import (
    Session,
    WorkflowNotRunning,
    WorkflowUnavailable,
    lookup,
    require_maintainer,
    require_owner,
    scoped,
    workspace_access,
)
from .webhooks import replay_stored_webhook

router = APIRouter(
    prefix="/api/v1", dependencies=[Depends(workspace_access)], tags=["control-plane"]
)


async def _actor_info(request: Request, s: Session) -> tuple[UUID | None, str]:
    uid = getattr(request.state, "user_id", None)
    if uid is not None:
        user = await s.get(User, uid)
        if user is not None:
            return user.id, user.email
    return None, "system@repohive.local"


async def record_audit_log(
    s: Session,
    *,
    actor_user_id: UUID | None,
    actor_email: str,
    action: str,
    resource_type: str,
    resource_id: str | None,
    summary: str,
    metadata: dict[str, Any] | None = None,
) -> AuditLog:
    row = AuditLog(
        tenant_id=s.info["tenant_id"],
        actor_user_id=actor_user_id,
        actor_email=actor_email,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        summary=summary,
        metadata_json=metadata or {},
    )
    s.add(row)
    await s.flush()
    return row


async def _tenant_and_entitlements(
    request: Request, s: Session
) -> tuple[Tenant, dict[str, ResolvedFeatureDTO]]:
    tid = s.info["tenant_id"]
    tenant = await s.get(Tenant, tid)
    if tenant is None:
        raise HTTPException(404, "Tenant not found")
    resolved = await resolve_all_entitlements(
        s, plan=tenant.plan, is_self_hosted=request.app.state.settings.self_hosted
    )
    return tenant, resolved


def require_feature(feature_key: FeatureKey):
    """FastAPI dependency enforcing feature entitlements with HTTP 402 Payment Required."""

    async def _guard(request: Request, s: Session) -> ResolvedFeatureDTO:
        tenant, resolved = await _tenant_and_entitlements(request, s)
        feat = resolved[feature_key.value]
        if not feat.allowed:
            raise HTTPException(
                status_code=402,
                detail={
                    "code": "feature_locked",
                    "feature": feat.key,
                    "required_plan": feat.required_plan.value,
                    "current_plan": tenant.plan.value,
                    "beta_eligible": feat.beta_eligible,
                    "upgrade_url": feat.upgrade_url,
                },
            )
        return feat

    return Depends(_guard)


async def seed_dev_workspace_data(s: Session, actor_email: str = "founder@repohive.dev") -> bool:
    """Populate realistic operational telemetry for local/dev workspaces (idempotent)."""
    tid = s.info["tenant_id"]
    existing_receipts = (
        await s.scalar(
            select(func.count())
            .select_from(WriteActionReceipt)
            .where(WriteActionReceipt.tenant_id == tid)
        )
        or 0
    )
    if existing_receipts > 0:
        return False

    now = datetime.now(UTC)

    install = await s.scalar(scoped(s, GithubInstallation))
    if install is None:
        install = GithubInstallation(
            tenant_id=tid,
            github_id=900000 + (tid.int % 90000),
            account_login="imTusharsingh",
            permissions={"contents": "write", "pull_requests": "write", "issues": "write"},
        )
        s.add(install)
        await s.flush()

    repos_existing = (await s.scalars(scoped(s, Repository))).all()
    if not repos_existing:
        r1 = Repository(
            tenant_id=tid,
            installation_id=install.id,
            github_id=101001 + (tid.int % 50000),
            full_name="imTusharsingh/repohive",
            default_branch="main",
            is_private=True,
            enabled=True,
            paused=False,
        )
        r2 = Repository(
            tenant_id=tid,
            installation_id=install.id,
            github_id=202002 + (tid.int % 50000),
            full_name="imTusharsingh/reelforge",
            default_branch="main",
            is_private=True,
            enabled=True,
            paused=False,
        )
        s.add_all([r1, r2])
        await s.flush()
    else:
        r1 = repos_existing[0]
        r2 = repos_existing[1] if len(repos_existing) > 1 else repos_existing[0]

    default_policy = RepoPolicy().model_dump(mode="json")
    s.add_all(
        [
            PolicySnapshot(
                tenant_id=tid,
                repo_id=r1.id,
                version=1,
                policy_json=default_policy,
                created_by_email=actor_email,
                note="Initial .agents/policy.json bootstrap",
                created_at=now - timedelta(days=3),
            ),
            PolicySnapshot(
                tenant_id=tid,
                repo_id=r1.id,
                version=2,
                policy_json={
                    **default_policy,
                    "verify": ["uv run ruff check .", "uv run pytest -q"],
                },
                created_by_email=actor_email,
                note="Added strict ruff + pytest verification gate",
                created_at=now - timedelta(hours=8),
            ),
            PolicySnapshot(
                tenant_id=tid,
                repo_id=r2.id,
                version=1,
                policy_json={**default_policy, "verify": ["pnpm typecheck", "pnpm build"]},
                created_by_email=actor_email,
                note="Initial Next.js + pnpm verification policy",
                created_at=now - timedelta(days=2),
            ),
        ]
    )

    d1 = WebhookDelivery(
        tenant_id=tid,
        delivery_id=f"del-{uuid4().hex[:12]}",
        event="issues.labeled",
        repo_full_name=r1.full_name,
        status="processed",
        payload_json={
            "action": "labeled",
            "label": {"name": "agent:fix"},
            "issue": {"number": 42, "title": "Fix race condition in Temporal dispatch"},
            "repository": {"full_name": r1.full_name},
        },
        replayed_count=0,
        received_at=now - timedelta(hours=2, minutes=15),
    )
    d2 = WebhookDelivery(
        tenant_id=tid,
        delivery_id=f"del-{uuid4().hex[:12]}",
        event="pull_request.synchronize",
        repo_full_name=r2.full_name,
        status="processed",
        payload_json={
            "action": "synchronize",
            "pull_request": {"number": 118, "title": "Bump Next.js 16.5.3 security patch"},
            "repository": {"full_name": r2.full_name},
        },
        replayed_count=0,
        received_at=now - timedelta(hours=1, minutes=5),
    )
    d3 = WebhookDelivery(
        tenant_id=tid,
        delivery_id=f"del-{uuid4().hex[:12]}",
        event="issue_comment.created",
        repo_full_name=r1.full_name,
        status="failed",
        payload_json={
            "action": "created",
            "comment": {"body": "/fix --verify-strict"},
            "issue": {"number": 47, "title": "Retry webhook signature verification"},
            "repository": {"full_name": r1.full_name},
        },
        replayed_count=0,
        received_at=now - timedelta(minutes=24),
    )
    s.add_all([d1, d2, d3])
    await s.flush()

    run1 = AgentRun(
        tenant_id=tid,
        repo_id=r1.id,
        delivery_id=d1.id,
        workflow_id=f"wf-fix-{uuid4().hex[:8]}",
        agent="fix",
        trigger="label:agent:fix",
        base_sha="a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
        status=RunStatus.DONE,
        report={
            "summary": "Eliminated duplicate Temporal start race with idempotency lock.",
            "pr_number": 43,
            "verify_passed": True,
        },
        started_at=now - timedelta(hours=2, minutes=14),
        finished_at=now - timedelta(hours=2, minutes=11),
    )
    run2 = AgentRun(
        tenant_id=tid,
        repo_id=r1.id,
        delivery_id=d3.id,
        workflow_id=f"wf-approval-{uuid4().hex[:8]}",
        agent="build",
        trigger="comment:/build",
        base_sha="b2c3d4e5f60718293a4b5c6d7e8f901234567890",
        status=RunStatus.VERIFYING,
        report={
            "awaiting_approval": True,
            "decision": "pending",
            "summary": "Add exponential backoff to GitHub App installation token refresh",
            "diff_summary": "3 files changed, +84 insertions(+), -12 deletions(-)",
            "verify_passed": True,
            "checks": ["uv run ruff check . (0 errors)", "uv run pytest -q (70 passed)"],
        },
        started_at=now - timedelta(minutes=18),
        finished_at=None,
    )
    run3 = AgentRun(
        tenant_id=tid,
        repo_id=r2.id,
        delivery_id=d2.id,
        workflow_id=f"wf-deps-{uuid4().hex[:8]}",
        agent="bump_deps",
        trigger="schedule:weekly",
        base_sha="c3d4e5f60718293a4b5c6d7e8f901234567890ab",
        status=RunStatus.DONE,
        report={
            "summary": "Bumped Next.js and eslint-config-next to 16.5.3; pnpm build green.",
            "pr_number": 119,
            "verify_passed": True,
        },
        started_at=now - timedelta(hours=1, minutes=4),
        finished_at=now - timedelta(hours=1, minutes=1),
    )
    s.add_all([run1, run2, run3])
    await s.flush()

    s.add_all(
        [
            RunStep(
                tenant_id=tid,
                run_id=run1.id,
                seq=1,
                kind="sandbox.checkout",
                input={"repo": r1.full_name, "base_sha": run1.base_sha[:8]},
                output={"message": "Cloned base commit and purged read-only clone token"},
                cost_tokens=0,
            ),
            RunStep(
                tenant_id=tid,
                run_id=run1.id,
                seq=2,
                kind="llm.patch",
                input={"model": "openai/gpt-4o", "agent": "fix"},
                output={"message": "Generated patch for services/api/src/repohive_api/runs.py"},
                cost_tokens=3420,
            ),
            RunStep(
                tenant_id=tid,
                run_id=run1.id,
                seq=3,
                kind="sandbox.verify",
                input={"commands": ["uv run ruff check .", "uv run pytest -q"]},
                output={"exit_code": 0, "message": "All 70 tests passed in 9.4s"},
                cost_tokens=0,
            ),
            RunStep(
                tenant_id=tid,
                run_id=run2.id,
                seq=1,
                kind="sandbox.verify",
                input={"commands": ["uv run pytest tests/test_policy_github.py"]},
                output={"exit_code": 0, "message": "Verification passed; paused at approval gate"},
                cost_tokens=4890,
            ),
            RunStep(
                tenant_id=tid,
                run_id=run3.id,
                seq=1,
                kind="github.write_gate",
                input={"action": "pr_merged", "pr_number": 119},
                output={"message": "Auto-merged PR #119 after all required checks passed"},
                cost_tokens=1950,
            ),
        ]
    )

    s.add_all(
        [
            WriteActionReceipt(
                tenant_id=tid,
                run_id=run1.id,
                repo_id=r1.id,
                repo_full_name=r1.full_name,
                action_type="pr_opened",
                pr_number=43,
                branch_name="repohive/fix-issue-42",
                base_sha="a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
                head_sha="9f8e7d6c5b4a32109876543210fedcba98765432",
                status="active",
                created_at=now - timedelta(hours=2, minutes=10),
            ),
            WriteActionReceipt(
                tenant_id=tid,
                run_id=run3.id,
                repo_id=r2.id,
                repo_full_name=r2.full_name,
                action_type="pr_merged",
                pr_number=119,
                branch_name="repohive/bump-deps-nextjs",
                base_sha="c3d4e5f60718293a4b5c6d7e8f901234567890ab",
                head_sha="7e6d5c4b3a291807f6e5d4c3b2a1908f7e6d5c4b",
                merge_commit_sha="44aa55bb66cc77dd88ee99ff0011223344556677",
                status="active",
                created_at=now - timedelta(hours=1),
            ),
            WriteActionReceipt(
                tenant_id=tid,
                run_id=None,
                repo_id=r1.id,
                repo_full_name=r1.full_name,
                action_type="policy_updated",
                pr_number=41,
                branch_name="repohive/setup-agents",
                base_sha="11223344556677889900aabbccddeeff00112233",
                head_sha="223344556677889900aabbccddeeff0011223344",
                status="active",
                created_at=now - timedelta(hours=8),
            ),
        ]
    )

    s.add_all(
        [
            AuditLog(
                tenant_id=tid,
                actor_email=actor_email,
                action="repo.deploy_bots",
                resource_type="repository",
                resource_id=str(r1.id),
                summary=f"Deployed .agents/policy.json to {r1.full_name}",
                metadata_json={"branch": "repohive/setup-agents", "self_dogfood": True},
                created_at=now - timedelta(hours=8),
            ),
            AuditLog(
                tenant_id=tid,
                actor_email="repohive-write-gate@system",
                action="github.pr_opened",
                resource_type="pull_request",
                resource_id=f"{r1.full_name}#43",
                summary=f"Opened verified fix PR #43 on {r1.full_name}",
                metadata_json={"run_id": str(run1.id), "agent": "fix"},
                created_at=now - timedelta(hours=2, minutes=10),
            ),
            AuditLog(
                tenant_id=tid,
                actor_email="repohive-write-gate@system",
                action="github.pr_merged",
                resource_type="pull_request",
                resource_id=f"{r2.full_name}#119",
                summary=f"Auto-merged dependency bump PR #119 on {r2.full_name}",
                metadata_json={"run_id": str(run3.id), "agent": "bump_deps"},
                created_at=now - timedelta(hours=1),
            ),
        ]
    )
    await s.flush()
    return True


@router.get("/entitlements", response_model=EntitlementsResponseDTO)
async def get_entitlements(request: Request, s: Session):
    tenant, resolved = await _tenant_and_entitlements(request, s)
    settings = request.app.state.settings
    limits = PLAN_LIMITS[tenant.plan]
    usage_summary = await UsageMeter(s).monthly_summary(datetime.now(UTC))
    repos_count = await enabled_repository_count(s)
    agent_feature_map = {
        "triage": FeatureKey.AGENT_TRIAGE.value,
        "fix": FeatureKey.AGENT_FIX.value,
        "review": FeatureKey.AGENT_REVIEW.value,
        "rebase": FeatureKey.AGENT_REBASE_MERGE.value,
        "bump_deps": FeatureKey.AGENT_BUMP_DEPS.value,
        "plan": FeatureKey.AGENT_PLAN_BUILD.value,
        "build": FeatureKey.AGENT_PLAN_BUILD.value,
    }
    agents_ent: dict[str, AgentEntitlementDTO] = {}
    for ag, fkey in agent_feature_map.items():
        feat = resolved.get(fkey)
        if feat is not None:
            agents_ent[ag] = AgentEntitlementDTO(
                agent=ag,  # type: ignore[arg-type]
                allowed=feat.allowed,
                required_plan=feat.required_plan,
                feature_key=fkey,
                reason=None if feat.allowed else (getattr(feat, "reason", None) or f"Requires the {feat.required_plan} plan or higher."),
            )
        else:
            agents_ent[ag] = AgentEntitlementDTO(
                agent=ag,  # type: ignore[arg-type]
                allowed=True,
                required_plan=None,
                feature_key=fkey,
                reason=None,
            )
    return EntitlementsResponseDTO(
        tenant_id=tenant.id,
        plan=tenant.plan,
        self_hosted=settings.self_hosted,
        dev_plan_switch_enabled=settings.repohive_env.lower() != "production",
        limits={
            "max_repos": limits.max_repos,
            "sandbox_minutes": limits.sandbox_minutes,
            "log_retention_days": limits.log_retention_days,
            "concurrency": limits.concurrency,
        },
        features=resolved,
        feature_list=list(resolved.values()),
        agents=agents_ent,
        usage={
            "repos_count": repos_count,
            "sandbox_seconds": float(usage_summary.sandbox_seconds),
            "tokens_in": usage_summary.tokens_in,
            "tokens_out": usage_summary.tokens_out,
            "cost_usd": float(usage_summary.cost_usd),
        },
    )


class BetaToggleInput(Contract):
    enabled: bool = True


@router.post("/entitlements/beta/{feature_key}", response_model=ResolvedFeatureDTO, dependencies=[require_owner])
async def toggle_beta_feature(
    feature_key: str,
    data: BetaToggleInput,
    request: Request,
    s: Session,
):
    try:
        key = FeatureKey(feature_key)
    except ValueError as exc:
        raise HTTPException(404, f"Unknown feature key: {feature_key}") from exc

    tenant, resolved = await _tenant_and_entitlements(request, s)
    current = resolved[key.value]
    if not current.beta_eligible:
        raise HTTPException(
            402,
            detail={
                "code": "beta_ineligible",
                "feature": key.value,
                "required_plan": Plan.TEAM.value,
                "current_plan": tenant.plan.value,
                "beta_eligible": False,
                "upgrade_url": "/dashboard/billing",
            },
        )

    uid, email = await _actor_info(request, s)
    row = await s.scalar(
        scoped(s, TenantBetaEnrollment).where(TenantBetaEnrollment.feature_key == key.value)
    )
    if row is None:
        row = TenantBetaEnrollment(
            tenant_id=tenant.id,
            feature_key=key.value,
            enabled=data.enabled,
            enrolled_by_user_id=uid,
        )
        s.add(row)
    else:
        row.enabled = data.enabled
        row.enrolled_by_user_id = uid

    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="beta.toggled",
        resource_type="feature_flag",
        resource_id=key.value,
        summary=f"{'Enabled' if data.enabled else 'Disabled'} beta feature {key.value}",
        metadata={"feature": key.value, "enabled": data.enabled},
    )
    await s.flush()

    updated = await resolve_all_entitlements(
        s, plan=tenant.plan, is_self_hosted=request.app.state.settings.self_hosted
    )
    return updated[key.value]


class DevPlanSwitchInput(Contract):
    plan: Plan


@router.post("/billing/dev-switch-plan", response_model=EntitlementsResponseDTO, dependencies=[require_owner])
async def dev_switch_plan(data: DevPlanSwitchInput, request: Request, s: Session):
    settings = request.app.state.settings
    if not settings.enable_dev_endpoints or settings.repohive_env.lower() == "production":
        raise HTTPException(403, "Dev plan switching is disabled")

    tid = s.info["tenant_id"]
    tenant = await s.get(Tenant, tid)
    if tenant is None:
        raise HTTPException(404, "Tenant not found")

    prev = tenant.plan
    tenant.plan = data.plan
    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="billing.dev_plan_switched",
        resource_type="tenant",
        resource_id=str(tenant.id),
        summary=f"Switched workspace plan from {prev.value} to {data.plan.value} (dev mode)",
        metadata={"from_plan": prev.value, "to_plan": data.plan.value},
    )
    await s.flush()
    return await get_entitlements(request, s)


@router.post("/controls/seed-demo", dependencies=[require_owner])
async def seed_demo(request: Request, s: Session):
    settings = request.app.state.settings
    if not settings.enable_dev_endpoints or settings.repohive_env.lower() == "production":
        raise HTTPException(403, "Demo seeding is disabled")
    _, email = await _actor_info(request, s)
    seeded = await seed_dev_workspace_data(s, actor_email=email)
    return {"seeded": seeded}


async def _collect_logs(
    s: Session,
    *,
    plan: Plan,
    repo_id: UUID | None = None,
    agent: str | None = None,
    level: str | None = None,
    status: str | None = None,
    run_id: UUID | None = None,
    q: str | None = None,
    limit: int = 100,
) -> list[LogEntryDTO]:
    retention_days = PLAN_LIMITS[plan].log_retention_days
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)

    repos_map = {r.id: r.full_name for r in (await s.scalars(scoped(s, Repository))).all()}
    runs_stmt = scoped(s, AgentRun).order_by(desc(AgentRun.started_at), desc(AgentRun.id))
    if repo_id:
        runs_stmt = runs_stmt.where(AgentRun.repo_id == repo_id)
    if agent:
        runs_stmt = runs_stmt.where(AgentRun.agent == agent)
    if status:
        runs_stmt = runs_stmt.where(AgentRun.status == status)
    if run_id:
        runs_stmt = runs_stmt.where(AgentRun.id == run_id)

    runs = (await s.scalars(runs_stmt.limit(50))).all()
    run_map = {r.id: r for r in runs}

    entries: list[LogEntryDTO] = []
    if run_map:
        steps = (
            await s.scalars(
                scoped(s, RunStep)
                .where(RunStep.run_id.in_(list(run_map.keys())))
                .order_by(desc(RunStep.seq))
            )
        ).all()
        for step in steps:
            run = run_map[step.run_id]
            ts = getattr(step, "created_at", None) or run.started_at or datetime.now(UTC)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if ts < cutoff:
                continue
            out = step.output or {}
            msg = str(
                out.get("message")
                or out.get("error")
                or out.get("summary")
                or f"Step {step.seq} ({step.kind}) executed"
            )
            step_failed = (
                out.get("exit_code", 0) != 0
                or bool(out.get("error"))
                or out.get("status") == "failed"
            )
            step_warn = bool(out.get("canceled")) or out.get("status") in {"warn", "skipped"}
            lvl: Literal["INFO", "WARN", "ERROR"] = (
                "ERROR" if step_failed else ("WARN" if step_warn else "INFO")
            )
            src: Literal["run", "sandbox", "step", "control"] = (
                "sandbox" if step.kind.startswith("sandbox") else "step"
            )
            entries.append(
                LogEntryDTO(
                    id=f"step-{step.id}",
                    timestamp=ts,
                    level=lvl,
                    source=src,
                    run_id=run.id,
                    repo_id=run.repo_id,
                    repo_full_name=repos_map.get(run.repo_id),
                    agent=run.agent,
                    status=run.status.value,
                    step_seq=step.seq,
                    kind=step.kind,
                    message=msg,
                    cost_tokens=step.cost_tokens,
                    metadata={"input": step.input, "output": out},
                )
            )

    for run in runs:
        ts = run.finished_at or run.started_at or datetime.now(UTC)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if ts < cutoff:
            continue
        lvl = (
            "ERROR"
            if run.status == RunStatus.FAILED
            else ("WARN" if run.status == RunStatus.CANCELED else "INFO")
        )
        summary = (run.report or {}).get("summary") if isinstance(run.report, dict) else None
        entries.append(
            LogEntryDTO(
                id=f"run-{run.id}",
                timestamp=ts,
                level=lvl,
                source="run",
                run_id=run.id,
                repo_id=run.repo_id,
                repo_full_name=repos_map.get(run.repo_id),
                agent=run.agent,
                status=run.status.value,
                step_seq=None,
                kind=f"run.{run.status.value.lower()}",
                message=str(
                    summary or f"{run.agent} triggered by {run.trigger} ({run.status.value})"
                ),
                cost_tokens=0,
                metadata={"workflow_id": run.workflow_id, "base_sha": run.base_sha},
            )
        )

    if level:
        entries = [e for e in entries if e.level.upper() == level.upper()]
    if q:
        needle = q.lower()
        entries = [
            e
            for e in entries
            if needle in e.message.lower()
            or needle in (e.repo_full_name or "").lower()
            or needle in e.kind.lower()
            or needle in (e.agent or "").lower()
        ]

    entries.sort(key=lambda e: e.timestamp, reverse=True)
    return entries[:limit]


@router.get("/logs", response_model=list[LogEntryDTO])
async def list_logs(
    s: Session,
    repo_id: UUID | None = None,
    agent: AgentName | None = None,
    level: Literal["INFO", "WARN", "ERROR"] | None = None,
    status: RunStatus | None = None,
    run_id: UUID | None = None,
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    tenant = await s.get(Tenant, s.info["tenant_id"])
    if tenant is None:
        raise HTTPException(404, "Tenant not found")
    return await _collect_logs(
        s,
        plan=tenant.plan,
        repo_id=repo_id,
        agent=agent,
        level=level,
        status=status.value if status else None,
        run_id=run_id,
        q=q,
        limit=limit,
    )


@router.get(
    "/logs/stream",
    dependencies=[require_feature(FeatureKey.OPS_LIVE_LOGS)],
)
async def stream_logs(
    request: Request,
    s: Session,
    repo_id: UUID | None = None,
    agent: AgentName | None = None,
    once: bool = False,
    max_polls: Annotated[int | None, Query(ge=1, le=1000)] = None,
    poll_interval: Annotated[float, Query(ge=1.0, le=10.0)] = 1.5,
):
    tid: UUID = s.info["tenant_id"]
    active_streams: dict[UUID, int] = getattr(request.app.state, "active_sse_streams", None)
    if active_streams is None:
        active_streams = {}
        request.app.state.active_sse_streams = active_streams
    if active_streams.get(tid, 0) >= 5:
        raise HTTPException(429, "Too many concurrent live log streams for this workspace")

    tenant = await s.get(Tenant, tid)
    if tenant is None:
        raise HTTPException(404, "Tenant not found")
    plan = tenant.plan
    initial_entries = await _collect_logs(s, plan=plan, repo_id=repo_id, agent=agent, limit=25)
    db = request.app.state.db
    active_streams[tid] = active_streams.get(tid, 0) + 1
    max_stream_seconds = 300.0

    async def _gen():
        try:
            seen_ids: set[str] = set()
            last_ts: datetime | None = None
            for entry in initial_entries:
                seen_ids.add(entry.id)
                if last_ts is None or entry.timestamp > last_ts:
                    last_ts = entry.timestamp
                yield f"event: log\ndata: {entry.model_dump_json()}\n\n"
            yield f"event: heartbeat\ndata: {json.dumps({'ts': datetime.now(UTC).isoformat()})}\n\n"
            if once:
                return

            polls = 0
            started = time.monotonic()
            last_keepalive = started
            while True:
                if max_polls is not None and polls >= max_polls:
                    break
                if time.monotonic() - started >= max_stream_seconds:
                    break
                if await request.is_disconnected():
                    break
                await asyncio.sleep(poll_interval)
                if await request.is_disconnected():
                    break
                polls += 1
                async with db.tenant_session(tid) as poll_s:
                    latest = await _collect_logs(
                        poll_s, plan=plan, repo_id=repo_id, agent=agent, limit=25
                    )
                new_entries = [
                    e
                    for e in latest
                    if e.id not in seen_ids and (last_ts is None or e.timestamp >= last_ts)
                ]
                # Emit oldest-first among newly discovered entries
                for entry in reversed(new_entries):
                    seen_ids.add(entry.id)
                    if last_ts is None or entry.timestamp > last_ts:
                        last_ts = entry.timestamp
                    yield f"event: log\ndata: {entry.model_dump_json()}\n\n"
                if len(seen_ids) > 2000:
                    seen_ids = {e.id for e in latest}
                now_mono = time.monotonic()
                if now_mono - last_keepalive >= 15.0:
                    last_keepalive = now_mono
                    yield ": keepalive\n\n"
        finally:
            remaining = active_streams.get(tid, 1) - 1
            if remaining <= 0:
                active_streams.pop(tid, None)
            else:
                active_streams[tid] = remaining

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/logs/webhooks", response_model=list[WebhookDeliveryDTO])
async def list_webhook_deliveries(
    s: Session,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    rows = (
        await s.scalars(
            scoped(s, WebhookDelivery).order_by(desc(WebhookDelivery.received_at)).limit(limit)
        )
    ).all()
    return [WebhookDeliveryDTO.model_validate(r) for r in rows]


@router.post(
    "/logs/webhooks/{delivery_id}/replay",
    response_model=WebhookDeliveryDTO,
    dependencies=[require_maintainer, require_feature(FeatureKey.OPS_WEBHOOK_REPLAY)],
)
async def replay_webhook_delivery(
    delivery_id: str,
    request: Request,
):
    tid: UUID = request.state.tenant_id
    async with request.app.state.db.tenant_session(tid) as s:
        row = await s.scalar(
            scoped(s, WebhookDelivery).where(WebhookDelivery.delivery_id == delivery_id)
        )
        if row is None:
            try:
                row = await s.scalar(
                    scoped(s, WebhookDelivery).where(WebhookDelivery.id == UUID(delivery_id))
                )
            except ValueError:
                row = None
        if row is None:
            raise HTTPException(404, "Webhook delivery not found")

        outcome, triggered_run_id, replay_error = await replay_stored_webhook(request, s, row)
        row.replayed_count = (row.replayed_count or 0) + 1
        row.status = outcome
        uid, email = await _actor_info(request, s)
        await record_audit_log(
            s,
            actor_user_id=uid,
            actor_email=email,
            action="webhook.replayed",
            resource_type="webhook_delivery",
            resource_id=row.delivery_id,
            summary=f"Replayed webhook {row.event} ({row.delivery_id}) -> {outcome}",
            metadata={
                "event": row.event,
                "replayed_count": row.replayed_count,
                "status": outcome,
                "triggered_run_id": str(triggered_run_id) if triggered_run_id else None,
                "error": replay_error,
            },
        )
        await s.flush()
        row_id = row.id
        dto = WebhookDeliveryDTO.model_validate(row)

    if triggered_run_id is not None:
        dispatched = await dispatch(request, triggered_run_id, tid)
        if not dispatched:
            replay_error = "Workflow dispatch pending"
            dto = dto.model_copy(update={"status": "failed", "replay_error": replay_error})
            async with request.app.state.db.tenant_session(tid) as err_s:
                err_row = await err_s.get(WebhookDelivery, row_id)
                if err_row is not None:
                    err_row.status = "failed"
            return dto
    return dto.model_copy(
        update={"triggered_run_id": triggered_run_id, "replay_error": replay_error}
    )


@router.get(
    "/logs/audit",
    response_model=list[AuditLogDTO],
    dependencies=[require_feature(FeatureKey.GOV_AUDIT_LOG)],
)
async def list_audit_logs(
    s: Session,
    action: str | None = None,
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
):
    stmt = scoped(s, AuditLog).order_by(desc(AuditLog.created_at))
    if action:
        stmt = stmt.where(AuditLog.action == action)
    rows = (await s.scalars(stmt.limit(limit))).all()
    if q:
        needle = q.lower()
        rows = [
            r
            for r in rows
            if needle in r.summary.lower()
            or needle in r.action.lower()
            or needle in r.actor_email.lower()
        ]
    return [AuditLogDTO.model_validate(r) for r in rows]


@router.get(
    "/logs/audit/export",
    dependencies=[require_feature(FeatureKey.GOV_AUDIT_EXPORT)],
)
async def export_audit_logs(
    s: Session,
    fmt: Annotated[Literal["csv", "json"], Query(alias="format")] = "csv",
):
    rows = (
        await s.scalars(scoped(s, AuditLog).order_by(desc(AuditLog.created_at)).limit(1000))
    ).all()
    if fmt == "json":
        payload = [AuditLogDTO.model_validate(r).model_dump(mode="json") for r in rows]
        return Response(
            content=json.dumps(payload, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="repohive-audit-log.json"'},
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["created_at", "actor_email", "action", "resource_type", "resource_id", "summary"]
    )
    for r in rows:
        writer.writerow(
            [
                r.created_at.isoformat(),
                r.actor_email,
                r.action,
                r.resource_type,
                r.resource_id or "",
                r.summary,
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="repohive-audit-log.csv"'},
    )


class PauseRepoInput(Contract):
    reason: str = Field(default="Paused by workspace operator", max_length=240)


@router.post("/repos/{repo_id}/pause", response_model=RepositoryDTO, dependencies=[require_maintainer])
async def pause_repo(repo_id: UUID, data: PauseRepoInput, request: Request, s: Session):
    await require_repo_manager(request, s)
    await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    repo = await locked_repository(s, repo_id)
    repo.paused = True
    repo.paused_reason = data.reason.strip() or "Paused by operator"
    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="repo.paused",
        resource_type="repository",
        resource_id=str(repo.id),
        summary=f"Paused automation on {repo.full_name}: {repo.paused_reason}",
        metadata={"full_name": repo.full_name, "reason": repo.paused_reason},
    )
    await s.flush()
    return RepositoryDTO.model_validate(repo)


@router.post("/repos/{repo_id}/resume", response_model=RepositoryDTO, dependencies=[require_maintainer])
async def resume_repo(repo_id: UUID, request: Request, s: Session):
    await require_repo_manager(request, s)
    await locked_workspace(s)
    await require_repo_manager(request, s, final=True)
    repo = await locked_repository(s, repo_id)
    repo.paused = False
    repo.paused_reason = None
    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="repo.resumed",
        resource_type="repository",
        resource_id=str(repo.id),
        summary=f"Resumed automation on {repo.full_name}",
        metadata={"full_name": repo.full_name},
    )
    await s.flush()
    return RepositoryDTO.model_validate(repo)


@router.get("/repos/{repo_id}/policy/history", response_model=list[PolicySnapshotDTO])
async def policy_history(repo_id: UUID, s: Session):
    await lookup(s, Repository, repo_id)
    rows = (
        await s.scalars(
            scoped(s, PolicySnapshot)
            .where(PolicySnapshot.repo_id == repo_id)
            .order_by(desc(PolicySnapshot.version))
        )
    ).all()
    return [PolicySnapshotDTO.model_validate(r) for r in rows]


async def _apply_policy_snapshot_restore(
    s: Session,
    request: Request,
    repo_id: UUID,
    snap: PolicySnapshot,
    *,
    note: str | None = None,
) -> tuple[PolicySnapshot, UUID | None, str]:
    cfg = await s.scalar(
        scoped(s, RepoConfig).where(
            RepoConfig.repo_id == repo_id, RepoConfig.base_sha == "dashboard"
        )
    )
    if cfg is None:
        cfg = RepoConfig(
            tenant_id=s.info["tenant_id"],
            repo_id=repo_id,
            base_sha="dashboard",
            policy_json=snap.policy_json,
            skills_hash="",
        )
        s.add(cfg)
    else:
        cfg.policy_json = snap.policy_json

    max_ver = (
        await s.scalar(
            select(func.max(PolicySnapshot.version)).where(
                PolicySnapshot.tenant_id == s.info["tenant_id"],
                PolicySnapshot.repo_id == repo_id,
            )
        )
        or 0
    )
    uid, email = await _actor_info(request, s)
    restored = PolicySnapshot(
        tenant_id=s.info["tenant_id"],
        repo_id=repo_id,
        version=max_ver + 1,
        policy_json=snap.policy_json,
        created_by_email=email,
        note=note or f"Restored from policy v{snap.version}",
    )
    s.add(restored)
    return restored, uid, email

@router.post(
    "/repos/{repo_id}/policy/restore/{snapshot_id}",
    response_model=PolicySnapshotDTO,
    dependencies=[require_maintainer],
)
async def restore_policy_snapshot(
    repo_id: UUID,
    snapshot_id: UUID,
    request: Request,
    s: Session,
):
    repo = await lookup(s, Repository, repo_id)
    snap = await s.scalar(
        scoped(s, PolicySnapshot).where(
            PolicySnapshot.id == snapshot_id, PolicySnapshot.repo_id == repo_id
        )
    )
    if snap is None:
        raise HTTPException(404, "Policy snapshot not found")

    restored, uid, email = await _apply_policy_snapshot_restore(s, request, repo_id, snap)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="policy.restored",
        resource_type="policy_snapshot",
        resource_id=str(snap.id),
        summary=(
            f"Restored {repo.full_name} policy to v{snap.version} (created v{restored.version})"
        ),
        metadata={
            "repo": repo.full_name,
            "source_version": snap.version,
            "new_version": restored.version,
        },
    )
    await s.flush()
    return PolicySnapshotDTO.model_validate(restored)


@router.get("/controls/kill-switch", response_model=KillSwitchStateDTO)
async def get_kill_switch(s: Session):
    tid = s.info["tenant_id"]
    ws = await s.get(WorkspaceSettings, tid)
    if ws is None:
        return KillSwitchStateDTO(active=False)
    return KillSwitchStateDTO(
        active=ws.global_kill_switch,
        reason=ws.kill_switch_reason,
        killed_at=ws.killed_at,
        default_require_approval=ws.default_require_approval,
    )


class KillSwitchInput(Contract):
    active: bool
    reason: str | None = Field(default=None, max_length=240)
    default_require_approval: bool | None = None


@router.post(
    "/controls/kill-switch",
    response_model=KillSwitchStateDTO,
    dependencies=[require_owner, require_feature(FeatureKey.OPS_KILL_SWITCH)],
)
async def set_kill_switch(data: KillSwitchInput, request: Request, s: Session):
    tid = s.info["tenant_id"]
    ws = await s.get(WorkspaceSettings, tid)
    if ws is None:
        ws = WorkspaceSettings(tenant_id=tid)
        s.add(ws)

    ws.global_kill_switch = data.active
    ws.kill_switch_reason = (data.reason or "").strip() or (
        "Emergency kill switch engaged" if data.active else None
    )
    ws.killed_at = datetime.now(UTC) if data.active else None
    if data.default_require_approval is not None:
        ws.default_require_approval = data.default_require_approval

    canceled_count = 0
    if data.active:
        in_flight = (
            await s.scalars(
                scoped(s, AgentRun).where(
                    AgentRun.status.in_(
                        [
                            RunStatus.QUEUED,
                            RunStatus.RUNNING,
                            RunStatus.VERIFYING,
                            RunStatus.WRITING,
                        ]
                    )
                )
            )
        ).all()
        for run in in_flight:
            run.status = RunStatus.CANCELED
            run.finished_at = datetime.now(UTC)
            canceled_count += 1

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="controls.kill_switch_engaged" if data.active else "controls.kill_switch_released",
        resource_type="workspace",
        resource_id=str(tid),
        summary=(
            f"Engaged Global Kill Switch ({canceled_count} runs canceled): {ws.kill_switch_reason}"
            if data.active
            else "Released Global Kill Switch; workspace automation resumed"
        ),
        metadata={
            "active": data.active,
            "canceled_runs": canceled_count,
            "reason": ws.kill_switch_reason,
        },
    )
    await s.flush()
    await send_tenant_push(
        s,
        title="Global Kill Switch Engaged" if data.active else "Global Kill Switch Released",
        body=(
            f"Automation halted ({canceled_count} runs canceled): {ws.kill_switch_reason}"
            if data.active
            else "Workspace automation has resumed."
        ),
        channel_id="alerts",
        data={"route": "/dashboard/settings"},
    )
    return KillSwitchStateDTO(
        active=ws.global_kill_switch,
        reason=ws.kill_switch_reason,
        killed_at=ws.killed_at,
        default_require_approval=ws.default_require_approval,
    )


@router.get("/rollbacks", response_model=list[WriteActionReceiptDTO])
async def list_rollbacks(s: Session):
    rows = (
        await s.scalars(scoped(s, WriteActionReceipt).order_by(desc(WriteActionReceipt.created_at)))
    ).all()
    return [WriteActionReceiptDTO.model_validate(r) for r in rows]


class ExecuteRollbackInput(Contract):
    strategy: Literal["close_pr_delete_branch", "revert_merged_pr", "restore_policy"] | None = None
    reason: str = Field(default="Operator-initiated 1-click rollback", max_length=240)


@router.post(
    "/rollbacks/{receipt_id}/execute",
    response_model=WriteActionReceiptDTO,
    dependencies=[require_maintainer, require_feature(FeatureKey.OPS_ROLLBACK_PR)],
)
async def execute_rollback(
    receipt_id: UUID,
    data: ExecuteRollbackInput,
    request: Request,
    s: Session,
):
    receipt = await lookup(s, WriteActionReceipt, receipt_id)
    if receipt.status == "rolled_back":
        raise HTTPException(409, "Write action receipt has already been rolled back")

    strategy = data.strategy or (
        "revert_merged_pr"
        if receipt.action_type == "pr_merged"
        else (
            "restore_policy"
            if receipt.action_type == "policy_updated"
            else "close_pr_delete_branch"
        )
    )

    rollback_url = await _perform_github_rollback(request, s, receipt, strategy)
    pr_num = receipt.pr_number

    receipt.status = "rolled_back"
    receipt.rolled_back_at = datetime.now(UTC)
    receipt.rollback_pr_url = rollback_url
    receipt.rollback_reason = data.reason.strip()

    uid, email = await _actor_info(request, s)
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action="rollback.executed",
        resource_type="write_action_receipt",
        resource_id=str(receipt.id),
        summary=f"Executed {strategy} on {receipt.repo_full_name} (PR #{pr_num})",
        metadata={
            "strategy": strategy,
            "repo": receipt.repo_full_name,
            "pr_number": receipt.pr_number,
            "rollback_pr_url": rollback_url,
            "reason": receipt.rollback_reason,
        },
    )
    await s.flush()
    await send_incident_alert(
        s,
        s.info["tenant_id"],
        "rollback_executed",
        f"Rollback Executed ({strategy})",
        f"Executed {strategy} on {receipt.repo_full_name} (PR #{pr_num}): {receipt.rollback_reason}",
        url=rollback_url or f"{request.app.state.settings.dashboard_url.rstrip('/')}/dashboard/rollbacks",
        secret_key=request.app.state.settings.repohive_secret_key.get_secret_value(),
        http_client=getattr(request.app.state, "alerts_http", None),
    )
    return WriteActionReceiptDTO.model_validate(receipt)


class RollbackGitHubError(Exception):
    """A GitHub call needed for rollback failed; the receipt must stay active."""


async def _gh(
    access: Any, method: str, path: str, *, permission: dict[str, str], payload: dict | None = None
) -> httpx.Response:
    try:
        headers = await access.headers(**permission)
        return await access.client.request(
            method, access.prefix + path, json=payload, headers=headers
        )
    except httpx.HTTPError as exc:
        raise RollbackGitHubError(f"GitHub request failed: {type(exc).__name__}") from exc
    except Exception as exc:  # token minting / app credentials
        raise RollbackGitHubError("Could not authenticate to GitHub as the installation") from exc


def _ref_missing(response: httpx.Response) -> bool:
    if response.status_code == 404:
        return True
    if response.status_code == 422:
        try:
            return "does not exist" in str(response.json().get("message", "")).lower()
        except ValueError:
            return False
    return False


async def _perform_revert_merged_pr(
    access: Any, repo: Repository, receipt: WriteActionReceipt
) -> str:
    """Create a real GitHub revert PR for a merged pull request."""
    merge_sha = receipt.merge_commit_sha
    base_ref: str | None = repo.default_branch
    pr_title: str = (
        f"Revert PR #{receipt.pr_number}" if receipt.pr_number else "Revert merged change"
    )
    try:
        if receipt.pr_number:
            got = await _gh(
                access,
                "GET",
                f"/pulls/{receipt.pr_number}",
                permission={"pull_requests": "read"},
            )
            if got.status_code == 404:
                raise HTTPException(
                    404, f"Pull request #{receipt.pr_number} not found on GitHub"
                )
            if got.status_code >= 400:
                raise RollbackGitHubError(
                    f"GitHub returned {got.status_code} reading pull request #{receipt.pr_number}"
                )
            pr = got.json()
            if not (pr.get("merged") or pr.get("merged_at")):
                raise HTTPException(
                    409,
                    f"Pull request #{receipt.pr_number} is not merged; cannot revert a non-merged PR",
                )
            merge_sha = pr.get("merge_commit_sha") or merge_sha
            base_ref = (pr.get("base") or {}).get("ref") or base_ref
            if pr.get("title"):
                pr_title = f'Revert "{pr["title"]}" (#{receipt.pr_number})'

        if not merge_sha or not base_ref:
            raise HTTPException(
                409,
                "Missing merge commit SHA or base branch; cannot create revert PR",
            )

        commit_res = await _gh(
            access, "GET", f"/git/commits/{merge_sha}", permission={"contents": "read"}
        )
        if commit_res.status_code == 404:
            raise HTTPException(409, f"Merge commit {merge_sha[:7]} not found on GitHub")
        if commit_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {commit_res.status_code} reading merge commit"
            )
        parents = commit_res.json().get("parents") or []
        if not parents:
            raise HTTPException(409, "Merge commit has no parent commit to revert against")
        parent_sha = parents[0]["sha"]

        cmp_res = await _gh(
            access,
            "GET",
            f"/compare/{parent_sha}...{merge_sha}",
            permission={"contents": "read"},
        )
        if cmp_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {cmp_res.status_code} comparing merge commit changes"
            )
        changed_files = cmp_res.json().get("files") or []
        if not changed_files:
            raise HTTPException(409, "Merge commit contains no file changes to revert")

        ref_res = await _gh(
            access,
            "GET",
            "/git/ref/heads/" + quote(base_ref, safe="/"),
            permission={"contents": "read"},
        )
        if ref_res.status_code == 404:
            raise HTTPException(409, f"Base branch '{base_ref}' not found on GitHub")
        if ref_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {ref_res.status_code} reading base branch '{base_ref}'"
            )
        base_tip_sha = ref_res.json()["object"]["sha"]

        base_commit_res = await _gh(
            access, "GET", f"/git/commits/{base_tip_sha}", permission={"contents": "read"}
        )
        if base_commit_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {base_commit_res.status_code} reading base tip commit"
            )
        base_tree_sha = base_commit_res.json()["tree"]["sha"]

        parent_tree_res = await _gh(
            access,
            "GET",
            f"/git/trees/{parent_sha}?recursive=1",
            permission={"contents": "read"},
        )
        base_tree_res = await _gh(
            access,
            "GET",
            f"/git/trees/{base_tip_sha}?recursive=1",
            permission={"contents": "read"},
        )
        if parent_tree_res.status_code >= 400 or base_tree_res.status_code >= 400:
            raise RollbackGitHubError("GitHub failed reading repository trees for revert")

        parent_blobs = {
            item["path"]: item
            for item in (parent_tree_res.json().get("tree") or [])
            if item.get("type") == "blob"
        }
        base_blobs = {
            item["path"]: item
            for item in (base_tree_res.json().get("tree") or [])
            if item.get("type") == "blob"
        }

        tree_entries: list[dict[str, Any]] = []
        for f in changed_files:
            path = f["filename"]
            status = f.get("status", "modified")
            merged_blob_sha = f.get("sha")
            cur = base_blobs.get(path)
            if status == "added":
                if cur is not None and merged_blob_sha and cur["sha"] != merged_blob_sha:
                    raise HTTPException(
                        409,
                        f"Revert conflict: '{path}' was modified on '{base_ref}' after merge",
                    )
                tree_entries.append(
                    {"path": path, "mode": "100644", "type": "blob", "sha": None}
                )
            elif status == "removed":
                if cur is not None:
                    raise HTTPException(
                        409,
                        f"Revert conflict: '{path}' was recreated on '{base_ref}' after merge",
                    )
                prior = parent_blobs.get(path)
                if prior is None:
                    raise HTTPException(
                        409, f"Revert conflict: prior blob for '{path}' not found"
                    )
                tree_entries.append(
                    {
                        "path": path,
                        "mode": prior.get("mode", "100644"),
                        "type": "blob",
                        "sha": prior["sha"],
                    }
                )
            elif status == "renamed":
                prev_path = f.get("previous_filename")
                if cur is None or (merged_blob_sha and cur["sha"] != merged_blob_sha):
                    raise HTTPException(
                        409,
                        f"Revert conflict: '{path}' changed on '{base_ref}' after merge",
                    )
                if not prev_path or prev_path in base_blobs:
                    raise HTTPException(
                        409,
                        f"Revert conflict: original path '{prev_path}' already exists on '{base_ref}'",
                    )
                prior = parent_blobs.get(prev_path)
                if prior is None:
                    raise HTTPException(
                        409, f"Revert conflict: prior blob for '{prev_path}' not found"
                    )
                tree_entries.append(
                    {"path": path, "mode": "100644", "type": "blob", "sha": None}
                )
                tree_entries.append(
                    {
                        "path": prev_path,
                        "mode": prior.get("mode", "100644"),
                        "type": "blob",
                        "sha": prior["sha"],
                    }
                )
            else:
                if cur is None or (merged_blob_sha and cur["sha"] != merged_blob_sha):
                    raise HTTPException(
                        409,
                        f"Revert conflict: '{path}' was modified on '{base_ref}' after merge",
                    )
                prior = parent_blobs.get(path)
                if prior is None:
                    raise HTTPException(
                        409, f"Revert conflict: prior blob for '{path}' not found"
                    )
                tree_entries.append(
                    {
                        "path": path,
                        "mode": prior.get("mode", "100644"),
                        "type": "blob",
                        "sha": prior["sha"],
                    }
                )

        new_tree_res = await _gh(
            access,
            "POST",
            "/git/trees",
            permission={"contents": "write"},
            payload={"base_tree": base_tree_sha, "tree": tree_entries},
        )
        if new_tree_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {new_tree_res.status_code} creating revert tree"
            )
        new_tree_sha = new_tree_res.json()["sha"]

        new_commit_res = await _gh(
            access,
            "POST",
            "/git/commits",
            permission={"contents": "write"},
            payload={
                "message": f"{pr_title}\n\nThis reverts commit {merge_sha}.",
                "tree": new_tree_sha,
                "parents": [base_tip_sha],
            },
        )
        if new_commit_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {new_commit_res.status_code} creating revert commit"
            )
        new_commit_sha = new_commit_res.json()["sha"]

        pr_tag = str(receipt.pr_number) if receipt.pr_number else merge_sha[:7]
        revert_branch = f"repohive/revert/pr-{pr_tag}-{str(receipt.id)[:8]}"
        new_ref_res = await _gh(
            access,
            "POST",
            "/git/refs",
            permission={"contents": "write"},
            payload={"ref": f"refs/heads/{revert_branch}", "sha": new_commit_sha},
        )
        if new_ref_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {new_ref_res.status_code} creating revert branch '{revert_branch}'"
            )

        pr_res = await _gh(
            access,
            "POST",
            "/pulls",
            permission={"pull_requests": "write"},
            payload={
                "title": pr_title,
                "head": revert_branch,
                "base": base_ref,
                "body": f"Automated 1-click rollback reverting commit {merge_sha} via RepoHive receipt `{receipt.id}`.",
            },
        )
        if pr_res.status_code >= 400:
            raise RollbackGitHubError(
                f"GitHub returned {pr_res.status_code} opening revert pull request"
            )
        return pr_res.json().get("html_url") or f"https://github.com/{repo.full_name}/pulls"
    except RollbackGitHubError as exc:
        raise HTTPException(502, f"Rollback failed on GitHub: {exc}") from exc

async def _perform_github_rollback(
    request: Request, s: Session, receipt: WriteActionReceipt, strategy: str
) -> str | None:
    """Carry out the rollback on GitHub. Raises HTTPException without touching the receipt on failure."""
    if strategy == "restore_policy":
        snaps = (
            await s.scalars(
                scoped(s, PolicySnapshot)
                .where(PolicySnapshot.repo_id == receipt.repo_id)
                .order_by(desc(PolicySnapshot.version))
                .limit(2)
            )
        ).all()
        if len(snaps) < 2:
            raise HTTPException(
                409,
                "No prior policy snapshot exists for this repository to restore",
            )
        await _apply_policy_snapshot_restore(
            s,
            request,
            receipt.repo_id,
            snaps[1],
            note=f"Rolled back to policy v{snaps[1].version} via receipt {receipt.id}",
        )
        return None

    if strategy not in {"close_pr_delete_branch", "revert_merged_pr"}:
        raise HTTPException(
            400,
            f"Unknown rollback strategy '{strategy}'",
        )
    repo = await lookup(s, Repository, receipt.repo_id)
    installation = await lookup(s, GithubInstallation, repo.installation_id)
    if installation.suspended_at:
        raise HTTPException(409, "GitHub App installation is suspended; cannot roll back on GitHub")
    access = request.app.state.access(installation, repo)
    if strategy == "revert_merged_pr":
        return await _perform_revert_merged_pr(access, repo, receipt)

    pr_url: str | None = None
    branch = receipt.branch_name
    base_ref: str | None = None
    try:
        if receipt.pr_number:
            got = await _gh(
                access, "GET", f"/pulls/{receipt.pr_number}", permission={"pull_requests": "read"}
            )
            if got.status_code == 404:
                raise HTTPException(404, f"Pull request #{receipt.pr_number} not found on GitHub")
            if got.status_code >= 400:
                raise RollbackGitHubError(
                    f"GitHub returned {got.status_code} reading the pull request"
                )
            pr = got.json()
            pr_url = (
                pr.get("html_url")
                or f"https://github.com/{repo.full_name}/pull/{receipt.pr_number}"
            )
            if pr.get("merged") or pr.get("merged_at"):
                raise HTTPException(
                    409,
                    f"Pull request #{receipt.pr_number} is already merged; closing it cannot undo the merge",
                )
            head = pr.get("head") or {}
            head_repo = (head.get("repo") or {}).get("full_name")
            if head_repo and head_repo.lower() != repo.full_name.lower():
                raise HTTPException(409, "Pull request head is on a fork; refusing to roll back")
            base_ref = (pr.get("base") or {}).get("ref")
            branch = head.get("ref") or branch
            if branch and branch in ({repo.default_branch, base_ref} - {None}):
                raise HTTPException(
                    409, f"Refusing to delete protected branch '{branch}' on {repo.full_name}"
                )
            if pr.get("state") != "closed":
                closed = await _gh(
                    access,
                    "PATCH",
                    f"/pulls/{receipt.pr_number}",
                    permission={"pull_requests": "write"},
                    payload={"state": "closed"},
                )
                if closed.status_code >= 400:
                    raise RollbackGitHubError(
                        f"GitHub returned {closed.status_code} closing pull request #{receipt.pr_number}"
                    )

        if branch:
            protected = {repo.default_branch, base_ref} - {None}
            if branch in protected:
                raise HTTPException(
                    409, f"Refusing to delete protected branch '{branch}' on {repo.full_name}"
                )
            ref_path = "/git/refs/heads/" + quote(branch, safe="/")
            deleted = await _gh(access, "DELETE", ref_path, permission={"contents": "write"})
            if deleted.status_code >= 400 and not _ref_missing(deleted):
                raise RollbackGitHubError(
                    f"GitHub returned {deleted.status_code} deleting branch '{branch}'"
                )
    except RollbackGitHubError as exc:
        raise HTTPException(502, f"Rollback failed on GitHub: {exc}") from exc
    return pr_url


CONSOLE_DECISION = "console_decision"
CONSOLE_DECISION_NOTE = "console_decision_note"
CONSOLE_APPROVER = "console_approver"
_APPROVAL_STEPS = (JournalSeq.BASE_POLICY, JournalSeq.PROPOSAL, JournalSeq.VERIFY, JournalSeq.WRITE)


async def _approval_steps(s: Session, run_ids: list[UUID]) -> dict[UUID, dict[int, RunStep]]:
    steps: dict[UUID, dict[int, RunStep]] = {}
    if not run_ids:
        return steps
    rows = await s.scalars(
        scoped(s, RunStep).where(
            RunStep.run_id.in_(run_ids), RunStep.seq.in_([int(q) for q in _APPROVAL_STEPS])
        )
    )
    for step in rows.all():
        steps.setdefault(step.run_id, {})[step.seq] = step
    return steps


def _gate_waiting(run: AgentRun, steps: dict[int, RunStep]) -> bool:
    """True when the workflow checkpoints show the run paused at the write approval gate."""
    policy = steps.get(JournalSeq.BASE_POLICY)
    verify = steps.get(JournalSeq.VERIFY)
    return (
        run.status == RunStatus.VERIFYING
        and policy is not None
        and bool((policy.output or {}).get("require_approval"))
        and verify is not None
        and (verify.output or {}).get("status") in {"passed", "skipped"}
        and JournalSeq.WRITE not in steps
    )


def _recorded_decision(
    rep: dict[str, Any], steps: dict[int, RunStep]
) -> Literal["approved", "rejected"] | None:
    recorded = rep.get("decision")
    policy = steps.get(JournalSeq.BASE_POLICY)
    if recorded not in {"approved", "rejected"} and policy is not None:
        recorded = (policy.output or {}).get(CONSOLE_DECISION)
    return recorded if recorded in {"approved", "rejected"} else None


def _small_model_warning_text(model: str | None) -> str | None:
    if not model:
        return None
    low = model.lower()
    if any(tok in low for tok in ("mini", "nano", "haiku", "flash-lite", "small", "7b", "8b")):
        return (
            f"This run used a small model ({model}), which may produce lower-quality patches. "
            "Review the diff carefully or switch to a stronger model in LLM Settings."
        )
    return None


def _approval_item(
    run: AgentRun,
    repo_full_name: str,
    rep: dict[str, Any],
    decision: Literal["pending", "approved", "rejected"],
    steps: dict[int, RunStep] | None = None,
) -> ApprovalItemDTO:
    steps = steps or {}
    proposal_step = steps.get(JournalSeq.PROPOSAL)
    proposal_out = proposal_step.output if proposal_step and isinstance(proposal_step.output, dict) else {}
    proposal_rep = proposal_out.get("report") if isinstance(proposal_out.get("report"), dict) else {}
    patch = rep.get("patch") or proposal_rep.get("patch") or proposal_out.get("patch")
    files_changed = rep.get("files_changed") or proposal_rep.get("files_changed") or list((proposal_out.get("changes") or {}).keys())
    if not isinstance(files_changed, list):
        files_changed = []
    policy_step = steps.get(JournalSeq.BASE_POLICY)
    policy_out = policy_step.output if policy_step and isinstance(policy_step.output, dict) else {}
    decision_note = rep.get("decision_note") or policy_out.get(CONSOLE_DECISION_NOTE)
    model_used = getattr(run, "model", None) or proposal_out.get("model") or rep.get("model")
    diff_summary = rep.get("diff_summary")
    if not diff_summary:
        if files_changed:
            diff_summary = f"{len(files_changed)} file(s) changed: {', '.join(str(f) for f in files_changed[:5])}"
        elif patch:
            diff_summary = f"Patch ready ({len(str(patch).splitlines())} diff lines)"
        else:
            diff_summary = "Verified diff ready for GitHub write gate"
    verification = rep.get("verification")
    checks = rep.get("checks")
    if not checks and isinstance(verification, str):
        checks = [f"Sandbox verification {verification}"]
    return ApprovalItemDTO(
        run_id=run.id,
        repo_id=run.repo_id,
        repo_full_name=repo_full_name,
        agent=run.agent,  # type: ignore[arg-type]
        trigger=run.trigger,
        status=run.status,
        base_sha=run.base_sha,
        summary=str(rep.get("summary") or f"{run.agent} run awaiting approval"),
        diff_summary=str(diff_summary),
        verify_passed=bool(rep.get("verify_passed", verification in {None, "passed", "skipped"})),
        checks=list(checks or []),
        created_at=run.started_at or datetime.now(UTC),
        decision=decision,
        patch=str(patch) if isinstance(patch, str) and patch else None,
        files_changed=[str(f) for f in files_changed],
        model=str(model_used) if model_used else None,
        small_model_warning=_small_model_warning_text(str(model_used) if model_used else None),
        decision_note=str(decision_note) if decision_note else None,
    )


@router.get("/approvals", response_model=list[ApprovalItemDTO])
async def list_approvals(
    s: Session,
    status: Literal["pending", "decided", "all"] = Query(default="all"),
):
    repos_map = {r.id: r.full_name for r in (await s.scalars(scoped(s, Repository))).all()}
    runs = (
        await s.scalars(
            scoped(s, AgentRun).order_by(desc(AgentRun.started_at), desc(AgentRun.id)).limit(100)
        )
    ).all()
    steps_by_run = await _approval_steps(s, [run.id for run in runs])
    items: list[ApprovalItemDTO] = []
    for run in runs:
        rep = run.report if isinstance(run.report, dict) else {}
        steps = steps_by_run.get(run.id, {})
        recorded = _recorded_decision(rep, steps)
        demo_pending = bool(rep.get("awaiting_approval")) or rep.get("decision") == "pending"
        if recorded is None and not demo_pending and not _gate_waiting(run, steps):
            continue
        item_decision: Literal["pending", "approved", "rejected"] = recorded or "pending"
        if status == "pending" and item_decision != "pending":
            continue
        if status == "decided" and item_decision == "pending":
            continue
        items.append(
            _approval_item(
                run,
                repos_map.get(run.repo_id, str(run.repo_id)),
                rep,
                item_decision,
                steps,
            )
        )
    return items


class ApprovalDecisionInput(Contract):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=240)


async def _console_approver(request: Request, s: Session, repo: Repository) -> str:
    """The signed-in maintainer's GitHub login, which the write gate re-checks before pushing."""
    uid = getattr(request.state, "user_id", None)
    user = await s.get(User, uid) if uid else None
    login = user.github_login if user else None
    if not uid:
        raise HTTPException(
            403,
            "Approving requires a signed-in user session; API tokens cannot approve held runs",
        )
    if not login:
        raise HTTPException(
            403,
            "Your account has no linked GitHub login. Sign in with the GitHub account that has "
            "write access to this repository, using the same email address, then approve again. "
            "You can still reject this run.",
        )
    installation = await lookup(s, GithubInstallation, repo.installation_id)
    if not repo.enabled or installation.suspended_at:
        raise HTTPException(403, "Repository or installation disabled")
    try:
        allowed = await request.app.state.access(installation, repo).can_push(login)
    except Exception as exc:
        raise HTTPException(503, "Could not verify maintainer access on GitHub") from exc
    if not allowed:
        raise HTTPException(
            403,
            f"GitHub user @{login} does not have write access to {repo.full_name}; "
            "only collaborators with write, maintain, or admin permission can approve this run",
        )
    return login


@router.post(
    "/approvals/{run_id}/decision",
    response_model=ApprovalItemDTO,
    dependencies=[require_maintainer],
)
async def decide_approval(
    run_id: UUID,
    data: ApprovalDecisionInput,
    request: Request,
    s: Session,
):
    # Deciding a held run is a safety control, not a paid feature: any workspace
    # whose bot paused for approval must be able to approve or reject it.
    run = await s.scalar(scoped(s, AgentRun).where(AgentRun.id == run_id).with_for_update())
    if run is None:
        raise HTTPException(404, "Run not found")
    repo = await lookup(s, Repository, run.repo_id)
    rep = dict(run.report) if isinstance(run.report, dict) else {}
    steps = (await _approval_steps(s, [run.id])).get(run.id, {})
    if _recorded_decision(rep, steps) is not None:
        raise HTTPException(409, "This run was already decided")
    if run.status == RunStatus.CANCELED:
        raise HTTPException(409, "Run canceled")

    gate_waiting = _gate_waiting(run, steps)
    demo_waiting = bool(rep.get("awaiting_approval")) or rep.get("decision") == "pending"
    if not gate_waiting and not demo_waiting:
        raise HTTPException(409, "This run is not waiting for approval")

    approve = data.decision == "approve"
    starter = request.app.state.starter
    signaled = False
    approver: str | None = None
    if gate_waiting:
        if approve:
            approver = await _console_approver(request, s, repo)
        try:
            if approve:
                await starter.approve(run.workflow_id, approver)
            else:
                await starter.cancel(run.workflow_id)
            signaled = True
        except WorkflowNotRunning:
            signaled = False
        except WorkflowUnavailable as exc:
            raise HTTPException(
                503, "Workflow service unavailable; the decision was not recorded"
            ) from exc
        except AttributeError as exc:
            raise HTTPException(
                503, "Workflow service unavailable; the decision was not recorded"
            ) from exc
        if not signaled and not demo_waiting:
            raise HTTPException(409, "No paused workflow is waiting for this run")

    decision: Literal["approved", "rejected"] = "approved" if approve else "rejected"
    if signaled:
        # The workflow owns the run from here: on approval it performs the GitHub write
        # and records the final status, so do not finish the run or invent a receipt.
        policy = steps[JournalSeq.BASE_POLICY]
        policy.output = {
            **(policy.output or {}),
            CONSOLE_DECISION: decision,
            CONSOLE_DECISION_NOTE: data.note,
            **({CONSOLE_APPROVER: approver} if approver else {}),
        }
        if not approve:
            run.status, run.finished_at = RunStatus.CANCELED, datetime.now(UTC)
            dispatch = await s.scalar(
                scoped(s, RunStep).where(
                    RunStep.run_id == run.id, RunStep.seq == JournalSeq.DISPATCH
                )
            )
            if dispatch:
                dispatch.output = {**(dispatch.output or {}), "canceled": True}
    elif approve:
        # Demo or stale console record with no workflow behind it: record locally.
        run.status = RunStatus.DONE
        run.finished_at = datetime.now(UTC)
        rep["decision"] = "approved"
        rep["awaiting_approval"] = False
        rep["decision_note"] = data.note
        s.add(
            WriteActionReceipt(
                tenant_id=s.info["tenant_id"],
                run_id=run.id,
                repo_id=repo.id,
                repo_full_name=repo.full_name,
                action_type="pr_opened",
                pr_number=200 + (run.id.int % 500),
                branch_name=f"repohive/{run.agent}-{str(run.id)[:6]}",
                base_sha=run.base_sha,
                head_sha=uuid4().hex + uuid4().hex[:8],
                status="active",
            )
        )
        run.report = rep
    else:
        run.status = RunStatus.CANCELED
        run.finished_at = datetime.now(UTC)
        rep["decision"] = "rejected"
        rep["awaiting_approval"] = False
        rep["decision_note"] = data.note
        run.report = rep

    uid, email = await _actor_info(request, s)
    verb = "Approved" if approve else "Rejected"
    if signaled and approve:
        verb = "Approved; workflow resumed to push"
    elif not signaled and approve:
        verb = "Approved & pushed"
    await record_audit_log(
        s,
        actor_user_id=uid,
        actor_email=email,
        action=f"approval.{decision}",
        resource_type="agent_run",
        resource_id=str(run.id),
        summary=f"{verb} {run.agent} run on {repo.full_name}",
        metadata={
            "run_id": str(run.id),
            "decision": data.decision,
            "note": data.note,
            "workflow_signaled": signaled,
            **({"approver": approver} if approver else {}),
        },
    )
    await s.flush()
    return _approval_item(run, repo.full_name, rep, decision, steps)
