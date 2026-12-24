"""Register catalog linking and per-store sales SKU permissions."""

import sqlalchemy as sa
from alembic import op

revision = "0028_catalog_management"
down_revision = "0027_store_display_alias"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('catalog.link.manage','global'),('sales.sku_rule.manage','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM role_permission rp JOIN permission p "
            "ON p.id=rp.permission_id WHERE p.code IN "
            "('catalog.link.manage','sales.sku_rule.manage'))"
        )
    ):
        raise RuntimeError("Remove catalog management grants before downgrading")
    op.execute(
        "DELETE FROM permission WHERE code IN ('catalog.link.manage','sales.sku_rule.manage')"
    )
