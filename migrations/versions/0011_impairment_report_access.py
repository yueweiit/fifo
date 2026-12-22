"""Register store and company access to the inventory impairment report."""

from alembic import op

revision = "0011_impairment_report_access"
down_revision = "0010_daily_provision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('reports.impairment.read','store'),('reports.impairment.company.read','global') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Roles may already refer to these codes. Older versions ignore the grants.
    pass
