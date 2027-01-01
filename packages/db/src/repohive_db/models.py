from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from repohive_contracts.core import Mode, Plan, RunStatus
from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    Numeric,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

type Document = dict[str, Any]
JsonType = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class Identity:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)


class Scoped(Identity):
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)


def tenant_fk(column: str, parent: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(["tenant_id", column], [f"{parent}.tenant_id", f"{parent}.id"])


class Tenant(Identity, Base):
    __tablename__ = "tenants"
    slug: Mapped[str] = mapped_column(unique=True)
    mode: Mapped[Mode] = mapped_column(default=Mode.CLOUD)
    plan: Mapped[Plan] = mapped_column(default=Plan.FREE)
    suspended_at: Mapped[datetime | None]
    suspended_reason: Mapped[str | None] = mapped_column(Text)
    stripe_customer_id: Mapped[str | None] = mapped_column(unique=True)
    stripe_subscription_id: Mapped[str | None] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    @property
    def suspended(self) -> bool:
        return self.suspended_at is not None


class GithubInstallation(Scoped, Base):
    __tablename__ = "github_installations"
    github_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    account_login: Mapped[str]
    permissions: Mapped[Document] = mapped_column(JsonType)
    suspended_at: Mapped[datetime | None]
    __table_args__ = (UniqueConstraint("tenant_id", "id"),)


class Repository(Scoped, Base):
    __tablename__ = "repositories"
    installation_id: Mapped[UUID]
    github_id: Mapped[int] = mapped_column(BigInteger)
    full_name: Mapped[str]
    default_branch: Mapped[str]
    is_private: Mapped[bool]
    enabled: Mapped[bool] = mapped_column(default=False)
    paused: Mapped[bool] = mapped_column(default=False)
    paused_reason: Mapped[str | None] = mapped_column(default=None)
    activation_status: Mapped[str] = mapped_column(default="not_activated")
    activation_checked_at: Mapped[datetime | None] = mapped_column(default=None)
    activation_pr_url: Mapped[str | None] = mapped_column(default=None)
    activation_error: Mapped[str | None] = mapped_column(Text, default=None)
    deployed_agents_json: Mapped[Document | None] = mapped_column(JsonType, default=None)
    policy_summary_json: Mapped[Document | None] = mapped_column(JsonType, default=None)
    __table_args__ = (
        tenant_fk("installation_id", "github_installations"),
        UniqueConstraint("tenant_id", "github_id"),
        UniqueConstraint("tenant_id", "id"),
    )


class RepoConfig(Scoped, Base):
    __tablename__ = "repo_configs"
    repo_id: Mapped[UUID]
    base_sha: Mapped[str]
    policy_json: Mapped[Document] = mapped_column(JsonType)
    skills_hash: Mapped[str]
    __table_args__ = (tenant_fk("repo_id", "repositories"), UniqueConstraint("repo_id", "base_sha"))


class PlanBoard(Scoped, Base):
    __tablename__ = "plan_boards"
    repo_id: Mapped[UUID]
    issue_number: Mapped[int]
    issue_title: Mapped[str | None] = mapped_column(default=None)
    plan_run_id: Mapped[UUID | None] = mapped_column(default=None)
    auto_run_next: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(default="pending_approval")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (
        tenant_fk("repo_id", "repositories"),
        UniqueConstraint("repo_id", "issue_number"),
        UniqueConstraint("tenant_id", "id"),
    )


class PlanItem(Scoped, Base):
    __tablename__ = "plan_tasks"
    board_id: Mapped[UUID]
    key: Mapped[str]
    position: Mapped[int]
    title: Mapped[str]
    description: Mapped[str | None] = mapped_column(Text, default=None)
    file_scope: Mapped[list[str]] = mapped_column(JsonType)
    depends_on: Mapped[list[str]] = mapped_column(JsonType)
    status: Mapped[str] = mapped_column(default="pending")
    pr_number: Mapped[int | None] = mapped_column(default=None)
    pr_url: Mapped[str | None] = mapped_column(default=None)
    pr_merged: Mapped[bool] = mapped_column(default=False)
    __table_args__ = (
        tenant_fk("board_id", "plan_boards"),
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("board_id", "position"),
        UniqueConstraint("board_id", "key"),
    )


class WebhookDelivery(Scoped, Base):
    __tablename__ = "webhook_deliveries"
    delivery_id: Mapped[str] = mapped_column(unique=True)
    event: Mapped[str]
    repo_full_name: Mapped[str | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="processed")
    error_message: Mapped[str | None] = mapped_column(Text, default=None)
    payload_json: Mapped[Document | None] = mapped_column(JsonType, default=None)
    replayed_count: Mapped[int] = mapped_column(default=0)
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (UniqueConstraint("tenant_id", "id"),)


class AgentRun(Scoped, Base):
    __tablename__ = "agent_runs"
    repo_id: Mapped[UUID]
    task_id: Mapped[UUID | None]
    delivery_id: Mapped[UUID | None]
    workflow_id: Mapped[str] = mapped_column(unique=True)
    agent: Mapped[str]
    trigger: Mapped[str]
    base_sha: Mapped[str]
    status: Mapped[RunStatus] = mapped_column(default=RunStatus.QUEUED)
    report: Mapped[Document | None] = mapped_column(JsonType, nullable=True)
    error_class: Mapped[str | None] = mapped_column(default=None)
    error_message: Mapped[str | None] = mapped_column(Text, default=None)
    pr_url: Mapped[str | None] = mapped_column(default=None)
    model: Mapped[str | None] = mapped_column(default=None)
    queued_at: Mapped[datetime | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    __table_args__ = (
        tenant_fk("repo_id", "repositories"),
        tenant_fk("task_id", "plan_tasks"),
        tenant_fk("delivery_id", "webhook_deliveries"),
        UniqueConstraint("delivery_id", "agent"),
        UniqueConstraint("tenant_id", "id"),
        Index("ix_runs_tenant_repo_status", "tenant_id", "repo_id", "status"),
    )


class RunStep(Scoped, Base):
    __tablename__ = "run_steps"
    run_id: Mapped[UUID]
    seq: Mapped[int]
    kind: Mapped[str]
    input: Mapped[Document] = mapped_column(JsonType)
    output: Mapped[Document | None] = mapped_column(JsonType, nullable=True)
    cost_tokens: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (tenant_fk("run_id", "agent_runs"), UniqueConstraint("run_id", "seq"))


class UsageLedger(Scoped, Base):
    __tablename__ = "usage_ledger"
    run_id: Mapped[UUID | None]
    meter: Mapped[str]
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 6))
    source: Mapped[str]
    event_key: Mapped[str | None]
    at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (
        tenant_fk("run_id", "agent_runs"),
        UniqueConstraint("tenant_id", "event_key", "meter"),
        Index("ix_usage_tenant_at", "tenant_id", "at"),
    )


class ProviderKey(Scoped, Base):
    __tablename__ = "provider_keys"
    provider: Mapped[str]
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    key_version: Mapped[str]
    __table_args__ = (UniqueConstraint("tenant_id", "provider"),)


class User(Identity, Base):
    __tablename__ = "users"
    email: Mapped[str] = mapped_column(unique=True, index=True)
    name: Mapped[str]
    password_hash: Mapped[str | None]
    github_login: Mapped[str | None] = mapped_column(unique=True)
    avatar_url: Mapped[str | None]
    default_tenant_id: Mapped[UUID | None] = mapped_column(ForeignKey("tenants.id"))
    email_verified_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class TenantMembership(Scoped, Base):
    __tablename__ = "tenant_memberships"
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(default="owner")
    __table_args__ = (UniqueConstraint("tenant_id", "user_id"),)


class UserSession(Scoped, Base):
    __tablename__ = "user_sessions"
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    expires_at: Mapped[datetime]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class WorkspaceSettings(Base):
    __tablename__ = "workspace_settings"
    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    github_app_id: Mapped[str | None]
    github_app_slug: Mapped[str | None]
    github_private_key_enc: Mapped[str | None]
    github_webhook_secret_enc: Mapped[str | None]
    llm_mode: Mapped[str] = mapped_column(default="byok")
    default_model: Mapped[str] = mapped_column(default="openai/gpt-4o-mini")
    fallback_models_json: Mapped[list[str]] = mapped_column(JsonType, default=list)
    openai_api_key_enc: Mapped[str | None]
    anthropic_api_key_enc: Mapped[str | None]
    openrouter_api_key_enc: Mapped[str | None]
    llm_provider_meta_json: Mapped[Document | None] = mapped_column(JsonType, default=None)
    run_token_budget: Mapped[int | None] = mapped_column(default=None)
    sandbox_driver: Mapped[str] = mapped_column(default="docker")
    max_concurrency: Mapped[int] = mapped_column(default=4)
    self_dogfood_repo: Mapped[str | None]
    global_kill_switch: Mapped[bool] = mapped_column(default=False)
    kill_switch_reason: Mapped[str | None] = mapped_column(default=None)
    killed_at: Mapped[datetime | None] = mapped_column(default=None)
    default_require_approval: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


class ContactSubmission(Identity, Base):
    __tablename__ = "contact_submissions"
    name: Mapped[str]
    email: Mapped[str]
    company: Mapped[str | None]
    topic: Mapped[str]
    message: Mapped[str]
    status: Mapped[str] = mapped_column(default="new", server_default="new")
    admin_notes: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AdminAuditLog(Identity, Base):
    __tablename__ = "admin_audit_logs"
    actor_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor_login: Mapped[str]
    action: Mapped[str] = mapped_column(index=True)
    target_type: Mapped[str]
    target_id: Mapped[str | None]
    details_json: Mapped[Document] = mapped_column(JsonType, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)


class FeatureFlag(Base):
    __tablename__ = "feature_flags"
    key: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    description: Mapped[str]
    category: Mapped[str]
    stage: Mapped[str] = mapped_column(default="ga")
    min_plan: Mapped[Plan] = mapped_column(default=Plan.FREE)
    beta_eligible_plans_json: Mapped[list[str]] = mapped_column(JsonType, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


class TenantBetaEnrollment(Scoped, Base):
    __tablename__ = "tenant_beta_enrollments"
    feature_key: Mapped[str] = mapped_column(index=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    enrolled_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (UniqueConstraint("tenant_id", "feature_key"),)


class TenantEntitlementOverride(Scoped, Base):
    __tablename__ = "tenant_entitlement_overrides"
    feature_key: Mapped[str] = mapped_column(index=True)
    allowed: Mapped[bool]
    limit_value: Mapped[int | None] = mapped_column(default=None)
    reason: Mapped[str | None] = mapped_column(default=None)
    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (UniqueConstraint("tenant_id", "feature_key"),)


class AuditLog(Scoped, Base):
    __tablename__ = "audit_logs"
    actor_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    actor_email: Mapped[str]
    action: Mapped[str] = mapped_column(index=True)
    resource_type: Mapped[str]
    resource_id: Mapped[str | None] = mapped_column(default=None)
    summary: Mapped[str]
    metadata_json: Mapped[Document] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)


class WriteActionReceipt(Scoped, Base):
    __tablename__ = "write_action_receipts"
    run_id: Mapped[UUID | None] = mapped_column(nullable=True)
    repo_id: Mapped[UUID]
    repo_full_name: Mapped[str]
    action_type: Mapped[str]
    pr_number: Mapped[int | None] = mapped_column(default=None)
    branch_name: Mapped[str | None] = mapped_column(default=None)
    base_sha: Mapped[str | None] = mapped_column(default=None)
    head_sha: Mapped[str | None] = mapped_column(default=None)
    merge_commit_sha: Mapped[str | None] = mapped_column(default=None)
    status: Mapped[str] = mapped_column(default="active")
    rolled_back_at: Mapped[datetime | None] = mapped_column(default=None)
    rollback_pr_url: Mapped[str | None] = mapped_column(default=None)
    rollback_reason: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)
    __table_args__ = (
        tenant_fk("repo_id", "repositories"),
        Index("ix_receipts_tenant_status", "tenant_id", "status"),
    )


class PolicySnapshot(Scoped, Base):
    __tablename__ = "policy_snapshots"
    repo_id: Mapped[UUID]
    version: Mapped[int]
    policy_json: Mapped[Document] = mapped_column(JsonType)
    created_by_email: Mapped[str]
    note: Mapped[str | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (
        tenant_fk("repo_id", "repositories"),
        UniqueConstraint("repo_id", "version"),
    )


class MobilePushToken(Scoped, Base):
    __tablename__ = "mobile_push_tokens"
    user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    token: Mapped[str] = mapped_column(unique=True)
    platform: Mapped[str]
    device_name: Mapped[str | None] = mapped_column(default=None)
    enabled: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        Index("ix_mobile_push_tokens_tenant_enabled", "tenant_id", "enabled"),
    )


class WorkspaceInvite(Scoped, Base):
    __tablename__ = "workspace_invites"
    email: Mapped[str | None] = mapped_column(default=None, index=True)
    role: Mapped[str] = mapped_column(default="maintainer")
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_email: Mapped[str]
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None] = mapped_column(default=None)
    accepted_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (Index("ix_workspace_invites_tenant_created", "tenant_id", "created_at"),)


class PasswordResetToken(Identity, Base):
    __tablename__ = "password_reset_tokens"
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class AlertChannel(Scoped, Base):
    __tablename__ = "alert_channels"
    provider: Mapped[str]
    name: Mapped[str]
    webhook_url_encrypted: Mapped[str] = mapped_column(Text)
    events: Mapped[list] = mapped_column(JsonType, default=list)
    enabled: Mapped[bool] = mapped_column(default=True)
    last_status: Mapped[str | None] = mapped_column(default=None)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    last_sent_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        Index("ix_alert_channels_tenant_enabled", "tenant_id", "enabled"),
    )


class ScheduledRun(Scoped, Base):
    __tablename__ = "scheduled_runs"
    repo_id: Mapped[UUID]
    agent: Mapped[str]
    name: Mapped[str]
    cron_expr: Mapped[str]
    timezone: Mapped[str] = mapped_column(default="UTC")
    enabled: Mapped[bool] = mapped_column(default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(default=None)
    next_run_at: Mapped[datetime | None] = mapped_column(default=None, index=True)
    last_run_id: Mapped[UUID | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        tenant_fk("repo_id", "repositories"),
        Index("ix_scheduled_runs_tenant_enabled", "tenant_id", "enabled"),
    )


class SandboxRunnerConfig(Scoped, Base):
    __tablename__ = "sandbox_runner_configs"
    driver: Mapped[str] = mapped_column(default="docker")
    config_json: Mapped[Document] = mapped_column(JsonType, default=dict)
    secret_config_encrypted: Mapped[str | None] = mapped_column(Text, default=None)
    enabled: Mapped[bool] = mapped_column(default=False)
    last_validated_at: Mapped[datetime | None] = mapped_column(default=None)
    last_validation_status: Mapped[str | None] = mapped_column(default=None)
    last_validation_error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (UniqueConstraint("tenant_id"),)


class SsoConfiguration(Scoped, Base):
    __tablename__ = "sso_configurations"
    provider_name: Mapped[str] = mapped_column(default="Custom SAML")
    idp_entity_id: Mapped[str]
    idp_sso_url: Mapped[str]
    idp_x509_cert: Mapped[str] = mapped_column(Text)
    domains: Mapped[list] = mapped_column(JsonType, default=list)
    enforce_sso: Mapped[bool] = mapped_column(default=False)
    enabled: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (UniqueConstraint("tenant_id"),)


class ScimToken(Scoped, Base):
    __tablename__ = "scim_tokens"
    name: Mapped[str]
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    token_prefix: Mapped[str]
    last_used_at: Mapped[datetime | None] = mapped_column(default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    __table_args__ = (Index("ix_scim_tokens_tenant_created", "tenant_id", "created_at"),)


class SsoDomainRoute(Base):
    """Global (non-RLS) lookup for verified SSO domains and enforce_sso routing."""

    __tablename__ = "sso_domain_routes"
    domain: Mapped[str] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    enabled: Mapped[bool] = mapped_column(default=False)
    enforce_sso: Mapped[bool] = mapped_column(default=False)
    verified: Mapped[bool] = mapped_column(default=True)
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(), onupdate=func.now()
    )


class SamlConsumedAssertion(Base):
    """Global (non-RLS) replay cache for consumed SAML Assertion IDs."""

    __tablename__ = "saml_consumed_assertions"
    assertion_id: Mapped[str] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(index=True)
    expires_at: Mapped[datetime] = mapped_column(index=True)
    consumed_at: Mapped[datetime] = mapped_column(server_default=func.now())


class TenantSlugRoute(Base):
    """Global (non-RLS) slug -> tenant_id routing table for public SSO/webhook endpoints."""

    __tablename__ = "tenant_slug_routes"
    slug: Mapped[str] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), unique=True, index=True
    )


class GithubInstallationRoute(Base):
    """Global (non-RLS) GitHub installation_id -> tenant_id routing table for O(1) webhooks."""

    __tablename__ = "github_installation_routes"
    installation_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )


class EmailVerificationToken(Identity, Base):
    __tablename__ = "email_verification_tokens"
    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    token_hash: Mapped[str] = mapped_column(unique=True, index=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None] = mapped_column(default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
