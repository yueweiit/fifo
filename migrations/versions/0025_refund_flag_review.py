"""Keep Jingzhi refund flag observations separate from the financial ledger."""

import sqlalchemy as sa
from alembic import op

revision = "0025_refund_flag_review"
down_revision = "0024_refund_reversal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sales_order", sa.Column("source_refund_state", sa.String(8)))
    op.create_check_constraint(
        "ck_order_source_refund_state",
        "sales_order",
        "source_refund_state IN ('none','refunded')",
    )
    op.add_column("sales_order_revision", sa.Column("refund_review_context", sa.JSON()))
    op.create_index(
        "ix_order_refund_flag_review",
        "sales_order_revision",
        ["order_id", "state", "revision_no"],
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM sales_order_revision "
            "WHERE state IN ('refund_flag_pending','refund_flag_reviewed','refund_flag_superseded'))"
        )
    ):
        raise RuntimeError("Downgrading would lose refund flag review records")
    op.drop_index("ix_order_refund_flag_review", table_name="sales_order_revision")
    op.drop_column("sales_order_revision", "refund_review_context")
    op.drop_constraint("ck_order_source_refund_state", "sales_order", type_="check")
    op.drop_column("sales_order", "source_refund_state")
