"""Keep source-code ambiguity visible across catalog synchronization and review."""

import sqlalchemy as sa
from alembic import op

revision = "0030_catalog_code_ambiguity"
down_revision = "0029_catalog_auto_link"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "catalog_item",
        sa.Column(
            "code_ambiguous", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
    )


def downgrade() -> None:
    op.drop_column("catalog_item", "code_ambiguous")
