"""Enterprise roadmap tables: alerts, schedules, sandbox runner, SAML SSO & SCIM.

Revision ID: 0007_enterprise_roadmap
Revises: 0006_team_invites_password_reset
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0007_enterprise_roadmap"
down_revision = "0006_team_invites_password_reset"
branch_labels = None
depends_on = None


def _is_pg() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _json_type():
    return postgresql.JSONB(astext_type=sa.Text()) if _is_pg() else sa.JSON()


def _uuid_type():
    return postgresql.UUID(as_uuid=True) if _is_pg() else sa.Uuid()


def _enable_rls(table: str) -> None:
    scope = "tenant_id = current_setting('app.tenant_id', true)::uuid"
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {table} USING ({scope}) WITH CHECK ({scope})"
    )


def upgrade() -> None:
    pg = _is_pg()
    uuid_t = _uuid_type()
    json_t = _json_type()

    op.create_table(
        "alert_channels",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("tenant_id", uuid_t, nullable=False),
        sa.Column("provider", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("webhook_url_encrypted", sa.Text(), nullable=False),
        sa.Column("events", json_t, nullable=False, server_default="[]"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_status", sa.String(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        if_not_exists=pg,
    )
    op.create_index(
        "ix_alert_channels_tenant_enabled",
        "alert_channels",
        ["tenant_id", "enabled"],
        if_not_exists=pg,
    )

    op.create_table(
        "scheduled_runs",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("tenant_id", uuid_t, nullable=False),
        sa.Column("repo_id", uuid_t, nullable=False),
        sa.Column("agent", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("cron_expr", sa.String(), nullable=False),
        sa.Column("timezone", sa.String(), nullable=False, server_default="UTC"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_id", uuid_t, nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "repo_id"],
            ["repositories.tenant_id", "repositories.id"],
            ondelete="CASCADE",
        ),
        if_not_exists=pg,
    )
    op.create_index(
        "ix_scheduled_runs_tenant_enabled",
        "scheduled_runs",
        ["tenant_id", "enabled"],
        if_not_exists=pg,
    )
    op.create_index(
        "ix_scheduled_runs_next_run_at",
        "scheduled_runs",
        ["next_run_at"],
        if_not_exists=pg,
    )

    op.create_table(
        "sandbox_runner_configs",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("tenant_id", uuid_t, nullable=False),
        sa.Column("driver", sa.String(), nullable=False, server_default="docker"),
        sa.Column("config_json", json_t, nullable=False, server_default="{}"),
        sa.Column("secret_config_encrypted", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_validation_status", sa.String(), nullable=True),
        sa.Column("last_validation_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id", name="uq_sandbox_runner_configs_tenant_id"),
        if_not_exists=pg,
    )

    op.create_table(
        "sso_configurations",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("tenant_id", uuid_t, nullable=False),
        sa.Column("provider_name", sa.String(), nullable=False, server_default="Custom SAML"),
        sa.Column("idp_entity_id", sa.String(), nullable=False),
        sa.Column("idp_sso_url", sa.String(), nullable=False),
        sa.Column("idp_x509_cert", sa.Text(), nullable=False),
        sa.Column("domains", json_t, nullable=False, server_default="[]"),
        sa.Column("enforce_sso", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id", name="uq_sso_configurations_tenant_id"),
        if_not_exists=pg,
    )

    op.create_table(
        "scim_tokens",
        sa.Column("id", uuid_t, primary_key=True),
        sa.Column("tenant_id", uuid_t, nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("token_prefix", sa.String(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("token_hash", name="uq_scim_tokens_token_hash"),
        if_not_exists=pg,
    )
    op.create_index(
        "ix_scim_tokens_token_hash",
        "scim_tokens",
        ["token_hash"],
        unique=True,
        if_not_exists=pg,
    )
    op.create_index(
        "ix_scim_tokens_tenant_created",
        "scim_tokens",
        ["tenant_id", "created_at"],
        if_not_exists=pg,
    )

    if pg:
        for table in (
            "alert_channels",
            "scheduled_runs",
            "sandbox_runner_configs",
            "sso_configurations",
            "scim_tokens",
        ):
            _enable_rls(table)


def downgrade() -> None:
    op.drop_table("scim_tokens")
    op.drop_table("sso_configurations")
    op.drop_table("sandbox_runner_configs")
    op.drop_table("scheduled_runs")
    op.drop_table("alert_channels")
