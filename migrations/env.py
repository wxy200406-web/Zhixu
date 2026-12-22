from alembic import context
from sqlalchemy import engine_from_config, pool
from education.config import Settings
from education.infrastructure.database import Base
from education.memory import models as memory_models

config = context.config
if not config.attributes.get("explicit_url"):
    config.set_main_option("sqlalchemy.url", Settings.from_env().database_url.replace("%", "%%"))


def run():
    if context.is_offline_mode():
        context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=Base.metadata, literal_binds=True)
        with context.begin_transaction(): context.run_migrations()
    else:
        engine = engine_from_config(config.get_section(config.config_ini_section), prefix="sqlalchemy.", poolclass=pool.NullPool)
        with engine.connect() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("PRAGMA busy_timeout=30000")
                if connection.exec_driver_sql("PRAGMA journal_mode").scalar().lower() != "wal":
                    connection.exec_driver_sql("PRAGMA journal_mode=WAL")
                connection.commit()
            context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=connection.dialect.name == "sqlite")
            with context.begin_transaction(): context.run_migrations()

run()
