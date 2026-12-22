import asyncio
import json
from copy import deepcopy
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from education.business.common import enqueue
from education.business.math_verify import equivalence, verify_math
from education.core.contracts import entity_schema, validate
from education.core.types import Actor, DomainError
from education.infrastructure.database import (AttemptRow, Entity, EventRow, GradingRow,
    JobRow, get_entity, list_entities, put_entity)


def submit(client, ex="Q03", answer="[1,+∞)", key="req", assignment=None):
    return client.post("/api/attempts", json={"exercise_id": ex, "student_answer": answer,
        "assignment_id": assignment, "idempotency_key": key})


def test_catalog_and_seed_idempotency(env):
    from education.bootstrap import seed_catalog
    app, client, database, clock = env
    with database.transaction() as db:
        seed_catalog(db, clock)
        assert len(list_entities(db, "knowledge", public=True)) == 6
        assert len(list_entities(db, "exercise", public=True)) == 18
    response = client.get("/api/exercises?knowledge_id=K01").json()
    with database.transaction() as db:
        expected = {q["exercise_id"] for q in list_entities(db, "exercise", public=True) if "K01" in q["knowledge_ids"]}
    assert {q["exercise_id"] for q in response["results"]} == expected
    assert all("answer" not in x for x in response["results"])


@pytest.mark.parametrize("a,b,expected", [
    ("x≤4 且 x≠1", "(-∞,1)∪(1,4]", "correct"),
    ("x≠2", "R\\{2}", "correct"), ("2/4", "0.5", "correct"),
    ("[1,+∞)", "(1,+∞)", "incorrect"),
    ("(0,2)∪[2,3]", "(0,3]", "correct"),
    ("不知道", "7", "unknown"),
    ("__import__('os').system('whoami')", "1", "unknown"),
    ("9**9999999", "1", "unknown"),
])
def test_safe_math(a, b, expected):
    assert equivalence(a, b)[0] == expected


def test_identity_and_no_answer_leak(env):
    app, client, database, clock = env
    assert client.get("/api/me", headers={"Authorization": "Bearer invalid"}).status_code == 401
    ex = client.get("/api/exercises/Q03").json()["results"][0]
    assert "answer" not in ex and "solution" not in ex
    response = client.post("/api/attempts", json={"exercise_id": "Q03", "student_answer": "R",
        "assignment_id": None, "idempotency_key": "test", "student_id": "S2"})
    assert response.status_code == 422
    attempt_id = submit(client).json()["attempt"]["attempt_id"]
    assert client.get("/api/attempts/" + attempt_id, headers={"Authorization": "Bearer bob-token"}).status_code == 404


def test_submission_transaction_idempotency_and_mastery(env):
    app, client, database, clock = env
    before = client.get("/api/me").json()
    first, second = submit(client), submit(client)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["attempt"]["correctness"] == "incorrect"
    assert client.get("/api/mistakes/statistics").json()["total"] == 1
    assert submit(client, answer="(1,+∞)").status_code == 409
    assert client.get("/api/me").json() == before
    with database.transaction() as db:
        events = [r.data for r in db.scalars(select(EventRow))]
        assert sum(e["event_type"] == "answer_submitted" for e in events) == 1
        assert sum(e["event_type"] == "answer_graded" for e in events) == 1
        assert len(list(db.scalars(select(AttemptRow)))) == len(list(db.scalars(select(GradingRow)))) == 1


def test_raw_answer_immutable_even_direct_sql(env):
    app, client, database, clock = env
    attempt_id = submit(client).json()["attempt"]["attempt_id"]
    with pytest.raises(DBAPIError):
        with database.transaction() as db:
            db.execute(text("UPDATE attempts SET student_answer='forged' WHERE attempt_id=:id"), {"id": attempt_id})
    assert client.get("/api/attempts/"+attempt_id).json()["attempt"]["student_answer"] == "[1,+∞)"


def test_equivalent_answer_and_uncertain_answer(env):
    _, client, _, _ = env
    response = submit(client, ex="Q04", answer="x≤4 且 x≠1")
    assert response.status_code == 200, response.text
    assert response.json()["attempt"]["correctness"] == "correct"
    assert client.get("/api/mistakes/statistics").json()["total"] == 0
    unknown = submit(client, ex="Q04", answer="不知道怎么做", key="unknown").json()
    assert unknown["grading"]["status"] == "needs_review" and unknown["mistake_id"] is None


def test_assignment_version_and_answered_protection(env):
    app, client, database, clock = env
    req = {"exercise_ids": ["Q03", "Q04"], "title": "定义域练习", "purpose": "generic", "idempotency_key": "assign"}
    a = client.post("/api/assignments", json=req).json()["assignment"]
    assert client.post("/api/assignments", json=req).json()["assignment"] == a
    submit(client, assignment=a["assignment_id"])
    current = client.get("/api/assignments").json()["assignments"][0]
    url = "/api/assignments/"+a["assignment_id"]
    patch = {"reason": "换题", "expected_version": current["version"], "purpose": "generic", "remove_exercise_ids": ["Q03"]}
    assert client.patch(url, json=patch).status_code == 422
    patch.update(remove_exercise_ids=["Q04"], add_exercise_ids=["Q01"])
    changed = client.patch(url, json=patch)
    assert changed.status_code == 200, changed.text
    assert changed.json()["assignment"]["exercise_ids"] == ["Q03", "Q01"]
    assert client.patch(url, json=patch).status_code == 409


def test_batch_rejection_rolls_back(env):
    _, client, database, _ = env
    response = client.post("/api/assignments", json={"exercise_ids": ["Q03", "missing"], "title": "test", "purpose": "generic", "idempotency_key": "bad"})
    assert response.status_code == 404
    with database.transaction() as db:
        assert not list_entities(db, "assignment", "S1")
        assert not list(db.scalars(select(EventRow)))


def test_revision_preserves_history_and_corrects_mistake(env):
    app, client, database, clock = env
    response = submit(client, ex="Q04", answer="x≤4 且 x≠1").json()
    attempt_id = response["attempt"]["attempt_id"]
    # Simulate a legacy misgrading fixture; raw submission stays untouched.
    with database.transaction() as db:
        row = db.get(GradingRow, response["grading"]["grading_id"])
        row.data = deepcopy(row.data) | {"correctness": "incorrect"}
        put_entity(db, "mistake", "mistake_"+attempt_id, {"mistake_id": "mistake_"+attempt_id, "student_id": "S1",
            "attempt_id": attempt_id, "exercise_id": "Q04", "knowledge_ids": ["K01"], "error_pattern": "旧误判",
            "status": "active", "annotation": None, "version": 1, "created_at": clock.now().isoformat()}, "S1")
    revised = client.post(f"/api/attempts/{attempt_id}/revise", json={"reason": "重新核验集合等价", "expected_grading_version": 1})
    assert revised.status_code == 200, revised.text
    assert revised.json()["grading"]["correctness"] == "correct"
    details = client.get("/api/attempts/"+attempt_id).json()
    assert len(details["gradings"]) == 2 and details["gradings"][0]["correctness"] == "incorrect"
    assert client.get("/api/mistakes/statistics").json()["total"] == 0


def test_task_completion_counts_distinct_items(env):
    app, client, database, clock = env
    with database.transaction() as db:
        put_entity(db, "task", "T1", {"task_id": "T1", "student_id": "S1", "plan_id": None, "milestone_id": None,
            "knowledge_ids": ["K01"], "date": "2026-12-13", "type": "exercise", "minutes": 20,
            "status": "pending", "required_count": 2, "version": 1}, "S1")
    a = client.post("/api/assignments", json={"exercise_ids": ["Q03", "Q04"], "title": "练习",
        "purpose": "generic", "learning_task_id": "T1", "idempotency_key": "a"}).json()["assignment"]
    for key in ("one", "two"):
        submit(client, answer="(1,+∞)", assignment=a["assignment_id"], key=key)
    assert client.get("/api/tasks").json()["tasks"][0]["status"] == "pending"
    submit(client, ex="Q04", answer="x≤4且x≠1", assignment=a["assignment_id"], key="three")
    assert client.get("/api/tasks").json()["tasks"][0]["status"] == "completed"
    assert client.get("/api/progress").json()["completed_count"] == 1


def test_personalized_preconditions_and_permissions(env):
    app, client, database, clock = env
    result = client.post("/api/assignments", json={"exercise_ids": ["Q01"], "title": "定向", "purpose": "personalized", "idempotency_key": "p"})
    assert result.status_code == 422
    registry = app.state.registry
    result = asyncio.run(registry.invoke(Actor("S1", "SES1", role="diagnostic"), "assign_exercises",
        {"exercise_ids": ["Q01"], "title": "test", "purpose": "generic", "idempotency_key": "p"}, {"exercise"}))
    assert result["status"] == "failed" and result["error"]["code"] == "forbidden_or_not_found"
    with database.transaction() as db: assert not list_entities(db, "assignment", "S1")


def test_candidate_validation_and_private_delivery(env):
    app, client, database, clock = env
    services, actor = app.state.services, Actor("S1")
    candidate = {"question": "求1/(x-7)的定义域", "answer": "R", "solution": "任意实数都成立",
        "knowledge_ids": ["K01"], "difficulty": "easy", "question_type": "calculation", "tested_skills": ["定义域"], "target_error_patterns": []}
    with pytest.raises(DomainError):
        with database.transaction() as db: services.save_exercise(db, actor, candidate, "bad")
    candidate.update(answer="x≠7", solution="分母不能为0，所以x≠7")
    with database.transaction() as db: value = services.save_exercise(db, actor, candidate, "good")
    assert value["verification_status"] == "validated"
    assert client.get("/api/exercises/"+value["exercise_id"]).status_code == 200
    assert client.get("/api/exercises/"+value["exercise_id"], headers={"Authorization": "Bearer bob-token"}).status_code == 404
    assert value["exercise_id"] not in {x["exercise_id"] for x in client.get("/api/exercises").json()["results"]}


def test_generated_root_denominator_has_independent_strict_domain_and_tags(env):
    app, _, database, _ = env
    candidate = {"question": "求f(x)=1/√(2*x-6)的定义域。", "answer": "(3,+∞)",
        "solution": "根式在分母，所以2*x-6>0，解得x>3。", "knowledge_ids": ["K01"],
        "difficulty": "easy", "question_type": "calculation", "tested_skills": ["定义域"], "target_error_patterns": []}
    with database.transaction() as db:
        result = app.state.services.save_exercise(db, Actor("S1"), candidate, "root-domain")
    assert result["verification_status"] == "validated"
    for invalid in ({"answer": "[3,+∞)"}, {"knowledge_ids": ["K03"]}, {"solution": "根号非负，所以x>=3。"}):
        with pytest.raises(DomainError):
            with database.transaction() as db:
                app.state.services.save_exercise(db, Actor("S1"), candidate | invalid, "bad-root")


def test_same_domain_template_reuses_private_record_without_new_outbox(env):
    app, _, database, _ = env
    candidate = {"question": "求1/(x-123)的定义域", "answer": "x≠123", "solution": "分母不能为0，所以x≠123",
        "knowledge_ids": ["K01"], "difficulty": "easy", "question_type": "calculation", "tested_skills": ["定义域"], "target_error_patterns": []}
    with database.transaction() as db:
        first = app.state.services.save_exercise(db, Actor("S1"), candidate, "first")
        before_events = len(list(db.scalars(select(EventRow))))
    with database.transaction() as db:
        second = app.state.services.save_exercise(db, Actor("S1"), candidate | {"question": "求f(x)=1/(2*x-246)的定义域。",
            "solution": "分母不能为0，所以2*x-246!=0，解得x!=123。"}, "second")
        assert second["exercise_id"] == first["exercise_id"]
        assert len(list(db.scalars(select(EventRow)))) == before_events


def test_worker_claim_concurrency_retry_and_lease(env):
    app, client, database, clock = env
    worker = app.state.worker
    with database.transaction() as db:
        task_id = enqueue(db, clock, "deep_review", {"exercise_id": "missing"}, "lease-test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda _: worker.claim(), range(2)))
    assert sum(c is not None for c in claims) == 1
    clock.current += timedelta(seconds=151)
    result = asyncio.run(worker.run_one())
    assert result["status"] == "pending"
    for _ in range(3):
        clock.current += timedelta(seconds=20)
        asyncio.run(worker.run_one())
    with database.transaction() as db:
        row = db.get(JobRow, task_id)
        assert row.status == "failed" and row.retry_count == row.max_retries


def test_outbox_drain_and_idempotency(env):
    app, client, database, clock = env
    submit(client)
    first = asyncio.run(app.state.worker.drain())
    assert first and all(r["status"] == "success" for r in first)
    assert asyncio.run(app.state.worker.drain()) == []
    with database.transaction() as db:
        assert all(e.dispatched for e in db.scalars(select(EventRow)))


def test_registry_dynamic_loading_and_snapshot_auth(env):
    app, client, database, clock = env
    registry, actor, loaded = app.state.registry, Actor("S1", "SES1"), set()
    assert len(registry.catalog) == 37 and len(registry.definitions(loaded)) == 5
    denied = asyncio.run(registry.invoke(actor, "search_exercises", {}, loaded))
    assert denied["status"] == "failed"
    asyncio.run(registry.invoke(actor, "load_tools", {"modules": ["exercise"]}, loaded))
    assert len(registry.definitions(loaded)) == 13
    result = asyncio.run(registry.invoke(actor, "search_exercises", {}, loaded))
    assert result["status"] == "success", result
    validate(entity_schema("ToolEnvelope"), result)
    denied = asyncio.run(registry.invoke(Actor("S2", "SES2"), "read_tool_result", {"result_id": result["result_id"]}, set()))
    assert denied["status"] == "failed"


def test_missing_model_chat_sse_and_idempotency(env):
    app, client, database, clock = env
    body = {"session_id": "SES1", "content": "为什么分母不能为0？", "idempotency_key": "chat"}
    run = client.post("/api/sessions/SES1/messages", json=body)
    assert run.status_code == 200, run.text
    run_id = run.json()["run_id"]
    assert client.post("/api/sessions/SES1/messages", json=body).json()["run_id"] == run_id
    result = client.get("/api/runs/"+run_id).json()
    assert result["status"] == "failed"
    events = client.get(f"/api/runs/{run_id}/events").text
    assert '"type": "final"' in events and "尚未配置" in events
    assert len(client.get("/api/sessions/SES1/messages").json()["messages"]) == 2


def test_run_events_resume_and_owner_check(env):
    _, client, _, _ = env
    body = dict(session_id="SES1", content="函数", idempotency_key="resume")
    result = client.post("/api/sessions/SES1/messages", json=body).json()
    path = "/api/runs/" + result["run_id"] + "/events"

    def events(response):
        assert response.headers["content-type"].startswith("text/event-stream")
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    full = events(client.get(path))
    assert full[-1]["type"] == "run_finished"
    assert all(e["run_id"] == result["run_id"] for e in full)
    cursor = full[-2]["event_id"]
    assert events(client.get(path, headers={"Last-Event-ID": cursor})) == full[-1:]
    assert events(client.get(path, params={"after": full[-1]["event_id"]},
                             headers={"Last-Event-ID": cursor})) == []
    assert client.get(path, headers={"Last-Event-ID": "invalid"}).status_code == 422
    client.headers["Authorization"] = "Bearer bob-token"
    assert client.get(path).status_code == 404
    assert client.post("/api/runs/" + result["run_id"] + "/cancel").status_code == 404


def test_replaceable_ranking_sees_only_eligible_exercises(monkeypatch):
    from unittest.mock import Mock
    from education.startup import build_components
    from education.config import Settings

    rows = [dict(verification_status="approved", index_status="ready", exercise_id=name,
                 knowledge_ids=["K01"], difficulty="easy", question_type="choice",
                 source_type=source, question="test")
            for name, source in (("a", "generated"), ("b", "human"), ("c", "human"))]
    rows[2]["index_status"] = "pending"
    monkeypatch.setattr("education.business.services.list_entities", lambda *args, **kwargs: rows)
    ranking = Mock()
    ranking.exercises.return_value = ([0, 1], [0.9, 0.4])
    monkeypatch.setattr("education.business.services.catalog_ranking", ranking)
    services = build_components(Settings(), database=object(), llm=object()).services
    monkeypatch.setattr(services, "attempt_history", lambda *args: [])
    result = services.search_exercises(None, None, "query")
    ranking.exercises.assert_called_once_with(None, "query", rows[:2], "keyword", services.embedding)
    assert [(r["exercise_id"], r["rank_score"]) for r in result["results"]] == [("b", 0.4), ("a", 0.9)]
