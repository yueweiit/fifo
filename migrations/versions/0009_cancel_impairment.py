"""Preserve provision amounts at the same precision as the source allocation."""

from alembic import op
from sqlalchemy import DECIMAL

revision = "0009_cancel_impairment"
down_revision = "0008_unshipped_cancellation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, column, comment in (
        ("provision_movement", "amount", "准备金变动额，增加为正，减少为负"),
        ("provision_share", "amount", "店铺分得的有符号金额"),
        ("inventory_adjustment_line", "provision_delta", "跌价准备变化额"),
    ):
        op.alter_column(
            table,
            column,
            existing_type=DECIMAL(20, 6),
            type_=DECIMAL(30, 6),
            existing_nullable=False,
            existing_comment=comment,
        )
    op.drop_constraint("ck_provision_movement_3", "provision_movement", type_="check")
    op.create_check_constraint(
        "ck_provision_movement_3",
        "provision_movement",
        "(policy_revision IS NOT NULL AND rule_revision IS NOT NULL) OR "
        "(movement_type IN ('return_restore','cancel_restore') AND policy_revision IS NULL AND rule_revision IS NULL) OR "
        "(movement_type='accrual' AND cancel_source_id IS NOT NULL)",
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading can truncate posted provisions")
