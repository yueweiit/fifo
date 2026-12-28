"""Merchant sessions, confirmed shops, shipping evidence and refund quantities."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BIGINT, DATETIME

revision = "0032_merchant"
down_revision = "0031_catalog_order_sku"
branch_labels = depends_on = None
ID = BIGINT(unsigned=True)
TIME = DATETIME(fsp=6)
OPTIONS = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_0900_bin"}


def ref(name, target, *, pk=False, nullable=False):
    return sa.Column(
        name,
        ID,
        sa.ForeignKey(target),
        primary_key=pk,
        nullable=nullable,
        autoincrement=False,
    )


def upgrade():
    op.create_table(
        "merchant_account",
        ref("account_id", "source_account.id", pk=True),
        sa.Column("username", sa.String(128), nullable=False, unique=True),
        sa.Column("password_enc", sa.LargeBinary, nullable=False),
        sa.Column("token_enc", sa.LargeBinary),
        sa.Column("token_version", ID, nullable=False, server_default="1"),
        sa.Column("auth_error", sa.String(64)),
        sa.Column("created_at", TIME, nullable=False),
        **OPTIONS,
    )
    op.create_table(
        "merchant_shop",
        ref("account_id", "merchant_account.account_id", pk=True),
        ref("store_id", "store.id", pk=True),
        sa.Column("merchant_uid", sa.String(128)),
        **OPTIONS,
    )
    op.create_table(
        "merchant_user",
        ref("user_id", "app_user.id", pk=True),
        ref("account_id", "merchant_account.account_id"),
        sa.Column("profile", sa.String(16), nullable=False),
        **OPTIONS,
    )
    op.add_column("catalog_item", sa.Column("original_sku", sa.String(128)))
    op.add_column("sales_order", sa.Column("logistics_at", TIME))
    op.create_table(
        "merchant_order",
        ref("store_id", "store.id", pk=True),
        sa.Column("order_no", sa.String(160), primary_key=True),
        ref("account_id", "merchant_account.account_id"),
        ref("order_id", "sales_order.id", nullable=True),
        sa.Column("order_status", sa.String(24)),
        sa.Column("process_status", sa.String(24)),
        sa.Column("refund_status", sa.String(24)),
        sa.Column("modified_at", TIME),
        sa.Column("shipping_at", TIME),
        sa.Column("refund_incomplete", sa.Boolean, nullable=False, server_default="0"),
        sa.Column("attention", sa.String(96)),
        sa.Column("line_hash", sa.String(64)),
        sa.UniqueConstraint("order_id"),
        sa.Index("ix_shop_refund_pending", "store_id", "refund_incomplete"),
        **OPTIONS,
    )
    op.create_table(
        "merchant_refund_item",
        ref("order_id", "merchant_order.order_id", pk=True),
        sa.Column("line_key", sa.String(160), primary_key=True),
        ref("product_id", "product.id", pk=True),
        sa.Column("units_per_pack", sa.Integer, nullable=False),
        sa.Column("quantity", ID, nullable=False),
        sa.Column("updated_at", TIME, nullable=False),
        sa.Index("ix_refund_product_order", "product_id", "order_id"),
        **OPTIONS,
    )


def downgrade():
    op.drop_table("merchant_refund_item")
    op.drop_table("merchant_order")
    op.drop_column("sales_order", "logistics_at")
    op.drop_column("catalog_item", "original_sku")
    op.drop_table("merchant_user")
    op.drop_table("merchant_shop")
    op.drop_table("merchant_account")
