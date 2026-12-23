"""Distinguish the protected system role from configurable roles."""

import sqlalchemy as sa
from alembic import op

revision = "0026_super_admin"
down_revision = "0025_refund_flag_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "role",
        sa.Column("system_admin", sa.Boolean(), nullable=False, server_default="0"),
    )
    op.create_check_constraint(
        "ck_role_system_admin",
        "role",
        "system_admin = 0 OR (system_admin = 1 AND code = 'system-super-admin' AND status = 'active')",
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM role WHERE system_admin = 1)")
    ):
        raise RuntimeError(
            "Remove the protected role through an authorized migration before downgrading"
        )
    op.drop_constraint("ck_role_system_admin", "role", type_="check")
    op.drop_column("role", "system_admin")
