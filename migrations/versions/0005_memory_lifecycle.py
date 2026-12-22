"""S8 typed evidence dependencies and append-only revisions. Existing S7 evidence stays intact."""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"


def upgrade():
    op.create_index("uq_gradings_id_version_owner", "gradings", ["grading_id", "version", "student_id"], unique=True)
    op.create_index("uq_attempts_id_owner", "attempts", ["attempt_id", "student_id"], unique=True)
    op.create_table("memory_dependencies",
        sa.Column("evidence_id", sa.String(100), primary_key=True),
        sa.Column("student_id", sa.String(100), nullable=False),
        sa.Column("memory_id", sa.String(100), nullable=False), sa.Column("memory_version", sa.Integer, nullable=False),
        sa.Column("source_type", sa.String(40), nullable=False), sa.Column("source_id", sa.String(100), nullable=False),
        sa.Column("source_version", sa.Integer, nullable=False), sa.Column("relation", sa.String(20), nullable=False),
        sa.Column("validity", sa.String(20), nullable=False), sa.Column("locator", sa.JSON, nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("grading_id", sa.String(100)), sa.Column("grading_version", sa.Integer),
        sa.Column("attempt_id", sa.String(100)), sa.Column("entity_kind", sa.String(40)), sa.Column("entity_id", sa.String(100)),
        sa.Column("parent_memory_id", sa.String(100)), sa.Column("parent_version", sa.Integer), sa.Column("event_id", sa.String(100)),
        sa.ForeignKeyConstraint(["memory_id", "memory_version", "student_id"], ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        sa.ForeignKeyConstraint(["grading_id", "grading_version", "student_id"], ["gradings.grading_id", "gradings.version", "gradings.student_id"]),
        sa.ForeignKeyConstraint(["attempt_id", "student_id"], ["attempts.attempt_id", "attempts.student_id"]),
        sa.ForeignKeyConstraint(["entity_kind", "entity_id", "student_id"], ["entities.kind", "entities.entity_id", "entities.student_id"]),
        sa.ForeignKeyConstraint(["parent_memory_id", "parent_version", "student_id"], ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        sa.ForeignKeyConstraint(["event_id", "student_id"], ["business_events.event_id", "business_events.student_id"]),
        sa.UniqueConstraint("memory_id", "memory_version", "source_type", "source_id", "source_version"),
        sa.CheckConstraint("source_version > 0 AND relation IN ('supports','contradicts','qualifies') AND validity IN ('valid','stale','invalid')"),
        sa.CheckConstraint("(source_type = 'grading' AND grading_id IS NOT NULL AND grading_version IS NOT NULL AND grading_id = source_id AND grading_version = source_version "
            "AND attempt_id IS NULL AND entity_id IS NULL AND parent_memory_id IS NULL AND event_id IS NULL) OR "
            "(source_type = 'attempt' AND attempt_id IS NOT NULL AND attempt_id = source_id AND source_version = 1 "
            "AND grading_id IS NULL AND entity_id IS NULL AND parent_memory_id IS NULL AND event_id IS NULL) OR "
            "(source_type IN ('diagnosis','business_state') AND entity_id IS NOT NULL AND entity_kind IS NOT NULL AND entity_id = source_id "
            "AND ((source_type = 'diagnosis' AND entity_kind = 'diagnosis') OR (source_type = 'business_state' AND entity_kind = 'student_state')) "
            "AND grading_id IS NULL AND attempt_id IS NULL AND parent_memory_id IS NULL AND event_id IS NULL) OR "
            "(source_type = 'memory_revision' AND parent_memory_id IS NOT NULL AND parent_version IS NOT NULL AND parent_memory_id = source_id AND parent_version = source_version "
            "AND grading_id IS NULL AND attempt_id IS NULL AND entity_id IS NULL AND event_id IS NULL) OR "
            "(source_type = 'business_event' AND event_id IS NOT NULL AND event_id = source_id AND source_version = 1 "
            "AND grading_id IS NULL AND attempt_id IS NULL AND entity_id IS NULL AND parent_memory_id IS NULL)"))
    op.create_index("ix_memory_dependency_source", "memory_dependencies", ["source_type", "source_id", "source_version"])
    op.create_index("ix_memory_dependency_parent", "memory_dependencies", ["parent_memory_id", "parent_version"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE FUNCTION deny_memory_revision_mutation() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'memory revisions are append-only'; END; $$")
        op.execute("CREATE TRIGGER immutable_memory_revisions BEFORE UPDATE OR DELETE ON memory_revisions FOR EACH ROW EXECUTE FUNCTION deny_memory_revision_mutation()")
    else:
        op.execute("CREATE TRIGGER immutable_memory_revision_update BEFORE UPDATE ON memory_revisions BEGIN SELECT RAISE(ABORT, 'memory revisions are append-only'); END")
        op.execute("CREATE TRIGGER immutable_memory_revision_delete BEFORE DELETE ON memory_revisions BEGIN SELECT RAISE(ABORT, 'memory revisions are append-only'); END")


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER immutable_memory_revisions ON memory_revisions")
        op.execute("DROP FUNCTION deny_memory_revision_mutation()")
    else:
        op.execute("DROP TRIGGER immutable_memory_revision_update")
        op.execute("DROP TRIGGER immutable_memory_revision_delete")
    op.drop_table("memory_dependencies")
    op.drop_index("uq_attempts_id_owner", "attempts")
    op.drop_index("uq_gradings_id_version_owner", "gradings")
