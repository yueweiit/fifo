"""Keep merchant memberships and their store grants separately from roles."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.mysql import BIGINT

revision = "0037_merchant_onboarding"
down_revision = "0036_merchant_sources"
branch_labels = depends_on = None


def upgrade():
    op.add_column(
        "merchant_account",
        sa.Column("discover_shops", sa.Boolean(), nullable=False, server_default="0"),
    )
    # Keep the original user index prefix for the existing foreign key.
    op.execute(
        "ALTER TABLE merchant_user DROP PRIMARY KEY, "
        "ADD PRIMARY KEY (user_id, account_id), MODIFY profile VARCHAR(16) NULL"
    )
    op.add_column("merchant_user", sa.Column("admin_role_id", BIGINT(unsigned=True)))
    op.create_foreign_key(
        "fk_merchant_user_admin_role", "merchant_user", "role", ["admin_role_id"], ["id"]
    )
    op.create_table(
        "merchant_store_grant",
        sa.Column("user_id", BIGINT(unsigned=True), primary_key=True, autoincrement=False),
        sa.Column("account_id", BIGINT(unsigned=True), primary_key=True, autoincrement=False),
        sa.Column("store_id", BIGINT(unsigned=True), primary_key=True, autoincrement=False),
        sa.ForeignKeyConstraint(
            ["user_id", "account_id"], ["merchant_user.user_id", "merchant_user.account_id"],
            name="fk_merchant_grant_member", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "store_id"], ["merchant_shop.account_id", "merchant_shop.store_id"],
            name="fk_merchant_grant_shop",
        ),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_bin",
    )
    op.create_index("ix_store_entity_external", "store", ["entity_id", "external_store_id"])
    op.create_index("ix_merchant_shop_uid", "merchant_shop", ["source_shop_uid"])
    op.create_index("ix_shop_history_uid", "merchant_shop_identity", ["source_shop_uid"])
    op.create_index("ix_merchant_order_source_id", "merchant_order", ["source_order_id"])
    op.create_index("ix_merchant_order_platform_number", "merchant_order", ["platform_order_no"])
    op.create_index("ix_merchant_order_alias_external_id", "merchant_order_source", ["external_order_id"])


def downgrade():
    bind = op.get_bind()
    if bind.scalar(sa.text(
        "SELECT 1 FROM merchant_store_grant LIMIT 1"
    )) or bind.scalar(sa.text(
        "SELECT 1 FROM merchant_user GROUP BY user_id "
        "HAVING COUNT(*) > 1 OR COUNT(profile) < COUNT(*) OR COUNT(admin_role_id) > 0 LIMIT 1"
    )):
        raise RuntimeError("Restore an audited backup to roll back merchant memberships")
    op.drop_index("ix_merchant_order_alias_external_id", table_name="merchant_order_source")
    op.drop_index("ix_merchant_order_platform_number", table_name="merchant_order")
    op.drop_index("ix_merchant_order_source_id", table_name="merchant_order")
    op.drop_index("ix_shop_history_uid", table_name="merchant_shop_identity")
    op.drop_index("ix_merchant_shop_uid", table_name="merchant_shop")
    op.drop_index("ix_store_entity_external", table_name="store")
    op.drop_table("merchant_store_grant")
    op.drop_constraint("fk_merchant_user_admin_role", "merchant_user", type_="foreignkey")
    op.drop_column("merchant_user", "admin_role_id")
    op.execute(
        "ALTER TABLE merchant_user DROP PRIMARY KEY, "
        "ADD PRIMARY KEY (user_id), MODIFY profile VARCHAR(16) NOT NULL"
    )
    op.drop_column("merchant_account", "discover_shops")
