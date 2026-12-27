"""team invites and password reset tokens

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-27 23:15:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pg = op.get_bind().dialect.name == "postgresql"
    timestamp = sa.DateTime(timezone=True)

    op.create_table(
        "workspace_invites",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(), nullable=True),
        sa.Column("role", sa.String(), nullable=False, server_default="maintainer"),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("created_by_email", sa.String(), nullable=False),
        sa.Column("expires_at", timestamp, nullable=False),
        sa.Column("accepted_at", timestamp, nullable=True),
        sa.Column("accepted_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_at", timestamp, nullable=True),
        sa.Column("created_at", timestamp, server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["accepted_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("token_hash"),
        if_not_exists=pg,
    )
    op.create_index(
        "ix_workspace_invites_tenant_id", "workspace_invites", ["tenant_id"], if_not_exists=pg
    )
    op.create_index(
        "ix_workspace_invites_email", "workspace_invites", ["email"], if_not_exists=pg
    )
    op.create_index(
        "ix_workspace_invites_token_hash",
        "workspace_invites",
        ["token_hash"],
        unique=True,
        if_not_exists=pg,
    )
    op.create_index(
        "ix_workspace_invites_tenant_created",
        "workspace_invites",
        ["tenant_id", "created_at"],
        if_not_exists=pg,
    )

    if pg:
        scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
        op.execute("ALTER TABLE workspace_invites ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE workspace_invites FORCE ROW LEVEL SECURITY")
        op.execute("DROP POLICY IF EXISTS tenant_isolation ON workspace_invites")
        op.execute(
            f"CREATE POLICY tenant_isolation ON workspace_invites "
            f"USING ({scope}) WITH CHECK ({scope})"
        )

    op.create_table(
        "password_reset_tokens",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(), nullable=False),
        sa.Column("expires_at", timestamp, nullable=False),
        sa.Column("used_at", timestamp, nullable=True),
        sa.Column("created_at", timestamp, server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("token_hash"),
        if_not_exists=pg,
    )
    op.create_index(
        "ix_password_reset_tokens_user_id",
        "password_reset_tokens",
        ["user_id"],
        if_not_exists=pg,
    )
    op.create_index(
        "ix_password_reset_tokens_token_hash",
        "password_reset_tokens",
        ["token_hash"],
        unique=True,
        if_not_exists=pg,
    )


def downgrade() -> None:
    op.drop_table("password_reset_tokens")
    op.drop_table("workspace_invites")
