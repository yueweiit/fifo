"""Index original shop order identifiers for merchant cutover."""

from alembic import op

revision = "0035_merchant_cutover"
down_revision = "0034_opening"
branch_labels = depends_on = None
depends_on = None


def upgrade():
    op.create_index(
        "ix_sales_order_store_external",
        "sales_order",
        ["store_id", "external_order_no"],
    )
    op.create_index(
        "ix_sales_order_store_platform",
        "sales_order",
        ["store_id", "platform_order_no"],
    )


def downgrade():
    op.drop_index("ix_sales_order_store_platform", table_name="sales_order")
    op.drop_index("ix_sales_order_store_external", table_name="sales_order")
