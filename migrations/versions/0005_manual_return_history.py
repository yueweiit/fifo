"""Let documented restorations retain historical provision without calculation rules."""

from alembic import op
from sqlalchemy.dialects.mysql import BIGINT

revision = "0005_manual_return_history"
down_revision = "0004_return_cost_precision"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "provision_movement",
        "policy_revision",
        existing_type=BIGINT(unsigned=True),
        nullable=True,
        comment="当日全局参数主键，凭证恢复历史准备时可空",
    )
    op.alter_column(
        "provision_movement",
        "rule_revision",
        existing_type=BIGINT(unsigned=True),
        nullable=True,
        comment="当日商品规则主键，凭证恢复历史准备时可空",
    )
    op.create_check_constraint(
        "ck_provision_movement_3",
        "provision_movement",
        "(policy_revision IS NOT NULL AND rule_revision IS NOT NULL) OR "
        "(movement_type='return_restore' AND policy_revision IS NULL AND rule_revision IS NULL)",
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading would require replacing recorded manual restoration evidence"
    )
