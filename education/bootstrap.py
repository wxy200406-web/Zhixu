from copy import deepcopy

from alembic import command
from alembic.config import Config

from education.config import DEFAULT_TIMEZONE, ROOT, Settings
from education.core.contracts import entity_schema, read_resource, registry, validate
from education.core.types import DomainError, SystemClock
from education.infrastructure.database import Database, Entity, put_entity


def migrate(url):
    for name in ("alembic.ini", "migrations/env.py"):
        if not (ROOT / name).is_file():
            raise RuntimeError(f"Missing migration resource: {name}")
    if not any((ROOT / "migrations/versions").glob("*.py")):
        raise RuntimeError("Missing migrations/versions")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    cfg.attributes["explicit_url"] = True
    command.upgrade(cfg, "head")


def seed_if_missing(db, kind, identity, data, student_id=None):
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(Entity).values(kind=kind, entity_id=identity, student_id=student_id,
        version=data.get("version", data.get("state_version", 1)), data=data)
        .on_conflict_do_nothing(index_elements=["kind", "entity_id"]))


def read_catalog(clock):
    catalog = read_resource("data/catalog.json")
    now = clock.now().isoformat()
    try:
        knowledge, exercises = catalog["knowledge_points"], catalog["exercises"]
        for rows, key in ((knowledge, "knowledge_id"), (exercises, "exercise_id")):
            if not isinstance(rows, list) or not rows or len({r[key] for r in rows}) != len(rows):
                raise ValueError
        ids = {k["knowledge_id"] for k in knowledge}
        for k in knowledge:
            validate(entity_schema("KnowledgePoint"), k)
            if not ids.issuperset(k["prerequisite_ids"]):
                raise ValueError
        for q in exercises:
            validate(entity_schema("Exercise"), _exercise(q, now))
            if not ids.issuperset(q["knowledge_ids"]):
                raise ValueError
    except (KeyError, TypeError, ValueError, DomainError):
        raise RuntimeError("Invalid catalog.json entities, IDs or references") from None
    return catalog


def _exercise(question, now):
    return deepcopy(question) | {"version": 1, "owner_student_id": None,
                                 "created_at": now, "updated_at": now}


def seed_catalog(db, clock, exercise_ids=None, *, catalog=None):
    if catalog is None:
        catalog = read_catalog(clock)
    for k in catalog["knowledge_points"]:
        seed_if_missing(db, "knowledge", k["knowledge_id"], k)
    for q in catalog["exercises"]:
        if exercise_ids is not None and q["exercise_id"] not in exercise_ids: continue
        value = _exercise(q, clock.now().isoformat())
        seed_if_missing(db, "exercise", q["exercise_id"], value)


def seed_student(db, clock, student_id, timezone=DEFAULT_TIMEZONE):
    seed_if_missing(db, "student", student_id, {"student_id": student_id, "grade": "高一", "timezone": timezone}, student_id)
    seed_if_missing(db, "student_state", student_id, {"student_id": student_id, "grade": "高一", "goal": None,
        "daily_available_minutes": None, "preferences": {}, "mastery": [], "latest_diagnosis_id": None,
        "state_version": 1, "diagnosis_stale": False, "updated_at": clock.now().isoformat()}, student_id)


def initialize(settings=None):
    settings = settings or Settings.from_env()
    clock = SystemClock()
    registry()
    catalog = read_catalog(clock)
    migrate(settings.database_url)
    database = Database(settings.database_url)
    with database.transaction() as db:
        seed_catalog(db, clock, catalog=catalog)
        if settings.seed_demo:
            for sid in set(settings.auth_tokens.values()):
                seed_student(db, clock, sid, settings.timezone)
    return database
