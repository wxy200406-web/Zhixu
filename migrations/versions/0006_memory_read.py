"""S9 version-bound memory access accounting; no business data changes."""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"


def upgrade():
    op.create_table("memory_access_logs",
        sa.Column("access_id", sa.String(100), primary_key=True), sa.Column("student_id", sa.String(100), nullable=False),
        sa.Column("run_id", sa.String(100)), sa.Column("action_id", sa.String(100)),
        sa.Column("task_scope", sa.String(40), nullable=False), sa.Column("query_id", sa.String(100), nullable=False),
        sa.Column("memory_id", sa.String(100), nullable=False), sa.Column("version", sa.Integer, nullable=False),
        sa.Column("stage", sa.String(20), nullable=False), sa.Column("rank", sa.Integer),
        sa.Column("score_components", sa.JSON, nullable=False), sa.Column("token_count", sa.Integer, nullable=False),
        sa.Column("receipt_id", sa.String(100)), sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["memory_id", "version", "student_id"], ["memory_revisions.memory_id", "memory_revisions.version", "memory_revisions.student_id"]),
        sa.CheckConstraint("version > 0 AND token_count >= 0 AND (rank IS NULL OR rank > 0)"),
        sa.CheckConstraint("stage IN ('recalled','ranked','injected','detail_read','evidence_read')"))
    for column in ("student_id", "run_id", "query_id"):
        op.create_index("ix_memory_access_logs_"+column, "memory_access_logs", [column])


def downgrade():
    op.drop_table("memory_access_logs")
