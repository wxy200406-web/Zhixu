import asyncio
import json
from dataclasses import replace

import pytest

from education.core.budget import ModelBudget
from education.core.types import Actor, DomainError
from education.infrastructure.database import get_entity, list_entities, put_entity
from education.infrastructure.llm import ModelReply


class ScriptedModel:
    """Test-only model double; never used by the application composition root."""
    def __init__(self, replies):
        self.replies, self.calls, self.contexts = list(replies), 0, []

    async def complete(self, messages, tools, max_tokens):
        self.calls += 1
        self.contexts.append(messages.copy())
        return ModelReply(self.replies.pop(0), 120, 30, "test-only-scripted-model")


def tool_reply(name, args):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": "call_"+name,
        "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def submit(client, ex, answer, key):
    result = client.post("/api/attempts", json={"exercise_id": ex, "student_answer": answer, "assignment_id": None, "idempotency_key": key})
    assert result.status_code == 200, result.text
    return result.json()["attempt"]["attempt_id"]


def plan_payload():
    return {"plan_id": None, "goal": "函数复习", "start_date": "2026-12-13", "end_date": "2026-12-15",
        "milestones": [{"title": "定义域基础", "knowledge_ids": ["K01"], "start_date": "2026-12-13", "end_date": "2026-12-15"}], "idempotency_key": "plan"}


def seed_profile_and_diagnosis(database, clock):
    with database.transaction() as db:
        state = get_entity(db, "student_state", "S1", "S1")
        state.update(daily_available_minutes=30, latest_diagnosis_id="D1", state_version=2)
        put_entity(db, "student_state", "S1", state, "S1", 1)
        put_entity(db, "diagnosis", "D1", {"diagnosis_id": "D1", "student_id": "S1", "knowledge_gaps": [],
            "mastery": [{"knowledge_id": "K01", "score": None, "sample_count": 0}], "created_at": clock.now().isoformat(), "stale": False}, "S1")


def test_diagnosis_uses_all_evidence_and_preserves_scope(env):
    app, client, database, clock = env
    wrong1 = submit(client, "Q01", "R", "1")
    submit(client, "Q02", "[-3,+∞)", "2")
    wrong2 = submit(client, "Q03", "[1,+∞)", "3")
    submit(client, "Q05", "R\\{-5}", "4")
    with database.transaction() as db:
        state = get_entity(db, "student_state", "S1", "S1")
        state["mastery"] = [{"knowledge_id": "K03", "score": .8, "sample_count": 5}]
        state["state_version"] = 2
        put_entity(db, "student_state", "S1", state, "S1", 1)
    model = ScriptedModel([{"role": "assistant", "content": json.dumps({"knowledge_gaps": [
        {"description": "分母非零条件遗漏", "knowledge_id": "K01", "evidence_ids": [wrong1, wrong2], "certainty": "supported"}],
        "error_patterns": [], "summary": "定义域有效作答正确率为50%，不等于真实掌握概率。"}, ensure_ascii=False)}])
    app.state.services.llm = model
    payload = {"knowledge_ids": ["K01", "K06"], "idempotency_key": "diagnosis"}
    response = client.post("/api/diagnoses", json=payload)
    assert response.status_code == 200, response.text
    diagnosis = response.json()["diagnosis"]
    stats = {m["knowledge_id"]: m for m in diagnosis["mastery"]}
    assert (stats["K01"]["sample_count"], stats["K01"]["correct_count"], stats["K01"]["score"]) == (4, 2, .5)
    assert stats["K06"]["sample_count"] == 0 and stats["K06"]["score"] is None
    assert any(m["knowledge_id"] == "K03" and m["score"] == .8 for m in client.get("/api/me").json()["state"]["mastery"])
    assert client.post("/api/diagnoses", json=payload).json() == response.json()
    assert model.calls == 1


def test_diagnostic_readonly_tools_and_shared_budget(env):
    app, client, database, clock = env
    model = ScriptedModel([tool_reply("assign_exercises", {"exercise_ids": ["Q01"], "title": "forged", "purpose": "generic", "idempotency_key": "forged"})])
    app.state.services.llm = model
    result = client.post("/api/diagnoses", json={"knowledge_ids": ["K01"], "idempotency_key": "bad"})
    assert result.status_code == 404
    with database.transaction() as db:
        assert not list_entities(db, "assignment", "S1") and not list_entities(db, "diagnosis", "S1")
    budget = ModelBudget(max_calls=1, max_tokens=100000)
    budget.calls = 1
    with pytest.raises(DomainError) as exc:
        with database.transaction() as db:
            asyncio.run(app.state.services.diagnose_student(db, Actor("S1", budget=budget), "budget", ["K01"]))
    assert exc.value.code == "budget_exhausted" and model.calls == 1


def test_diagnosis_rejects_fabricated_evidence(env):
    app, client, database, clock = env
    app.state.services.llm = ScriptedModel([{"role": "assistant", "content": json.dumps({"knowledge_gaps": [
        {"description": "虚构结论", "knowledge_id": "K06", "evidence_ids": ["other-student-attempt"]}], "summary": "invalid"})}])
    response = client.post("/api/diagnoses", json={"knowledge_ids": ["K06"], "idempotency_key": "bad"})
    assert response.status_code == 422
    with database.transaction() as db: assert not list_entities(db, "diagnosis", "S1")


def test_plan_tasks_window_idempotency_and_completed_history(env):
    app, client, database, clock = env
    seed_profile_and_diagnosis(database, clock)
    plan = client.post("/api/plans", json=plan_payload()).json()["plan"]
    payload = {"plan_id": plan["plan_id"], "start_date": "2026-12-13", "idempotency_key": "window"}
    response = client.post("/api/tasks/generate", json=payload)
    assert response.status_code == 200, response.text
    tasks = response.json()["tasks"]
    assert {t["date"] for t in tasks} == {"2026-12-13", "2026-12-14", "2026-12-15"}
    assert all(t["minutes"] <= 30 for t in tasks)
    assert client.post("/api/tasks/generate", json=payload).json() == response.json()
    assert client.post("/api/tasks/generate", json={**payload, "idempotency_key": "different"}).json()["tasks"] == []
    before = client.get("/api/me").json()
    assert before["state"]["daily_available_minutes"] == 30
    update = plan_payload() | {"plan_id": plan["plan_id"], "expected_version": 1, "goal": "先补定义域", "idempotency_key": "edit"}
    updated = client.post("/api/plans", json=update)
    assert updated.status_code == 200, updated.text
    assert len(updated.json()["affected_task_ids"]) == 3
    assert all(t["needs_replanning"] for t in client.get("/api/tasks").json()["tasks"])
    cancelled = client.post(f"/api/plans/{plan['plan_id']}/cancel", json={"reason": "学生取消", "expected_version": 2})
    assert cancelled.status_code == 200
    assert all(t["status"] == "cancelled" for t in client.get("/api/tasks").json()["tasks"])


def test_task_batch_time_limit_and_explicit_confirmation(env):
    app, client, database, clock = env
    seed_profile_and_diagnosis(database, clock)
    def task(title): return {"task_id": None, "plan_id": None, "knowledge_ids": ["K01"], "date": "2026-12-13", "type": "reading", "minutes": 20, "title": title}
    result = client.post("/api/tasks", json={"tasks": [task("一"), task("二")], "idempotency_key": "over"})
    assert result.status_code == 422
    assert client.get("/api/tasks").json()["tasks"] == []
    one = client.post("/api/tasks", json={"tasks": [task("阅读")], "idempotency_key": "one"}).json()["tasks"][0]
    done = client.post(f"/api/tasks/{one['task_id']}/confirm", json={"confirmation": "我已读完", "expected_version": 1})
    assert done.status_code == 200 and done.json()["task"]["completion_source"] == "student"
    assert client.get("/api/me").json()["state"]["mastery"] == []
    assert client.post(f"/api/tasks/{one['task_id']}/cancel", json={"reason": "取消", "expected_version": 2}).status_code == 422


def test_main_model_dynamic_loop_and_budget_stop(env):
    app, client, database, clock = env
    runtime = app.state.runtime
    runtime.settings.max_tokens = 100000
    model = ScriptedModel([
        tool_reply("load_tools", {"modules": ["exercise"]}),
        tool_reply("assign_exercises", {"exercise_ids": ["Q01"], "title": "练习", "purpose": "generic", "idempotency_key": "ignored-model-key"}),
        {"role": "assistant", "content": "已分配一题练习，请开始作答。"},
        {"role": "assistant", "content": '{"supported":true,"goal_complete":true}'}
    ])
    runtime.llm = model
    response = client.post("/api/sessions/SES1/messages", json={"session_id": "SES1", "content": "给我一道普通练习", "idempotency_key": "main"})
    run = client.get("/api/runs/"+response.json()["run_id"]).json()
    assert run["status"] == "success" and run["llm_calls"] == model.calls == 4
    assert len(client.get("/api/assignments").json()["assignments"]) == 1
    runtime.settings.max_calls = 1
    runtime.llm = ScriptedModel([tool_reply("load_tools", {"modules": ["exercise"]})])
    response = client.post("/api/sessions/SES1/messages", json={"session_id": "SES1", "content": "继续一题", "idempotency_key": "budget-main"})
    run = client.get("/api/runs/"+response.json()["run_id"]).json()
    assert run["stop_reason"] == "budget_exhausted" and run["llm_calls"] == 1


def test_final_plan_claim_requires_a_plan_even_when_assignment_exists(env):
    app, client, _, _ = env
    app.state.runtime.settings.max_tokens = 100000
    app.state.runtime.llm = ScriptedModel([
        tool_reply("load_tools", {"modules": ["exercise"]}),
        tool_reply("assign_exercises", {"exercise_ids": ["Q01"], "title": "练习", "purpose": "generic", "idempotency_key": "key"}),
        {"role": "assistant", "content": "已创建学习计划。"},
    ])
    response = client.post("/api/sessions/SES1/messages", json={"session_id": "SES1", "content": "给我一道普通练习", "idempotency_key": "claim"})
    run = client.get("/api/runs/" + response.json()["run_id"]).json()
    assert run["status"] == "partial" and run["stop_reason"] == "completion_check_failed"


def test_grading_revision_invalidates_only_diagnoses_within_affected_scope(env):
    app, client, database, clock = env
    attempt_id = submit(client, "Q03", "[1,+∞)", "scope-attempt")
    with database.transaction() as db:
        for identity, scope in (("D-domain", ["K01"]), ("D-other", ["K03"])):
            put_entity(db, "diagnosis", identity, {"diagnosis_id": identity, "student_id": "S1", "stale": False,
                "scope_knowledge_ids": scope, "mastery": [], "knowledge_gaps": [], "error_patterns": [],
                "created_at": clock.now().isoformat()}, "S1")
        state = get_entity(db, "student_state", "S1", "S1")
        state.update(latest_diagnosis_id="D-other", state_version=2)
        put_entity(db, "student_state", "S1", state, "S1", 1)
    response = client.post(f"/api/attempts/{attempt_id}/revise", json={"reason": "复核", "expected_grading_version": 1})
    assert response.status_code == 200
    with database.transaction() as db:
        assert get_entity(db, "diagnosis", "D-domain", "S1")["stale"] is True
        assert get_entity(db, "diagnosis", "D-other", "S1")["stale"] is False
    assert client.get("/api/me").json()["state"]["diagnosis_stale"] is False


def test_rejected_diagnosis_keeps_real_model_trace_without_saving_diagnosis(env):
    app, client, database, _ = env
    app.state.services.llm = ScriptedModel([{"role": "assistant", "content": json.dumps({
        "knowledge_gaps": [{"knowledge_id": "K01", "description": "虚构证据", "certainty": "supported", "evidence_ids": ["missing-attempt"]}],
        "error_patterns": [], "summary": "无效诊断"})}])
    response = client.post("/api/diagnoses", json={"knowledge_ids": ["K01"], "idempotency_key": "trace-failure"})
    assert response.status_code == 422
    with database.transaction() as db:
        assert not list_entities(db, "diagnosis", "S1")
        traces = [t for t in list_entities(db, "trace", "S1") if t["name"].startswith("diagnostic:")]
        assert len(traces) == 1 and traces[0]["attributes"]["input_tokens"] == 120


def test_diagnostic_read_tool_has_parent_trace_and_role_private_snapshot(env):
    app, client, database, _ = env
    app.state.services.llm = ScriptedModel([
        tool_reply("get_knowledge_detail", {"knowledge_ids": ["K01"]}),
        {"role": "assistant", "content": '{"knowledge_gaps":[],"error_patterns":[],"summary":"暂无有效样本"}'}])
    response = client.post("/api/diagnoses", json={"knowledge_ids": ["K01"], "idempotency_key": "child-audit"})
    assert response.status_code == 200, response.text
    with database.transaction() as db:
        traces = list_entities(db, "trace", "S1")
        child = [t for t in traces if t["kind"] == "tool" and t["name"] == "get_knowledge_detail"]
        assert len(child) == 1 and child[0]["parent_span_id"] in {t["span_id"] for t in traces if t["kind"] == "llm"}
        snapshot = get_entity(db, "tool_result", child[0]["attributes"]["result_id"], "S1")
    result = asyncio.run(app.state.registry.invoke(Actor("S1", snapshot["session_id"]), "read_tool_result", {"result_id": snapshot["result_id"]}))
    assert result["status"] == "failed" and result["error"]["code"] == "forbidden_or_not_found"


def test_all_contracts_have_handlers_and_history_output_schema(env):
    app, client, database, clock = env
    assert all(app.state.registry.implemented(n) for n in app.state.registry.catalog)
    result = asyncio.run(app.state.registry.invoke(Actor("S1", "SES1"), "get_progress_history", {}, {"progress"}))
    assert result["status"] == "success", result


def test_missing_progress_history_is_partial_without_invented_zeroes(env):
    app, client, database, clock = env
    response = client.get("/api/progress/history?start=2026-12-01&end=2026-12-02")
    assert response.status_code == 200
    assert response.json()["status"] == "partial"
    assert response.json()["result"]["history"] == []
    assert response.json()["unresolved_items"]
