"""S7 deterministic integration probes. Scripted model outputs are not live semantic evidence."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from education.bootstrap import migrate
from education.core.types import DomainError
from education.infrastructure.database import (DeliveryRow, EventRow, JobRow,
    get_entity, put_entity)
from education.infrastructure.llm import ModelReply
from education.memory.models import MemoryEvidence, MemoryItem, MemoryRevision, MemorySource


TEXT = "请记住：我上周学函数时，把自变量想成机器的输入，终于理解了定义域。"


class ScriptedMemoryModel:
    def __init__(self):
        self.memory_calls = self.chat_calls = 0
        self.before_reply = self.error = None
        self.changes = {}

    async def complete(self, messages, tools, max_tokens):
        if "三层长期记忆提取器" in messages[0]["content"]:
            self.memory_calls += 1
            if self.error:
                raise self.error
            if self.before_reply:
                self.before_reply()
            source = json.loads(messages[-1]["content"])["batch"][0]["user"]
            record = dict(layer="L3", content="学生上周借助机器输入的类比理解了函数定义域。",
                          source_ids=[source["id"]])
            value = {"memories": [record | self.changes]}
        else:
            self.chat_calls += 1
            return ModelReply({"role": "assistant", "content": "函数定义域是使表达式有意义的自变量的集合。"}, 100, 50, "scripted-test")
        return ModelReply({"role": "assistant", "content": json.dumps(value, ensure_ascii=False)}, 100, 50, "scripted-test")


def enable(env, model=None):
    app, client, database, clock = env
    app.state.runtime.settings.memory_batch_size = 1
    model = model or ScriptedMemoryModel()
    app.state.runtime.settings.memory_enabled = True
    app.state.runtime.llm = app.state.worker.llm = model
    return model


def send(env, content=TEXT, key="message-1", session="SES1"):
    app, client, database, clock = env
    result = client.post(f"/api/sessions/{session}/messages", json={"session_id": session,
        "content": content, "idempotency_key": key})
    assert result.status_code == 200, result.text
    run = client.get("/api/runs/" + result.json()["run_id"]).json()
    assert run["status"] == "success", run
    history = client.get(f"/api/sessions/{session}/messages").json()["messages"]
    message = next(m for m in history if m["role"] == "user" and m["run_id"] == run["run_id"])
    return message


def drain(env):
    result = asyncio.run(env[0].state.worker.drain(100))
    return result


def items(env):
    response = env[1].get("/api/memories")
    assert response.status_code == 200, response.text
    return response.json()["memories"]


@pytest.mark.parametrize("invalid", [
    dict(layer="L4"), dict(layer="L2"), dict(layer="L2", scenarios=["unknown"]),
    dict(scenarios=["planning"]), dict(content=""), dict(content="题"*2001),
    dict(source_ids=[]), dict(source_ids=["unknown"]), dict(student_id="S2"),
    dict(event_at="0"*41), dict(status="active"), dict(version=99),
])
def test_invalid_extraction_cannot_advance_watermark(env, invalid):
    model = enable(env)
    model.changes = invalid
    source = send(env)
    drain(env)
    assert model.memory_calls == 1 and not items(env)
    with env[2].transaction() as db:
        assert db.get(MemorySource, source["message_id"]) is None
        assert get_entity(db, "memory_cursor", "S1", "S1")["processed"] == 0


def test_flush_rejects_assistant_and_duplicate_sources(env):
    enable(env)
    source = send(env)
    history = env[1].get("/api/sessions/SES1/messages").json()["messages"]
    assistant = next(m for m in history if m["role"] == "assistant")
    for ids in ([assistant["message_id"]], [source["message_id"]]*2):
        result = env[1].post("/api/memories/extractions", json=dict(message_ids=ids, idempotency_key="invalid"))
        assert result.status_code == 422
    assert not items(env)


def test_s7_foreground_unblocked_timeout_then_retry(env):
    model = enable(env)
    model.error = DomainError("timeout", "injected timeout")
    source = send(env)
    assert model.memory_calls == 0
    outcomes = drain(env)
    assert any(r.get("error") == "timeout" and r["status"] == "pending" for r in outcomes)
    with env[2].transaction() as db:
        event = db.scalar(select(EventRow).where(EventRow.data["payload"]["message_id"].as_string() == source["message_id"]))
        assert db.get(DeliveryRow, (event.event_id, "audit")).data["status"] == "success"
        assert db.get(MemorySource, source["message_id"]) is None
        assert db.scalar(select(JobRow).where(JobRow.task_type=="memory_batch")).retry_count == 1
    model.error = None
    env[3].current += timedelta(seconds=2)
    drain(env)
    assert len(items(env)) == 1


def test_s7_foreground_finishes_while_memory_inference_is_blocked(env):
    model = enable(env)
    send(env)
    entered, release = Event(), Event()
    def wait_for_release():
        entered.set()
        assert release.wait(10), "foreground did not finish before the memory worker was released"
    model.before_reply = wait_for_release
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(drain, env)
        try:
            assert entered.wait(5)
            # This POST must finish before the blocked worker is allowed to continue.
            send(env, "什么是函数？", key="foreground-while-worker-blocked")
            assert not future.done()
        finally:
            release.set()
        assert any(r["status"] == "success" for r in future.result(timeout=10))
    assert len(items(env)) == 2 and model.memory_calls == 2


def test_s7_disable_before_commit_preserves_sources_for_explicit_retry(env):
    model = enable(env)
    source = send(env)
    model.before_reply = lambda: setattr(env[0].state.runtime.settings, "memory_enabled", False)
    drain(env)
    with env[2].transaction() as db:
        assert db.get(MemorySource, source["message_id"]) is None
        assert db.scalar(select(func.count()).select_from(MemoryItem)) == 0
        assert get_entity(db, "memory_cursor", "S1", "S1")["processed"] == 0
    model.before_reply = None
    env[0].state.runtime.settings.memory_enabled = True
    assert env[1].post("/api/memories/extractions", json={"message_ids": [source["message_id"]],
        "idempotency_key": "retry-after-enable"}).status_code == 200
    drain(env)
    assert len(items(env)) == 1


def test_s7_student_isolation_api_and_db(env):
    enable(env)
    source = send(env)
    drain(env)
    memory_id = items(env)[0]["memory_id"]
    env[1].headers["Authorization"] = "Bearer bob-token"
    assert not items(env)
    assert env[1].get("/api/memories/"+memory_id).status_code == 404
    assert env[1].post("/api/memories/extractions", json={"message_ids": [source["message_id"]], "idempotency_key": "cross"}).status_code == 404
    assert env[1].post("/api/memories/"+memory_id+"/corrections", json={"content": "伪造纠正", "expected_version": 1, "idempotency_key": "cross"}).status_code == 404
    assert env[1].post("/api/memories/extractions", json={"student_id": "S1", "message_ids": [source["message_id"]], "idempotency_key": "spoof"}).status_code == 422
    # Database also rejects evidence that changes the source owner, even through raw SQL.
    with pytest.raises(IntegrityError):
        with env[2].transaction() as db:
            db.execute(text("UPDATE memory_evidence SET student_id = 'S2' WHERE memory_id = :id"), {"id": memory_id})


def test_s7_explicit_batch_replay_and_correction(env):
    model = enable(env)
    source = send(env)
    request = {"message_ids": [source["message_id"]], "idempotency_key": "batch"}
    first = env[1].post("/api/memories/extractions", json=request)
    assert first.status_code == 200
    assert env[1].post("/api/memories/extractions", json=request).json() == first.json()
    drain(env)
    assert len(items(env)) == 1
    with env[2].transaction() as db:
        assert db.scalar(select(func.count()).select_from(MemoryEvidence)) == 1
        assert db.scalar(select(func.count()).select_from(MemorySource)) == 1
    memory_id = items(env)[0]["memory_id"]
    correction = {"content": "请纠正：机器输入的类比其实没有帮助我理解。", "expected_version": 1, "idempotency_key": "correction"}
    result = env[1].post("/api/memories/"+memory_id+"/corrections", json=correction)
    assert result.status_code == 200
    assert env[1].post("/api/memories/"+memory_id+"/corrections", json=correction).json() == result.json()
    assert env[1].post("/api/memories/"+memory_id+"/corrections", json={**correction, "idempotency_key": "stale"}).status_code == 409
    detail = env[1].get("/api/memories/"+memory_id).json()
    assert detail["memory"]["status"] == "invalidated" and detail["memory"]["version"] == 2
    assert [r["operation"] for r in detail["revisions"]] == ["ADD", "INVALIDATE"]
    with env[2].transaction() as db:
        assert get_entity(db, "message", source["message_id"], "S1")["content"] == TEXT
        assert get_entity(db, "message", result.json()["message_id"], "S1")["content"] == correction["content"]


@pytest.mark.parametrize("fault", ["lease_expired", "source_changed", "before_commit"])
def test_s7_computation_is_outside_transaction_and_fenced(env, fault):
    model = enable(env)
    source = send(env)
    if fault == "lease_expired":
        model.before_reply = lambda: setattr(env[3], "current", env[3].now()+timedelta(seconds=151))
    elif fault == "source_changed":
        def mutate():
            # This independent connection can commit while model inference is running.
            with env[2].transaction() as db:
                message = get_entity(db, "message", source["message_id"], "S1")
                put_entity(db, "message", source["message_id"], {**message, "content": TEXT+"（证据版本变化）"}, "S1")
        model.before_reply = mutate
    else:
        class FailOnce:
            fired = False
            def before_worker_commit(self, job):
                if job.task_type == "memory_batch" and not self.fired:
                    self.fired = True
                    raise RuntimeError("injected crash before commit")
        env[0].state.services.faults = FailOnce()
    outcomes = drain(env)
    assert any(r["status"] == "pending" for r in outcomes)
    assert not items(env)
    with env[2].transaction() as db:
        assert db.get(MemorySource, source["message_id"]) is None
        assert db.scalar(select(func.count()).select_from(MemoryEvidence)) == 0
    model.before_reply = None
    env[3].current += timedelta(seconds=2)
    drain(env)
    assert len(items(env)) == 1


def test_s7_batch_threshold_and_disabled_zero_calls(env):
    model = enable(env)
    env[0].state.runtime.settings.memory_batch_size = 2
    first = send(env, "这个函数的定义域是什么？")
    drain(env)
    assert model.memory_calls == 0
    send(env, "机器输入的类比帮我理解了定义域。", key="second")
    drain(env)
    assert model.memory_calls == 1
    env[0].state.runtime.settings.memory_enabled = False
    send(env, TEXT, key="disabled")
    drain(env)
    assert model.memory_calls == 1
    assert env[1].get("/api/memories").status_code == 422


@pytest.mark.postgres
def test_s7_postgres_concurrent_overlap_and_event_replay(env):
    from education.infrastructure.worker import Worker
    model = enable(env)
    source = send(env)
    # Queue automatic event once; explicit flush targets the same student cursor.
    env[1].post("/api/memories/extractions", json={"message_ids": [source["message_id"]], "idempotency_key": "overlap"})
    with env[2].transaction() as db:
        dispatches = list(db.scalars(select(JobRow).where(JobRow.task_type == "dispatch_event", JobRow.status == "pending")))
        for job in dispatches:
            env[0].state.worker.dispatch(db, job)
            job.status = "success"
    workers = [Worker(env[2], env[3], env[0].state.services, model, name=f"p2-{i}") for i in range(2)]
    barrier = Barrier(2)
    def contend(worker):
        barrier.wait(timeout=10)
        return asyncio.run(worker.run_one())
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(contend, workers))
    assert any(r and r["status"] == "success" for r in outcomes)
    assert model.memory_calls == 1
    drain(env)
    with env[2].transaction() as db:
        assert db.scalar(select(func.count()).select_from(MemoryItem)) == 1
        assert db.scalar(select(func.count()).select_from(MemoryRevision)) == 1
        assert db.scalar(select(func.count()).select_from(MemoryEvidence)) == 1
        assert db.scalar(select(func.count()).select_from(MemorySource)) == 1
        event_job = db.scalar(select(JobRow).where(JobRow.task_type == "dispatch_event").limit(1))
        env[0].state.worker.dispatch(db, event_job)
    drain(env)
    assert len(items(env)) == 1


def test_s7_migration_roundtrip_preserves_business_and_attempt_guard(env, isolated_db):
    from alembic import command
    from alembic.config import Config
    from education.config import ROOT
    url, database = isolated_db
    with database.transaction() as db:
        before = get_entity(db, "student_state", "S1", "S1")
    cfg = Config(str(ROOT/"alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT/"migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    cfg.attributes["explicit_url"] = True
    command.downgrade(cfg, "0003")
    migrate(url)
    with database.transaction() as db:
        assert get_entity(db, "student_state", "S1", "S1") == before
        from alembic.script import ScriptDirectory
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == ScriptDirectory.from_config(cfg).get_current_head()
        if db.bind.dialect.name == "postgresql":
            assert db.scalar(text("SELECT count(*) FROM pg_trigger WHERE tgname = 'immutable_attempts'")) == 1
            assert db.scalar(text("SELECT count(*) FROM pg_extension WHERE extname = 'vector'")) == 1
        else:
            assert db.scalar(text("SELECT count(*) FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'immutable_attempt_%'")) == 2
