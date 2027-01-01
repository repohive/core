from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from .core import AgentName, Contract, Mode, Plan, RunStatus

type FeatureStage = Literal["ga", "beta_opt_in", "allowlist_tenants", "alpha"]
type FeatureCategory = Literal["agents", "ops", "governance"]


class TenantDTO(Contract):
    id: UUID
    slug: str
    mode: Mode
    plan: Plan
    suspended: bool = False
    suspended_reason: str | None = None
    stripe_customer_id: str | None = None
    stripe_subscription_id: str | None = None
    created_at: datetime


class InstallationSummaryDTO(Contract):
    id: UUID
    github_id: int
    account_login: str
    suspended_at: datetime | None = None
    configure_url: str | None = None


class InstallationDTO(InstallationSummaryDTO):
    tenant_id: UUID
    permissions: dict[str, Any]


class RepositoryDTO(Contract):
    id: UUID
    tenant_id: UUID
    installation_id: UUID
    github_id: int
    full_name: str
    default_branch: str
    is_private: bool
    enabled: bool
    paused: bool = False
    paused_reason: str | None = None
    activation_status: str = "not_activated"
    activation_checked_at: datetime | None = None
    activation_pr_url: str | None = None
    activation_error: str | None = None
    deployed_agents: dict[str, bool] = {}
    gated_agents_enabled: list[str] = []
    policy_summary: dict[str, Any] | None = None


class AgentRunDTO(Contract):
    id: UUID
    tenant_id: UUID
    repo_id: UUID
    task_id: UUID | None
    workflow_id: str
    agent: AgentName
    trigger: str
    base_sha: str
    status: RunStatus
    report: dict[str, Any] | None
    error_class: str | None = None
    error_message: str | None = None
    pr_url: str | None = None
    model: str | None = None
    started_at: datetime | None
    finished_at: datetime | None


class RunStepDTO(Contract):
    id: UUID
    tenant_id: UUID
    run_id: UUID
    seq: int
    kind: str
    input: dict[str, Any]
    output: dict[str, Any] | None
    cost_tokens: int


class PlanItemDTO(Contract):
    id: UUID
    tenant_id: UUID
    board_id: UUID
    position: int
    title: str
    file_scope: list[str]
    depends_on: list[str]
    status: str


class UsageSummary(Contract):
    sandbox_seconds: Decimal
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal


class BillingCheckout(Contract):
    url: str | None
    session_id: str | None = None
    self_hosted: bool = False


class UserDTO(Contract):
    id: UUID
    email: str
    name: str
    github_login: str | None = None
    avatar_url: str | None = None
    email_verified: bool = False
    email_verified_at: datetime | None = None
    created_at: datetime


class SetupStepDTO(Contract):
    key: str
    label: str
    done: bool
    detail: str


class SetupItemDTO(Contract):
    key: str
    label: str
    configured: bool
    detail: str
    href: str


class SetupStatusDTO(Contract):
    github_configured: bool
    self_hosted: bool
    api_public_url: str
    cloud_github_app_configured: bool
    github_install_url: str | None
    github_installations: list[InstallationSummaryDTO]
    connected_repo_count: int
    github_connected: bool
    github_app_slug: str | None = None
    llm_configured: bool
    llm_mode: str
    repos_total: int
    repos_activated: int
    self_dogfood_active: bool
    self_dogfood_repo: str | None = None
    completed: bool
    steps: list[SetupStepDTO]
    items: list[SetupItemDTO] = []


class AuthResponseDTO(Contract):
    is_admin: bool = False
    user: UserDTO
    tenant: TenantDTO
    role: str
    access_token: str | None = None
    onboarding: SetupStatusDTO


class ProviderStatusDTO(Contract):
    provider: Literal["openai", "anthropic", "openrouter"]
    configured: bool = False
    last4: str | None = None
    key_hint: str | None = None
    status: Literal["not_set", "saved", "verified", "failed"] = "not_set"
    verified_at: datetime | None = None
    last_error: str | None = None


class WorkspaceSettingsDTO(Contract):
    tenant_id: UUID
    github_app_id: str | None = None
    github_app_slug: str | None = None
    github_private_key_configured: bool = False
    github_private_key_hint: str | None = None
    github_webhook_secret_configured: bool = False
    github_webhook_secret_hint: str | None = None
    llm_mode: str = "byok"
    default_model: str = "openai/gpt-4o-mini"
    fallback_models: list[str] = []
    openai_configured: bool = False
    openai_key_hint: str | None = None
    anthropic_configured: bool = False
    anthropic_key_hint: str | None = None
    openrouter_configured: bool = False
    openrouter_key_hint: str | None = None
    providers: list[ProviderStatusDTO] = []
    default_model_provider: str | None = None
    default_model_is_small: bool = False
    default_model_warning: str | None = None
    run_token_budget: int | None = None
    sandbox_driver: str = "docker"
    max_concurrency: int = 4
    self_dogfood_repo: str | None = None
    global_kill_switch: bool = False
    kill_switch_reason: str | None = None
    killed_at: datetime | None = None
    default_require_approval: bool = False
    updated_at: datetime | None = None


class GeneratedFileDTO(Contract):
    path: str
    content: str


class DeployBotsResponseDTO(Contract):
    repo_id: UUID
    full_name: str
    dry_run: bool
    status: str
    pr_url: str | None = None
    branch: str
    self_dogfood: bool
    policy: dict[str, Any]
    environment: dict[str, Any]
    files: list[GeneratedFileDTO]
    gated_agents: list[str] = []
    message: str


class ContactResponseDTO(Contract):
    id: UUID
    status: str
    created_at: datetime


class ResolvedFeatureDTO(Contract):
    key: str
    name: str
    description: str
    category: FeatureCategory
    stage: FeatureStage
    min_plan: Plan
    required_plan: Plan
    allowed: bool
    source: str
    beta_eligible: bool = False
    beta_enabled: bool = False
    limit_value: int | None = None
    upgrade_url: str = "/dashboard/billing"


class AgentEntitlementDTO(Contract):
    agent: AgentName
    allowed: bool
    required_plan: str | None = None
    feature_key: str | None = None
    reason: str | None = None


class EntitlementsResponseDTO(Contract):
    tenant_id: UUID
    plan: Plan
    self_hosted: bool
    dev_plan_switch_enabled: bool
    limits: dict[str, int]
    features: dict[str, ResolvedFeatureDTO]
    feature_list: list[ResolvedFeatureDTO]
    agents: dict[str, AgentEntitlementDTO] = {}
    usage: dict[str, Any]


class AuditLogDTO(Contract):
    id: UUID
    tenant_id: UUID
    actor_user_id: UUID | None = None
    actor_email: str
    action: str
    resource_type: str
    resource_id: str | None = None
    summary: str
    metadata_json: dict[str, Any]
    created_at: datetime


class LogEntryDTO(Contract):
    id: str
    timestamp: datetime
    level: Literal["INFO", "WARN", "ERROR"]
    source: Literal["run", "sandbox", "step", "control"]
    run_id: UUID | None = None
    repo_id: UUID | None = None
    repo_full_name: str | None = None
    agent: str | None = None
    status: str | None = None
    step_seq: int | None = None
    kind: str
    message: str
    cost_tokens: int = 0
    metadata: dict[str, Any] = {}


class WebhookDeliveryDTO(Contract):
    id: UUID
    tenant_id: UUID
    delivery_id: str
    event: str
    repo_full_name: str | None = None
    status: str = "processed"
    error_message: str | None = None
    payload_json: dict[str, Any] | None = None
    replayed_count: int = 0
    received_at: datetime
    triggered_run_id: UUID | None = None
    replay_error: str | None = None


class WriteActionReceiptDTO(Contract):
    id: UUID
    tenant_id: UUID
    run_id: UUID | None = None
    repo_id: UUID
    repo_full_name: str
    action_type: Literal["pr_opened", "pr_merged", "commit_pushed", "policy_updated"]
    pr_number: int | None = None
    branch_name: str | None = None
    base_sha: str | None = None
    head_sha: str | None = None
    merge_commit_sha: str | None = None
    status: Literal["active", "rolled_back"]
    rolled_back_at: datetime | None = None
    rollback_pr_url: str | None = None
    rollback_reason: str | None = None
    created_at: datetime


class PolicySnapshotDTO(Contract):
    id: UUID
    tenant_id: UUID
    repo_id: UUID
    version: int
    policy_json: dict[str, Any]
    created_by_email: str
    note: str | None = None
    created_at: datetime


class KillSwitchStateDTO(Contract):
    active: bool
    reason: str | None = None
    killed_at: datetime | None = None
    default_require_approval: bool = False


class ApprovalItemDTO(Contract):
    run_id: UUID
    repo_id: UUID
    repo_full_name: str
    agent: AgentName
    trigger: str
    status: RunStatus
    base_sha: str
    summary: str
    diff_summary: str
    verify_passed: bool
    checks: list[str]
    created_at: datetime
    decision: Literal["pending", "approved", "rejected"]
    patch: str | None = None
    files_changed: list[str] = []
    model: str | None = None
    small_model_warning: str | None = None
    decision_note: str | None = None


class StackDetectionDTO(Contract):
    repo_id: UUID
    full_name: str
    stack: str
    base_image: str
    setup_commands: list[str] = []
    verify_setup: str | None = None
    verify_commands: list[str] = []
    network_allowlist: list[str] = []
    has_dependencies: bool = False
    has_lockfile: bool = False
    detected_files: list[str] = []
    reasons: list[str] = []


class PlanTaskDetailDTO(Contract):
    id: UUID
    board_id: UUID
    repo_id: UUID
    issue_number: int
    key: str
    position: int = 0
    title: str
    description: str | None = None
    file_scope: list[str] = []
    depends_on: list[str] = []
    status: str
    ready_to_build: bool = False
    blocked_by: list[str] = []
    latest_run_id: UUID | None = None
    latest_run_status: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    pr_merged: bool = False
    can_mark_done: bool = False


class PlanBoardSummaryDTO(Contract):
    id: UUID
    repo_id: UUID
    repo_full_name: str
    issue_number: int
    issue_title: str | None = None
    issue_url: str
    plan_run_id: UUID | None = None
    status: str
    auto_run_next: bool = False
    total_tasks: int = 0
    approved_tasks: int = 0
    done_tasks: int = 0
    in_progress_tasks: int = 0
    created_at: datetime | None = None


class PlanBoardDetailDTO(PlanBoardSummaryDTO):
    tasks: list[PlanTaskDetailDTO] = []
