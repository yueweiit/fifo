"""Register permission to export a store's saved monthly reports."""

from alembic import op

revision = "0018_profit_loss_export_access"
down_revision = "0017_profit_loss_versions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) "
        "VALUES ('reports.profit_loss.export','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Older versions ignore the grants.
    pass
