"""Keep merchant sources separate from personnel and canonical sales."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BIGINT, DATETIME

revision = "0036_merchant_sources"
down_revision = "0035_merchant_cutover"
branch_labels = depends_on = None

ID = BIGINT(unsigned=True)
TIME = DATETIME(fsp=6)
OPTIONS = {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_0900_bin"}
REVIEW = "sales.sync_issue.resolve"


def upgrade():
    op.add_column(
        "merchant_account",
        sa.Column("config_revision", ID, nullable=False, server_default="1"),
    )
    op.add_column("merchant_shop", sa.Column("source_shop_uid", sa.String(128)))
    op.add_column(
        "merchant_shop",
        sa.Column("active", sa.Boolean(), nullable=False, server_default="1"),
    )
    op.create_table(
        "merchant_shop_identity",
        sa.Column(
            "account_id",
            ID,
            sa.ForeignKey("merchant_account.account_id"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("platform", sa.String(32), primary_key=True),
        sa.Column("source_shop_uid", sa.String(128), primary_key=True),
        sa.Column("store_id", ID, sa.ForeignKey("store.id"), nullable=False),
        sa.Index("ix_merchant_shop_identity_uid", "account_id", "source_shop_uid"),
        **OPTIONS,
    )
    op.add_column("merchant_order", sa.Column("platform_order_no", sa.String(160)))
    op.create_index(
        "ix_merchant_order_platform",
        "merchant_order",
        ["store_id", "platform_order_no"],
    )
    op.create_table(
        "merchant_order_source",
        sa.Column(
            "account_id",
            ID,
            sa.ForeignKey("merchant_account.account_id"),
            primary_key=True,
            autoincrement=False,
        ),
        sa.Column("store_id", ID, primary_key=True, autoincrement=False),
        sa.Column("external_order_no", sa.String(160), primary_key=True),
        sa.Column("external_order_id", sa.String(160)),
        sa.Column("order_no", sa.String(160), nullable=False),
        sa.ForeignKeyConstraint(
            ["store_id", "order_no"],
            ["merchant_order.store_id", "merchant_order.order_no"],
        ),
        sa.UniqueConstraint(
            "account_id",
            "store_id",
            "external_order_id",
            name="uq_merchant_source_order_id",
        ),
        **OPTIONS,
    )
    op.create_table(
        "merchant_order_review",
        sa.Column("id", ID, primary_key=True, autoincrement=True),
        sa.Column(
            "account_id",
            ID,
            sa.ForeignKey("merchant_account.account_id"),
            nullable=False,
        ),
        sa.Column("store_id", ID, sa.ForeignKey("store.id")),
        sa.Column("source_key", sa.String(64), nullable=False),
        sa.Column("reason_code", sa.String(96), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("revision", ID, nullable=False, server_default="1"),
        sa.Column("created_at", TIME, nullable=False),
        sa.Column("updated_at", TIME, nullable=False),
        sa.Column("resolution", sa.String(24)),
        sa.Column("resolved_order_no", sa.String(160)),
        sa.Column("resolved_by", ID, sa.ForeignKey("app_user.id")),
        sa.Column("resolved_at", TIME),
        sa.UniqueConstraint(
            "account_id", "source_key", name="uq_merchant_review_source"
        ),
        sa.Index("ix_merchant_review_store", "store_id", "resolution", "id"),
        **OPTIONS,
    )
    op.execute(
        "UPDATE merchant_order AS observation JOIN sales_order AS sale ON sale.id=observation.order_id "
        "SET observation.platform_order_no=sale.platform_order_no "
        "WHERE sale.store_id=observation.store_id AND observation.platform_order_no IS NULL"
    )
    op.execute(
        "INSERT INTO merchant_order_source (account_id,store_id,external_order_no,external_order_id,order_no) "
        "SELECT account_id,store_id,order_no,source_order_id,order_no FROM merchant_order"
    )
    op.execute(
        "INSERT INTO merchant_shop_identity (account_id,platform,source_shop_uid,store_id) "
        "SELECT DISTINCT observation.account_id,store.platform,store.external_store_id,store.id "
        "FROM merchant_order AS observation JOIN store ON store.id=observation.store_id"
    )
    op.execute("""
        INSERT INTO merchant_order_review (account_id,store_id,source_key,reason_code,payload,created_at,updated_at)
        SELECT candidate.account_id,candidate.store_id,
               SHA2(CONCAT('merchant-history:',candidate.store_id,':',candidate.platform_order_no),256),
               'merchant_order_history_conflict',
               JSON_OBJECT('orderDto',JSON_OBJECT('orderNo',candidate.order_no,'shopOrderNo',candidate.platform_order_no)),
               UTC_TIMESTAMP(6),UTC_TIMESTAMP(6)
        FROM (
            SELECT observation.account_id,observation.store_id,observation.order_no,observation.platform_order_no,
                   ROW_NUMBER() OVER (PARTITION BY observation.store_id,observation.platform_order_no
                                      ORDER BY observation.account_id,observation.order_no) AS position
            FROM merchant_order AS observation
            JOIN (
                SELECT store_id,platform_order_no
                FROM merchant_order
                WHERE platform_order_no IS NOT NULL AND order_id IS NOT NULL
                GROUP BY store_id,platform_order_no
                HAVING COUNT(DISTINCT account_id) > 1
            ) AS overlapping
            ON overlapping.store_id=observation.store_id AND overlapping.platform_order_no=observation.platform_order_no
            WHERE observation.order_id IS NOT NULL
        ) AS candidate WHERE candidate.position=1
    """)
    connection = op.get_bind()
    connection.execute(
        sa.text("INSERT INTO permission (code,scope_type) VALUES (:code,'store')"),
        {"code": REVIEW},
    )
    connection.execute(
        sa.text(
            "INSERT IGNORE INTO role_permission (role_id,permission_id) "
            "SELECT role.id,permission.id FROM role JOIN permission ON permission.code=:permission "
            "WHERE role.code IN ('_merchant_stores','_merchant_admin')"
        ),
        {"permission": REVIEW},
    )


def downgrade():
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "DELETE rp FROM role_permission rp JOIN permission p ON p.id=rp.permission_id WHERE p.code=:code"
        ),
        {"code": REVIEW},
    )
    connection.execute(
        sa.text("DELETE FROM permission WHERE code=:code"), {"code": REVIEW}
    )
    op.drop_table("merchant_order_review")
    op.drop_table("merchant_order_source")
    op.drop_table("merchant_shop_identity")
    op.drop_index("ix_merchant_order_platform", table_name="merchant_order")
    op.drop_column("merchant_order", "platform_order_no")
    op.drop_column("merchant_shop", "active")
    op.drop_column("merchant_shop", "source_shop_uid")
    op.drop_column("merchant_account", "config_revision")
