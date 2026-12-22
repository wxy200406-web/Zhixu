"""Server-written information receipts describe the data actually returned to an actor."""
from datetime import datetime, timedelta

from education.core.types import DomainError, uid
from education.infrastructure.database import get_entity, list_entities, put_entity


def record_receipt(db, clock, actor, tool, arguments, result, result_id):
    if not actor.run_id or not isinstance(result, dict):
        return
    state = result.get("state")
    diagnosis = result.get("diagnosis")
    receipt = {"receipt_id": uid("receipt"), "student_id": actor.student_id,
        "session_id": actor.session_id, "run_id": actor.run_id, "visible_to": actor.role,
        "tool_name": tool, "result_id": result_id, "created_at": clock.now().isoformat(),
        "expires_at": (clock.now() + timedelta(minutes=30)).isoformat(),
        "fields": list(state) if state else [], "knowledge_ids": arguments.get("knowledge_ids"),
        "time_range": arguments.get("time_range"), "versions": []}
    if tool == "read_tool_result":
        # Fragments do not grant profile coverage, but retain all memory invalidation fences.
        sources = [r for r in list_entities(db, "receipt", actor.student_id) if r.get("result_id") == arguments["result_id"]
            and r.get("session_id") == actor.session_id and r.get("visible_to") == actor.role]
        memory_versions = {v["id"]: v for source in sources for v in source.get("versions", []) if v["kind"] == "memory"}
        if memory_versions:
            receipt["versions"] = list(memory_versions.values())
            receipt["fields"] = ["memory_fragment"]
        if arguments.get("offset", 0) == 0 and not result.get("truncated", True):
            for source in sources:
                if versions_current(db, source, actor.student_id, clock):
                    for key in ("fields", "knowledge_ids", "time_range", "versions", "state_version"):
                        if key in source: receipt[key] = source[key]
                    receipt["restored_from_result_id"] = arguments["result_id"]
                    break
    if state:
        receipt["state_version"] = state["state_version"]
        receipt["versions"].append({"kind": "student_state", "id": actor.student_id, "version": state["state_version"]})
    if diagnosis:
        receipt["knowledge_ids"] = diagnosis.get("scope_knowledge_ids", [m["knowledge_id"] for m in diagnosis["mastery"]])
        receipt["fields"] = ["mastery", "diagnosis"]
        current = get_entity(db, "student_state", actor.student_id, actor.student_id)
        receipt["state_version"] = current["state_version"]
        receipt["versions"].append({"kind": "student_state", "id": actor.student_id, "version": current["state_version"]})
        from education.infrastructure.database import Entity
        row = db.get(Entity, ("diagnosis", diagnosis["diagnosis_id"]))
        receipt["versions"].append({"kind": "diagnosis", "id": diagnosis["diagnosis_id"], "version": row.version})
    for key, kind, field in (("plans", "plan", "plan_id"), ("tasks", "task", "task_id"), ("mistakes", "mistake", "mistake_id")):
        for value in result.get(key, []):
            receipt["versions"].append({"kind": kind, "id": value[field], "version": value.get("version", 1)})
    put_entity(db, "receipt", receipt["receipt_id"], receipt, actor.student_id)
    return receipt


def versions_current(db, receipt, student_id, clock=None):
    from education.infrastructure.database import Entity
    for version in receipt.get("versions", []):
        if version["kind"] == "memory":
            from education.memory.models import MemoryItem
            from education.memory.lifecycle import MemoryLifecycle
            from education.config import Settings
            from education.core.types import SystemClock
            item = db.get(MemoryItem, version["id"])
            lifecycle = MemoryLifecycle(clock or SystemClock(), Settings())
            if not item or item.student_id != student_id or item.version != version["version"] or not lifecycle.usable(db, item,
                    allow_candidates=receipt.get("visible_to") in ("diagnostic", "policy")):
                return False
            continue
        try:
            data = get_entity(db, version["kind"], version["id"], student_id)
        except DomainError:
            return False
        row = db.get(Entity, (version["kind"], version["id"]))
        if row.version != version["version"] or data.get("stale") or data.get("needs_replanning") or data.get("status") == "cancelled":
            return False
    return True


def memory_receipt_current(db, clock, actor, receipt):
    expiry = receipt.get("expires_at")
    return (receipt.get("student_id") == actor.student_id and receipt.get("session_id") == actor.session_id
        and receipt.get("visible_to") == actor.role and bool(expiry) and datetime.fromisoformat(expiry) > clock.now()
        and versions_current(db, receipt, actor.student_id, clock))


def current_receipts(db, clock, actor, *, state_version=None, knowledge_ids=None):
    values = []
    for receipt in list_entities(db, "receipt", actor.student_id):
        if receipt.get("run_id") != actor.run_id or receipt.get("session_id") != actor.session_id or receipt.get("visible_to") != actor.role:
            continue
        expiry = receipt.get("expires_at")
        if not expiry or datetime.fromisoformat(expiry) <= clock.now():
            continue
        if state_version is not None and receipt.get("state_version") != state_version:
            continue
        scope = receipt.get("knowledge_ids")
        if knowledge_ids and scope is not None and not set(knowledge_ids) <= set(scope):
            continue
        if versions_current(db, receipt, actor.student_id, clock):
            values.append(receipt)
    return values


def append_tool_order(db, actor, result_id):
    from education.infrastructure.database import Entity
    row = db.get(Entity, ("tool_order", actor.run_id))
    ids = list(row.data["ids"]) if row else []
    ids.append(result_id)
    put_entity(db, "tool_order", actor.run_id, {"ids": ids}, actor.student_id)
