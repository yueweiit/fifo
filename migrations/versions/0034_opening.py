"""One opening count per product in the single shared ledger."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0034_opening"
down_revision = "0033_merchant_identity"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "business_settings",
        sa.Column(
            "require_opening", mysql.TINYINT(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "business_settings", sa.Column("opening_completed_at", mysql.DATETIME(fsp=6))
    )
    op.add_column("merchant_order", sa.Column("refund_at", mysql.DATETIME(fsp=6)))
    op.add_column("merchant_order", sa.Column("refund_basis", sa.String(32)))
    op.add_column("merchant_order", sa.Column("packed_at", mysql.DATETIME(fsp=6)))
    op.add_column("merchant_order", sa.Column("packed_basis", sa.String(64)))
    op.add_column("merchant_order", sa.Column("reported_amount", sa.Numeric(20, 6)))
    op.create_table(
        "opening_stock",
        sa.Column(
            "product_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("product.id"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column(
            "batch_id",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("inventory_batch.id"),
            unique=True,
        ),
        sa.Column("quantity", mysql.INTEGER(unsigned=True), nullable=False),
        sa.Column("unit_cost", sa.Numeric(20, 6)),
        sa.Column("effective_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("recorded_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column(
            "recorded_by",
            mysql.BIGINT(unsigned=True),
            sa.ForeignKey("app_user.id"),
            nullable=False,
        ),
        sa.Column("submission", sa.String(64), nullable=False, index=True),
        sa.CheckConstraint(
            "(quantity=0 AND batch_id IS NULL) OR (quantity>0 AND batch_id IS NOT NULL)",
            name="ck_opening_batch",
        ),
        sa.CheckConstraint("unit_cost IS NULL OR unit_cost>=0", name="ck_opening_cost"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )


def downgrade():
    op.drop_table("opening_stock")
    op.drop_column("merchant_order", "reported_amount")
    op.drop_column("merchant_order", "packed_basis")
    op.drop_column("merchant_order", "packed_at")
    op.drop_column("merchant_order", "refund_basis")
    op.drop_column("merchant_order", "refund_at")
    op.drop_column("business_settings", "opening_completed_at")
    op.drop_column("business_settings", "require_opening")
