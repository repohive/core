"""Workspace suspension, support inbox and global administrator audit log."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pg = op.get_bind().dialect.name == "postgresql"
    timestamp = sa.DateTime(timezone=True)
    columns = [
        ("tenants", sa.Column("suspended_at", timestamp)),
        ("tenants", sa.Column("suspended_reason", sa.Text())),
        (
            "contact_submissions",
            sa.Column("status", sa.String(), nullable=False, server_default="new"),
        ),
        ("contact_submissions", sa.Column("admin_notes", sa.Text())),
        ("contact_submissions", sa.Column("updated_at", timestamp)),
        # Historical manual runs may have no recorded queue time.
        ("agent_runs", sa.Column("queued_at", timestamp)),
    ]
    for table, column in columns:
        op.add_column(table, column, if_not_exists=pg)

    op.create_table(
        "admin_audit_logs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("actor_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("actor_login", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("target_type", sa.String(), nullable=False),
        sa.Column("target_id", sa.String()),
        sa.Column(
            "details_json",
            sa.JSON().with_variant(JSONB(), "postgresql"),
            nullable=False,
            server_default="{}",
        ),
        sa.Column("created_at", timestamp, server_default=sa.func.now(), nullable=False),
        if_not_exists=pg,
    )
    for field in ("action", "created_at"):
        op.create_index(
            f"ix_admin_audit_logs_{field}", "admin_audit_logs", [field], if_not_exists=pg
        )


def downgrade() -> None:
    op.drop_table("admin_audit_logs")
    op.drop_column("agent_runs", "queued_at")
    for field in ("status", "admin_notes", "updated_at"):
        op.drop_column("contact_submissions", field)
    op.drop_column("tenants", "suspended_reason")
    op.drop_column("tenants", "suspended_at")
