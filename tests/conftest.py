import pytest
from fastapi.testclient import TestClient

from education.api.app import create_app
from education.bootstrap import migrate, seed_catalog, seed_student
from education.config import Settings
from education.core.types import Actor, VirtualClock
from education.infrastructure.database import Database, put_entity
from education.evaluation.isolation import isolated_database


def pytest_addoption(parser):
    parser.addoption("--postgres", action="store_true", help="Use fresh PostgreSQL databases from local configuration")


def pytest_configure(config):
    config.addinivalue_line("markers", "postgres: requires --postgres and real PostgreSQL")


@pytest.fixture
def isolated_db(request):
    base_url = Settings.from_env().budget_database_url if request.config.getoption("--postgres") else None
    if request.node.get_closest_marker("postgres") and not base_url:
        pytest.skip("real PostgreSQL acceptance requires --postgres")
    with isolated_database(base_url) as value:
        yield value


@pytest.fixture
def env(isolated_db):
    url, database = isolated_db
    clock = VirtualClock("2026-12-13T09:00:00+08:00")
    settings = Settings(database_url=url, auth_tokens={"alice-token": "S1", "bob-token": "S2"})
    with database.transaction() as db:
        seed_catalog(db, clock)
        for sid in ("S1", "S2"):
            seed_student(db, clock, sid)
            put_entity(db, "session", "SE"+sid, {"session_id": "SE"+sid, "student_id": sid, "active_execution_id": None}, sid)
    app = create_app(settings, database=database, clock=clock)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer alice-token"
        yield app, client, database, clock
    database.engine.dispose()
