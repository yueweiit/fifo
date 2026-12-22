"""Create the reviewed MySQL schema in an empty database."""

from pathlib import Path

from alembic import op
from sqlalchemy import inspect

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    existing = inspect(connection)
    if (
        set(existing.get_table_names()) - {"alembic_version"}
        or existing.get_view_names()
    ):
        raise RuntimeError("Initial migration requires an empty MySQL database")

    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    statements = []
    for line in ddl.splitlines():
        if not line.strip() or line.lstrip().startswith("--"):
            continue
        statements.append(line)
        if line.rstrip().endswith(";"):
            connection.exec_driver_sql("\n".join(statements))
            statements.clear()
    if statements:
        raise RuntimeError("Incomplete statement in initial migration")


def downgrade() -> None:
    raise RuntimeError("Reversing the baseline would drop business tables and data")
