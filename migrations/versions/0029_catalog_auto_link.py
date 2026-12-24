"""Store verified catalog matching evidence and the auto-link setting."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BIGINT

revision = "0029_catalog_auto_link"
down_revision = "0028_catalog_management"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "business_settings",
        sa.Column(
            "catalog_auto_link",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column("catalog_item", sa.Column("match_specification", sa.JSON()))
    op.add_column("catalog_item", sa.Column("source_identity", sa.JSON()))
    op.add_column("catalog_item", sa.Column("match_conflict_details", sa.JSON()))
    op.add_column(
        "catalog_item",
        sa.Column(
            "match_conflict", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column("product", sa.Column("catalog_spec_evidence", sa.JSON()))
    op.add_column("catalog_link", sa.Column("review_context", sa.JSON()))
    op.create_table(
        "catalog_origin_evidence",
        sa.Column(
            "source_account_id",
            BIGINT(unsigned=True),
            sa.ForeignKey("source_account.id"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("source_key", sa.String(160), primary_key=True),
        sa.Column(
            "product_id",
            BIGINT(unsigned=True),
            sa.ForeignKey("product.id"),
            nullable=False,
        ),
        sa.Column("proof", sa.JSON(), nullable=False),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM catalog_origin_evidence) "
            "OR EXISTS(SELECT 1 FROM product WHERE catalog_spec_evidence IS NOT NULL) "
            "OR EXISTS(SELECT 1 FROM catalog_link WHERE review_context IS NOT NULL) "
            "OR EXISTS(SELECT 1 FROM business_settings WHERE catalog_auto_link = 1)"
        )
    ):
        raise RuntimeError("Preserve catalog matching evidence before downgrading")
    op.drop_table("catalog_origin_evidence")
    op.drop_column("catalog_link", "review_context")
    op.drop_column("product", "catalog_spec_evidence")
    op.drop_column("catalog_item", "match_conflict")
    op.drop_column("catalog_item", "match_conflict_details")
    op.drop_column("catalog_item", "source_identity")
    op.drop_column("catalog_item", "match_specification")
    op.drop_column("business_settings", "catalog_auto_link")
