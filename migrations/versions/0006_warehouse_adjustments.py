"""Store count snapshots and reviewable inventory adjustment proposals."""

from alembic import op
from sqlalchemy import Column, String, text
from sqlalchemy.dialects.mysql import BIGINT, DATETIME, JSON

revision = "0006_warehouse_adjustments"
down_revision = "0005_manual_return_history"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stock_count", Column("batch_snapshot", JSON, nullable=True))
    for column in (
        Column("basis_version", BIGINT(unsigned=True), nullable=True),
        Column("proposal", JSON, nullable=True),
        Column("rejected_at", DATETIME(fsp=6), nullable=True),
        Column("rejected_by", BIGINT(unsigned=True), nullable=True),
        Column("rejection_reason", String(500), nullable=True),
    ):
        op.add_column("inventory_adjustment", column)
    op.create_foreign_key(
        "fk_adjustment_rejected_by",
        "inventory_adjustment",
        "app_user",
        ["rejected_by"],
        ["id"],
    )
    op.create_check_constraint(
        "ck_inventory_adjustment_rejection",
        "inventory_adjustment",
        "(rejected_at IS NULL AND rejected_by IS NULL AND rejection_reason IS NULL) OR "
        "(rejected_at IS NOT NULL AND rejected_by IS NOT NULL AND rejection_reason IS NOT NULL "
        "AND confirmed_at IS NULL AND actor_id <> rejected_by AND basis_version IS NOT NULL)",
    )
    op.add_column(
        "inventory_adjustment_line",
        Column("source_batch_id", BIGINT(unsigned=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_adjustment_line_source_batch",
        "inventory_adjustment_line",
        "inventory_batch",
        ["source_batch_id", "product_id"],
        ["id", "product_id"],
    )

    # Initialized ledgers get the new permission choices without granting them to existing roles.
    connection = op.get_bind()
    if connection.scalar(text("SELECT id FROM business_settings LIMIT 1")) is not None:
        for code in (
            "inventory.count.submit",
            "inventory.count.review",
            "inventory.adjustment.submit",
            "inventory.adjustment.review",
            "settings.warehouse_policy.manage",
        ):
            connection.execute(
                text(
                    "INSERT INTO permission(code,scope_type) "
                    "SELECT :code,'global' WHERE NOT EXISTS (SELECT id FROM permission WHERE code=:code)"
                ),
                {"code": code},
            )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading would remove recorded warehouse count and approval evidence"
    )
