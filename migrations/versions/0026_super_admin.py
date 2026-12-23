"""Distinguish the protected system role from configurable roles."""

import sqlalchemy as sa
from alembic import op

revision = "0026_super_admin"
down_revision = "0025_refund_flag_review"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE `role`
        ADD COLUMN system_admin BOOLEAN NOT NULL DEFAULT 0,
        ADD CONSTRAINT ck_role_system_admin
          CHECK (system_admin = 0 OR (system_admin = 1 AND code = 'system-super-admin' AND status = 'active'))
        """
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM role WHERE system_admin = 1)")
    ):
        raise RuntimeError(
            "Remove the protected role through an authorized migration before downgrading"
        )
    op.execute(
        "ALTER TABLE `role` DROP CHECK ck_role_system_admin, DROP COLUMN system_admin"
    )
