from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone

from sqlalchemy import (JSON, Boolean, DateTime, ForeignKey, Index, Integer, String,
                        Text, UniqueConstraint, create_engine, event, select)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from education.core.types import DomainError


class Base(DeclarativeBase):
    pass


class Entity(Base):
    __tablename__ = "entities"
    kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str | None] = mapped_column(String(100), index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    data: Mapped[dict] = mapped_column(JSON)
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}
    __table_args__ = (Index("uq_entities_kind_id_owner", "kind", "entity_id", "student_id", unique=True),)


class AttemptRow(Base):
    __tablename__ = "attempts"
    attempt_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(100), index=True)
    exercise_id: Mapped[str] = mapped_column(String(100))
    exercise_version: Mapped[int] = mapped_column(Integer)
    assignment_id: Mapped[str | None] = mapped_column(String(100))
    student_answer: Mapped[str] = mapped_column(Text)
    submitted_at: Mapped[str] = mapped_column(String(50))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    __table_args__ = (UniqueConstraint("student_id", "idempotency_key"),
        Index("uq_attempts_id_owner", "attempt_id", "student_id", unique=True))


@event.listens_for(AttemptRow, "before_update")
@event.listens_for(AttemptRow, "before_delete")
def immutable_attempt(*args):
    raise DomainError("invalid_input", "原始作答不可修改或删除")


class GradingRow(Base):
    __tablename__ = "gradings"
    grading_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(ForeignKey("attempts.attempt_id"), index=True)
    student_id: Mapped[str] = mapped_column(String(100), index=True)
    version: Mapped[int] = mapped_column(Integer)
    data: Mapped[dict] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("attempt_id", "version"),
        Index("uq_gradings_id_version_owner", "grading_id", "version", "student_id", unique=True))


class Idempotency(Base):
    __tablename__ = "idempotency"
    student_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    operation: Mapped[str] = mapped_column(String(80), primary_key=True)
    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)


class EventRow(Base):
    __tablename__ = "business_events"
    event_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str | None] = mapped_column(String(100), index=True)
    data: Mapped[dict] = mapped_column(JSON)
    dispatched: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (Index("uq_business_events_id_owner", "event_id", "student_id", unique=True),)


class DeliveryRow(Base):
    __tablename__ = "event_deliveries"
    event_id: Mapped[str] = mapped_column(ForeignKey("business_events.event_id"), primary_key=True)
    subscriber: Mapped[str] = mapped_column(String(100), primary_key=True)
    data: Mapped[dict] = mapped_column(JSON)


class JobRow(Base):
    __tablename__ = "background_tasks"
    task_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    task_type: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, default=3)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(String(100))
    error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_jobs_poll", "status", "scheduled_at"),)


class RunEvent(Base):
    __tablename__ = "run_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(100), index=True)
    student_id: Mapped[str] = mapped_column(String(100), index=True)
    event_type: Mapped[str] = mapped_column(String(40))
    data: Mapped[dict] = mapped_column(JSON)


class EmbeddingRow(Base):
    __tablename__ = "embedding_records"
    entity_type: Mapped[str] = mapped_column(String(30), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    model: Mapped[str] = mapped_column(String(200), primary_key=True)
    model_version: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str | None] = mapped_column(String(100), index=True)
    dimension: Mapped[int] = mapped_column(Integer)
    vector: Mapped[list] = mapped_column(JSON)
    content_hash: Mapped[str] = mapped_column(String(64))
    source_version: Mapped[int] = mapped_column(Integer)


class BudgetAccount(Base):
    __tablename__ = "model_budget_accounts"
    account_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    token_limit: Mapped[int] = mapped_column(Integer)
    call_limit: Mapped[int] = mapped_column(Integer)
    calls: Mapped[int] = mapped_column(Integer, default=0)
    used_tokens: Mapped[int] = mapped_column(Integer, default=0)
    reserved_tokens: Mapped[int] = mapped_column(Integer, default=0)


class BudgetReceipt(Base):
    __tablename__ = "model_budget_receipts"
    receipt_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("model_budget_accounts.account_id"), index=True)
    reserved_tokens: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)


class Database:
    def __init__(self, url):
        options = {}
        if url.startswith("sqlite"):
            options["connect_args"] = {"check_same_thread": False, "timeout": 30}
            if ":memory:" in url:
                options["poolclass"] = StaticPool
        self.engine = create_engine(url, **options)
        if url.startswith("sqlite"):
            @event.listens_for(self.engine, "connect")
            def configure_sqlite(conn, _):
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA busy_timeout=30000")
                # journal_mode is persistent and is configured once by migration.
                # Changing it while another connection writes can ignore busy_timeout.
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def create_for_tests(self):
        Base.metadata.create_all(self.engine)

    @contextmanager
    def transaction(self):
        with self.sessions.begin() as session:
            yield session


def get_entity(db, kind, entity_id, student_id=None, *, public=False):
    row = db.get(Entity, (kind, entity_id))
    if row is None or (not public and row.student_id != student_id):
        raise DomainError("forbidden_or_not_found", "记录不存在或无权访问")
    return deepcopy(row.data)


def list_entities(db, kind, student_id=None, *, public=False):
    query = select(Entity).where(Entity.kind == kind)
    if not public:
        query = query.where(Entity.student_id == student_id)
    return [deepcopy(row.data) for row in db.scalars(query.order_by(Entity.entity_id))]


def put_entity(db, kind, entity_id, data, student_id=None, expected_version=None):
    row = db.get(Entity, (kind, entity_id))
    if row is not None:
        if row.student_id != student_id:
            raise DomainError("forbidden_or_not_found", "记录不存在或无权访问")
        if expected_version is not None and row.version != expected_version:
            raise DomainError("version_conflict", "数据版本已变更，请重新读取")
        row.version += 1
        row.data = deepcopy(data)
    else:
        if expected_version is not None:
            raise DomainError("version_conflict", "记录尚不存在")
        row = Entity(kind=kind, entity_id=entity_id, student_id=student_id,
                     version=data.get("version", data.get("state_version", 1)), data=deepcopy(data))
        db.add(row)
    db.flush()
    return data


def append_message(db, data):
    student_id, session_id = data["student_id"], data["session_id"]
    put_entity(db, "message", data["message_id"], data, student_id)
    row = db.get(Entity, ("message_order", session_id))
    ids = list(row.data["ids"]) if row else []
    if data["message_id"] not in ids: ids.append(data["message_id"])
    put_entity(db, "message_order", session_id, {"ids": ids}, student_id)


def ordered_messages(db, student_id, session_id):
    values = [m for m in list_entities(db, "message", student_id) if m["session_id"] == session_id]
    row = db.get(Entity, ("message_order", session_id))
    if row and row.student_id != student_id:
        raise DomainError("forbidden_or_not_found", "消息索引无权访问")
    positions = {mid: i for i, mid in enumerate(row.data["ids"])} if row else {}
    return sorted(values, key=lambda m: (positions.get(m["message_id"], len(positions)), m["created_at"], m["message_id"]))
