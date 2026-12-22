"""Keep the reason with each refund amount or date correction."""

import sqlalchemy as sa
from alembic import op

revision = "0023_refund_correction_reason"
down_revision = "0022_sale_detail_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sales_refund_revision",
        sa.Column("correction_reason", sa.String(500), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("sales_refund_revision", "correction_reason")
