"""Register store exchange-rate maintenance and scheduled quote permissions."""

from alembic import op

revision = "0019_fx_access"
down_revision = "0018_profit_loss_export_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('reports.fx.manage','store'),('reports.fx.sync','global') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Keep role assignments available after reapplying the migration.
    pass
