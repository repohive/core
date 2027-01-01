"""Bulk-fix schema: email verification, repo activation health, LLM meta, plan boards/tasks, run errors & step timestamps

Revision ID: 0009
Revises: 0008
Create Date: 2027-01-01 23:55:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "email_verification_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        op.f("ix_email_verification_tokens_user_id"),
        "email_verification_tokens",
        ["user_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_email_verification_tokens_token_hash"),
        "email_verification_tokens",
        ["token_hash"],
        unique=True,
    )

    op.add_column(
        "repositories",
        sa.Column(
            "activation_status",
            sa.String(),
            nullable=False,
            server_default="not_activated",
        ),
    )
    op.add_column(
        "repositories",
        sa.Column("activation_checked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "repositories",
        sa.Column("activation_pr_url", sa.String(), nullable=True),
    )
    op.add_column(
        "repositories",
        sa.Column("activation_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "repositories",
        sa.Column("deployed_agents_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "repositories",
        sa.Column("policy_summary_json", sa.JSON(), nullable=True),
    )

    op.add_column(
        "workspace_settings",
        sa.Column("llm_provider_meta_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "workspace_settings",
        sa.Column("run_token_budget", sa.Integer(), nullable=True),
    )

    op.add_column(
        "plan_boards",
        sa.Column("issue_title", sa.String(), nullable=True),
    )
    op.add_column(
        "plan_boards",
        sa.Column("plan_run_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "plan_boards",
        sa.Column(
            "auto_run_next",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "plan_boards",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )

    op.add_column(
        "plan_tasks",
        sa.Column("description", sa.Text(), nullable=True),
    )
    op.add_column(
        "plan_tasks",
        sa.Column("pr_number", sa.Integer(), nullable=True),
    )
    op.add_column(
        "plan_tasks",
        sa.Column("pr_url", sa.String(), nullable=True),
    )
    op.add_column(
        "plan_tasks",
        sa.Column(
            "pr_merged",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )

    op.add_column(
        "webhook_deliveries",
        sa.Column("error_message", sa.Text(), nullable=True),
    )

    op.add_column(
        "agent_runs",
        sa.Column("error_class", sa.String(), nullable=True),
    )
    op.add_column(
        "agent_runs",
        sa.Column("error_message", sa.Text(), nullable=True),
    )
    op.add_column(
        "agent_runs",
        sa.Column("pr_url", sa.String(), nullable=True),
    )
    op.add_column(
        "agent_runs",
        sa.Column("model", sa.String(), nullable=True),
    )

    op.add_column(
        "run_steps",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'repohive_app') THEN
                    GRANT USAGE ON SCHEMA public TO repohive_app;
                    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO repohive_app;
                    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO repohive_app;
                END IF;
            END
            $$;
            """
        )


def downgrade() -> None:
    op.drop_column("run_steps", "created_at")
    op.drop_column("agent_runs", "model")
    op.drop_column("agent_runs", "pr_url")
    op.drop_column("agent_runs", "error_message")
    op.drop_column("agent_runs", "error_class")
    op.drop_column("webhook_deliveries", "error_message")
    op.drop_column("plan_tasks", "pr_merged")
    op.drop_column("plan_tasks", "pr_url")
    op.drop_column("plan_tasks", "pr_number")
    op.drop_column("plan_tasks", "description")
    op.drop_column("plan_boards", "created_at")
    op.drop_column("plan_boards", "auto_run_next")
    op.drop_column("plan_boards", "plan_run_id")
    op.drop_column("plan_boards", "issue_title")
    op.drop_column("workspace_settings", "run_token_budget")
    op.drop_column("workspace_settings", "llm_provider_meta_json")
    op.drop_column("repositories", "policy_summary_json")
    op.drop_column("repositories", "deployed_agents_json")
    op.drop_column("repositories", "activation_error")
    op.drop_column("repositories", "activation_pr_url")
    op.drop_column("repositories", "activation_checked_at")
    op.drop_column("repositories", "activation_status")
    op.drop_index(
        op.f("ix_email_verification_tokens_token_hash"),
        table_name="email_verification_tokens",
    )
    op.drop_index(
        op.f("ix_email_verification_tokens_user_id"),
        table_name="email_verification_tokens",
    )
    op.drop_table("email_verification_tokens")
