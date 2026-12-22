"""Fresh databases for acceptance; never run fixtures against an existing database."""
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from education.bootstrap import migrate
from education.infrastructure.database import Database


@contextmanager
def isolated_database(base_url=None):
    if not base_url:
        with tempfile.TemporaryDirectory(prefix="education_eval_") as folder:
            url = "sqlite:///" + (Path(folder) / "case.db").as_posix()
            migrate(url)
            database = Database(url)
            try:
                yield url, database
            finally:
                database.engine.dispose()
        return
    source = make_url(base_url)
    if source.get_backend_name() != "postgresql":
        raise ValueError("Acceptance base URL must be PostgreSQL")
    name = "education_eval_" + uuid4().hex
    assert re.fullmatch(r"education_eval_[0-9a-f]{32}", name)
    admin = create_engine(source, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    created, database = False, None
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
            created = True
        url = source.set(database=name).render_as_string(hide_password=False)
        migrate(url)
        database = Database(url)
        yield url, database
    finally:
        if database:
            database.engine.dispose()
        if created:
            # Exact name was generated and CREATE succeeded in this invocation.
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()
