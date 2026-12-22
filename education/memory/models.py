from datetime import datetime, timezone

from sqlalchemy import (JSON, CheckConstraint, DateTime, ForeignKeyConstraint, Index,
                        Integer, String, Text, UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from education.infrastructure.database import Base


class UTCDateTime(TypeDecorator):
    """SQLite strips timezone offsets, so normalize on bind as well as on read."""
    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is None: return None
        if value.tzinfo is None: raise ValueError("Memory timestamps require timezone")
        value = value.astimezone(timezone.utc)
        return value.replace(tzinfo=None) if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        if value is None: return None
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


class MemoryItem(Base):
    __tablename__ = "memory_items"
    memory_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(100), index=True)
    owner_kind: Mapped[str] = mapped_column(String(40), default="student")
    content: Mapped[str] = mapped_column(Text)
    content_key: Mapped[str] = mapped_column(String(64))
    # NULL marks pre-V1 records. Date-only evidence must not acquire a made-up time.
    layer: Mapped[str | None] = mapped_column(String(2))
    scenarios: Mapped[list | None] = mapped_column(JSON)
    event_at: Mapped[str | None] = mapped_column(String(40))
    memory_type: Mapped[str] = mapped_column(String(20))
    epistemic_type: Mapped[str] = mapped_column(String(20))
    origin: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20))
    activity: Mapped[str] = mapped_column(String(20), default="normal")
    scope: Mapped[dict] = mapped_column(JSON)
    confidence: Mapped[float | None]
    importance: Mapped[float | None]
    tags: Mapped[list] = mapped_column(JSON)
    attributes: Mapped[dict] = mapped_column("metadata", JSON)
    version: Mapped[int] = mapped_column(Integer, default=1)
    index_status: Mapped[str] = mapped_column(String(20), default="pending")
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    valid_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    superseded_by: Mapped[str | None] = mapped_column(String(100))
    __mapper_args__ = {"version_id_col": version, "version_id_generator": False}
    __table_args__ = (
        ForeignKeyConstraint(["owner_kind", "student_id"], ["entities.kind", "entities.entity_id"]),
        UniqueConstraint("memory_id", "student_id"),
        UniqueConstraint("student_id", "content_key"),
        ForeignKeyConstraint(["superseded_by", "student_id"], ["memory_items.memory_id", "memory_items.student_id"]),
        CheckConstraint("owner_kind = 'student'"),
        CheckConstraint("length(content) BETWEEN 1 AND 2000"),
        CheckConstraint("version > 0"),
        CheckConstraint("memory_type IN ('episodic','semantic','procedural')"),
        CheckConstraint("epistemic_type IN ('fact','pattern','hypothesis')"),
        CheckConstraint("origin IN ('explicit','observed','inferred')"),
        CheckConstraint("status IN ('candidate','active','rejected','superseded','invalidated')"),
        CheckConstraint("activity IN ('normal','dormant') AND (activity <> 'dormant' OR status = 'active')"),
        CheckConstraint("NOT (status = 'active' AND epistemic_type = 'hypothesis')"),
        CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)"),
        CheckConstraint("importance IS NULL OR (importance >= 0 AND importance <= 1)"),
        CheckConstraint("index_status IN ('pending','ready','failed')"),
    )


class MemoryRevision(Base):
    __tablename__ = "memory_revisions"
    memory_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    student_id: Mapped[str] = mapped_column(String(100))
    snapshot: Mapped[dict] = mapped_column(JSON)
    operation: Mapped[str] = mapped_column(String(20))
    actor: Mapped[str] = mapped_column(String(100))
    source_event_id: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    __table_args__ = (
        ForeignKeyConstraint(["memory_id", "student_id"], ["memory_items.memory_id", "memory_items.student_id"]),
        ForeignKeyConstraint(["source_event_id", "student_id"], ["business_events.event_id", "business_events.student_id"]),
        UniqueConstraint("memory_id", "version", "student_id"),
        CheckConstraint("version > 0"),
    )


class MemoryEvidence(Base):
    __tablename__ = "memory_evidence"
    evidence_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(100))
    memory_id: Mapped[str] = mapped_column(String(100))
    memory_version: Mapped[int] = mapped_column(Integer)
    source_type: Mapped[str] = mapped_column(String(40))
    source_id: Mapped[str] = mapped_column(String(100))
    source_version: Mapped[int] = mapped_column(Integer)
    locator: Mapped[dict] = mapped_column(JSON)
    relation: Mapped[str] = mapped_column(String(20), default="supports")
    validity: Mapped[str] = mapped_column(String(20), default="valid")
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    __table_args__ = (
        ForeignKeyConstraint(["memory_id", "memory_version", "student_id"],
            ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        ForeignKeyConstraint(["source_type", "source_id", "student_id"], ["entities.kind", "entities.entity_id", "entities.student_id"]),
        UniqueConstraint("memory_id", "memory_version", "source_type", "source_id", "source_version"),
        Index("ix_memory_evidence_source", "source_type", "source_id", "source_version"),
        CheckConstraint("source_type = 'message' AND source_version > 0"),
        CheckConstraint("relation IN ('supports','contradicts','qualifies')"),
        CheckConstraint("validity IN ('valid','stale','invalid')"),
    )


class MemorySource(Base):
    __tablename__ = "memory_sources"
    source_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(40), default="message")
    student_id: Mapped[str] = mapped_column(String(100))
    source_version: Mapped[int] = mapped_column(Integer)
    source_hash: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)
    processed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    __table_args__ = (
        ForeignKeyConstraint(["source_type", "source_id", "student_id"], ["entities.kind", "entities.entity_id", "entities.student_id"]),
        CheckConstraint("source_type = 'message' AND source_version > 0"),
    )


class MemoryDependency(Base):
    """Typed non-message evidence. Public evidence projections union this with MemoryEvidence."""
    __tablename__ = "memory_dependencies"
    evidence_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(100))
    memory_id: Mapped[str] = mapped_column(String(100))
    memory_version: Mapped[int] = mapped_column(Integer)
    source_type: Mapped[str] = mapped_column(String(40))
    source_id: Mapped[str] = mapped_column(String(100))
    source_version: Mapped[int] = mapped_column(Integer)
    relation: Mapped[str] = mapped_column(String(20))
    validity: Mapped[str] = mapped_column(String(20))
    locator: Mapped[dict] = mapped_column(JSON)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime())
    grading_id: Mapped[str | None] = mapped_column(String(100))
    grading_version: Mapped[int | None] = mapped_column(Integer)
    attempt_id: Mapped[str | None] = mapped_column(String(100))
    entity_kind: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(100))
    parent_memory_id: Mapped[str | None] = mapped_column(String(100))
    parent_version: Mapped[int | None] = mapped_column(Integer)
    event_id: Mapped[str | None] = mapped_column(String(100))
    __table_args__ = (
        ForeignKeyConstraint(["memory_id", "memory_version", "student_id"],
            ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        ForeignKeyConstraint(["grading_id", "grading_version", "student_id"], ["gradings.grading_id", "gradings.version", "gradings.student_id"]),
        ForeignKeyConstraint(["attempt_id", "student_id"], ["attempts.attempt_id", "attempts.student_id"]),
        ForeignKeyConstraint(["entity_kind", "entity_id", "student_id"], ["entities.kind", "entities.entity_id", "entities.student_id"]),
        ForeignKeyConstraint(["parent_memory_id", "parent_version", "student_id"],
            ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        ForeignKeyConstraint(["event_id", "student_id"], ["business_events.event_id", "business_events.student_id"]),
        UniqueConstraint("memory_id", "memory_version", "source_type", "source_id", "source_version"),
        Index("ix_memory_dependency_source", "source_type", "source_id", "source_version"),
        Index("ix_memory_dependency_parent", "parent_memory_id", "parent_version"),
        CheckConstraint("source_version > 0 AND relation IN ('supports','contradicts','qualifies') AND validity IN ('valid','stale','invalid')"),
        CheckConstraint("(source_type = 'grading' AND grading_id IS NOT NULL AND grading_version IS NOT NULL AND grading_id = source_id AND grading_version = source_version "
            "AND attempt_id IS NULL AND entity_id IS NULL AND parent_memory_id IS NULL AND event_id IS NULL) OR "
            "(source_type = 'attempt' AND attempt_id IS NOT NULL AND attempt_id = source_id AND source_version = 1 "
            "AND grading_id IS NULL AND entity_id IS NULL AND parent_memory_id IS NULL AND event_id IS NULL) OR "
            "(source_type IN ('diagnosis','business_state') AND entity_id IS NOT NULL AND entity_kind IS NOT NULL AND entity_id = source_id "
            "AND ((source_type = 'diagnosis' AND entity_kind = 'diagnosis') OR (source_type = 'business_state' AND entity_kind = 'student_state')) "
            "AND grading_id IS NULL AND attempt_id IS NULL AND parent_memory_id IS NULL AND event_id IS NULL) OR "
            "(source_type = 'memory_revision' AND parent_memory_id IS NOT NULL AND parent_version IS NOT NULL AND parent_memory_id = source_id AND parent_version = source_version "
            "AND grading_id IS NULL AND attempt_id IS NULL AND entity_id IS NULL AND event_id IS NULL) OR "
            "(source_type = 'business_event' AND event_id IS NOT NULL AND event_id = source_id AND source_version = 1 "
            "AND grading_id IS NULL AND attempt_id IS NULL AND entity_id IS NULL AND parent_memory_id IS NULL)"),
    )


class MemoryAccessLog(Base):
    __tablename__ = "memory_access_logs"
    access_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(100), index=True)
    run_id: Mapped[str | None] = mapped_column(String(100), index=True)
    action_id: Mapped[str | None] = mapped_column(String(100))
    task_scope: Mapped[str] = mapped_column(String(40))
    query_id: Mapped[str] = mapped_column(String(100), index=True)
    memory_id: Mapped[str] = mapped_column(String(100))
    version: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(20))
    rank: Mapped[int | None] = mapped_column(Integer)
    score_components: Mapped[dict] = mapped_column(JSON)
    token_count: Mapped[int] = mapped_column(Integer)
    receipt_id: Mapped[str | None] = mapped_column(String(100))
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime())
    __table_args__ = (
        ForeignKeyConstraint(["memory_id", "version", "student_id"],
            ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        CheckConstraint("version > 0 AND token_count >= 0 AND (rank IS NULL OR rank > 0)"),
        CheckConstraint("stage IN ('recalled','ranked','injected','detail_read','evidence_read')"),
    )
