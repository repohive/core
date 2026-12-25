from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from repohive_contracts.api import FeatureCategory, FeatureStage, ResolvedFeatureDTO
from repohive_contracts.core import Plan
from repohive_db import FeatureFlag, TenantBetaEnrollment, TenantEntitlementOverride
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class FeatureKey(StrEnum):
    # Agents
    AGENT_TRIAGE = "agent.triage"
    AGENT_REVIEW = "agent.review"
    AGENT_FIX = "agent.fix"
    AGENT_BUMP_DEPS = "agent.bump_deps"
    AGENT_REBASE_MERGE = "agent.rebase_merge"
    AGENT_PLAN_BUILD = "agent.plan_build"

    # Ops & Controls
    OPS_LIVE_LOGS = "ops.live_logs"
    OPS_WEBHOOK_REPLAY = "ops.webhook_replay"
    OPS_ROLLBACK_PR = "ops.rollback_pr"
    OPS_KILL_SWITCH = "ops.kill_switch"
    OPS_APPROVAL_GATES = "ops.approval_gates"
    OPS_SCHEDULED_RUNS = "ops.scheduled_runs"
    OPS_SLACK_ALERTS = "ops.slack_alerts"

    # Governance & Enterprise
    GOV_PRIVATE_REPOS = "gov.private_repos"
    GOV_BYOK = "gov.byok"
    GOV_AUDIT_LOG = "gov.audit_log"
    GOV_AUDIT_EXPORT = "gov.audit_export"
    GOV_CUSTOM_SANDBOX_DRIVER = "gov.custom_sandbox_driver"
    GOV_RBAC_ROLES = "gov.rbac_roles"
    GOV_SSO_SAML = "gov.sso_saml"


PLAN_ORDER: dict[Plan, int] = {
    Plan.FREE: 0,
    Plan.PRO: 1,
    Plan.TEAM: 2,
    Plan.ENTERPRISE: 3,
}


@dataclass(frozen=True)
class PlanLimits:
    max_repos: int
    sandbox_minutes: int
    log_retention_days: int
    concurrency: int


PLAN_LIMITS: dict[Plan, PlanLimits] = {
    Plan.FREE: PlanLimits(
        max_repos=2,
        sandbox_minutes=60,
        log_retention_days=7,
        concurrency=1,
    ),
    Plan.PRO: PlanLimits(
        max_repos=10,
        sandbox_minutes=600,
        log_retention_days=30,
        concurrency=3,
    ),
    Plan.TEAM: PlanLimits(
        max_repos=9999,
        sandbox_minutes=3000,
        log_retention_days=90,
        concurrency=10,
    ),
    Plan.ENTERPRISE: PlanLimits(
        max_repos=99999,
        sandbox_minutes=20000,
        log_retention_days=365,
        concurrency=50,
    ),
}


@dataclass(frozen=True)
class FeatureDefinition:
    key: FeatureKey
    name: str
    description: str
    category: FeatureCategory
    min_plan: Plan
    stage: FeatureStage = "ga"
    beta_eligible_plans: frozenset[Plan] = frozenset()


FEATURE_CATALOG: dict[FeatureKey, FeatureDefinition] = {
    FeatureKey.AGENT_TRIAGE: FeatureDefinition(
        key=FeatureKey.AGENT_TRIAGE,
        name="Issue Triage Agent",
        description="Automatically classify, label, and route incoming GitHub issues.",
        category="agents",
        min_plan=Plan.FREE,
    ),
    FeatureKey.AGENT_REVIEW: FeatureDefinition(
        key=FeatureKey.AGENT_REVIEW,
        name="PR Review Agent",
        description="Automated code review, risk checks, and policy verification on PRs.",
        category="agents",
        min_plan=Plan.FREE,
    ),
    FeatureKey.AGENT_FIX: FeatureDefinition(
        key=FeatureKey.AGENT_FIX,
        name="Autonomous Fix Agent",
        description="Generate verified bug fixes and pull requests from issue reports.",
        category="agents",
        min_plan=Plan.FREE,
    ),
    FeatureKey.AGENT_BUMP_DEPS: FeatureDefinition(
        key=FeatureKey.AGENT_BUMP_DEPS,
        name="Dependency Bump Agent",
        description="Keep lockfiles and packages current with automated test verification.",
        category="agents",
        min_plan=Plan.PRO,
    ),
    FeatureKey.AGENT_REBASE_MERGE: FeatureDefinition(
        key=FeatureKey.AGENT_REBASE_MERGE,
        name="Rebase & Safe Auto-Merge",
        description="Automatically rebase stale PRs and merge when all policy gates pass.",
        category="agents",
        min_plan=Plan.PRO,
    ),
    FeatureKey.AGENT_PLAN_BUILD: FeatureDefinition(
        key=FeatureKey.AGENT_PLAN_BUILD,
        name="Plan & Multi-PR Build Agent",
        description="Decompose feature specs into dependency-ordered tasks and execute them.",
        category="agents",
        min_plan=Plan.TEAM,
    ),
    FeatureKey.OPS_LIVE_LOGS: FeatureDefinition(
        key=FeatureKey.OPS_LIVE_LOGS,
        name="Live Sandbox Log Streaming",
        description="Real-time SSE log streaming across agent runs and sandbox executions.",
        category="ops",
        min_plan=Plan.PRO,
    ),
    FeatureKey.OPS_WEBHOOK_REPLAY: FeatureDefinition(
        key=FeatureKey.OPS_WEBHOOK_REPLAY,
        name="1-Click Webhook Replay",
        description="Inspect raw GitHub webhook payloads and replay failed deliveries safely.",
        category="ops",
        min_plan=Plan.PRO,
    ),
    FeatureKey.OPS_ROLLBACK_PR: FeatureDefinition(
        key=FeatureKey.OPS_ROLLBACK_PR,
        name="1-Click PR Rollback & Revert",
        description="Close open agent PRs, delete branches, or open revert PRs from receipts.",
        category="ops",
        min_plan=Plan.PRO,
    ),
    FeatureKey.OPS_SLACK_ALERTS: FeatureDefinition(
        key=FeatureKey.OPS_SLACK_ALERTS,
        name="Slack & Discord Incident Alerts",
        description="Push run failures, approval prompts, and rollback notices to team chat.",
        category="ops",
        min_plan=Plan.PRO,
    ),
    FeatureKey.OPS_SCHEDULED_RUNS: FeatureDefinition(
        key=FeatureKey.OPS_SCHEDULED_RUNS,
        name="Scheduled Maintenance Windows",
        description="Cron-scheduled dependency sweeps and nightly repo hygiene runs (Beta).",
        category="ops",
        min_plan=Plan.ENTERPRISE,
        stage="beta_opt_in",
        beta_eligible_plans=frozenset({Plan.TEAM, Plan.ENTERPRISE}),
    ),
    FeatureKey.OPS_APPROVAL_GATES: FeatureDefinition(
        key=FeatureKey.OPS_APPROVAL_GATES,
        name="Human Approval Gates",
        description="Pause risky agent runs before GitHub writes for human diff approval.",
        category="ops",
        min_plan=Plan.TEAM,
    ),
    FeatureKey.OPS_KILL_SWITCH: FeatureDefinition(
        key=FeatureKey.OPS_KILL_SWITCH,
        name="Global Emergency Kill Switch",
        description="Immediately halt all scheduled, webhook, and in-flight agent runs workspace-wide.",
        category="ops",
        min_plan=Plan.TEAM,
    ),
    FeatureKey.GOV_PRIVATE_REPOS: FeatureDefinition(
        key=FeatureKey.GOV_PRIVATE_REPOS,
        name="Private Repositories",
        description="Connect and automate private GitHub repositories with zero-credential sandboxes.",
        category="governance",
        min_plan=Plan.PRO,
    ),
    FeatureKey.GOV_BYOK: FeatureDefinition(
        key=FeatureKey.GOV_BYOK,
        name="Bring Your Own LLM Keys (BYOK)",
        description="Route through your own encrypted OpenAI, Anthropic, or OpenRouter keys.",
        category="governance",
        min_plan=Plan.FREE,
    ),
    FeatureKey.GOV_AUDIT_LOG: FeatureDefinition(
        key=FeatureKey.GOV_AUDIT_LOG,
        name="Workspace Audit Trail",
        description="Immutable 90-day log of bot toggles, approvals, rollbacks, and key updates.",
        category="governance",
        min_plan=Plan.TEAM,
    ),
    FeatureKey.GOV_RBAC_ROLES: FeatureDefinition(
        key=FeatureKey.GOV_RBAC_ROLES,
        name="Multi-Seat RBAC Roles",
        description="Assign owner, maintainer, and viewer permissions across your engineering org.",
        category="governance",
        min_plan=Plan.TEAM,
    ),
    FeatureKey.GOV_CUSTOM_SANDBOX_DRIVER: FeatureDefinition(
        key=FeatureKey.GOV_CUSTOM_SANDBOX_DRIVER,
        name="Custom ECS / Self-Hosted Runners",
        description="Dispatch agent sandboxes to your own AWS ECS Fargate or E2B clusters (Beta).",
        category="governance",
        min_plan=Plan.ENTERPRISE,
        stage="beta_opt_in",
        beta_eligible_plans=frozenset({Plan.TEAM, Plan.ENTERPRISE}),
    ),
    FeatureKey.GOV_AUDIT_EXPORT: FeatureDefinition(
        key=FeatureKey.GOV_AUDIT_EXPORT,
        name="SIEM & CSV Audit Export",
        description="Export 365-day audit logs as signed CSV/JSON bundles for compliance.",
        category="governance",
        min_plan=Plan.ENTERPRISE,
    ),
    FeatureKey.GOV_SSO_SAML: FeatureDefinition(
        key=FeatureKey.GOV_SSO_SAML,
        name="SAML SSO & SCIM Provisioning",
        description="Enterprise single sign-on with Okta, Azure AD, or Google Workspace.",
        category="governance",
        min_plan=Plan.ENTERPRISE,
    ),
}


def plan_includes(current: Plan, required: Plan) -> bool:
    return PLAN_ORDER[current] >= PLAN_ORDER[required]


def _self_hosted_license_mode() -> str:
    return os.getenv("REPOHIVE_LICENSE_TIER", "community").strip().lower()


async def resolve_all_entitlements(
    s: AsyncSession,
    *,
    plan: Plan,
    is_self_hosted: bool = False,
) -> dict[str, ResolvedFeatureDTO]:
    """Resolve every feature in FEATURE_CATALOG via 4-layer precedence:
    1. Self-hosted license override (community unlocks every GA feature; enterprise also unlocks beta)
    2. Per-tenant admin overrides (TenantEntitlementOverride with optional expires_at)
    3. Beta / Early-Access flags (FeatureFlag + TenantBetaEnrollment)
    4. Subscription plan baseline (PLAN_ORDER)
    """
    tid = s.info["tenant_id"]
    now = datetime.now(UTC)

    db_flags = {
        row.key: row for row in (await s.scalars(select(FeatureFlag))).all()
    }
    enrollments = {
        row.feature_key: row
        for row in (
            await s.scalars(
                select(TenantBetaEnrollment).where(TenantBetaEnrollment.tenant_id == tid)
            )
        ).all()
    }
    overrides = {
        row.feature_key: row
        for row in (
            await s.scalars(
                select(TenantEntitlementOverride).where(
                    TenantEntitlementOverride.tenant_id == tid
                )
            )
        ).all()
    }

    license_tier = _self_hosted_license_mode()
    resolved: dict[str, ResolvedFeatureDTO] = {}

    for key, base in FEATURE_CATALOG.items():
        flag = db_flags.get(key.value)
        stage: FeatureStage = flag.stage if flag else base.stage  # type: ignore[assignment]
        min_plan = flag.min_plan if flag else base.min_plan
        beta_plans = (
            frozenset(Plan(p) for p in flag.beta_eligible_plans_json)
            if flag and flag.beta_eligible_plans_json
            else base.beta_eligible_plans
        )
        beta_eligible = stage == "beta_opt_in" and plan in beta_plans
        enrollment = enrollments.get(key.value)
        beta_enabled = bool(enrollment and enrollment.enabled)

        # Layer 4: Plan baseline
        allowed = plan_includes(plan, min_plan)
        source = "plan"
        limit_value: int | None = None

        # Layer 3: Beta opt-in flag
        if stage == "beta_opt_in":
            if allowed:
                source = "plan"
            elif beta_eligible and beta_enabled:
                allowed = True
                source = "beta"
            else:
                allowed = False
                source = "beta_locked" if beta_eligible else "plan_locked"
        elif stage == "alpha":
            allowed = False
            source = "alpha_locked"

        # Layer 1: Self-hosted license
        if is_self_hosted:
            if license_tier == "enterprise" and stage != "alpha":
                allowed = True
                source = "self_hosted_enterprise"
            elif stage == "ga":
                # Community self-hosted MIT installs get every shipped (GA) feature,
                # including Team-level approval gates, so held runs can be approved.
                if not allowed or source == "plan":
                    source = "self_hosted_community"
                allowed = True

        # Layer 2: Per-tenant override (highest precedence when active)
        override = overrides.get(key.value)
        if override is not None:
            exp = override.expires_at
            if exp is not None and exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp is None or exp > now:
                allowed = override.allowed
                limit_value = override.limit_value
                source = "tenant_override"

        resolved[key.value] = ResolvedFeatureDTO(
            key=key.value,
            name=flag.name if flag else base.name,
            description=flag.description if flag else base.description,
            category=base.category,
            stage=stage,
            min_plan=min_plan,
            required_plan=min_plan,
            allowed=allowed,
            source=source,
            beta_eligible=beta_eligible,
            beta_enabled=beta_enabled,
            limit_value=limit_value,
            upgrade_url="/dashboard/billing",
        )

    return resolved
