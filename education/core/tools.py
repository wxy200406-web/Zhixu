import inspect
import json
from dataclasses import replace

from education.business.request_scope import check_write_scope
from education.core.diagnostic_audit import recover
from education.core import tool_catalog
from education.core.contracts import entity_schema, validate
from education.core.harness import Harness
from education.core.completion import CompletionChecker
from education.core.types import DomainError, uid
from education.core.receipts import append_tool_order, record_receipt
from education.infrastructure.database import Entity, get_entity, put_entity


class ToolRegistry:
    def __init__(self, database, services, clock, memory=None):
        self.database, self.services, self.clock = database, services, clock
        self.harness = Harness(clock)
        self.completion = CompletionChecker()
        self.memory = memory
        self.harness.memory_reader = memory
        self.catalog = tool_catalog.new_catalog()

    def handler(self, name):
        return getattr(self.harness, name, None) or getattr(self.services, name, None)

    def implemented(self, name):
        return name == "load_tools" or self.handler(name) is not None

    def definitions(self, loaded, diagnostic=False, *, allowed=None):
        return tool_catalog.definitions(self.catalog, self.implemented, loaded, diagnostic, allowed)

    def envelope(self, name, result_id, status, result, refs, error):
        changes = [r["entity_type"] + ":" + r["entity_id"] for r in refs] if status == "success" and self.catalog.get(name, {}).get("mutating") else []
        value = {"result_id": result_id, "tool_name": name, "status": status, "result": result,
            "artifact_refs": refs, "state_changes": changes,
            "unresolved_items": [error["message"]] if error else getattr(result, "unresolved", []), "error": error}
        validate(entity_schema("ToolEnvelope"), value)
        return value

    def persist(self, db, actor, arguments, envelope, started, loaded, *, standalone=False, execution_id=None):
        name, result_id, status, error = (envelope[k] for k in ("tool_name", "result_id", "status", "error"))
        result = envelope["result"]
        if isinstance(result, dict) and "execution" in result:
            execution_id = result["execution"]["execution_id"]
        snapshot = {"result_id": result_id, "run_id": actor.run_id, "student_id": actor.student_id,
            "session_id": actor.session_id, "tool_name": name, "execution_id": execution_id,
            "input": arguments if isinstance(arguments, dict) else {"_invalid_arguments": arguments}, "output": envelope, "summary": name + ": " + status,
            "artifact_refs": envelope["artifact_refs"], "created_at": started}
        validate(entity_schema("ToolResult"), snapshot)
        put_entity(db, "tool_result", result_id, snapshot, actor.student_id)
        put_entity(db, "tool_visibility", result_id, {"result_id": result_id, "visible_to": actor.role}, actor.student_id)
        append_tool_order(db, actor, result_id)
        span_id = uid("span")
        trace = {"trace_id": actor.run_id, "span_id": span_id, "parent_span_id": getattr(actor, "parent_span_id", None),
            "run_id": actor.run_id, "student_id": actor.student_id, "kind": "tool", "name": name,
            "started_at": started, "finished_at": self.clock.now().isoformat(),
            "status": "error" if status == "failed" else status,
            "attributes": {"result_id": result_id, "error_code": error["code"] if error else None, "actor_role": actor.role},
            "error": error["message"] if error else None}
        validate(entity_schema("TraceSpan"), trace)
        put_entity(db, "trace", span_id, trace, actor.student_id)
        if standalone:
            run = get_entity(db, "run", actor.run_id, actor.student_id)
            run.update(status=status, stop_reason=error["code"] if error else None,
                finished_at=self.clock.now().isoformat(), tool_calls=1, loaded_modules=sorted(loaded))
            put_entity(db, "run", actor.run_id, run, actor.student_id)
        return snapshot, trace

    def invoke_readonly_in_transaction(self, db, actor, name, arguments, allowed, loaded):
        result_id, started = uid("result"), self.clock.now().isoformat()
        result, error = None, None
        try:
            with db.begin_nested():
                if actor.role not in ("diagnostic", "policy") or name not in allowed or name not in self.catalog:
                    raise DomainError("forbidden_or_not_found", "诊断执行者仅允许指定只读工具")
                tool = self.catalog[name]
                if not tool_catalog.read_only(tool):
                    raise DomainError("forbidden_or_not_found", "诊断执行者只读")
                validate(tool["input_schema"], arguments)
                if len(json.dumps(arguments, ensure_ascii=False).encode()) > 65536:
                    raise DomainError("invalid_input", "诊断工具输入过长")
                handler = self.handler(name)
                if handler is None: raise DomainError("precondition_failed", "只读处理器未注册")
                result = handler(db, actor, **arguments)
                validate(tool["result_schema"], result)
        except DomainError as exc:
            error = exc.wire()
        envelope = self.envelope(name, result_id, "failed" if error else "success", None if error else result, [], error)
        receipt = record_receipt(db, self.clock, actor, name, arguments, result, result_id) if not error else None
        snapshot, trace = self.persist(db, actor, arguments, envelope, started, loaded)
        return envelope, {"tool_result": snapshot, "trace": trace, "receipt": receipt,
            "tool_visibility": {"result_id": result_id, "visible_to": actor.role}}

    async def invoke(self, actor, name, arguments, loaded=None, *, allowed=None, exposed=None):
        loaded = loaded if loaded is not None else set()
        standalone = actor.run_id is None
        if standalone:
            session_id = actor.session_id or "service_" + actor.student_id
            run_id = uid("tool_run")
            actor = replace(actor, session_id=session_id, run_id=run_id)
            with self.database.transaction() as db:
                self.services.owned(db, actor, "student", actor.student_id)
                if not db.get(Entity, ("session", session_id)):
                    put_entity(db, "session", session_id, {"session_id": session_id, "student_id": actor.student_id,
                        "active_execution_id": None, "created_at": self.clock.now().isoformat()}, actor.student_id)
                put_entity(db, "run", run_id, {"run_id": run_id, "student_id": actor.student_id, "session_id": session_id,
                    "execution_id": None, "status": "running", "stop_reason": None, "started_at": self.clock.now().isoformat(),
                    "finished_at": None, "main_iterations": 0, "subagent_iterations": 0, "llm_calls": 0, "tool_calls": 0,
                    "input_tokens": 0, "output_tokens": 0, "cost": None, "cost_currency": None, "loaded_modules": [], "budget": {}}, actor.student_id)
        result_id = uid("result")
        started = self.clock.now().isoformat()
        result, error, refs = None, None, []
        status = "success"
        envelope, execution_id = None, None
        pending_audit = None
        try:
            if name not in self.catalog: raise DomainError("invalid_input", "未知工具")
            t = self.catalog[name]
            validate(t["input_schema"], arguments)
            if len(json.dumps(arguments, ensure_ascii=False).encode()) > 65536:
                raise DomainError("invalid_input", "工具输入过长")
            for key, value in arguments.items():
                if key.endswith("_ids") and isinstance(value, list) and len(value) > 20:
                    raise DomainError("invalid_input", "批量ID最多20个")
            if actor.role in ("diagnostic", "policy") and not tool_catalog.read_only(t):
                raise DomainError("forbidden_or_not_found", "诊断执行者只读")
            if not tool_catalog.visible(t, loaded, allowed) or (exposed is not None and name not in exposed):
                raise DomainError("precondition_failed", "请先加载对应模块", suggested_tools=["load_tools"])
            faults = getattr(self.services, "faults", None)
            if faults:
                arguments = faults.before_tool(actor, name, arguments)
            with self.database.transaction() as db:
                active = self.completion.active(db, actor)
                execution_id = active["execution_id"] if active else None
                if name == "load_tools":
                    requested = set(arguments["modules"])
                    if allowed is not None:
                        requested.intersection_update(self.catalog[n]["module"] for n in allowed)
                    loaded.update(requested)
                    result = {"loaded_modules": sorted(loaded), "available_tool_names": [t["name"] for t in self.catalog.values()
                        if tool_catalog.visible(t, loaded, allowed)]}
                else:
                    if t["mutating"] and t["module"] != "harness":
                        check_write_scope(actor, name, arguments)
                    if t["mutating"] and actor.role == "main": self.completion.before(db, actor, t["module"])
                    handler = self.handler(name)
                    if handler is None:
                        raise DomainError("precondition_failed", "此工具契约已注册，业务切片尚未实现；没有执行任何业务写入")
                    result = handler(db, actor, **arguments)
                    if inspect.isawaitable(result): result = await result
                validate(t["result_schema"], result)
                if hasattr(result, "unresolved"):
                    status = "partial"
                record_receipt(db, self.clock, actor, name, arguments, result, result_id)
                for key, kind in (("assignment", "Assignment"), ("attempt", "Attempt"), ("plan", "LearningPlan"), ("task", "LearningTask"), ("diagnosis", "Diagnosis"), ("mistake", "Mistake")):
                    if isinstance(result, dict) and key in result:
                        data = result[key]
                        id_key = {"assignment": "assignment_id", "attempt": "attempt_id", "plan": "plan_id", "task": "task_id", "diagnosis": "diagnosis_id", "mistake": "mistake_id"}[key]
                        refs.append({"entity_type": kind, "entity_id": data[id_key], "version": data.get("version", data.get("grading_version", 1))})
                if isinstance(result, dict) and "tasks" in result and t["mutating"]:
                    refs.extend({"entity_type": "LearningTask", "entity_id": task["task_id"], "version": task["version"]} for task in result["tasks"])
                if name == "update_learning_preferences":
                    refs.append({"entity_type": "StudentState", "entity_id": actor.student_id, "version": result["state"]["state_version"]})
                if t["module"] != "harness" and actor.role == "main":
                    self.completion.after(db, actor, t["module"], name, refs, result_id, result)
                envelope = self.envelope(name, result_id, status, result, refs, error)
                self.persist(db, actor, arguments, envelope, started, loaded, standalone=standalone, execution_id=execution_id)
        except DomainError as exc:
            status, error, result = "failed", exc.wire(), None
            refs, envelope = [], None
            pending_audit = getattr(exc, "diagnostic_audit", None)
        except (ValueError, TypeError):
            status, error, result = "failed", DomainError("invalid_input", "工具参数或数学表达式无效").wire(), None
            refs, envelope = [], None
        if envelope is None:
            envelope = self.envelope(name, result_id, status, result, refs, error)
            with self.database.transaction() as db:
                if pending_audit:
                    recover(db, pending_audit, self.clock, error["code"])
                self.persist(db, actor, arguments, envelope, started, loaded, standalone=standalone, execution_id=execution_id)
        faults = getattr(self.services, "faults", None)
        if faults:
            faults.tool_finished(envelope)
        return envelope
