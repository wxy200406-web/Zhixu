"""PostgreSQL ownership and invariant guards; no business rows are rewritten or removed."""
from alembic import op

revision = "0003"
down_revision = "0002"

CHECKS = (
    ("entities", "ck_entities_positive_version", "version > 0"),
    ("attempts", "ck_attempt_exercise_version", "exercise_version > 0"),
    ("gradings", "ck_grading_positive_version", "version > 0"),
    ("background_tasks", "ck_job_retry_bounds", "retry_count >= 0 AND max_retries > 0 AND retry_count <= max_retries"),
    ("background_tasks", "ck_job_status", "status IN ('pending','running','success','failed','cancelled')"),
    ("background_tasks", "ck_running_job_lease", "status <> 'running' OR (locked_by IS NOT NULL AND lease_until IS NOT NULL)"),
    ("embedding_records", "ck_embedding_shape", "dimension > 0 AND source_version > 0 AND json_array_length(vector) = dimension AND (vector_native IS NULL OR vector_dims(vector_native) = dimension)"),
    ("model_budget_accounts", "ck_model_budget_nonnegative", "token_limit > 0 AND call_limit > 0 AND calls >= 0 AND calls <= call_limit AND used_tokens >= 0 AND reserved_tokens >= 0"),
    ("model_budget_receipts", "ck_model_receipt_shape", "reserved_tokens > 0 AND status IN ('reserved','known','unknown') AND (input_tokens IS NULL OR input_tokens >= 0) AND (output_tokens IS NULL OR output_tokens >= 0)"),
)


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.create_unique_constraint("uq_attempt_owner", "attempts", ["attempt_id", "student_id"])
    op.create_foreign_key("fk_grading_attempt_owner", "gradings", "attempts", ["attempt_id", "student_id"], ["attempt_id", "student_id"])
    for table, name, condition in CHECKS:
        op.create_check_constraint(name, table, condition)


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    for table, name, _ in reversed(CHECKS):
        op.drop_constraint(name, table, type_="check")
    op.drop_constraint("fk_grading_attempt_owner", "gradings", type_="foreignkey")
    op.drop_constraint("uq_attempt_owner", "attempts", type_="unique")
