from alembic import context

from fifo_app.database import create_db_engine, database_url


def run_online() -> None:
    engine = create_db_engine(database_url())
    try:
        with engine.connect() as connection:
            context.configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("The MySQL baseline must be applied to a live connection")

run_online()
