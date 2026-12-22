"""Keep purchase cost edits and the exact remaining cost of each batch."""

from alembic import op
from sqlalchemy import DECIMAL, Column
from sqlalchemy.dialects.mysql import JSON

revision = "0014_purchase_cost_restatement"
down_revision = "0013_provision_rule_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "inventory_batch", Column("remaining_cost", DECIMAL(30, 6), nullable=True)
    )
    op.add_column("cost_revision_line", Column("change_context", JSON(), nullable=True))
    for name in ("old_amount", "new_amount"):
        op.alter_column(
            "cost_revision_line",
            name,
            existing_type=DECIMAL(20, 6),
            type_=DECIMAL(30, 6),
            existing_nullable=False,
        )
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES ('inventory.batch_cost.manage','global') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading would discard the audit context for purchase cost revisions"
    )
