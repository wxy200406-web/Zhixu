"""Run-scoped visibility is independent of registration and business authorization."""
import asyncio
import json

import pytest

from education.core.budget import input_upper_bound
from education.core.runtime import user_intent
from education.core.tool_catalog import task_tools
from education.core.tools import ToolRegistry
from education.core.types import Actor
from education.infrastructure.llm import ModelReply


def names(definitions):
    return {item["function"]["name"] for item in definitions}


@pytest.mark.parametrize("text,needed,hidden", [
    ("讲解二次函数", "get_knowledge_detail verify_math", "assign_exercises"),
    ("给我讲解这道题", "search_knowledge verify_math", "assign_exercises"),
    ("能不能给我出类似的练习题？", "search_knowledge search_exercises assign_exercises", "save_learning_plan"),
    ("提交练习答案并批改", "get_attempt grade_attempt get_exercise", "assign_exercises"),
    ("复习错题", "search_mistakes update_mistake_annotation assign_exercises", "save_learning_plan"),
    ("学习诊断", "get_student_state diagnose_student get_attempt_history", "assign_exercises"),
    ("制定学习计划", "save_learning_plan generate_daily_tasks diagnose_student get_learning_tasks", "grade_attempt"),
    ("查看学习进度", "get_learning_progress get_progress_history get_student_state", "save_learning_plan"),
    ("根据我的薄弱知识点出两道题", "get_student_state diagnose_student assign_exercises", "save_learning_plan"),
    ("按计划出题", "get_learning_plan get_student_state diagnose_student assign_exercises", "cancel_learning_plan"),
    ("先诊断再制定计划", "create_task_plan diagnose_student save_learning_plan", "grade_attempt"),
])
def test_task_coverage(text, needed, hidden):
    registry = ToolRegistry(None, None, None)
    actor = Actor("S1", intent=user_intent(text))
    allowed = task_tools(registry.catalog, text, actor)
    first = registry.definitions(set(), allowed=allowed)
    assert "load_tools" in names(first)
    loader = next(d["function"] for d in first if d["function"]["name"] == "load_tools")
    modules = set(loader["parameters"]["properties"]["modules"]["items"]["enum"])
    visible = names(registry.definitions(modules, allowed=allowed))
    assert set(needed.split()) <= visible
    assert hidden not in visible and hidden in registry.catalog
    assert visible == allowed


def test_unknown_request_retains_explicit_module_loading():
    registry = ToolRegistry(None, None, None)
    assert task_tools(registry.catalog, "你好", Actor("S1")) is None
    assert "load_tools" in names(registry.definitions(set()))
    assert "get_student_state" not in names(registry.definitions(set()))
    assert "get_student_state" in names(registry.definitions({"diagnosis"}))


def call(name, **args):
    return {"id": "call_" + name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def test_real_dispatch_and_request_bound(env):
    app, client, _, _ = env
    runtime = app.state.runtime
    requested = ["exercise", "knowledge", "diagnosis", "planning", "progress"]
    assignment = call("assign_exercises", exercise_ids=["Q01"], title="练习", purpose="generic",
                      idempotency_key="model")
    seen = []

    class Model:
        async def complete(self, messages, tools, max_tokens):
            try:
                return self.respond(messages, tools)
            except Exception as exc:
                pytest.fail(str(exc))

        def respond(self, messages, tools):
            seen.append(names(tools))
            i = len(seen)
            if i == 1:
                assert seen[-1] == {"load_tools", "read_tool_result"}
                # A sibling call must not benefit from load_tools until the next request.
                calls = [call("load_tools", modules=requested), assignment]
            elif i == 2:
                loaded, denied = [json.loads(m["content"]) for m in messages[-2:]]
                assert loaded["result"]["loaded_modules"] == ["exercise", "knowledge"]
                assert set(loaded["result"]["available_tool_names"]) == seen[-1]
                assert denied["error"]["code"] == "precondition_failed"
                assert "assign_exercises" in seen[-1] and "get_student_state" not in seen[-1]
                old = app.state.registry.definitions(set(requested))
                assert len(old) == 29
                assert input_upper_bound(messages, tools) + 128 <= 18289 < input_upper_bound(messages, old) + 128
                calls = [call("get_student_state", fields=["profile"])]
            elif i == 3:
                assert seen[-1] == seen[-2]
                assert json.loads(messages[-1]["content"])["error"]["code"] == "precondition_failed"
                calls = [assignment]
            elif i == 4:
                assert json.loads(messages[-1]["content"])["status"] == "success"
                return ModelReply({"role": "assistant", "content": "已分配练习"}, 100, 30, "offline")
            elif i == 5:
                assert not tools
                return ModelReply({"role": "assistant", "content": '{"supported":true,"goal_complete":true}'}, 30, 20, "offline")
            elif i == 6:
                calls = [call("load_tools", modules=requested)]
            else:
                assert i == 7 and "get_learning_progress" in seen[-1] and "assign_exercises" not in seen[-1]
                return ModelReply({"role": "assistant", "content": "查看进度"}, 100, 30, "offline")
            return ModelReply({"role": "assistant", "content": None, "tool_calls": calls},
                              1582 if i == 1 else 100, 129 if i == 1 else 30, "offline")

    runtime.llm = Model()
    for key, text in enumerate(["能不能给我出类似的练习题？", "查看学习进度"]):
        response = client.post("/api/sessions/SES1/messages", json={
            "session_id": "SES1", "content": text, "idempotency_key": "scope-" + str(key)})
        run = client.get("/api/runs/" + response.json()["run_id"]).json()
        assert run["status"] == "success", (run["stop_reason"], len(seen))
    assert len(seen) == 7
    assert len(client.get("/api/assignments").json()["assignments"]) == 1
    client.headers["Authorization"] = "Bearer bob-token"
    assert not client.get("/api/assignments").json()["assignments"]


def test_loaded_module_is_not_a_grant(env):
    app, _, _, _ = env
    registry = app.state.registry
    actor = Actor("S1", "SES1", request_scope={"read_only": True})
    allowed = task_tools(registry.catalog, "给我练习", actor)
    def invoke(name, args):
        return asyncio.run(registry.invoke(actor, name, args, {"exercise"}, allowed=allowed))
    assert invoke("cancel_exercise_assignment", {"assignment_id": "a", "expected_version": 1,
                                                "reason": "x"})["error"]["code"] == "precondition_failed"
    assert invoke("assign_exercises", {})["error"]["code"] == "invalid_input"
    denied = invoke("assign_exercises", {"exercise_ids": ["Q01"], "title": "练习",
                                        "purpose": "generic", "idempotency_key": "readonly"})
    assert "不授权" in denied["error"]["message"]


def test_route_targets_follow_task_and_keep_configured_limits():
    from education.core.budget import ModelBudget
    from education.core.tool_catalog import route_task

    catalog = ToolRegistry(None, None, None).catalog
    def targets(text, **caps):
        route = route_task(catalog, text, Actor("S1", intent=user_intent(text)))
        budget = ModelBudget(**caps)
        budget.route(route)
        assert route.allowed == task_tools(catalog, text, Actor("S1", intent=user_intent(text)))
        return route.kind, budget.target_tokens, budget.target_calls

    assert targets("讲解函数") == ("math", 6000, 3)
    assert targets("证明函数单调性")[1] > targets("讲解函数")[1]
    assert targets("给我一道练习")[1] < targets("根据我的错题出十道练习")[1]
    assert targets("制定学习计划", max_tokens=3000, max_calls=2) == ("planning", 3000, 2)
    assert targets("你好")[0] == "general"


def test_exploration_protects_verifier_and_unknown_usage():
    from education.core.budget import ModelBudget
    from education.core.tool_catalog import TaskRoute
    from education.core.types import DomainError

    budget = ModelBudget()
    budget.route(TaskRoute("exercise", None, False))
    tools = [{"name": "example"}]
    budget.input_tokens = 9000
    assert budget.prepare([], tools, has_artifacts=False, ready=False) == tools
    assert budget.hold_tokens == 4096
    budget.calls = 1
    assert budget.prepare([], tools, has_artifacts=True, ready=False) == []
    assert budget.closing == "target" and budget.hold_calls == 1
    budget.calls = 11
    with pytest.raises(DomainError, match="预算"):
        asyncio.run(budget.complete(None, [], []))
    assert budget.calls == 11
    budget.release()
    assert budget.hold_tokens == budget.hold_calls == 0

    budget = ModelBudget()
    budget.route(TaskRoute("math", None, False))
    budget.calls, budget.reserved_tokens = 1, 4800
    assert budget.prepare([], tools, has_artifacts=False, ready=False) == []
    assert budget.closing == "target"


@pytest.mark.parametrize("mode", ["ready", "short", "forged", "rejected", "partial_count"])
def test_result_first_closeout(env, mode):
    app, client, _, _ = env
    runtime = app.state.runtime
    if mode in ("short", "partial_count"):
        runtime.settings.max_calls = 2
    seen = []
    assign = call("assign_exercises", exercise_ids=["Q01"], title="测试", purpose="generic",
                  idempotency_key="test")

    class Model:
        async def complete(self, messages, tools, max_tokens):
            seen.append(names(tools))
            n = len(seen)
            if n <= 2 or (mode == "forged" and n == 3):
                invocation = call("load_tools", modules=["exercise"]) if n == 1 else assign
                msg = {"role": "assistant", "content": None, "tool_calls": [invocation]}
            elif n == 3:
                msg = {"role": "assistant", "content": "已分配一题练习。"}
            else:
                msg = {"role": "assistant", "content": json.dumps(
                    {"supported": mode != "rejected", "goal_complete": True})}
            return ModelReply(msg, 300, 40, "offline")

    runtime.llm = Model()
    text = "给我三道练习" if mode == "partial_count" else "给我一道练习"
    path = "/api/sessions/SES1/messages"
    response = client.post(path, json={"session_id": "SES1", "content": text, "idempotency_key": mode})
    run = client.get("/api/runs/" + response.json()["run_id"]).json()
    final = client.get(path).json()["messages"][-1]["content"]
    assert len(client.get("/api/assignments").json()["assignments"]) == 1
    assert "assign_exercises" in seen[1] and not any(seen[2:])
    assert "assignment_" not in final and "共享的模型预算" not in final
    if mode in ("short", "partial_count", "forged"):
        assert len(seen) == (3 if mode == "forged" else 2)
        assert run["status"] == "partial" and run["stop_reason"] == "budget_exhausted"
        assert "我的练习" in final and "1 道题" in final
        if mode == "partial_count":
            assert "还差 2 道" in final
    else:
        assert len(seen) == 4 and run["budget"]["closing"] == "result_ready"
        if mode == "rejected":
            assert run["stop_reason"] == "completion_check_failed" and "已分配" not in final
        else:
            assert run["status"] == "success" and "已分配" in final


def test_partial_answer_checks_owner_version_and_cancellation(env):
    from education.core.commitments import partial_answer
    from education.infrastructure.database import put_entity

    with env[2].transaction() as db:
        for key, owner, status in [("foreign", "S2", "pending"), ("cancel", "S1", "cancelled"),
                                   ("old", "S1", "pending")]:
            put_entity(db, "assignment", key, {"status": status, "exercise_ids": ["Q01"], "version": 1}, owner)
            refs = [dict(entity_type="Assignment", entity_id=key, version=2 if key == "old" else 1)]
            assert "我的练习" not in partial_answer(db, Actor("S1"), refs)


def test_closeout_uses_smaller_request_without_increasing_cap():
    from education.core.budget import ModelBudget
    from education.core.tool_catalog import TaskRoute

    budget = ModelBudget()
    budget.route(TaskRoute("planning", None, False))
    budget.input_tokens, budget.calls = 5000, 2
    messages = [{"role": "user", "content": "列出已有结果"}]
    tools = [{"description": "x" * 12000}]
    assert budget.prepare(messages, tools, has_artifacts=True, ready=False) == []
    assert budget.closing == "reserve" and budget.hold_tokens == 2048
    assert budget.max_tokens == 20000 and budget.max_calls == 12
    assert input_upper_bound(messages, []) + 2000 + budget.hold_tokens < budget.max_tokens - budget.used


@pytest.mark.parametrize("bars", ["｜｜", "||"])
def test_text_tool_protocol_is_never_an_answer_or_an_invocation(env, bars):
    from education.core.budget import answer_preview

    app, client, _, _ = env
    runtime = app.state.runtime
    runtime.settings.llm_stream = True
    markup = f'<{bars}DSML{bars} calls><{bars}DSML{bars} invoke name="search_exercises">'
    drafts = []

    class Model:
        async def complete(self, messages, tools, max_tokens):
            push = answer_preview.get()
            for end in range(1, len(markup) + 1):
                push(markup[:end])
                drafts.extend(runtime.previews.values())
            return ModelReply({"role": "assistant", "content": markup}, 100, 30, "offline")

    runtime.llm = Model()
    path = "/api/sessions/SES1/messages"
    rid = client.post(path, json={"session_id": "SES1", "content": "能不能给我出类似练习题",
                                "idempotency_key": "markup"}).json()["run_id"]
    run = client.get("/api/runs/" + rid).json()
    assert not any(drafts)
    assert run["status"] == "partial" and run["tool_calls"] == 0 and run["llm_calls"] == 1
    assert "没有分配" in client.get(path).json()["messages"][-1]["content"]
    assert "DSML" not in client.get("/api/runs/" + rid + "/events").text


def test_reserve_after_search_does_not_ask_model_to_call_missing_tools(env):
    app, client, _, _ = env
    runtime = app.state.runtime
    seen = []

    class Model:
        async def complete(self, messages, tools, max_tokens):
            seen.append(names(tools))
            if len(seen) == 1:
                invocation = call("load_tools", modules=["exercise"])
            elif len(seen) == 2:
                invocation = call("search_exercises", query="积分", limit=10, retrieval_mode="keyword")
            else:
                return ModelReply({"role": "assistant", "content": "<｜｜DSML｜｜ calls>"}, 100, 30, "offline")
            return ModelReply({"role": "assistant", "content": None, "tool_calls": [invocation]},
                              2000 if len(seen) == 1 else 5800, 100, "offline")

    runtime.llm = Model()
    path = "/api/sessions/SES1/messages"
    rid = client.post(path, json={"session_id": "SES1", "content": "能不能给我出类似练习题",
                                "idempotency_key": "reserve"}).json()["run_id"]
    run = client.get("/api/runs/" + rid).json()
    assert run["budget"]["closing"] == "reserve"
    assert len(seen) == 2 and run["status"] == "partial"
    assert "题库" in client.get(path).json()["messages"][-1]["content"]
    assert not client.get("/api/assignments").json()["assignments"]


def test_old_protocol_hidden_in_history_context_and_replay_without_rewriting(env):
    from education.core.context import UNREADABLE_REPLY
    from education.infrastructure.database import RunEvent, append_message, get_entity, put_entity

    app, client, database, clock = env
    markup = "\n\n<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name=\"search_exercises\">"
    with database.transaction() as db:
        put_entity(db, "run", "old", {"status": "partial", "run_id": "old", "session_id": "SES1",
                                      "student_id": "S1"}, "S1")
        for i, (role, content) in enumerate([("user", markup), ("assistant", markup),
                                             ("user", "比较大小"), ("assistant", "x < 2 且 |x| < 5")]):
            append_message(db, dict(student_id="S1", session_id="SES1", message_id=f"old-{i}",
                                    run_id="old", role=role, content=content, created_at=clock.now().isoformat()))
        db.add(RunEvent(run_id="old", student_id="S1", event_type="final", data={"payload": {"content": markup}}))
    history = client.get("/api/sessions/SES1/messages").json()["messages"]
    assert [m["content"] for m in history] == [markup, UNREADABLE_REPLY, "比较大小", "x < 2 且 |x| < 5"]
    replay = client.get("/api/runs/old/events").text
    assert UNREADABLE_REPLY in replay and "DSML" not in replay
    with database.transaction() as db:
        messages = app.state.runtime.context_builder.build(db, Actor("S1", "SES1"))
        assert messages[2]["content"] == UNREADABLE_REPLY
        assert get_entity(db, "message", "old-1", "S1")["content"] == markup


def test_photo_is_transient_and_bound_to_submission(env):
    import base64
    app, client, _, _ = env
    seen = []

    class Model:
        async def complete(self, messages, tools, max_tokens):
            seen.append([m["content"] for m in messages if m["role"] == "user"])
            return ModelReply({"role": "assistant", "content": "结果为 4"}, 200, 5, "offline")

    app.state.runtime.llm = Model()
    url = "/api/sessions/SES1/"
    image = base64.b64encode(b"\xff\xd8\xff" + b"fixture" * 9000 + b"\xff\xd9").decode()
    body = dict(session_id="SES1", content="图片中的算式", idempotency_key="pic")
    assert client.post(url+"photos", json=dict(body, image="https://example.invalid")).status_code == 422
    result = client.post(url+"photos", json=dict(body, image=image)).json()
    assert "run_id" in result
    assert client.post(url+"photos", json=dict(body, image=image)).json() == result
    assert client.post(url+"messages", json=body).status_code == 409
    assert len(seen) == 1 and seen[0][-1][1]["image_url"]["url"] == "data:image/jpeg;base64," + image
    assert image not in client.get(url+"messages").text
    client.post(url+"messages", json=dict(body, idempotency_key="next", content="再讲一遍"))
    assert len(seen) == 2 and all(isinstance(c, str) for c in seen[-1])
