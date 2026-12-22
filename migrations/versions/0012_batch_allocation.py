"""Publish revised batch provision shares while retaining their source history."""

from alembic import op
from sqlalchemy import Column, String
from sqlalchemy.dialects.mysql import BIGINT

revision = "0012_batch_allocation"
down_revision = "0011_impairment_report_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("batch_allocation", Column("request_key", String(104), nullable=True))
    op.add_column(
        "batch_allocation", Column("request_signature", String(64), nullable=True)
    )
    op.create_unique_constraint(
        "uq_batch_allocation_request", "batch_allocation", ["batch_id", "request_key"]
    )
    op.add_column(
        "provision_share",
        Column("superseded_by_allocation_id", BIGINT(unsigned=True), nullable=True),
    )
    op.create_index(
        "ix_provision_share_active",
        "provision_share",
        ["movement_id", "superseded_by_allocation_id"],
    )
    op.create_foreign_key(
        "fk_provision_share_superseded",
        "provision_share",
        "batch_allocation",
        ["superseded_by_allocation_id", "batch_id"],
        ["id", "batch_id"],
    )
    op.drop_constraint("ck_provision_movement_3", "provision_movement", type_="check")
    op.create_check_constraint(
        "ck_provision_movement_3",
        "provision_movement",
        "(policy_revision IS NOT NULL AND rule_revision IS NOT NULL) OR "
        "(movement_type IN ('return_restore','cancel_restore') AND policy_revision IS NULL AND rule_revision IS NULL) OR "
        "(movement_type='accrual' AND cancel_source_id IS NOT NULL) OR "
        "(cancel_source_id IS NULL AND source_key LIKE 'daily:%' "
        "AND movement_type IN ('accrual','sale_writeoff','adjustment_release')) OR "
        "(movement_type='allocation_transfer' AND source_key LIKE 'allocation:%' AND amount=0)",
    )
    op.execute(
        "INSERT INTO permission(code,scope_type) VALUES ('inventory.batch_allocation.manage','global') "
        "ON DUPLICATE KEY UPDATE code=permission.code"
    )


def downgrade() -> None:
    raise RuntimeError("Downgrading would count superseded provision shares again")
