"""Keep an immutable chain of corrections for each shared inbound charge."""

from alembic import op
from sqlalchemy import Column
from sqlalchemy.dialects.mysql import BIGINT, JSON

revision = "0016_charge_revisions"
down_revision = "0015_inbound_charge_basis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "cost_revision",
        Column("previous_revision_id", BIGINT(unsigned=True), nullable=True),
    )
    op.add_column("cost_revision", Column("charge_context", JSON(), nullable=True))
    op.create_unique_constraint(
        "uq_cost_revision_charge_version", "cost_revision", ["id", "charge_id"]
    )
    op.create_unique_constraint(
        "uq_cost_revision_previous", "cost_revision", ["previous_revision_id"]
    )
    op.create_foreign_key(
        "fk_cost_revision_previous",
        "cost_revision",
        "cost_revision",
        ["previous_revision_id", "charge_id"],
        ["id", "charge_id"],
    )
    op.create_check_constraint(
        "ck_cost_revision_previous_charge",
        "cost_revision",
        "previous_revision_id IS NULL OR charge_id IS NOT NULL",
    )


def downgrade() -> None:
    raise RuntimeError(
        "Downgrading would remove the history of shared charge corrections"
    )
