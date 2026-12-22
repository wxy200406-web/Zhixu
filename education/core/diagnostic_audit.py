"""Recover read-only executor audit after its proposed business update rolls back."""
from education.core.types import Actor
from education.infrastructure.database import Entity, put_entity


def ensure_namespace(db, audit, clock, status="running", error=None):
    if not audit["owns_run"]:
        return
    sid, session_id, run_id = audit["student_id"], audit["session_id"], audit["run_id"]
    if not db.get(Entity, ("session", session_id)):
        put_entity(db, "session", session_id, {"session_id": session_id, "student_id": sid,
            "active_execution_id": None, "created_at": audit["started_at"]}, sid)
    budget = audit.get("budget")
    value = {"run_id": run_id, "student_id": sid, "session_id": session_id, "execution_id": None,
        "status": status, "stop_reason": error, "started_at": audit["started_at"],
        "finished_at": None if status == "running" else clock.now().isoformat(), "main_iterations": 0,
        "subagent_iterations": budget.calls-audit.get("initial_calls", 0) if budget else 0,
        "llm_calls": budget.calls-audit.get("initial_calls", 0) if budget else 0,
        "tool_calls": audit.get("tool_calls", 0), "input_tokens": budget.input_tokens-audit.get("initial_input", 0) if budget else 0,
        "output_tokens": budget.output_tokens-audit.get("initial_output", 0) if budget else 0, "cost": None, "cost_currency": None,
        "loaded_modules": [], "budget": {"usage_known": budget.usage_known if budget else True}}
    put_entity(db, "run", run_id, value, sid)


def recover(db, audit, clock, error):
    ensure_namespace(db, audit, clock, "failed", error)
    sid = audit["student_id"]
    for entry in audit["records"]:
        for kind, id_key in (("trace", "span_id"), ("tool_result", "result_id"), ("receipt", "receipt_id"), ("tool_visibility", "result_id")):
            value = entry.get(kind)
            if value and not db.get(Entity, (kind, value[id_key])):
                put_entity(db, kind, value[id_key], value, sid)
                if kind == "tool_result":
                    from education.core.receipts import append_tool_order
                    append_tool_order(db, Actor(sid, audit["session_id"], audit["run_id"], role="diagnostic"), value["result_id"])
