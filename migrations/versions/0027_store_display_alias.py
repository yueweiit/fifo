"""Add local store display names and register the workspace edit permissions."""

import sqlalchemy as sa
from alembic import op

revision = "0027_store_display_alias"
down_revision = "0026_super_admin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('catalog.product_sku.manage','global'),('store.alias.manage','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )
    op.add_column("store", sa.Column("display_alias", sa.String(192), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS(SELECT 1 FROM store WHERE display_alias IS NOT NULL)")
    ):
        raise RuntimeError("Clear or preserve store display names before downgrading")
    op.drop_column("store", "display_alias")
