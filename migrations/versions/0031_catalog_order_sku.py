"""Record verified order SKUs independently of their stock deduction rules."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BIGINT

revision = "0031_catalog_order_sku"
down_revision = "0030_catalog_code_ambiguity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "catalog_order_sku",
        sa.Column(
            "source_account_id",
            BIGINT(unsigned=True),
            sa.ForeignKey("source_account.id"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column(
            "store_id",
            BIGINT(unsigned=True),
            sa.ForeignKey("store.id"),
            primary_key=True,
        ),
        sa.Column("sales_sku", sa.String(128), primary_key=True),
        sa.Column(
            "item_id",
            BIGINT(unsigned=True),
            sa.ForeignKey("catalog_item.id"),
            nullable=False,
        ),
        sa.Column(
            "confirmed_new", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM catalog_order_sku)")):
        raise RuntimeError("Preserve verified catalog order SKUs before downgrading")
    op.drop_table("catalog_order_sku")
