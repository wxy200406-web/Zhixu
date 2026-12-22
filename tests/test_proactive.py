import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import pytest
from sqlalchemy import select

from education.business.common import enqueue
from education.core.types import Actor
from education.infrastructure.database import DeliveryRow, EventRow, GradingRow, JobRow, list_entities
from education.infrastructure.llm import ModelReply
from test_business import submit


def enable(env, **preferences):
    app, client, _, _ = env
    app.state.worker.proactive.settings.proactive_enabled = True
    current = client.get("/api/proactive/settings").json()
    response = client.put("/api/proactive/settings", json={
        "expected_version": current["version"], "task_reminders": False, **preferences})
    assert response.status_code == 200, response.text
    return response.json()


def drain(env, count=100):
    return asyncio.run(env[0].state.worker.drain(count))


def task(env, day, key="task", kind="reading"):
    response = env[1].post("/api/tasks", json={"idempotency_key": key, "daily_minutes_override": 40,
        "tasks": [{"task_id": None, "plan_id": None, "date": day, "type": kind, "title": "复习",
            "minutes": 15, "knowledge_ids": ["K01"]}]})
    assert response.status_code == 200, response.text
    return response.json()["tasks"][0]


def records(env, kind):
    with env[2].transaction() as db:
        return list_entities(db, kind, "S1")


def inbox(env, token="alice-token"):
    return env[1].get("/api/proactive/notifications", headers={"Authorization": f"Bearer {token}"}).json()["notifications"]


def at(env, value):
    env[3].current = datetime.fromisoformat(value)


class Tutor:
    def __init__(self, reject=False):
        self.calls = 0
        self.reject = reject

    async def complete(self, messages, tools, max_tokens):
        self.calls += 1
        sources = json.loads(messages[-1]["content"])
        ids = ["invented", sources[0]["id"]] if self.reject else [source["id"] for source in sources]
        return ModelReply({"role": "assistant", "content": json.dumps({
            "description": "两次提问都涉及函数输入的允许范围", "message_ids": ids}, ensure_ascii=False)},
            620, 70, "test-proactive")


def test_s10_due_check_uses_student_time_and_delivers_one_owned_notification(env):
    enable(env, task_reminders=True)
    first = task(env, "2026-12-13")
    second = task(env, "2026-12-13", "second")
    drain(env)
    at(env, "2026-12-13T17:59:00+08:00")
    assert drain(env) == []
    assert not inbox(env)
    at(env, "2026-12-13T18:00:00+08:00")
    outcomes = drain(env)
    assert outcomes and all(outcome["status"] == "success" for outcome in outcomes)
    notices = inbox(env)
    assert len(notices) == 1 and notices[0]["task_id"] in {first["task_id"], second["task_id"]}
    assert inbox(env, "bob-token") == []
    assert {action["reason"] for action in records(env, "proactive_action")} == {"delivered", "cooldown"}
    assert {need["scope"]["task_id"] for need in records(env, "candidate_need")} == {first["task_id"], second["task_id"]}
    assert drain(env) == [] and inbox(env) == notices


@pytest.mark.parametrize("change", ["completed", "revoked", "expired", "quiet"])
def test_s10_send_rechecks_completion_consent_expiration_and_quiet_time(env, change):
    quiet = {"quiet_start_minute": 1020, "quiet_end_minute": 360} if change == "quiet" else {}
    enable(env, task_reminders=True, **quiet)
    saved = task(env, "2026-12-13")
    drain(env)
    at(env, "2026-12-13T18:00:00+08:00")
    assert len(drain(env, 1)) == 1
    if change == "completed":
        response = env[1].post(f"/api/tasks/{saved['task_id']}/confirm",
            json={"expected_version": 1, "confirmation": "阅读结束"})
        assert response.status_code == 200, response.text
    elif change == "revoked":
        enable(env)
    elif change == "expired":
        at(env, "2026-12-14T09:00:00+08:00")
    assert all(outcome["status"] == "success" for outcome in drain(env))
    assert inbox(env) == []
    reasons = {"completed": "task_changed", "revoked": "consent_changed", "expired": "window_ended", "quiet": "quiet_hours"}
    assert [action["reason"] for action in records(env, "proactive_action")] == [reasons[change]]


def test_s10_idle_and_restart_only_check_current_window(env):
    enable(env, task_reminders=True, monitor_learning=True, open_analysis=True)
    task(env, "2026-12-13")
    drain(env)
    env[0].state.worker.llm = model = Tutor()
    at(env, "2026-12-15T09:00:00+08:00")
    drain(env)
    assert records(env, "candidate_need") == [] and not inbox(env) and model.calls == 0
    task(env, "2026-12-15", "today")
    drain(env)
    at(env, "2026-12-15T18:00:00+08:00")
    drain(env)
    assert len(inbox(env)) == 1 and model.calls == 0


def test_s10_grading_events_aggregate_current_independent_evidence(env):
    consent = enable(env, monitor_learning=True)
    for number in range(4):
        response = submit(env[1], answer="R", key=f"grade-{number}")
        assert response.status_code == 200 and response.json()["grading"]["correctness"] == "incorrect"
    duplicate = submit(env[1], answer="R", key="grade-3")
    assert duplicate.status_code == 200
    drain(env)
    needs = records(env, "candidate_need")
    assert len(needs) == 1 and needs[0]["need_type"] == "repeated_error"
    refs = needs[0]["evidence_refs"]
    assert len({ref["attempt_id"] for ref in refs}) == 4
    with env[2].transaction() as db:
        event = db.get(EventRow, needs[0]["source_event_id"])
        assert event.data["event_type"] == "answer_graded" and db.get(DeliveryRow, (event.event_id, "proactive"))
        assert all(db.get(GradingRow, ref["id"]).version == ref["version"] for ref in refs)
        original = db.scalar(select(JobRow).where(JobRow.idempotency_key == f"proactive-event:{event.event_id}:{consent['version']}"))
        enqueue(db, env[3], "proactive_event", original.payload, "test-replay")
    drain(env)
    assert records(env, "candidate_need") == needs and not inbox(env)


def test_s10_event_replay_after_new_settings_preserves_one_delivery(env):
    enable(env, monitor_learning=True)
    assert submit(env[1], answer="R").status_code == 200
    drain(env)
    enable(env, monitor_learning=True, quiet_start_minute=1260)
    with env[2].transaction() as db:
        event = db.scalar(select(EventRow).where(EventRow.data["event_type"].as_string() == "answer_graded"))
        enqueue(db, env[3], "dispatch_event", {"event_id": event.event_id}, "test-dispatch-replay")
    assert all(outcome["status"] == "success" for outcome in drain(env))
    with env[2].transaction() as db:
        deliveries = list(db.scalars(select(DeliveryRow).where(DeliveryRow.event_id == event.event_id,
            DeliveryRow.subscriber == "proactive")))
        assert len(deliveries) == 1


@pytest.mark.parametrize("forged", [False, True])
def test_s10_open_analysis_is_bounded_and_requires_owned_sources(env, forged):
    enable(env, open_analysis=True)
    worker = env[0].state.worker
    worker.llm = model = Tutor(reject=forged)
    actor = Actor("S1", "SES1")
    for index, content in enumerate(("定义域为什么要排除分母为零的输入？", "为什么根号下的负数不属于定义域？")):
        run = env[0].state.runtime.create_run(actor, content, str(index))
        env[0].state.runtime.cancel(actor, run["run_id"])
    at(env, "2026-12-13T18:00:00+08:00")
    drain(env)
    assert model.calls == 1 and not inbox(env)
    needs = records(env, "candidate_need")
    assert len(needs) == int(not forged)
    if needs:
        assert needs[0]["need_type"] == "cognitive_difficulty" and len(needs[0]["evidence_refs"]) == 2
    assert drain(env) == [] and model.calls == 1


@pytest.mark.postgres
def test_s10_parallel_workers_replay_one_effect(env, monkeypatch):
    enable(env, task_reminders=True)
    task(env, "2026-12-13")
    drain(env)
    at(env, "2026-12-13T18:00:00+08:00")
    drain(env, 1)
    action = records(env, "proactive_action")[0]
    with env[2].transaction() as db:
        enqueue(db, env[3], "proactive_reminder", {"student_id": "S1", "action_id": action["action_id"]}, "test-reminder-replay")
    outcomes = run_parallel(env, monkeypatch)
    assert all(outcome["status"] == "success" for outcome in outcomes)
    assert len(inbox(env)) == 1
    assert len(drain(env)) == 1


@pytest.mark.postgres
def test_s10_parallel_grading_events_merge_one_need(env, monkeypatch):
    consent = enable(env, monitor_learning=True)
    worker = env[0].state.worker
    worker.proactive.settings.proactive_enabled = False
    for number in range(4):
        assert submit(env[1], answer="R", key=f"competing-{number}").status_code == 200
    drain(env)
    worker.proactive.settings.proactive_enabled = True
    with env[2].transaction() as db:
        gr = list(db.scalars(select(EventRow).where(EventRow.student_id == "S1",
            EventRow.data["event_type"].as_string() == "answer_graded").order_by(EventRow.event_id)))[:2]
        for event in gr:
            enqueue(db, env[3], "proactive_event", {"student_id": "S1", "event_id": event.event_id,
                "version": consent["version"]}, "test-original-assessment:" + event.event_id)
    outcomes = run_parallel(env, monkeypatch)
    assert all(outcome["status"] == "success" for outcome in outcomes)
    needs = records(env, "candidate_need")
    assert len(needs) == 1 and needs[0]["version"] == 1 and len(needs[0]["evidence_refs"]) == 4
    with env[2].transaction() as db:
        assert all(db.get(DeliveryRow, (event.event_id, "proactive")) for event in gr)


def run_parallel(env, monkeypatch):
    worker = env[0].state.worker
    original_claim, claimed = worker.claim, Barrier(2)

    def claim_together():
        job = original_claim()
        assert job
        claimed.wait(timeout=10)
        return job

    with monkeypatch.context() as context, ThreadPoolExecutor(2) as pool:
        context.setattr(worker, "claim", claim_together)
        return list(pool.map(lambda _: asyncio.run(worker.run_one()), range(2)))
