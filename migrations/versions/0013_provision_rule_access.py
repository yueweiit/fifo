"""Register permissions for scheduling global and per-product provision rules."""

from alembic import op

revision = "0013_provision_rule_access"
down_revision = "0012_batch_allocation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES "
        "('settings.provision_policy.manage','global'),('catalog.product_rule.manage','global') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    # Older versions ignore the grants and can still read the scheduled rules.
    pass
