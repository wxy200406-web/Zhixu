"""S9 actual tool adapters, role/version fences and receipt restoration probes."""
import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from education.core.types import Actor, DomainError
from education.infrastructure.database import EventRow, get_entity, put_entity
from education.memory.models import MemoryAccessLog, MemoryItem
from education.infrastructure.llm import ModelReply
from test_memory_write import ScriptedMemoryModel, drain, enable, items, send


def stored(env):
    enable(env)
    send(env)
    drain(env)
    return items(env)[0]


def invoke(env, name, arguments, *, actor=None, loaded=None):
    return asyncio.run(env[0].state.registry.invoke(actor or Actor("S1", "SES1"), name, arguments,
        {"memory"} if loaded is None else loaded))


def historical_snapshot(env, memory):
    rid = "old-detail"
    with env[2].transaction() as db:
        put_entity(db, "tool_result", rid, dict(result_id=rid, session_id="SES1", student_id="S1",
            tool_name="get_memory_detail", output={"memory": memory, "detail": "证据"*120}), "S1")
        put_entity(db, "receipt", "old-proof", dict(receipt_id="old-proof", result_id=rid,
            student_id="S1", session_id="SES1", visible_to=Actor("S1").role, run_id="old",
            expires_at=(env[3].now()+timedelta(minutes=30)).isoformat(),
            versions=[dict(kind="memory", id=memory["memory_id"], version=1)]), "S1")
    return dict(result_id=rid, tool_name="get_memory_detail", status="success", result=memory)


@pytest.mark.parametrize("reason", ["expired", "disabled", "session", "role", "revision"])
def test_invalid_snapshot_cannot_be_restored_or_reinjected(env, reason):
    memory = stored(env)
    detail = historical_snapshot(env, memory)
    actor = Actor("S1", "SES1")
    if reason == "expired":
        env[3].current += timedelta(minutes=31)
    elif reason == "disabled":
        env[0].state.runtime.settings.memory_enabled = False
    elif reason == "session":
        actor = Actor("S1", env[1].post("/api/sessions").json()["session_id"])
    elif reason == "role":
        actor = Actor("S1", "SES1", role="diagnostic")
    else:
        assert env[1].delete("/api/memories/"+memory["memory_id"],
            params=dict(expected_version=1, idempotency_key="retire")).status_code == 200
    messages = [{"role": "tool", "content": json.dumps(detail)}]
    with env[2].transaction() as db:
        registry = env[0].state.registry
        with pytest.raises(DomainError):
            registry.harness.read_tool_result(db, actor, detail["result_id"])
        assert not registry.memory.sanitize_tool_messages(db, actor, messages)
    assert json.loads(messages[0]["content"])["status"] == "failed"


@pytest.mark.parametrize("reason", ["student", "missing", "version", "deleted", "expired", "disabled"])
def test_reference_revalidation(env, reason):
    memory = stored(env)
    reader = env[0].state.memory_reader
    ref = dict(id=memory["memory_id"], version=1)
    with env[2].transaction() as db:
        assert reader.refs_current(db, Actor("S1"), [ref])
    if reason == "missing":
        ref["id"] = "absent"
    elif reason == "version":
        ref["version"] = 2
    elif reason == "expired":
        ref["expires_at"] = env[3].now().isoformat()
    elif reason == "deleted":
        assert env[1].delete("/api/memories/"+ref["id"],
            params=dict(expected_version=1, idempotency_key="del")).status_code == 200
    elif reason == "disabled":
        reader.settings.memory_enabled = False
    with env[2].transaction() as db:
        assert not reader.refs_current(db, Actor("S2" if reason == "student" else "S1"), [ref])


def test_s9_old_memory_and_nested_tool_fragments_cannot_bypass_validity(env):
    memory = stored(env)
    actor = Actor("S1", "SES1")
    detail = historical_snapshot(env, memory)
    # Cache a partial read of the otherwise-valid memory snapshot in the same session.
    fragment = invoke(env, "read_tool_result", {"result_id": detail["result_id"], "offset": 0, "limit_bytes": 256}, actor=actor)
    assert fragment["status"] == "success" and fragment["result"]["truncated"]
    result = env[1].post("/api/memories/"+memory["memory_id"]+"/corrections", json={"content": "请纠正原经历，尚需核实。",
        "expected_version": 1, "idempotency_key": "invalidate-before-read"})
    assert result.status_code == 200
    for identity in (detail["result_id"], fragment["result_id"]):
        assert invoke(env, "read_tool_result", {"result_id": identity}, actor=actor)["status"] == "failed"
def test_s9_disabling_preserves_original_catalog_and_refuses_explicit_reads(env):
    memory = stored(env)
    env[0].state.runtime.settings.memory_enabled = False
    definitions = env[0].state.registry.definitions({"memory"})
    assert not any(d["function"]["name"] == "search_memory" for d in definitions)
    assert len(env[0].state.registry.catalog) == 37
    assert invoke(env, "get_memory_detail", {"memory_id": memory["memory_id"]})["status"] == "failed"


class RecordingTutor(ScriptedMemoryModel):
    def __init__(self, before=None):
        super().__init__()
        self.before, self.prompts = before, []

    async def complete(self, messages, tools, max_tokens):
        self.prompts.append({"messages": json.loads(json.dumps(messages)), "tools": tools, "max_tokens": max_tokens})
        if self.before: self.before(len(self.prompts))
        return ModelReply({"role": "assistant", "content": "分母不能为零，所以 x≠2。"}, 100, 20, "recording-tutor")


def new_chat(env, model, text="继续用有效类比讲定义域。"):
    env[0].state.runtime.llm = model
    session = env[1].post("/api/sessions").json()["session_id"]
    return send(env, text, key="new-session-message", session=session)


def test_s9_cross_session_automatic_memory_has_budget_and_real_receipt(env):
    memory = stored(env)
    model = RecordingTutor()
    source = new_chat(env, model)
    from education.memory.provider import MARKER
    from education.core.budget import input_upper_bound
    prompt = model.prompts[0]
    sections = [m["content"] for m in prompt["messages"] if m["role"] == "system" and m["content"].startswith(MARKER)]
    assert sections and memory["memory_id"] in sections[0]
    assert input_upper_bound(prompt["messages"], prompt["tools"])+prompt["max_tokens"] <= env[0].state.runtime.settings.max_tokens
    with env[2].transaction() as db:
        injected = list(db.scalars(select(MemoryAccessLog).where(MemoryAccessLog.run_id == source["run_id"], MemoryAccessLog.stage == "injected")))
        assert injected and all(l.version == 1 and l.receipt_id for l in injected)
        receipt = get_entity(db, "receipt", injected[0].receipt_id, "S1")
        assert receipt["fields"] == ["memory"] and receipt["versions"][0]["kind"] == "memory"


def test_s9_source_change_during_model_discards_reply_and_rebuilds_context(env):
    memory = stored(env)
    def change_on_first_call(count):
        if count != 1: return
        with env[2].transaction() as db:
            event = db.scalar(select(EventRow.event_id).where(EventRow.student_id == "S1").limit(1))
            item = db.get(MemoryItem, memory["memory_id"])
            env[0].state.worker.memory_lifecycle.revise(db, Actor("S1"), item, 1, "REFINE", event,
                "changed during inference", {"content": "定义域类比新的适用范围"})
    model = RecordingTutor(change_on_first_call)
    source = new_chat(env, model)
    assert len(model.prompts) == 2
    from education.memory.provider import MARKER
    second = next(m["content"] for m in model.prompts[1]["messages"] if m["role"] == "system" and m["content"].startswith(MARKER))
    assert '"version":2' in second and "新的适用范围" in second
    with env[2].transaction() as db:
        from education.infrastructure.database import RunEvent
        assert any(e.data.get("payload", {}).get("discarded_reply") for e in db.scalars(select(RunEvent).where(RunEvent.run_id == source["run_id"])))


def test_s9_planning_prompt_routes_current_constraints_to_student_state_tool(env):
    stored(env)
    model = RecordingTutor()
    new_chat(env, model, "按我当前目标和每天默认可用时间给一条学习计划建议。")
    system = model.prompts[0]["messages"][0]["content"]
    assert "加载 diagnosis" in system and "get_student_state 的 profile" in system
    assert "查已有计划时使用 get_learning_plan" in system


def test_s9_memory_source_with_huge_base_never_sends_oversized_prompt(env):
    stored(env)
    model = RecordingTutor()
    env[0].state.runtime.settings.max_tokens = 1000
    env[0].state.runtime.llm = model
    session = env[1].post("/api/sessions").json()["session_id"]
    result = env[1].post(f"/api/sessions/{session}/messages", json={"session_id": session, "content": "定义域"*300, "idempotency_key": "oversized-base"})
    assert result.status_code == 200
    run = env[1].get("/api/runs/"+result.json()["run_id"]).json()
    assert run["stop_reason"] == "budget_exhausted" and model.prompts == []


@pytest.mark.parametrize("change", [{"status":"candidate"}, {"status":"candidate","epistemic_type":"hypothesis"}])
def test_uncertain_memory_excluded_from_student_prompts(env, change):
    memory = stored(env)
    reader = env[0].state.memory_reader
    with env[2].transaction() as db:
        item = db.get(MemoryItem, memory["memory_id"])
        reader.lifecycle.revise(db, Actor("S1"), item, 1, "DEFER", db.scalar(select(EventRow.event_id).where(EventRow.student_id=="S1")), "待核对", change)
        db.flush()
        assert reader.prepare(db, Actor("S1"), "函数定义域")[0] == []
        assert reader.lifecycle.read_current(db, Actor("S1", role="diagnostic"), memory["memory_id"]).status == "candidate"
