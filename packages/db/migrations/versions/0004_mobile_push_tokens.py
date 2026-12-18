"""mobile_push_tokens

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18 21:45:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add mobile_push_tokens table with tenant RLS."""
    op.create_table(
        "mobile_push_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=True),
        sa.Column("token", sa.String(), nullable=False),
        sa.Column("platform", sa.String(), nullable=False),
        sa.Column("device_name", sa.String(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token"),
    )
    op.create_index(
        op.f("ix_mobile_push_tokens_tenant_id"),
        "mobile_push_tokens",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_mobile_push_tokens_tenant_enabled",
        "mobile_push_tokens",
        ["tenant_id", "enabled"],
        unique=False,
    )

    if op.get_bind().dialect.name == "postgresql":
        scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        op.execute("ALTER TABLE mobile_push_tokens ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE mobile_push_tokens FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON mobile_push_tokens "
            f"USING ({scope}) WITH CHECK ({scope})"
        )


def downgrade() -> None:
    """Drop mobile_push_tokens table."""
    op.drop_index("ix_mobile_push_tokens_tenant_enabled", table_name="mobile_push_tokens")
    op.drop_index(op.f("ix_mobile_push_tokens_tenant_id"), table_name="mobile_push_tokens")
    op.drop_table("mobile_push_tokens")
