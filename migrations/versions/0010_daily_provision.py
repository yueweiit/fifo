"""Keep the daily provision cutoff and the surviving batch layers."""

from alembic import op
from sqlalchemy import DECIMAL, Column, Date, ForeignKey, String
from sqlalchemy.dialects.mysql import BIGINT, DATETIME, JSON

revision = "0010_daily_provision"
down_revision = "0009_cancel_impairment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "business_settings", Column("provision_start_on", Date, nullable=True)
    )
    op.add_column("cancel_source", Column("provision_layers", JSON, nullable=True))
    op.alter_column(
        "issue_part",
        "writeoff_amount",
        existing_type=DECIMAL(20, 6),
        type_=DECIMAL(30, 6),
        existing_nullable=False,
        existing_comment="本组已转销的跌价绝对额",
    )
    op.alter_column(
        "return_source",
        "restored_provision",
        existing_type=DECIMAL(20, 6),
        type_=DECIMAL(30, 6),
        existing_nullable=False,
        existing_comment="恢复的历史跌价金额",
    )
    op.create_table(
        "provision_checkpoint",
        Column(
            "product_id",
            BIGINT(unsigned=True),
            ForeignKey("product.id"),
            primary_key=True,
        ),
        Column("through_on", Date, nullable=False),
        Column("inventory_digest", String(64), nullable=False),
        Column("layers", JSON, nullable=False),
        Column("recorded_at", DATETIME(fsp=6), nullable=False),
    )
    op.drop_constraint("ck_provision_movement_3", "provision_movement", type_="check")
    op.create_check_constraint(
        "ck_provision_movement_3",
        "provision_movement",
        "(policy_revision IS NOT NULL AND rule_revision IS NOT NULL) OR "
        "(movement_type IN ('return_restore','cancel_restore') AND policy_revision IS NULL AND rule_revision IS NULL) OR "
        "(movement_type='accrual' AND cancel_source_id IS NOT NULL) OR "
        "(cancel_source_id IS NULL AND source_key LIKE 'daily:%' "
        "AND movement_type IN ('accrual','sale_writeoff','adjustment_release'))",
    )
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES ('inventory.provision.run','global') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading would discard the daily provision cutoff and batch layers"
    )
