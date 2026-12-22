"""Register store-scoped review of order payment-time corrections."""

from alembic import op

revision = "0021_payment_time_access"
down_revision = "0020_store_currency_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('sales.payment_time.review','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Keep existing role assignments available after reapplying the migration.
    pass
