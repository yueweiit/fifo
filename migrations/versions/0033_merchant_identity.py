"""Remember the secondary Jingzhi order identifier within each confirmed shop."""

import sqlalchemy as sa
from alembic import op

revision = "0033_merchant_identity"
down_revision = "0032_merchant"
branch_labels = depends_on = None


def upgrade():
    # Historical records cannot safely be classified as number vs id from their text.
    op.add_column("merchant_order", sa.Column("source_order_id", sa.String(160)))
    op.create_unique_constraint(
        "uq_merchant_shop_source_order",
        "merchant_order",
        ["store_id", "source_order_id"],
    )


def downgrade():
    op.drop_constraint(
        "uq_merchant_shop_source_order", "merchant_order", type_="unique"
    )
    op.drop_column("merchant_order", "source_order_id")
