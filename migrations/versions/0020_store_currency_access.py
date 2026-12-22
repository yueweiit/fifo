"""Register store-scoped transaction currency maintenance."""

from alembic import op

revision = "0020_store_currency_access"
down_revision = "0019_fx_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('store.currency.manage','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Keep existing role assignments available after reapplying the migration.
    pass
