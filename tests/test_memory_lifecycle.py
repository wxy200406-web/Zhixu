"""Current version, ownership, and evidence fences, including pre-V1 rows."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from education.business.common import emit, fingerprint
from education.business.common import enqueue
from education.core.types import Actor, DomainError, uid
from education.infrastructure.database import EmbeddingRow, Entity, EventRow, get_entity, put_entity
from education.memory.models import MemoryItem
from test_memory_write import drain, enable, items, send


def initial(env):
    model = enable(env)
    source = send(env)
    assert all(r["status"] == "success" for r in drain(env))
    return model, source, items(env)[0]


def event_id(db):
    return db.scalar(select(EventRow.event_id).where(EventRow.student_id == "S1").limit(1))


def derived_child(env, parent_id):
    lifecycle = env[0].state.worker.memory_lifecycle
    with env[2].transaction() as db:
        parent = db.get(MemoryItem, parent_id)
        now = env[3].now()
        child = MemoryItem(memory_id=uid("memory"), student_id="S1", owner_kind="student", content="已有可追溯的教学经历，可供后续核对。",
            content_key=fingerprint({"fixture_child": parent_id}), memory_type="semantic", epistemic_type="fact", origin="observed",
            status="active", activity="normal", scope={"topics": ["K01"], "conditions": "以该原始经历为限"}, confidence=None,
            importance=.5, tags=["K01"], attributes={"fixture": "derived dependency module probe"}, version=1,
            index_status="pending", observed_at=now, created_at=now, updated_at=now)
        db.add(child)
        db.flush()
        lifecycle.append_revision(db, Actor("S1", role="memory_worker"), child, "ADD", event_id(db), "依赖探针夹具，不代表模型归纳效果")
        lifecycle.link(db, Actor("S1"), child, "memory_revision", parent_id, parent.version)
        return child.memory_id


def test_s8_expiry_is_enforced_without_maintenance_tick(env):
    _, _, original = initial(env)
    with env[2].transaction() as db:
        lifecycle = env[0].state.worker.memory_lifecycle
        item = db.get(MemoryItem, original["memory_id"])
        lifecycle.revise(db, Actor("S1"), item, 1, "REFINE", event_id(db), "已知有效期限",
            {"valid_until": env[3].now()+timedelta(seconds=1)})
    env[3].current += timedelta(seconds=2)
    with env[2].transaction() as db:
        with pytest.raises(DomainError): env[0].state.worker.memory_lifecycle.read_current(db, Actor("S1"), original["memory_id"])
        from education.memory.retrieval import MemoryRetrieval
        recalled, _ = MemoryRetrieval(lifecycle, env[0].state.services.embedding).retrieve(db, "S1", "定义域")
        assert recalled == []
    assert env[1].get("/api/memories/"+original["memory_id"]).json()["memory"]["usable_now"] is False


def test_s8_dependency_dag_and_unique_original_roots(env):
    _, source, original = initial(env)
    child_id = derived_child(env, original["memory_id"])
    lifecycle = env[0].state.worker.memory_lifecycle
    with env[2].transaction() as db:
        child, parent = db.get(MemoryItem, child_id), db.get(MemoryItem, original["memory_id"])
        raw = source | {"source_version": db.get(Entity, ("message", source["message_id"])).version}
        lifecycle.add_message_evidence(db, child, raw, raw["content"])
        db.flush()
        assert lifecycle.roots(db, child) == {("message", source["message_id"])}
        with pytest.raises(DomainError, match="成环"):
            lifecycle.link(db, Actor("S1"), parent, "memory_revision", child_id, child.version)


def test_s8_revision_append_only_and_stale_cas(env):
    _, _, original = initial(env)
    lifecycle = env[0].state.worker.memory_lifecycle
    first, second = env[2].sessions(), env[2].sessions()
    try:
        a, b = first.get(MemoryItem, original["memory_id"]), second.get(MemoryItem, original["memory_id"])
        event = event_id(first)
        lifecycle.revise(first, Actor("S1"), a, 1, "REFINE", event, "first writer", {"scope": {"topics": ["K01"], "conditions": "only first"}})
        first.commit()
        with pytest.raises((DomainError, StaleDataError)):
            lifecycle.revise(second, Actor("S1"), b, 1, "REFINE", event, "stale writer", {"scope": {"topics": ["K01"], "conditions": "must not overwrite"}})
            second.commit()
        second.rollback()
    finally:
        first.close()
        second.close()
    assert items(env)[0]["scope"]["conditions"] == "only first"
    with pytest.raises(DBAPIError):
        with env[2].transaction() as db:
            db.execute(text("UPDATE memory_revisions SET reason = 'tampered' WHERE memory_id = :id"), {"id": original["memory_id"]})


@pytest.mark.postgres
def test_s8_actual_concurrent_cas_has_one_winner(env):
    _, _, original = initial(env)
    barrier = Barrier(2)
    lifecycle = env[0].state.worker.memory_lifecycle
    def writer(number):
        try:
            with env[2].transaction() as db:
                item = db.get(MemoryItem, original["memory_id"])
                event = event_id(db)
                barrier.wait(timeout=10)
                lifecycle.revise(db, Actor("S1"), item, 1, "REFINE", event, "concurrent writer",
                    {"scope": {"topics": ["K01"], "conditions": str(number)}})
            return "committed"
        except (DomainError, StaleDataError):
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(writer, (1, 2)))
    assert sorted(outcomes) == ["committed", "conflict"]
    assert items(env)[0]["version"] == 2


@pytest.mark.parametrize("event", ["revision", "quarantine"])
def test_s8_real_grading_revision_and_quarantine_block_dependent_memory(env, event):
    _, _, original = initial(env)
    lifecycle = env[0].state.worker.memory_lifecycle
    response = env[1].post("/api/attempts", json={"exercise_id": "Q01", "assignment_id": None,
        "student_answer": "R", "idempotency_key": "source-grade"})
    assert response.status_code == 200
    grading = response.json()["grading"]
    assert grading["status"] == "graded" and grading["correctness"] == "incorrect"
    parent = original["memory_id"]
    with env[2].transaction() as db:
        lifecycle.link(db, Actor("S1"), db.get(MemoryItem, parent), "grading", grading["grading_id"], grading["version"])
    child = derived_child(env, parent)
    with env[2].transaction() as db:
        assert lifecycle.read_current(db, Actor("S1"), child)
    if event == "revision":
        response = env[1].post("/api/attempts/"+response.json()["attempt"]["attempt_id"]+"/revise",
            json={"reason": "复核有效批改版本", "expected_grading_version": 1})
        assert response.status_code == 200
    else:
        with env[2].transaction() as db:
            exercise = get_entity(db, "exercise", "Q01", public=True)
            put_entity(db, "exercise", "Q01", {**exercise, "verification_status": "quarantined"})
            emit(db, env[3], Actor(None, role="system"), "exercise_quarantined", {"exercise_id": "Q01"})
    with env[2].transaction() as db:
        for identity in (parent, child):
            with pytest.raises(DomainError):
                lifecycle.read_current(db, Actor("S1"), identity)
    assert all(r["status"] == "success" for r in drain(env))
    with env[2].transaction() as db:
        assert all(db.get(MemoryItem, mid).status == "invalidated" for mid in (parent, child))
    with pytest.raises(IntegrityError):
        with env[2].transaction() as db:
            db.execute(text("UPDATE memory_dependencies SET grading_version = NULL WHERE memory_id = :id AND source_type = 'grading'"), {"id": parent})


@pytest.mark.parametrize("changes", [
    {"student_id": "S2"}, {"version": 4}, {"epistemic_type": "hypothesis"},
    {"scope": {"topics": [""]}}, {"scope": {"topics": ["k"]*25}},
    {"scope": {"conditions": 1}}, {"scope": {"unknown": "value"}},
    {"content": " "}, {"content": "x"*2001},
])
def test_rejected_revision_is_atomic(env, changes):
    _, _, original = initial(env)
    with pytest.raises(DomainError), env[2].transaction() as db:
        item = db.get(MemoryItem, original["memory_id"])
        env[0].state.worker.memory_lifecycle.revise(db, Actor("S1"), item, 1, "REFINE", event_id(db), "invalid", changes)
    assert items(env)[0] == original


@pytest.mark.parametrize("action", ["delete", "correct"])
def test_owner_retires_unlayered_history(env, action):
    _, _, original = initial(env)
    child = derived_child(env, original["memory_id"])
    path = "/api/memories/"+child
    params = dict(expected_version=1, idempotency_key=action)
    assert env[1].get(path).json()["memory"]["usable_now"]
    if action == "delete":
        assert env[1].delete(path, params=params).status_code == 200
    else:
        result = env[1].post(path+"/corrections", json=dict(params, content="更正之前的学习经历"))
        assert result.status_code == 200
        assert env[1].get("/api/memories/"+result.json()["replacement_id"]).json()["memory"]["layer"] == "L3"
    assert not env[1].get(path).json()["memory"]["usable_now"]


def test_s8_typed_evidence_rejects_cross_student_sources(env):
    _, _, original = initial(env)
    env[1].headers["Authorization"] = "Bearer bob-token"
    response = env[1].post("/api/attempts", json={"exercise_id": "Q01", "assignment_id": None,
        "student_answer": "R", "idempotency_key": "bob-source"})
    assert response.status_code == 200
    grading = response.json()["grading"]
    with env[2].transaction() as db:
        item = db.get(MemoryItem, original["memory_id"])
        with pytest.raises(DomainError):
            env[0].state.worker.memory_lifecycle.link(db, Actor("S1"), item, "grading", grading["grading_id"], grading["version"])


@pytest.mark.postgres
def test_s8_native_memory_index_uses_current_version_and_student_filter(env):
    _, _, original = initial(env)
    from education.infrastructure.retrieval import content_hash
    from education.memory.retrieval import MemoryRetrieval, memory_document as document
    settings = env[0].state.runtime.settings
    settings.embedding_provider, settings.embedding_dimension = "unit-test-vector", 3
    class UnitVector:
        signature = ("unit-test-vector", "s8-v1")
        def __init__(self): self.settings = settings
        def encode(self, texts):
            return [[1., float(len(t) % 7 + 1), float(t.count("定义域") + 1)] for t in texts]
    vector = UnitVector()
    env[0].state.services.embedding = vector
    lifecycle = env[0].state.worker.memory_lifecycle
    with env[2].transaction() as db:
        enqueue(db, env[3], "index_memory", {"memory_id": original["memory_id"], "student_id": "S1", "version": 1}, "unit-index-v1")
    drain(env)
    with env[2].transaction() as db:
        row = db.get(EmbeddingRow, ("memory", original["memory_id"], *vector.signature))
        assert row.source_version == 1
        item = db.get(MemoryItem, original["memory_id"])
        lifecycle.revise(db, Actor("S1"), item, 1, "REFINE", event_id(db), "新条件需要重建索引",
            {"scope": {"topics": ["K01"], "conditions": "当前版本的新适用条件"}})
        enqueue(db, env[3], "index_memory", {"memory_id": item.memory_id, "student_id": "S1", "version": 1}, "stale-index-replay")
    with env[2].transaction() as db:
        item = db.get(MemoryItem, original["memory_id"])
        reader = MemoryRetrieval(lifecycle, vector)
        recalled, trace = reader.retrieve(db, "S1", "定义域")
        assert trace["mode"] == "weighted_rrf" and recalled[0].version == 2
        row = db.get(EmbeddingRow, ("memory", item.memory_id, *vector.signature))
        db.refresh(row)
        assert row.source_version == 2 and row.content_hash == content_hash(document(item))
        empty, _ = reader.retrieve(db, "S2", "定义域")
        assert empty == []
    drain(env)
    with env[2].transaction() as db:
        assert db.get(EmbeddingRow, ("memory", original["memory_id"], *vector.signature)).source_version == 2
