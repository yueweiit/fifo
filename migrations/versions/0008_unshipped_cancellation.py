"""Register warehouse cancellation permissions and preserve exact reversal amounts."""

from alembic import op
from sqlalchemy import DECIMAL

revision = "0008_unshipped_cancellation"
down_revision = "0007_count_reconciliation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "cancel_source",
        "cost_amount",
        existing_type=DECIMAL(20, 6),
        type_=DECIMAL(30, 6),
        existing_nullable=True,
        existing_comment="冲回总成本",
    )
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('inventory.cancel.confirm','store'),('inventory.cancel.cost.read','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading can truncate confirmed cancellation costs")
