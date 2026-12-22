"""Preserve the exact amount of each cost allocation."""

import sqlalchemy as sa
from alembic import op

revision = "0002_sale_cost_amount"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cost_type = sa.DECIMAL(30, 6)
    op.add_column(
        "sale_cost_detail",
        sa.Column(
            "cost_amount",
            cost_type,
            nullable=True,
            comment="本次分配金额，包含批次尾差",
        ),
    )
    op.execute("UPDATE sale_cost_detail SET cost_amount = quantity * unit_cost")
    op.alter_column(
        "sale_cost_detail",
        "cost_amount",
        existing_type=cost_type,
        nullable=False,
        existing_comment="本次分配金额，包含批次尾差",
    )
    op.create_check_constraint(
        "ck_sale_cost_detail_3", "sale_cost_detail", "cost_amount>=0"
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading would discard recorded allocation amounts")
