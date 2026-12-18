"""entitlements_logs_rollbacks

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-18 16:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
PLAN_ENUM = sa.Enum("FREE", "PRO", "TEAM", "ENTERPRISE", name="plan", create_type=False)


def upgrade() -> None:
    """Add entitlements, beta enrollments, audit logs, receipts, snapshots, and controls."""
    op.add_column(
        "repositories",
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("repositories", sa.Column("paused_reason", sa.String(), nullable=True))

    op.add_column("webhook_deliveries", sa.Column("repo_full_name", sa.String(), nullable=True))
    op.add_column(
        "webhook_deliveries",
        sa.Column("status", sa.String(), nullable=False, server_default="processed"),
    )
    op.add_column("webhook_deliveries", sa.Column("payload_json", JSON_TYPE, nullable=True))
    op.add_column(
        "webhook_deliveries",
        sa.Column("replayed_count", sa.Integer(), nullable=False, server_default="0"),
    )

    op.add_column(
        "workspace_settings",
        sa.Column("global_kill_switch", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "workspace_settings", sa.Column("kill_switch_reason", sa.String(), nullable=True)
    )
    op.add_column(
        "workspace_settings",
        sa.Column("killed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "workspace_settings",
        sa.Column(
            "default_require_approval",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )

    op.create_table(
        "feature_flags",
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("stage", sa.String(), nullable=False),
        sa.Column("min_plan", PLAN_ENUM, nullable=False),
        sa.Column("beta_eligible_plans_json", JSON_TYPE, nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("key"),
    )

    op.create_table(
        "tenant_beta_enrollments",
        sa.Column("feature_key", sa.String(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("enrolled_by_user_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["enrolled_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "feature_key"),
    )
    op.create_index(
        op.f("ix_tenant_beta_enrollments_tenant_id"),
        "tenant_beta_enrollments",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_tenant_beta_enrollments_feature_key"),
        "tenant_beta_enrollments",
        ["feature_key"],
        unique=False,
    )

    op.create_table(
        "tenant_entitlement_overrides",
        sa.Column("feature_key", sa.String(), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("limit_value", sa.Integer(), nullable=True),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "feature_key"),
    )
    op.create_index(
        op.f("ix_tenant_entitlement_overrides_tenant_id"),
        "tenant_entitlement_overrides",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_tenant_entitlement_overrides_feature_key"),
        "tenant_entitlement_overrides",
        ["feature_key"],
        unique=False,
    )

    op.create_table(
        "audit_logs",
        sa.Column("actor_user_id", sa.Uuid(), nullable=True),
        sa.Column("actor_email", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("resource_type", sa.String(), nullable=False),
        sa.Column("resource_id", sa.String(), nullable=True),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("metadata_json", JSON_TYPE, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_audit_logs_tenant_id"), "audit_logs", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_audit_logs_action"), "audit_logs", ["action"], unique=False)
    op.create_index(op.f("ix_audit_logs_created_at"), "audit_logs", ["created_at"], unique=False)

    op.create_table(
        "write_action_receipts",
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("repo_full_name", sa.String(), nullable=False),
        sa.Column("action_type", sa.String(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("branch_name", sa.String(), nullable=True),
        sa.Column("base_sha", sa.String(), nullable=True),
        sa.Column("head_sha", sa.String(), nullable=True),
        sa.Column("merge_commit_sha", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("rolled_back_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rollback_pr_url", sa.String(), nullable=True),
        sa.Column("rollback_reason", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(
            ["tenant_id", "repo_id"], ["repositories.tenant_id", "repositories.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_write_action_receipts_tenant_id"),
        "write_action_receipts",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_receipts_tenant_status",
        "write_action_receipts",
        ["tenant_id", "status"],
        unique=False,
    )
    op.create_index(
        op.f("ix_write_action_receipts_created_at"),
        "write_action_receipts",
        ["created_at"],
        unique=False,
    )

    op.create_table(
        "policy_snapshots",
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("policy_json", JSON_TYPE, nullable=False),
        sa.Column("created_by_email", sa.String(), nullable=False),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.ForeignKeyConstraint(
            ["tenant_id", "repo_id"], ["repositories.tenant_id", "repositories.id"]
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("repo_id", "version"),
    )
    op.create_index(
        op.f("ix_policy_snapshots_tenant_id"), "policy_snapshots", ["tenant_id"], unique=False
    )

    if op.get_bind().dialect.name == "postgresql":
        scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        for table in (
            "tenant_beta_enrollments",
            "tenant_entitlement_overrides",
            "audit_logs",
            "write_action_receipts",
            "policy_snapshots",
        ):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"CREATE POLICY tenant_isolation ON {table} USING ({scope}) WITH CHECK ({scope})"
            )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_policy_snapshots_tenant_id"), table_name="policy_snapshots")
    op.drop_table("policy_snapshots")
    op.drop_index(
        op.f("ix_write_action_receipts_created_at"), table_name="write_action_receipts"
    )
    op.drop_index("ix_receipts_tenant_status", table_name="write_action_receipts")
    op.drop_index(
        op.f("ix_write_action_receipts_tenant_id"), table_name="write_action_receipts"
    )
    op.drop_table("write_action_receipts")
    op.drop_index(op.f("ix_audit_logs_created_at"), table_name="audit_logs")
    op.drop_index(op.f("ix_audit_logs_action"), table_name="audit_logs")
    op.drop_index(op.f("ix_audit_logs_tenant_id"), table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_index(
        op.f("ix_tenant_entitlement_overrides_feature_key"),
        table_name="tenant_entitlement_overrides",
    )
    op.drop_index(
        op.f("ix_tenant_entitlement_overrides_tenant_id"),
        table_name="tenant_entitlement_overrides",
    )
    op.drop_table("tenant_entitlement_overrides")
    op.drop_index(
        op.f("ix_tenant_beta_enrollments_feature_key"), table_name="tenant_beta_enrollments"
    )
    op.drop_index(
        op.f("ix_tenant_beta_enrollments_tenant_id"), table_name="tenant_beta_enrollments"
    )
    op.drop_table("tenant_beta_enrollments")
    op.drop_table("feature_flags")
    op.drop_column("workspace_settings", "default_require_approval")
    op.drop_column("workspace_settings", "killed_at")
    op.drop_column("workspace_settings", "kill_switch_reason")
    op.drop_column("workspace_settings", "global_kill_switch")
    op.drop_column("webhook_deliveries", "replayed_count")
    op.drop_column("webhook_deliveries", "payload_json")
    op.drop_column("webhook_deliveries", "status")
    op.drop_column("webhook_deliveries", "repo_full_name")
    op.drop_column("repositories", "paused_reason")
    op.drop_column("repositories", "paused")
