"""Fit the purchase value of a full batch in an inbound charge basis."""

from alembic import op
from sqlalchemy import DECIMAL

revision = "0015_inbound_charge_basis"
down_revision = "0014_purchase_cost_restatement"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "inbound_charge_line",
        "basis_value",
        existing_type=DECIMAL(24, 8),
        type_=DECIMAL(32, 8),
        existing_nullable=False,
    )
    op.drop_constraint("ck_inbound_charge_line_1", "inbound_charge_line", type_="check")
    op.create_check_constraint(
        "ck_inbound_charge_line_1",
        "inbound_charge_line",
        "receipt_qty>0 AND (basis_value>0 OR (basis_value=0 AND basis_unit='CNY'))",
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading could truncate saved allocation bases")
