"""Allow separate store confirmations of a published month revision."""

from alembic import op
from sqlalchemy import CHAR, Column, String

revision = "0017_profit_loss_versions"
down_revision = "0016_charge_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "report_confirmation",
        Column("scope_key", String(160), nullable=False, server_default="company"),
    )
    op.add_column("report_confirmation", Column("preview_version", CHAR(64)))
    op.execute(
        "ALTER TABLE report_confirmation DROP PRIMARY KEY, "
        "ADD PRIMARY KEY (revision_id, scope_key)"
    )
    op.execute(
        "INSERT INTO permission(code,scope_type) "
        "VALUES ('reports.profit_loss.confirm','store') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading could discard store-level month confirmations")
