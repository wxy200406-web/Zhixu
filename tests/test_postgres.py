import asyncio
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError

from education.business.common import emit, enqueue
from education.core.types import Actor, DomainError, VirtualClock
from education.infrastructure.database import Database, DeliveryRow, EmbeddingRow, GradingRow, JobRow
from education.infrastructure.worker import Worker

pytestmark = pytest.mark.postgres


class FixtureEmbedding:
    """Independent fixed vectors at the external embedding boundary, tests only."""
    def __init__(self, settings):
        self.settings = replace(settings, embedding_provider="api", embedding_model="fixture-vectors", embedding_dimension=3)
        self.calls = []

    @property
    def signature(self):
        return "fixture-vectors", "v1"

    def encode(self, texts):
        self.calls.append(len(texts))
        return [[1., 0., 0.] if "定义域" in t else [0., 1., 0.] for t in texts]


def test_semantic_search_executes_pgvector_and_reuses_matching_index(env):
    app, client, database, _ = env
    embedding = FixtureEmbedding(app.state.services.embedding.settings)
    app.state.services.embedding = embedding
    statements = []

    def observe(connection, cursor, statement, parameters, context, many):
        if "<=>" in statement:
            statements.append(statement)

    event.listen(database.engine, "before_cursor_execute", observe)
    try:
        first = client.get("/api/exercises", params={"query": "定义域", "retrieval_mode": "semantic"})
        assert first.status_code == 200, first.text
        assert max(r["rank_score"] for r in first.json()["results"]) > .99
        count = len(embedding.calls)
        second = client.get("/api/exercises", params={"query": "定义域", "retrieval_mode": "hybrid", "knowledge_id": "K01"})
        assert second.status_code == 200
        assert all("K01" in r["knowledge_ids"] for r in second.json()["results"])
        assert embedding.calls[count:] == [1], "matching indexed documents should not be re-embedded"
        assert len(statements) == 2, "both semantic and hybrid must execute native pgvector distance"
    finally:
        event.remove(database.engine, "before_cursor_execute", observe)


def test_native_mistake_search_indexes_only_authorized_student_documents(env):
    app, client, database, _ = env
    payload = {"exercise_id": "Q03", "student_answer": "[1,+∞)", "assignment_id": None, "idempotency_key": "mistake-index"}
    alice = client.post("/api/attempts", json=payload).json()["mistake_id"]
    bob = client.post("/api/attempts", json=payload, headers={"Authorization": "Bearer bob-token"}).json()["mistake_id"]
    app.state.services.embedding = FixtureEmbedding(app.state.services.embedding.settings)
    first = client.get("/api/mistakes", params={"query": "定义域", "retrieval_mode": "semantic"})
    assert first.status_code == 200 and [m["mistake_id"] for m in first.json()["results"]] == [alice]
    second = client.get("/api/mistakes", params={"query": "定义域", "retrieval_mode": "hybrid"}, headers={"Authorization": "Bearer bob-token"})
    assert second.status_code == 200 and [m["mistake_id"] for m in second.json()["results"]] == [bob]
    with database.transaction() as db:
        indexed = list(db.scalars(select(EmbeddingRow).where(EmbeddingRow.entity_type == "mistake")))
        assert {(r.entity_id, r.student_id) for r in indexed} == {(alice, "S1"), (bob, "S2")}


def test_worker_cannot_commit_effects_after_lease_expiry(env):
    app, _, database, clock = env
    with database.transaction() as db:
        emit(db, clock, Actor("S1"), "lease_probe", {})

    class ExpiringWorker(Worker):
        def dispatch(self, db, job):
            super().dispatch(db, job)
            self.clock.current += timedelta(seconds=151)

    worker = ExpiringWorker(database, clock, app.state.services, app.state.worker.llm)
    result = asyncio.run(worker.run_one())
    assert result["status"] == "pending"
    with database.transaction() as db:
        assert not list(db.scalars(select(DeliveryRow)))


def test_same_submission_is_idempotent_under_real_concurrency(env):
    _, client, database, _ = env
    barrier = Barrier(8)
    payload = {"exercise_id": "Q03", "student_answer": "[1,+∞)", "assignment_id": None, "idempotency_key": "concurrent-submit"}

    def submit(_):
        barrier.wait(timeout=10)
        response = client.post("/api/attempts", json=payload)
        assert response.status_code == 200, response.text
        return response.json()["attempt"]["attempt_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(submit, range(8)))
    assert len(set(attempts)) == 1
    assert client.get("/api/mistakes/statistics").json()["total"] == 1
    with database.transaction() as db:
        assert db.scalar(text("SELECT count(*) FROM attempts")) == 1
        assert db.scalar(text("SELECT count(*) FROM gradings")) == 1
        events = db.execute(text("SELECT data FROM business_events")).scalars().all()
        assert sum(e["event_type"] == "answer_submitted" for e in events) == 1
        assert sum(e["event_type"] == "answer_graded" for e in events) == 1


def test_concurrent_assignment_edits_reject_stale_version(env):
    _, client, _, _ = env
    assignment = client.post("/api/assignments", json={"exercise_ids": ["Q03"], "title": "版本竞争",
        "purpose": "generic", "idempotency_key": "version-race"}).json()["assignment"]
    barrier = Barrier(2)

    def edit(exercise_id):
        barrier.wait(timeout=10)
        return client.patch("/api/assignments/" + assignment["assignment_id"], json={
            "reason": "追加题目", "expected_version": assignment["version"], "purpose": "generic",
            "add_exercise_ids": [exercise_id]}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(edit, ["Q01", "Q04"])) == [200, 409]
    saved = client.get("/api/assignments").json()["assignments"][0]
    assert saved["version"] == 2 and len(saved["exercise_ids"]) == 2


def test_fault_after_submission_rolls_back_grading_mistake_progress_and_outbox(env):
    app, client, database, _ = env
    fired = []

    def fail_outbox(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO business_events"):
            fired.append(True)
            raise RuntimeError("injected outbox failure")

    event.listen(database.engine, "before_cursor_execute", fail_outbox)
    try:
        with pytest.raises(RuntimeError, match="injected outbox failure"):
            with database.transaction() as db:
                app.state.services.submit_answer(db, Actor("S1"), "Q03", "[1,+∞)", None, "rollback-probe")
    finally:
        event.remove(database.engine, "before_cursor_execute", fail_outbox)
    assert fired
    assert client.get("/api/mistakes/statistics").json()["total"] == 0
    with database.transaction() as db:
        for table in ("attempts", "gradings", "idempotency", "business_events", "background_tasks"):
            assert db.scalar(text(f"SELECT count(*) FROM {table}")) == 0


def test_workers_skip_locked_rows_without_duplicate_claims(env):
    app, _, database, clock = env
    with database.transaction() as db:
        task_ids = [enqueue(db, clock, "dispatch_event", {"event_id": "probe"}, "claim:" + str(i)) for i in range(16)]
    with database.transaction() as holder:
        holder.scalar(select(JobRow).where(JobRow.task_id == task_ids[0]).with_for_update())
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: app.state.worker.claim(), range(15)))
        assert all(claim is not None for claim in claims)
        assert len({claim[0] for claim in claims}) == 15
        assert task_ids[0] not in {claim[0] for claim in claims}
    assert app.state.worker.claim()[0] == task_ids[0]


def test_concurrent_enqueue_reuses_one_job_and_rejects_different_payload(env):
    _, _, database, clock = env
    barrier = Barrier(8)

    def schedule(_):
        barrier.wait(timeout=10)
        with database.transaction() as db:
            return enqueue(db, clock, "index_exercise", {"exercise_id": "Q01"}, "same-index")

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(schedule, range(8)))
    assert len(set(ids)) == 1
    with pytest.raises(DomainError) as error:
        with database.transaction() as db:
            enqueue(db, clock, "index_exercise", {"exercise_id": "Q02"}, "same-index")
    assert error.value.code == "duplicate_conflict"


def test_catalog_and_student_bootstrap_are_safe_under_concurrency(isolated_db):
    from education.bootstrap import seed_catalog, seed_student
    _, database = isolated_db
    clock = VirtualClock("2026-12-13T09:00:00+08:00")
    barrier = Barrier(4)

    def bootstrap(_):
        barrier.wait(timeout=10)
        with database.transaction() as db:
            seed_catalog(db, clock)
            seed_student(db, clock, "S1")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(bootstrap, range(4)))
    with database.transaction() as db:
        assert db.scalar(text("SELECT count(*) FROM entities WHERE kind='exercise'")) == 18
        assert db.scalar(text("SELECT count(*) FROM entities WHERE kind='student_state'")) == 1


def test_database_rejects_grading_owned_by_another_student(env):
    _, client, database, _ = env
    attempt = client.post("/api/attempts", json={"exercise_id": "Q03", "student_answer": "[1,+∞)",
        "assignment_id": None, "idempotency_key": "grading-owner"}).json()["attempt"]
    with pytest.raises(IntegrityError):
        with database.transaction() as db:
            db.add(GradingRow(grading_id="forged-grade", attempt_id=attempt["attempt_id"], student_id="S2", version=2, data={}))
            db.flush()


def test_paid_budget_reservation_is_atomic_in_postgresql(isolated_db):
    import httpx
    from education.config import Settings
    from education.infrastructure.llm import OpenAICompatibleClient
    url, _ = isolated_db
    settings = Settings(database_url=url, llm_api_key="test-secret", llm_model="test-model",
        total_token_limit=2000, total_call_limit=10, budget_account="parallel-postgres")
    barrier = Barrier(4)

    def timeout(request):
        raise httpx.ReadTimeout("unknown provider usage", request=request)

    def reserve(_):
        barrier.wait(timeout=10)
        try:
            asyncio.run(OpenAICompatibleClient(settings, transport=httpx.MockTransport(timeout)).complete(
                [{"role": "user", "content": "hello"}], [], 3000))
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(reserve, range(4)))
    assert outcomes.count("dependency_failed") == 1 and outcomes.count("budget_exhausted") == 3


def _stage_then_wait(url, now, pipe):
    from threading import Event

    database = Database(url)

    class CrashWorker(Worker):
        def dispatch(self, db, job):
            super().dispatch(db, job)
            db.flush()
            pipe.send("effects_staged")
            Event().wait(30)

    asyncio.run(CrashWorker(database, VirtualClock(now), None, None).run_one())


def test_killed_worker_rolls_back_and_new_process_recovers_after_expiry(env):
    app, _, database, clock = env
    with database.transaction() as db:
        emit(db, clock, Actor("S1"), "crash_probe", {})
    context = multiprocessing.get_context("spawn")
    receiving, sending = context.Pipe(duplex=False)
    process = context.Process(target=_stage_then_wait, args=(
        database.engine.url.render_as_string(hide_password=False), clock.now().isoformat(), sending))
    process.start()
    try:
        assert receiving.poll(15), "child never reached a real staged database write"
        assert receiving.recv() == "effects_staged"
    finally:
        process.terminate()
        process.join(timeout=10)
        receiving.close()
        sending.close()
    assert process.exitcode != 0
    with database.transaction() as db:
        assert not list(db.scalars(select(DeliveryRow))), "uncommitted delivery survived process termination"
    assert app.state.worker.claim() is None
    clock.current += timedelta(seconds=151)
    result = asyncio.run(app.state.worker.run_one())
    assert result["status"] == "success"
    assert asyncio.run(app.state.worker.run_one()) is None
    with database.transaction() as db:
        assert len(list(db.scalars(select(DeliveryRow)))) == 1
        assert db.scalar(select(JobRow)).retry_count == 1
