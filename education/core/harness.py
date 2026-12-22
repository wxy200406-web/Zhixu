import json
from copy import deepcopy

from education.business.common import check_version, emit
from education.core.types import DomainError, uid
from education.core.completion import CompletionChecker
from education.infrastructure.database import get_entity, list_entities, put_entity


def validate_dag(tasks):
    ids = [t["id"] for t in tasks]
    if not ids or len(ids) != len(set(ids)) or len(ids) > 30:
        raise DomainError("invalid_input", "任务ID不可重复；任务数量应为1至30")
    remaining = {t["id"]: set(t["dependencies"]) for t in tasks}
    if any(not deps <= set(ids) for deps in remaining.values()):
        raise DomainError("invalid_input", "任务依赖不存在")
    completed = set()
    while remaining:
        ready = {i for i, deps in remaining.items() if deps <= completed}
        if not ready: raise DomainError("invalid_input", "任务依赖包含环")
        completed |= ready
        remaining = {i: deps for i, deps in remaining.items() if i not in ready}


class Harness:
    def __init__(self, clock):
        self.clock = clock

    def create_task_plan(self, db, actor, goal, tasks):
        if not actor.session_id:
            raise DomainError("precondition_failed", "需要会话上下文")
        session = get_entity(db, "session", actor.session_id, actor.student_id)
        if session.get("active_execution_id"):
            raise DomainError("precondition_failed", "已有前台任务；先切换或取消", suggested_tools=["get_task_plan", "update_task_plan"])
        validate_dag(tasks)
        ex_id, now = uid("execution"), self.clock.now().isoformat()
        ex = {"execution_id": ex_id, "student_id": actor.student_id, "session_id": actor.session_id,
            "goal": goal, "status": "running", "version": 1,
            "tasks": [t | {"status": "pending", "artifact_refs": [], "unresolved_items": []} for t in tasks],
            "missing_information": [], "artifact_refs": [], "created_at": now, "updated_at": now}
        put_entity(db, "execution", ex_id, ex, actor.student_id)
        session["active_execution_id"] = ex_id
        put_entity(db, "session", actor.session_id, session, actor.student_id)
        return {"execution": ex}

    def update_task_plan(self, db, actor, execution_id, expected_version, action,
                         upsert_tasks=None, remove_task_ids=None, reason=None):
        ex = get_entity(db, "execution", execution_id, actor.student_id)
        if ex["session_id"] != actor.session_id:
            raise DomainError("forbidden_or_not_found", "任务不属于当前会话")
        check_version(ex, expected_version)
        session = get_entity(db, "session", actor.session_id, actor.student_id)
        if action == "patch":
            by_id = {t["id"]: t for t in ex["tasks"]}
            for task in upsert_tasks or []:
                if by_id.get(task["id"], {}).get("status") == "success":
                    raise DomainError("precondition_failed", "已完成子任务保留历史")
                by_id[task["id"]] = task | {"status": "pending", "artifact_refs": [], "unresolved_items": []}
            for i in remove_task_ids or []:
                if i in by_id and by_id[i]["status"] == "success":
                    raise DomainError("precondition_failed", "已完成子任务不可删除")
                by_id.pop(i, None)
            validate_dag(list(by_id.values()))
            ex["tasks"] = list(by_id.values())
        elif action == "cancel":
            ex["status"] = "cancelled"
            if session.get("active_execution_id") == execution_id: session["active_execution_id"] = None
        else:
            active_id = session.get("active_execution_id")
            if active_id and active_id != execution_id:
                previous = get_entity(db, "execution", active_id, actor.student_id)
                previous.update(status="waiting_for_input", version=previous["version"]+1)
                put_entity(db, "execution", active_id, previous, actor.student_id)
            if ex["status"] in ("success", "cancelled"):
                raise DomainError("precondition_failed", "已结束任务不可恢复")
            ex = CompletionChecker().revalidate(db, actor, ex)
            ex["status"] = "running"
            session["active_execution_id"] = execution_id
        ex.update(version=ex["version"]+1, updated_at=self.clock.now().isoformat())
        put_entity(db, "execution", execution_id, ex, actor.student_id, expected_version)
        put_entity(db, "session", actor.session_id, session, actor.student_id)
        return {"execution": ex}

    def get_task_plan(self, db, actor, execution_id=None, include_unfinished=True, limit=10):
        exs = [e for e in list_entities(db, "execution", actor.student_id) if e["session_id"] == actor.session_id
            and (not execution_id or e["execution_id"] == execution_id)
            and (not include_unfinished or e["status"] not in ("success", "cancelled"))]
        return {"executions": exs[:limit]}

    def read_tool_result(self, db, actor, result_id, offset=0, limit_bytes=8192):
        result = get_entity(db, "tool_result", result_id, actor.student_id)
        if result["session_id"] != actor.session_id:
            raise DomainError("forbidden_or_not_found", "快照不属于当前会话")
        from education.infrastructure.database import Entity
        visibility = db.get(Entity, ("tool_visibility", result_id))
        if visibility and visibility.data["visible_to"] != actor.role:
            raise DomainError("forbidden_or_not_found", "该快照不对当前执行角色可见")
        receipts = [r for r in list_entities(db, "receipt", actor.student_id) if r.get("result_id") == result_id]
        if receipts and not any(r.get("visible_to") == actor.role for r in receipts):
            raise DomainError("forbidden_or_not_found", "该快照不对当前执行角色可见")
        if result["tool_name"] in ("search_memory", "get_memory_detail", "get_memory_evidence") or any(
                any(v["kind"] == "memory" for v in r.get("versions", [])) for r in receipts):
            reader = getattr(self, "memory_reader", None)
            if reader is None or not reader.settings.memory_enabled:
                raise DomainError("precondition_failed", "长期记忆已关闭，不能恢复记忆快照")
            from education.core.receipts import memory_receipt_current
            if not receipts or not any(memory_receipt_current(db, self.clock, actor, r) for r in receipts):
                raise DomainError("forbidden_or_not_found", "记忆快照已失效，不能恢复为当前事实")
        content = json.dumps(result["output"], ensure_ascii=False).encode("utf-8")
        # Byte offsets remain byte offsets; do not split UTF-8 code points on return.
        end = min(offset + limit_bytes, len(content))
        if offset > len(content) or offset < 0:
            raise DomainError("invalid_input", "快照偏移超出范围")
        while True:
            try:
                chunk = content[offset:end].decode("utf-8")
                break
            except UnicodeDecodeError as exc:
                if exc.reason == "unexpected end of data" and end > offset:
                    end -= 1
                    continue
                raise DomainError("invalid_input", "偏移必须位于UTF-8字符边界") from None
        used = len(chunk.encode("utf-8"))
        if used == 0 and offset < len(content):
            raise DomainError("invalid_input", "字节限额不足以读取一个字符，请增大limit_bytes")
        return {"result_id": result_id, "content": chunk, "truncated": offset+used < len(content),
            "next_offset": offset+used if offset+used < len(content) else None}
