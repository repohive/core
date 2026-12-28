"""Audit remediation: email_verified_at, SAML replay cache, O(1) routing tables, app role grants

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-28 17:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "sso_domain_routes",
        sa.Column("domain", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("enforce_sso", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("domain"),
    )
    op.create_index(
        op.f("ix_sso_domain_routes_tenant_id"),
        "sso_domain_routes",
        ["tenant_id"],
        unique=False,
    )

    op.create_table(
        "saml_consumed_assertions",
        sa.Column("assertion_id", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "consumed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("assertion_id"),
    )
    op.create_index(
        op.f("ix_saml_consumed_assertions_tenant_id"),
        "saml_consumed_assertions",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_saml_consumed_assertions_expires_at"),
        "saml_consumed_assertions",
        ["expires_at"],
        unique=False,
    )

    op.create_table(
        "tenant_slug_routes",
        sa.Column("slug", sa.String(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("slug"),
        sa.UniqueConstraint("tenant_id"),
    )
    op.create_index(
        op.f("ix_tenant_slug_routes_tenant_id"),
        "tenant_slug_routes",
        ["tenant_id"],
        unique=True,
    )

    op.create_table(
        "github_installation_routes",
        sa.Column("installation_id", sa.BigInteger(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("installation_id"),
    )
    op.create_index(
        op.f("ix_github_installation_routes_tenant_id"),
        "github_installation_routes",
        ["tenant_id"],
        unique=False,
    )

    # Backfill global routing tables from existing rows.
    op.execute(
        "INSERT INTO tenant_slug_routes (slug, tenant_id) "
        "SELECT slug, id FROM tenants ON CONFLICT DO NOTHING"
    )
    op.execute(
        "INSERT INTO github_installation_routes (installation_id, tenant_id) "
        "SELECT installation_id, tenant_id FROM github_installations ON CONFLICT DO NOTHING"
    )

    if op.get_bind().dialect.name == "postgresql":
        # Grant least-privilege DML on new & existing tables to repohive_app when present.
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
    op.drop_index(
        op.f("ix_github_installation_routes_tenant_id"),
        table_name="github_installation_routes",
    )
    op.drop_table("github_installation_routes")
    op.drop_index(op.f("ix_tenant_slug_routes_tenant_id"), table_name="tenant_slug_routes")
    op.drop_table("tenant_slug_routes")
    op.drop_index(
        op.f("ix_saml_consumed_assertions_expires_at"),
        table_name="saml_consumed_assertions",
    )
    op.drop_index(
        op.f("ix_saml_consumed_assertions_tenant_id"),
        table_name="saml_consumed_assertions",
    )
    op.drop_table("saml_consumed_assertions")
    op.drop_index(op.f("ix_sso_domain_routes_tenant_id"), table_name="sso_domain_routes")
    op.drop_table("sso_domain_routes")
    op.drop_column("users", "email_verified_at")
