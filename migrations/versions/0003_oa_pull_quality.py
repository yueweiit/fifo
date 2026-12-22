"""Retain review summaries for OA expense pulls."""

import sqlalchemy as sa
from alembic import op

revision = "0003_oa_pull_quality"
down_revision = "0002_sale_cost_amount"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "oa_expense_pull",
        sa.Column("quality", sa.JSON(), nullable=True, comment="取数告警和待分摊汇总"),
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading would discard the OA review summaries")
