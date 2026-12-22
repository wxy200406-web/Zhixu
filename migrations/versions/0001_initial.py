"""Initial immutable submissions, versioned entities, outbox, jobs and traces.

Revision ID: 0001
"""
from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None


def upgrade():
    op.create_table("entities", sa.Column("kind", sa.String(40), primary_key=True),
        sa.Column("entity_id", sa.String(100), primary_key=True), sa.Column("student_id", sa.String(100)),
        sa.Column("version", sa.Integer, nullable=False), sa.Column("data", sa.JSON, nullable=False))
    op.create_index("ix_entities_student_id", "entities", ["student_id"])
    op.create_table("attempts", sa.Column("attempt_id", sa.String(100), primary_key=True),
        sa.Column("student_id", sa.String(100), nullable=False), sa.Column("exercise_id", sa.String(100), nullable=False),
        sa.Column("exercise_version", sa.Integer, nullable=False), sa.Column("assignment_id", sa.String(100)),
        sa.Column("student_answer", sa.Text, nullable=False), sa.Column("submitted_at", sa.String(50), nullable=False),
        sa.Column("idempotency_key", sa.String(200), nullable=False), sa.UniqueConstraint("student_id", "idempotency_key"))
    op.create_index("ix_attempts_student_id", "attempts", ["student_id"])
    op.create_table("gradings", sa.Column("grading_id", sa.String(100), primary_key=True),
        sa.Column("attempt_id", sa.String(100), sa.ForeignKey("attempts.attempt_id"), nullable=False),
        sa.Column("student_id", sa.String(100), nullable=False), sa.Column("version", sa.Integer, nullable=False),
        sa.Column("data", sa.JSON, nullable=False), sa.UniqueConstraint("attempt_id", "version"))
    op.create_index("ix_gradings_student_id", "gradings", ["student_id"])
    op.create_index("ix_gradings_attempt_id", "gradings", ["attempt_id"])
    op.create_table("idempotency", sa.Column("student_id", sa.String(100), primary_key=True),
        sa.Column("operation", sa.String(80), primary_key=True), sa.Column("key", sa.String(200), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("result", sa.JSON, nullable=False))
    op.create_table("business_events", sa.Column("event_id", sa.String(100), primary_key=True),
        sa.Column("student_id", sa.String(100)), sa.Column("data", sa.JSON, nullable=False), sa.Column("dispatched", sa.Boolean, nullable=False))
    op.create_index("ix_business_events_student_id", "business_events", ["student_id"])
    op.create_table("event_deliveries", sa.Column("event_id", sa.String(100), sa.ForeignKey("business_events.event_id"), primary_key=True),
        sa.Column("subscriber", sa.String(100), primary_key=True), sa.Column("data", sa.JSON, nullable=False))
    op.create_table("background_tasks", sa.Column("task_id", sa.String(100), primary_key=True),
        sa.Column("task_type", sa.String(40), nullable=False), sa.Column("payload", sa.JSON, nullable=False),
        sa.Column("idempotency_key", sa.String(200), unique=True, nullable=False), sa.Column("status", sa.String(20), nullable=False),
        sa.Column("retry_count", sa.Integer, nullable=False), sa.Column("max_retries", sa.Integer, nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False), sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("locked_by", sa.String(100)), sa.Column("error", sa.Text))
    op.create_index("ix_background_tasks_status", "background_tasks", ["status"])
    op.create_index("ix_jobs_poll", "background_tasks", ["status", "scheduled_at"])
    op.create_table("run_events", sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(100), nullable=False), sa.Column("student_id", sa.String(100), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False), sa.Column("data", sa.JSON, nullable=False))
    op.create_index("ix_run_events_run_id", "run_events", ["run_id"])
    op.create_index("ix_run_events_student_id", "run_events", ["student_id"])
    op.create_table("embedding_records", sa.Column("entity_type", sa.String(30), primary_key=True),
        sa.Column("entity_id", sa.String(100), primary_key=True), sa.Column("model", sa.String(200), primary_key=True),
        sa.Column("model_version", sa.String(100), primary_key=True), sa.Column("student_id", sa.String(100)),
        sa.Column("dimension", sa.Integer, nullable=False), sa.Column("vector", sa.JSON, nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False), sa.Column("source_version", sa.Integer, nullable=False))
    op.create_index("ix_embedding_records_student_id", "embedding_records", ["student_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        op.execute("ALTER TABLE embedding_records ADD COLUMN vector_native vector")
        op.execute("CREATE FUNCTION deny_attempt_mutation() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'original attempts are immutable'; END; $$")
        op.execute("CREATE TRIGGER immutable_attempts BEFORE UPDATE OR DELETE ON attempts FOR EACH ROW EXECUTE FUNCTION deny_attempt_mutation()")
    elif op.get_bind().dialect.name == "sqlite":
        op.execute("CREATE TRIGGER immutable_attempt_update BEFORE UPDATE ON attempts BEGIN SELECT RAISE(ABORT, 'original attempts are immutable'); END")
        op.execute("CREATE TRIGGER immutable_attempt_delete BEFORE DELETE ON attempts BEGIN SELECT RAISE(ABORT, 'original attempts are immutable'); END")


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS immutable_attempts ON attempts")
        op.execute("DROP FUNCTION IF EXISTS deny_attempt_mutation()")
    for table in ("embedding_records", "run_events", "background_tasks", "event_deliveries", "business_events",
                  "idempotency", "gradings", "attempts", "entities"):
        op.drop_table(table)
