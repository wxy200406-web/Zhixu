"""Append V1 fields without reclassifying or rewriting existing rows."""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade():
    op.add_column("memory_items", sa.Column("layer", sa.String(2)))
    op.add_column("memory_items", sa.Column("scenarios", sa.JSON()))
    op.add_column("memory_items", sa.Column("event_at", sa.String(40)))


def downgrade():
    for column in ("event_at", "scenarios", "layer"):
        op.drop_column("memory_items", column)
