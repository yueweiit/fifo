"""Use the same amount precision for matched returns and their sale allocations."""

import sqlalchemy as sa
from alembic import op

revision = "0004_return_cost_precision"
down_revision = "0003_oa_pull_quality"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "return_source",
        "reversed_cost",
        existing_type=sa.DECIMAL(20, 6),
        type_=sa.DECIMAL(30, 6),
        existing_nullable=True,
        existing_comment="回库月份冲回的成本，未核实原销售时留空",
    )
    op.create_index("ix_15", "inventory_adjustment", ["kind", "effective_at"])


def downgrade() -> None:
    raise RuntimeError("Downgrading can truncate confirmed return costs")
