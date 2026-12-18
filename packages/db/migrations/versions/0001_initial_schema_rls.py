"""initial_schema_rls

Revision ID: 0001
Revises:
Create Date: 2026-12-18 11:52:29.172252

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "tenants",
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("mode", sa.Enum("CLOUD", "SELF_HOSTED", name="mode"), nullable=False),
        sa.Column(
            "plan", sa.Enum("FREE", "PRO", "TEAM", "ENTERPRISE", name="plan"), nullable=False
        ),
        sa.Column("stripe_customer_id", sa.String(), nullable=True),
        sa.Column("stripe_subscription_id", sa.String(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
        sa.UniqueConstraint("stripe_customer_id"),
        sa.UniqueConstraint("stripe_subscription_id"),
    )
    op.create_table(
        "github_installations",
        sa.Column("github_id", sa.BigInteger(), nullable=False),
        sa.Column("account_login", sa.String(), nullable=False),
        sa.Column(
            "permissions",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("github_id"),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index(
        op.f("ix_github_installations_tenant_id"),
        "github_installations",
        ["tenant_id"],
        unique=False,
    )
    op.create_table(
        "provider_keys",
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("key_version", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "provider"),
    )
    op.create_index(
        op.f("ix_provider_keys_tenant_id"), "provider_keys", ["tenant_id"], unique=False
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("delivery_id", sa.String(), nullable=False),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("delivery_id"),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index(
        op.f("ix_webhook_deliveries_tenant_id"), "webhook_deliveries", ["tenant_id"], unique=False
    )
    op.create_table(
        "repositories",
        sa.Column("installation_id", sa.Uuid(), nullable=False),
        sa.Column("github_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.String(), nullable=False),
        sa.Column("default_branch", sa.String(), nullable=False),
        sa.Column("is_private", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "installation_id"],
            ["github_installations.tenant_id", "github_installations.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "github_id"),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index(op.f("ix_repositories_tenant_id"), "repositories", ["tenant_id"], unique=False)
    op.create_table(
        "plan_boards",
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("issue_number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "repo_id"],
            ["repositories.tenant_id", "repositories.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("repo_id", "issue_number"),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index(op.f("ix_plan_boards_tenant_id"), "plan_boards", ["tenant_id"], unique=False)
    op.create_table(
        "repo_configs",
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("base_sha", sa.String(), nullable=False),
        sa.Column(
            "policy_json",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("skills_hash", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "repo_id"],
            ["repositories.tenant_id", "repositories.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("repo_id", "base_sha"),
    )
    op.create_index(op.f("ix_repo_configs_tenant_id"), "repo_configs", ["tenant_id"], unique=False)
    op.create_table(
        "plan_tasks",
        sa.Column("board_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column(
            "file_scope",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "depends_on",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "board_id"],
            ["plan_boards.tenant_id", "plan_boards.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("board_id", "key"),
        sa.UniqueConstraint("board_id", "position"),
        sa.UniqueConstraint("tenant_id", "id"),
    )
    op.create_index(op.f("ix_plan_tasks_tenant_id"), "plan_tasks", ["tenant_id"], unique=False)
    op.create_table(
        "agent_runs",
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("delivery_id", sa.Uuid(), nullable=True),
        sa.Column("workflow_id", sa.String(), nullable=False),
        sa.Column("agent", sa.String(), nullable=False),
        sa.Column("trigger", sa.String(), nullable=False),
        sa.Column("base_sha", sa.String(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "QUEUED",
                "RUNNING",
                "VERIFYING",
                "WRITING",
                "DONE",
                "FAILED",
                "CANCELED",
                name="runstatus",
            ),
            nullable=False,
        ),
        sa.Column(
            "report",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "delivery_id"],
            ["webhook_deliveries.tenant_id", "webhook_deliveries.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "repo_id"],
            ["repositories.tenant_id", "repositories.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "task_id"],
            ["plan_tasks.tenant_id", "plan_tasks.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("delivery_id", "agent"),
        sa.UniqueConstraint("tenant_id", "id"),
        sa.UniqueConstraint("workflow_id"),
    )
    op.create_index(op.f("ix_agent_runs_tenant_id"), "agent_runs", ["tenant_id"], unique=False)
    op.create_index(
        "ix_runs_tenant_repo_status", "agent_runs", ["tenant_id", "repo_id", "status"], unique=False
    )
    op.create_table(
        "run_steps",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column(
            "input",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "output",
            sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column("cost_tokens", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["agent_runs.tenant_id", "agent_runs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "seq"),
    )
    op.create_index(op.f("ix_run_steps_tenant_id"), "run_steps", ["tenant_id"], unique=False)
    op.create_table(
        "usage_ledger",
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("meter", sa.String(), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=18, scale=6), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("event_key", sa.String(), nullable=True),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "run_id"],
            ["agent_runs.tenant_id", "agent_runs.id"],
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "event_key", "meter"),
    )
    op.create_index(op.f("ix_usage_ledger_tenant_id"), "usage_ledger", ["tenant_id"], unique=False)
    op.create_index("ix_usage_tenant_at", "usage_ledger", ["tenant_id", "at"], unique=False)

    if op.get_bind().dialect.name == "postgresql":
        for table in (
            "tenants",
            "github_installations",
            "repositories",
            "repo_configs",
            "plan_boards",
            "plan_tasks",
            "provider_keys",
            "webhook_deliveries",
            "agent_runs",
            "run_steps",
            "usage_ledger",
        ):
            key = "id" if table == "tenants" else "tenant_id"
            # A pooled connection can retain an empty custom GUC after COMMIT.
            scope = f"{key} = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            if table == "usage_ledger":
                op.execute(f"CREATE POLICY tenant_isolation ON {table} FOR SELECT USING ({scope})")
                op.execute(
                    f"CREATE POLICY tenant_insert ON {table} FOR INSERT WITH CHECK ({scope})"
                )
            else:
                op.execute(
                    f"CREATE POLICY tenant_isolation ON {table} USING ({scope}) WITH CHECK ({scope})"
                )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_usage_tenant_at", table_name="usage_ledger")
    op.drop_index(op.f("ix_usage_ledger_tenant_id"), table_name="usage_ledger")
    op.drop_table("usage_ledger")
    op.drop_index(op.f("ix_run_steps_tenant_id"), table_name="run_steps")
    op.drop_table("run_steps")
    op.drop_index("ix_runs_tenant_repo_status", table_name="agent_runs")
    op.drop_index(op.f("ix_agent_runs_tenant_id"), table_name="agent_runs")
    op.drop_table("agent_runs")
    op.drop_index(op.f("ix_plan_tasks_tenant_id"), table_name="plan_tasks")
    op.drop_table("plan_tasks")
    op.drop_index(op.f("ix_repo_configs_tenant_id"), table_name="repo_configs")
    op.drop_table("repo_configs")
    op.drop_index(op.f("ix_plan_boards_tenant_id"), table_name="plan_boards")
    op.drop_table("plan_boards")
    op.drop_index(op.f("ix_repositories_tenant_id"), table_name="repositories")
    op.drop_table("repositories")
    op.drop_index(op.f("ix_webhook_deliveries_tenant_id"), table_name="webhook_deliveries")
    op.drop_table("webhook_deliveries")
    op.drop_index(op.f("ix_provider_keys_tenant_id"), table_name="provider_keys")
    op.drop_table("provider_keys")
    op.drop_index(op.f("ix_github_installations_tenant_id"), table_name="github_installations")
    op.drop_table("github_installations")
    op.drop_table("tenants")
    if op.get_bind().dialect.name == "postgresql":
        for name in ("runstatus", "plan", "mode"):
            op.execute(f"DROP TYPE {name}")
