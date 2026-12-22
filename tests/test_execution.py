import asyncio
import pytest

from education.core.types import Actor
from education.infrastructure.database import get_entity


def invoke(app, name, args, loaded=None):
    return asyncio.run(app.state.registry.invoke(Actor("S1", "SES1"), name, args, loaded or set()))


def test_dag_cycles_and_dependencies(env):
    app, client, database, clock = env
    result = invoke(app, "create_task_plan", {"goal": "有环任务", "tasks": [
        {"id": "one", "goal": "一", "dependencies": ["two"], "completion_criteria": ["knowledge_read"], "business": "knowledge"},
        {"id": "two", "goal": "二", "dependencies": ["one"], "completion_criteria": ["assignment_saved"], "business": "exercise"}]})
    assert result["status"] == "failed"
    plan = invoke(app, "create_task_plan", {"goal": "先读取再分配", "tasks": [
        {"id": "one", "goal": "读取知识点", "dependencies": [], "completion_criteria": ["knowledge_read"], "business": "knowledge"},
        {"id": "two", "goal": "分配练习", "dependencies": ["one"], "completion_criteria": ["assignment_saved"], "business": "exercise"}]})
    assert plan["status"] == "success"
    assignment = {"exercise_ids": ["Q01"], "title": "练习", "purpose": "generic", "idempotency_key": "dep"}
    blocked = invoke(app, "assign_exercises", assignment, {"exercise"})
    assert blocked["status"] == "failed" and blocked["error"]["code"] == "dependency_failed"
    assert invoke(app, "get_knowledge_detail", {"knowledge_ids": ["K01"]}, {"knowledge"})["status"] == "success"
    assert invoke(app, "assign_exercises", assignment, {"exercise"})["status"] == "success"
    eid = plan["result"]["execution"]["execution_id"]
    result = invoke(app, "get_task_plan", {"execution_id": eid, "include_unfinished": False})
    assert result["result"]["executions"][0]["status"] == "success"


def test_unregistered_completion_never_claims_success(env):
    app, _, _, _ = env
    plan = invoke(app, "create_task_plan", {"goal": "开放目标", "tasks": [
        {"id": "one", "goal": "理解知识", "dependencies": [], "completion_criteria": ["学生已经完全掌握"], "business": "knowledge"}]})
    invoke(app, "get_knowledge_detail", {"knowledge_ids": ["K01"]}, {"knowledge"})
    eid = plan["result"]["execution"]["execution_id"]
    result = invoke(app, "get_task_plan", {"execution_id": eid})["result"]["executions"][0]
    assert result["status"] != "success" and result["tasks"][0]["unresolved_items"]


def test_virtual_clock_message_order_across_runs(env):
    app, client, database, clock = env
    for index in range(2):
        result = client.post("/api/sessions/SES1/messages", json={"session_id": "SES1", "content": f"第{index}轮问题", "idempotency_key": f"message-{index}"})
        assert result.status_code == 200
    messages = client.get("/api/sessions/SES1/messages").json()["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert [m["content"] for m in messages if m["role"] == "user"] == ["第0轮问题", "第1轮问题"]


def test_profile_only_receipt_cannot_authorize_personalized_assignment(env):
    from dataclasses import replace
    from education.infrastructure.database import put_entity

    app, _, database, clock = env
    with database.transaction() as db:
        state = get_entity(db, "student_state", "S1", "S1")
        state.update(latest_diagnosis_id="D1", state_version=2)
        put_entity(db, "student_state", "S1", state, "S1", 1)
        put_entity(db, "diagnosis", "D1", {"diagnosis_id": "D1", "stale": False, "mastery": []}, "S1")
    actor = Actor("S1", "SES1")
    run_id = app.state.runtime.create_run(actor, "根据我的薄弱点安排练习", "receipt-scope")["run_id"]
    actor = replace(actor, run_id=run_id, intent="personalized")
    read = asyncio.run(app.state.registry.invoke(actor, "get_student_state", {"fields": ["profile"]}, {"diagnosis"}))
    assert read["status"] == "success"
    assignment = asyncio.run(app.state.registry.invoke(actor, "assign_exercises", {
        "exercise_ids": ["Q03"], "title": "个性化练习", "purpose": "personalized", "idempotency_key": "scope"}, {"exercise"}))
    assert assignment["status"] == "failed" and assignment["error"]["code"] == "precondition_failed"


def test_assignment_completion_checks_requested_count_not_only_persistence(env):
    app, _, _, _ = env
    plan = invoke(app, "create_task_plan", {"goal": "给我3道练习", "tasks": [{
        "id": "assign", "goal": "分配3道定义域题", "dependencies": [], "business": "exercise",
        "completion_criteria": ["assignment_saved"]}]})["result"]["execution"]
    assignment = invoke(app, "assign_exercises", {"exercise_ids": ["Q01"], "title": "分批练习",
        "purpose": "generic", "idempotency_key": "first-batch"}, {"exercise"})["result"]["assignment"]
    execution = invoke(app, "get_task_plan", {"execution_id": plan["execution_id"], "include_unfinished": False})["result"]["executions"][0]
    assert execution["status"] != "success"
    changed = invoke(app, "update_exercise_assignment", {"assignment_id": assignment["assignment_id"],
        "expected_version": 1, "reason": "补足3道", "purpose": "generic", "add_exercise_ids": ["Q02", "Q03"]}, {"exercise"})
    assert changed["status"] == "success"
    execution = invoke(app, "get_task_plan", {"execution_id": plan["execution_id"], "include_unfinished": False})["result"]["executions"][0]
    assert execution["status"] == "success"


def test_tool_snapshot_failure_rolls_back_business_effects(env):
    from sqlalchemy import event
    app, client, database, _ = env
    fired = []

    def fail_snapshot(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO entities") and context.compiled_parameters[0].get("kind") == "tool_result" and not fired:
            fired.append(True)
            raise RuntimeError("injected snapshot failure")

    event.listen(database.engine, "before_cursor_execute", fail_snapshot)
    try:
        with pytest.raises(RuntimeError, match="injected snapshot failure"):
            invoke(app, "assign_exercises", {"exercise_ids": ["Q01"], "title": "原子工具收据",
                "purpose": "generic", "idempotency_key": "snapshot-atomic"}, {"exercise"})
    finally:
        event.remove(database.engine, "before_cursor_execute", fail_snapshot)
    assert fired
    assert client.get("/api/assignments").json()["assignments"] == []


def test_complete_snapshot_restores_current_information_across_runs(env):
    from dataclasses import replace
    from education.infrastructure.database import put_entity
    app, _, database, _ = env
    with database.transaction() as db:
        state = get_entity(db, "student_state", "S1", "S1")
        state.update(latest_diagnosis_id="D1", state_version=2)
        put_entity(db, "student_state", "S1", state, "S1", 1)
        put_entity(db, "diagnosis", "D1", {"diagnosis_id": "D1", "stale": False, "mastery": []}, "S1")
    source = invoke(app, "get_student_state", {}, {"diagnosis"})
    actor = Actor("S1", "SES1", intent="personalized")
    run = app.state.runtime.create_run(actor, "继续练习", "resume-snapshot")
    actor = replace(actor, run_id=run["run_id"])
    restored = asyncio.run(app.state.registry.invoke(actor, "read_tool_result", {"result_id": source["result_id"]}))
    assert restored["status"] == "success" and not restored["result"]["truncated"]
    result = asyncio.run(app.state.registry.invoke(actor, "assign_exercises", {"exercise_ids": ["Q03"], "title": "恢复后练习",
        "purpose": "personalized", "idempotency_key": "restored"}, {"exercise"}))
    assert result["status"] == "success"


def test_context_history_retains_ids_and_exact_limits():
    from education.core.context import split_history

    messages = [{"message_id": i, "role": "user", "content": "题" * 180} for i in range(35)]
    summary, recent = split_history(messages)
    assert [m["message_id"] for m in summary] == list(range(3, 23))
    assert all(m["excerpt"] == "题" * 160 for m in summary)
    assert recent == messages[23:]
    assert split_history(recent) == ([], recent)


def test_diagnostic_tools_are_read_only():
    from education.core.tools import ToolRegistry
    from education.core.tool_catalog import read_only

    registry = ToolRegistry(None, None, None)
    definitions = registry.definitions({"exercise", "diagnosis"}, diagnostic=True)
    assert definitions and all(read_only(registry.catalog[d["function"]["name"]]) for d in definitions)


def test_memory_is_read_on_every_model_iteration(env, monkeypatch):
    from education.core.budget import ModelBudget
    from unittest.mock import Mock
    from education.memory.provider import MARKER

    provider = env[0].state.memory_reader
    provider.settings.memory_enabled = True
    prepare = Mock(return_value=([], {}))
    monkeypatch.setattr(provider, "prepare", prepare)
    attach = Mock(return_value=(None, []))
    monkeypatch.setattr(provider, "attach", attach)
    for run_id in ("a", "b"):
        actor = Actor("S1", "SES1", run_id=run_id)
        for _ in range(2):
            messages = [{"role": "system", "content": MARKER + "stale"}]
            result = env[0].state.runtime.memory_context(provider, actor, "q", messages, [], ModelBudget())
            assert result == ([], [])
            assert attach.call_args.args[3] > 0
    assert prepare.call_count == attach.call_count == 4


def test_runtime_discards_answer_and_reloads_changed_memory(env, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from education.infrastructure.llm import ModelReply

    app, client, _, _ = env
    runtime = app.state.runtime
    runtime.settings.memory_enabled = True
    provider = runtime.registry.memory
    prepare = Mock(return_value=([], {}))
    monkeypatch.setattr(provider, "prepare", prepare)
    monkeypatch.setattr(provider, "attach", lambda db, actor, prepared, allowance: ({"role": "system", "content": "current memory"}, ["ref"]))
    monkeypatch.setattr(provider, "refs_current", Mock(side_effect=[False, True]))
    replies = [ModelReply({"role": "assistant", "content": text}, 10, 2, "offline")
               for text in ("discarded", "current")]
    monkeypatch.setattr(runtime, "llm", Mock(complete=AsyncMock(side_effect=replies)))
    response = client.post("/api/sessions/SES1/messages", json={
        "session_id": "SES1", "content": "你好", "idempotency_key": "memory-reload"})
    assert response.status_code == 200
    messages = client.get("/api/sessions/SES1/messages").json()["messages"]
    assert [m["content"] for m in messages if m["role"] == "assistant"] == ["current"]
    assert prepare.call_count == 2
