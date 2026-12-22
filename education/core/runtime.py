import json
import re
import time
from datetime import date
from dataclasses import replace

from sqlalchemy import select

from education.business.request_scope import explicit_teaching_preference, request_scope
from education.core.commitments import partial_answer, verify_final
from education.memory.batches import register_turn
from education.memory.provider import MARKER
from education.business.common import emit, fingerprint, once
from education.core.context import ContextBuilder, TOOL_MARKUP, UNREADABLE_REPLY
from education.core.tool_catalog import route_task
from education.core.types import DomainError, uid
from education.core.budget import ModelBudget, input_upper_bound, answer_preview
from education.infrastructure.database import Entity, RunEvent, append_message, get_entity, list_entities, put_entity


def user_intent(text):
    if any(x in text for x in ("学习计划", "按计划", "根据计划")): return "plan_based"
    if any(x in text for x in ("薄弱", "针对性", "根据我的", "个性化")): return "personalized"
    return "generic"


class Runtime:
    def __init__(self, database, registry, llm, clock, settings):
        self.database, self.registry, self.llm, self.clock, self.settings = database, registry, llm, clock, settings
        self.previews = {}

        self.context_builder = ContextBuilder(
            settings, clock, registry.services.today, registry.completion.revalidate)

    def event(self, db, actor, event_type, payload):
        db.add(RunEvent(run_id=actor.run_id, student_id=actor.student_id, event_type=event_type,
            data={"timestamp": self.clock.now().isoformat(), "payload": payload}))

    def create_run(self, actor, content, idempotency_key, *, image=None):
        if not content.strip() or len(content) > 12000:
            raise DomainError("invalid_input", "消息长度应为1至12000字符")
        with self.database.transaction() as db:
            session = get_entity(db, "session", actor.session_id, actor.student_id)
            def write():
                # Serialize the session so two frontend runs cannot execute concurrently.
                db.scalar(select(Entity).where(Entity.kind == "session", Entity.entity_id == actor.session_id).with_for_update())
                if any(r["session_id"] == actor.session_id and r["status"] == "running"
                    for r in list_entities(db, "run", actor.student_id)):
                    raise DomainError("precondition_failed", "当前会话已有正在运行的消息")
                run_id, now = uid("run"), self.clock.now().isoformat()
                run = {"run_id": run_id, "student_id": actor.student_id, "session_id": actor.session_id,
                    "execution_id": session.get("active_execution_id"), "status": "running", "stop_reason": None,
                    "started_at": now, "finished_at": None, "main_iterations": 0, "subagent_iterations": 0,
                    "llm_calls": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0,
                    "cost": None, "cost_currency": None, "loaded_modules": [],
                    "budget": {"max_calls": self.settings.max_calls, "max_tokens": self.settings.max_tokens}}
                put_entity(db, "run", run_id, run, actor.student_id)
                message_id = uid("message")
                append_message(db, {"message_id": message_id, "student_id": actor.student_id,
                    "session_id": actor.session_id, "role": "user", "content": content, "run_id": run_id, "created_at": now})
                emit(db, self.clock, replace(actor, run_id=run_id), "message_received", {"message_id": message_id})
                return {"run_id": run_id}
            payload = {"content": content}
            if image:
                payload["image_digest"] = fingerprint(image)
            return once(db, actor, "message:" + actor.session_id, idempotency_key, payload, write)

    def memory_context(self, provider, actor, question, messages, definitions, budget):
        messages = [m for m in messages if not (m["role"] == "system" and m["content"].startswith(MARKER))]
        with self.database.transaction() as db:
            refs = provider.sanitize_tool_messages(db, actor, messages)
        if not self.settings.memory_enabled:
            return messages, refs
        try:
            with self.database.transaction() as db:
                prepared = provider.prepare(db, actor, question)
            # Same UTF-8 JSON bound as ModelBudget, including the extra list separator.
            remaining = budget.max_tokens - budget.input_tokens - budget.output_tokens - budget.reserved_tokens
            allowance = remaining - input_upper_bound(messages, definitions) - 128 - len(", ")
            with self.database.transaction() as db:
                message, attached = provider.attach(db, actor, prepared, allowance)
            if message:
                messages.insert(1, message)
                refs.extend(attached)
        except (DomainError, ValueError) as exc:
            with self.database.transaction() as db:
                span = uid("span")
                put_entity(db, "trace", span, {"trace_id": actor.run_id, "span_id": span, "parent_span_id": None,
                    "run_id": actor.run_id, "student_id": actor.student_id, "kind": "context", "name": "memory_unavailable",
                    "started_at": self.clock.now().isoformat(), "finished_at": self.clock.now().isoformat(), "status": "partial",
                    "attributes": {"error_code": exc.code if isinstance(exc, DomainError) else type(exc).__name__}, "error": None}, actor.student_id)
        return messages, refs

    async def execute(self, actor, run_id, *, image=None):
        actor = replace(actor, run_id=run_id)
        started = time.monotonic()
        loaded, failures, artifacts = set(), 0, []
        with self.database.transaction() as db:
            run = get_entity(db, "run", run_id, actor.student_id)
            if run["status"] != "running": return run
            messages = self.context_builder.build(db, actor)
            self.event(db, actor, "run_started", {"run_id": run_id})
        user_content = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        actor = replace(actor, intent=user_intent(user_content))
        with self.database.transaction() as db:
            today = date.fromisoformat(self.registry.services.today(db, actor))
        scope = request_scope(user_content, today)
        explicit_preference = any(s in user_content for s in ("修改默认", "更新偏好", "以后每天", "设为默认"))
        teaching_preference = explicit_teaching_preference(user_content)
        if teaching_preference and not explicit_preference:
            scope["teaching_preference_only"] = True
        if teaching_preference:
            messages[0]["content"] += (
                "\n本轮用户已明确授权长期讲解顺序。先加载 diagnosis 模块，再调用 update_learning_preferences。"
                "使用当前画像的 state_version，只提交 preferences 中的讲解顺序字段。工具返回成功后再确认保存。"
            )
        actor = replace(actor, request_scope=scope)
        # Explicit, conservative authorizations. Dedicated UI actions carry trusted flags.
        actor = replace(actor, preferences_authorized=explicit_preference or teaching_preference,
            confirmation_authorized=any(s in user_content for s in ("我已完成", "我完成了", "确认完成", "已经看完", "已读完")))
        route = route_task(self.registry.catalog, user_content, actor, bool(run["execution_id"]))
        allowed = route.allowed
        budget = ModelBudget(run["budget"]["max_calls"], run["budget"]["max_tokens"])
        budget.route(route)
        actor = replace(actor, budget=budget)
        run["budget"].update(task=route.kind, complex=route.complex,
                             target_tokens=budget.target_tokens, target_calls=budget.target_calls)
        assigned = set()
        searched = False
        final, stop_reason, status = "", None, "partial"
        has_reply = False
        try:
            for iteration in range(self.settings.max_calls):
                with self.database.transaction() as db:
                    latest = get_entity(db, "run", run_id, actor.student_id)
                    if latest["status"] == "cancelled":
                        raise DomainError("cancelled", "用户取消运行")
                definitions = self.registry.definitions(loaded, allowed=allowed)
                provider = getattr(self.registry, "memory", None)
                memory_refs = []
                if provider is not None:
                    messages, memory_refs = self.memory_context(
                        provider, actor, user_content, messages, definitions, budget)
                # Keep the original text for routing, verification, memory and persistence.
                outgoing = messages
                if image:
                    outgoing = messages.copy()
                    index = max(i for i, m in enumerate(messages) if m["role"] == "user")
                    outgoing[index] = {"role": "user", "content": [
                        {"type": "text", "text": messages[index]["content"]},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}}]}
                definitions = budget.prepare(outgoing, definitions, has_artifacts=bool(artifacts),
                                             ready=bool(route.assignment_count and len(assigned) >= route.assignment_count))
                if budget.closing and searched and route.assignment_count and not assigned and not artifacts:
                    # A tool-free call cannot assign a question. Do not invite another search.
                    final = "我查了题库，但没能确认有符合要求的题目，这次没有分配练习。可以换一个知识点，或把原题发给我一起讲解。"
                    status, stop_reason = "partial", "goal_incomplete"
                    break
                # Freeze the exact dispatch list, including the tool-free final call.
                exposed = frozenset(d["function"]["name"] for d in definitions)
                run["main_iterations"] += 1
                before = self.clock.now().isoformat()
                # Never preview tool results, verification calls or revocable memory.
                def preview(text):
                    # Hold incomplete protocol prefixes even across provider frames.
                    marker = TOOL_MARKUP.search(text) or re.search(
                        r"<\s*/?\s*[｜|]{0,2}\s*(?:D|DS|DSM)?$", text, re.I)
                    self.previews[run_id] = text[:marker.start()] if marker else text

                token = answer_preview.set(preview if self.settings.llm_stream and not iteration
                                           and not memory_refs and actor.intent == "generic" else None)
                try:
                    reply = await budget.complete(self.llm, outgoing, definitions)
                finally:
                    answer_preview.reset(token)
                    self.previews.pop(run_id, None)
                run.update(llm_calls=budget.calls, input_tokens=budget.input_tokens, output_tokens=budget.output_tokens)
                if reply.finish_reason == "length":
                    raise DomainError("budget_exhausted", "模型输出达到上限，未将截断内容标记为完成")
                with self.database.transaction() as db:
                    sid = uid("span")
                    put_entity(db, "trace", sid, {"trace_id": run_id, "span_id": sid, "parent_span_id": None,
                        "run_id": run_id, "student_id": actor.student_id, "kind": "llm", "name": reply.model,
                        "started_at": before, "finished_at": self.clock.now().isoformat(), "status": "success",
                        "attributes": {"input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
                            "cost": None, "usage_source": "provider" if reply.input_tokens is not None else "unavailable"}, "error": None}, actor.student_id)
                message = reply.message
                if provider is not None and memory_refs:
                    with self.database.transaction() as db:
                        if not provider.refs_current(db, actor, memory_refs):
                            self.event(db, actor, "progress", {"reason": "memory_changed_during_model_call", "discarded_reply": True})
                            continue
                calls = message.get("tool_calls") or []
                if TOOL_MARKUP.search(message.get("content") or ""):
                    if calls:
                        message = {**message, "content": None}
                    else:
                        status, stop_reason = "partial", "goal_incomplete"
                        if artifacts:
                            with self.database.transaction() as db:
                                final = partial_answer(db, actor, artifacts, route.assignment_count)
                        elif route.assignment_count:
                            final = "这次没能完成选题，没有分配练习。请告诉我具体想练的知识点。"
                        else:
                            final = UNREADABLE_REPLY
                        break
                if calls and budget.closing:
                    raise DomainError("budget_exhausted", "收尾阶段不能继续调用工具")
                messages.append(message)
                if not calls:
                    budget.release()
                    has_reply = bool((message.get("content") or "").strip())
                    final = message.get("content") or "未生成有效答复。"
                    supported, goal_complete = await verify_final(self.database, actor, self.clock, budget, self.llm,
                        [m["content"] for m in messages if m["role"] == "user"], final, artifacts)
                    if not supported:
                        final = "这次没能核实回答中的操作是否完成，请先查看已有记录。"
                        status, stop_reason = "partial", "completion_check_failed"
                    elif not goal_complete or (budget.closing and route.assignment_count and not assigned):
                        status, stop_reason = "partial", "goal_incomplete"
                    else:
                        status = "success"
                    break
                if len(calls) > 20: raise DomainError("budget_exhausted", "单轮工具调用过多")
                for call in calls:
                    with self.database.transaction() as db:
                        if get_entity(db, "run", run_id, actor.student_id)["status"] == "cancelled":
                            raise DomainError("cancelled", "用户取消运行")
                    try:
                        args = json.loads(call["function"]["arguments"])
                    except (ValueError, KeyError, TypeError):
                        raise DomainError("invalid_input", "模型返回无效工具参数") from None
                    name = call["function"]["name"]
                    # Stable server key prevents a model from changing keys to repeat identical effects.
                    if "idempotency_key" in args:
                        args["idempotency_key"] = run_id + ":" + fingerprint({k: v for k, v in args.items() if k != "idempotency_key"})[:40]
                    envelope = await self.registry.invoke(replace(actor, parent_span_id=sid), name, args,
                                                          loaded, allowed=allowed, exposed=exposed)
                    run["tool_calls"] += 1
                    if name == "search_exercises" and envelope["status"] == "success":
                        searched = True
                    artifacts.extend(envelope["artifact_refs"])
                    failures = failures+1 if envelope["status"] == "failed" else 0
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(envelope, ensure_ascii=False)})
                    with self.database.transaction() as db:
                        self.event(db, actor, "progress", {"tool": name, "status": envelope["status"], "result_id": envelope["result_id"]})
                        if name == "assign_exercises" and envelope["status"] == "success":
                            assigned.update(envelope["result"]["assignment"]["exercise_ids"])
                            self.event(db, actor, "exercise_delivered", {"assignment_id": envelope["result"]["assignment"]["assignment_id"],
                                "latency_ms": (time.monotonic()-started)*1000})
                    faults = getattr(self.registry.services, "faults", None)
                    if faults:
                        faults.after_committed_tool(actor, name, envelope)
                    if failures >= 3: raise DomainError("dependency_failed", "连续工具失败，已停止重试")
                run["loaded_modules"] = sorted(loaded)
                with self.database.transaction() as db:
                    latest = get_entity(db, "run", run_id, actor.student_id)
                    if latest["status"] == "cancelled": raise DomainError("cancelled", "用户取消运行")
                    put_entity(db, "run", run_id, run, actor.student_id)
            else:
                raise DomainError("budget_exhausted", "模型调用次数已达上限")
        except DomainError as exc:
            stop_reason = exc.code
            status = "cancelled" if exc.code == "cancelled" else "partial" if artifacts else "failed"
            final = exc.message + ("。已保存的产物：" + ", ".join(r["entity_id"] for r in artifacts) if artifacts else "。本轮未产生可确认的业务产物。")
            if image and exc.code == "dependency_failed":
                final = exc.message + "。请确认当前模型支持图片输入，或移除照片后用文字提问。"
        except Exception:
            stop_reason, status, final = "internal_error", "partial" if artifacts else "failed", "运行发生内部错误，已提交的产物已保留。"
        with self.database.transaction() as db:
            current = get_entity(db, "run", run_id, actor.student_id)
            traces = [t for t in list_entities(db, "trace", actor.student_id) if t.get("run_id") == run_id]
            run["subagent_iterations"] = sum(t["kind"] == "llm" and t["name"].startswith("diagnostic:") for t in traces)
            run["tool_calls"] = sum(t["kind"] == "tool" for t in traces)
            if current["status"] == "cancelled": status, stop_reason = "cancelled", "cancelled"
            if stop_reason == "budget_exhausted" or (artifacts and stop_reason == "completion_check_failed"):
                final = partial_answer(db, actor, artifacts, route.assignment_count)
            run.update(status=status, stop_reason=stop_reason, finished_at=self.clock.now().isoformat(), loaded_modules=sorted(loaded),
                llm_calls=budget.calls, input_tokens=budget.input_tokens, output_tokens=budget.output_tokens)
            run["budget"].update(usage_known=budget.usage_known, reserved_tokens=budget.reserved_tokens,
                                 closing=budget.closing)
            put_entity(db, "run", run_id, run, actor.student_id)
            message_id = uid("message")
            append_message(db, {"message_id": message_id, "student_id": actor.student_id,
                "session_id": actor.session_id, "role": "assistant", "content": final, "run_id": run_id,
                "created_at": self.clock.now().isoformat()})
            if (status == "success" and has_reply
                    and self.settings.memory_enabled):
                register_turn(db, self.clock, self.settings, actor, message_id)
            self.event(db, actor, "final", {"content": final, "artifact_refs": artifacts})
            self.event(db, actor, "run_finished", {"status": status, "stop_reason": stop_reason})
        return run

    def cancel(self, actor, run_id):
        with self.database.transaction() as db:
            run = get_entity(db, "run", run_id, actor.student_id)
            if run["status"] == "running":
                run.update(status="cancelled", stop_reason="cancelled", finished_at=self.clock.now().isoformat())
                put_entity(db, "run", run_id, run, actor.student_id)
                self.event(db, replace(actor, run_id=run_id), "run_finished", {"status": "cancelled", "stop_reason": "cancelled"})
            return run
