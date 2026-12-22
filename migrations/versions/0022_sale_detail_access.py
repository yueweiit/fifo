"""Register store-scoped review of booked sale detail changes."""

from alembic import op

revision = "0022_sale_detail_access"
down_revision = "0021_payment_time_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('sales.detail_change.review','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Keep existing role assignments available after reapplying the migration.
    pass
