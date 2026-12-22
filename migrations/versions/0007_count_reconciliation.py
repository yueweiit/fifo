"""Link historical count reviews to their Jingzhi order and verified evidence."""

from alembic import op
from sqlalchemy import Column, Integer, text
from sqlalchemy.dialects.mysql import BIGINT, JSON

revision = "0007_count_reconciliation"
down_revision = "0006_warehouse_adjustments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "count_review", Column("order_id", BIGINT(unsigned=True), nullable=True)
    )
    op.add_column("count_review", Column("order_revision_no", Integer, nullable=True))
    op.add_column("count_review", Column("review_context", JSON, nullable=True))
    op.create_foreign_key(
        "fk_count_review_order_revision",
        "count_review",
        "sales_order_revision",
        ["order_id", "order_revision_no"],
        ["order_id", "revision_no"],
    )
    op.create_check_constraint(
        "ck_count_review_order_revision",
        "count_review",
        "(order_id IS NULL AND order_revision_no IS NULL) OR (order_id IS NOT NULL AND order_revision_no IS NOT NULL)",
    )
    connection = op.get_bind()
    owner = connection.scalar(
        text("SELECT activated_by FROM business_settings LIMIT 1")
    )
    if owner is not None:
        for mode in ("automatic", "direct"):
            found = connection.scalar(
                text(
                    "SELECT id FROM warehouse_policy WHERE kind='count_correction' "
                    "AND approval_mode=:mode AND effective_at <= UTC_TIMESTAMP(6) LIMIT 1"
                ),
                {"mode": mode},
            )
            if found is None:
                revision_no = connection.scalar(
                    text(
                        "SELECT COALESCE(MAX(revision),0)+1 FROM warehouse_policy WHERE kind='count_correction'"
                    )
                )
                connection.execute(
                    text(
                        "INSERT INTO warehouse_policy(kind,revision,approval_mode,effective_at,operator_id,reason,recorded_at) "
                        "VALUES ('count_correction',:revision,:mode,UTC_TIMESTAMP(6),:owner,'count_reconciliation',UTC_TIMESTAMP(6))"
                    ),
                    {"revision": revision_no, "mode": mode, "owner": owner},
                )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading would remove the provenance of recorded count reviews"
    )
