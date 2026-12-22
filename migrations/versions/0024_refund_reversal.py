"""Recognize financial refund reversals while retaining all previous versions."""

import sqlalchemy as sa
from alembic import op

revision = "0024_refund_reversal"
down_revision = "0023_refund_correction_reason"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE sales_refund_revision DROP CHECK ck_sales_refund_revision_2, "
        "ADD CONSTRAINT ck_refund_revision_reversal CHECK "
        "(CHAR_LENGTH(TRIM(request_key))>0 AND state IN ('confirmed','superseded','reversed'))"
    )
    op.execute(
        "ALTER TABLE sales_order DROP CHECK ck_sales_order_4, "
        "ADD CONSTRAINT ck_refund_review_reversal CHECK "
        "(refund_review_state IN ('none','pending','confirmed','reversed'))"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM sales_refund_revision WHERE state='reversed') "
            "OR EXISTS(SELECT 1 FROM sales_order WHERE refund_review_state='reversed')"
        )
    ):
        raise RuntimeError("Downgrading would lose recorded refund reversals")
    op.execute(
        "ALTER TABLE sales_order DROP CHECK ck_refund_review_reversal, "
        "ADD CONSTRAINT ck_sales_order_4 CHECK (refund_review_state IN ('none','pending','confirmed'))"
    )
    op.execute(
        "ALTER TABLE sales_refund_revision DROP CHECK ck_refund_revision_reversal, "
        "ADD CONSTRAINT ck_sales_refund_revision_2 CHECK "
        "(CHAR_LENGTH(TRIM(request_key))>0 AND state IN ('confirmed','superseded'))"
    )
