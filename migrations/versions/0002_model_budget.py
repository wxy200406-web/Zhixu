"""Persistent shared model allowance; additive, preserves business data."""
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"


def upgrade():
    op.create_table("model_budget_accounts",
        sa.Column("account_id", sa.String(100), primary_key=True),
        sa.Column("token_limit", sa.Integer, nullable=False),
        sa.Column("call_limit", sa.Integer, nullable=False),
        sa.Column("calls", sa.Integer, nullable=False),
        sa.Column("used_tokens", sa.Integer, nullable=False),
        sa.Column("reserved_tokens", sa.Integer, nullable=False))
    op.create_table("model_budget_receipts",
        sa.Column("receipt_id", sa.String(100), primary_key=True),
        sa.Column("account_id", sa.String(100), sa.ForeignKey("model_budget_accounts.account_id"), nullable=False),
        sa.Column("reserved_tokens", sa.Integer, nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("input_tokens", sa.Integer), sa.Column("output_tokens", sa.Integer))
    op.create_index("ix_model_budget_receipts_account_id", "model_budget_receipts", ["account_id"])


def downgrade():
    op.drop_table("model_budget_receipts")
    op.drop_table("model_budget_accounts")
