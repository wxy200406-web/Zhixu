"""S7 derived memory, versioned evidence and successful-source watermarks; additive only."""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"


def upgrade():
    # Indexes add FK targets without rewriting generic business rows or SQLite triggers.
    op.create_index("uq_entities_kind_id_owner", "entities", ["kind", "entity_id", "student_id"], unique=True)
    op.create_index("uq_business_events_id_owner", "business_events", ["event_id", "student_id"], unique=True)
    op.create_table("memory_items",
        sa.Column("memory_id", sa.String(100), primary_key=True),
        sa.Column("student_id", sa.String(100), nullable=False),
        sa.Column("owner_kind", sa.String(40), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column("content_key", sa.String(64), nullable=False),
        sa.Column("memory_type", sa.String(20), nullable=False),
        sa.Column("epistemic_type", sa.String(20), nullable=False),
        sa.Column("origin", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("activity", sa.String(20), nullable=False),
        sa.Column("scope", sa.JSON, nullable=False),
        sa.Column("confidence", sa.Float), sa.Column("importance", sa.Float),
        sa.Column("tags", sa.JSON, nullable=False), sa.Column("metadata", sa.JSON, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("index_status", sa.String(20), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_until", sa.DateTime(timezone=True)),
        sa.Column("superseded_by", sa.String(100)),
        sa.ForeignKeyConstraint(["owner_kind", "student_id"], ["entities.kind", "entities.entity_id"]),
        sa.UniqueConstraint("memory_id", "student_id"), sa.UniqueConstraint("student_id", "content_key"),
        sa.ForeignKeyConstraint(["superseded_by", "student_id"], ["memory_items.memory_id", "memory_items.student_id"]),
        sa.CheckConstraint("owner_kind = 'student'"),
        sa.CheckConstraint("length(content) BETWEEN 1 AND 2000"), sa.CheckConstraint("version > 0"),
        sa.CheckConstraint("memory_type IN ('episodic','semantic','procedural')"),
        sa.CheckConstraint("epistemic_type IN ('fact','pattern','hypothesis')"),
        sa.CheckConstraint("origin IN ('explicit','observed','inferred')"),
        sa.CheckConstraint("status IN ('candidate','active','rejected','superseded','invalidated')"),
        sa.CheckConstraint("activity IN ('normal','dormant') AND (activity <> 'dormant' OR status = 'active')"),
        sa.CheckConstraint("NOT (status = 'active' AND epistemic_type = 'hypothesis')"),
        sa.CheckConstraint("confidence IS NULL OR (confidence >= 0 AND confidence <= 1)"),
        sa.CheckConstraint("importance IS NULL OR (importance >= 0 AND importance <= 1)"),
        sa.CheckConstraint("index_status IN ('pending','ready','failed')"))
    op.create_index("ix_memory_items_student_id", "memory_items", ["student_id"])
    op.create_table("memory_revisions",
        sa.Column("memory_id", sa.String(100), primary_key=True), sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("student_id", sa.String(100), nullable=False), sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("operation", sa.String(20), nullable=False), sa.Column("actor", sa.String(100), nullable=False),
        sa.Column("source_event_id", sa.String(100), nullable=False), sa.Column("reason", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["memory_id", "student_id"], ["memory_items.memory_id", "memory_items.student_id"]),
        sa.ForeignKeyConstraint(["source_event_id", "student_id"], ["business_events.event_id", "business_events.student_id"]),
        sa.UniqueConstraint("memory_id", "version", "student_id"), sa.CheckConstraint("version > 0"))
    op.create_table("memory_evidence",
        sa.Column("evidence_id", sa.String(100), primary_key=True), sa.Column("student_id", sa.String(100), nullable=False),
        sa.Column("memory_id", sa.String(100), nullable=False), sa.Column("memory_version", sa.Integer, nullable=False),
        sa.Column("source_type", sa.String(40), nullable=False), sa.Column("source_id", sa.String(100), nullable=False),
        sa.Column("source_version", sa.Integer, nullable=False), sa.Column("locator", sa.JSON, nullable=False),
        sa.Column("relation", sa.String(20), nullable=False), sa.Column("validity", sa.String(20), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["memory_id", "memory_version", "student_id"],
            ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        sa.ForeignKeyConstraint(["source_type", "source_id", "student_id"], ["entities.kind", "entities.entity_id", "entities.student_id"]),
        sa.UniqueConstraint("memory_id", "memory_version", "source_type", "source_id", "source_version"),
        sa.CheckConstraint("source_type = 'message' AND source_version > 0"),
        sa.CheckConstraint("relation IN ('supports','contradicts','qualifies')"),
        sa.CheckConstraint("validity IN ('valid','stale','invalid')"))
    op.create_index("ix_memory_evidence_source", "memory_evidence", ["source_type", "source_id", "source_version"])
    op.create_table("memory_sources",
        sa.Column("source_id", sa.String(100), primary_key=True), sa.Column("source_type", sa.String(40), nullable=False),
        sa.Column("student_id", sa.String(100), nullable=False), sa.Column("source_version", sa.Integer, nullable=False),
        sa.Column("source_hash", sa.String(64), nullable=False), sa.Column("result", sa.JSON, nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["source_type", "source_id", "student_id"], ["entities.kind", "entities.entity_id", "entities.student_id"]),
        sa.CheckConstraint("source_type = 'message' AND source_version > 0"))


def downgrade():
    for table in ("memory_sources", "memory_evidence", "memory_revisions", "memory_items"):
        op.drop_table(table)
    op.drop_index("uq_business_events_id_owner", "business_events")
    op.drop_index("uq_entities_kind_id_owner", "entities")
