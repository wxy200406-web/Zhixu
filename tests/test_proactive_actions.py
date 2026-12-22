import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select
from education.business.common import emit, enqueue
from education.core.types import Actor
from education.infrastructure.database import JobRow, get_entity, put_entity
from education.infrastructure.llm import ModelReply
from test_business import submit
from test_proactive import at, drain, enable, records, task


def opt_in(env, **flags):
    response = env[1].patch("/api/preferences", json={"expected_state_version": 1, "daily_available_minutes": 30})
    assert response.status_code == 200, response.text
    return enable(env, action_suggestions=True, monitor_learning=True, **flags)


def candidate(env, count=3):
    for number in range(count):
        response = submit(env[1], answer="R", key=f"s11-observation-{number}")
        assert response.status_code == 200 and response.json()["grading"]["correctness"] == "incorrect"
    return drain(env)


def actions(env):
    response = env[1].get("/api/proactive/actions")
    assert response.status_code == 200
    return response.json()["actions"]


def approve(env, action, **changes):
    return env[1].post(f"/api/proactive/actions/{action['action_id']}/approve",
        json={"expected_version": action["version"], "payload_hash": action["payload_hash"], **changes})


def present(env):
    opt_in(env)
    candidate(env)
    action, = actions(env)
    assert action["state"] == "awaiting_approval", action
    return action


def test_s11_insufficient_evidence_and_explicit_rejection_keep_silent(env):
    opt_in(env)
    candidate(env, 2)
    assert actions(env) == []
    assert submit(env[1], answer="R", key="third").status_code == 200
    drain(env)
    action, = actions(env)
    response = env[1].post(f"/api/proactive/actions/{action['action_id']}/reject",
        json={"expected_version": action["version"]})
    assert response.json()["state"] == "cancelled"
    assert submit(env[1], answer="R", key="fourth").status_code == 200
    drain(env)
    assert [action["reason"] for action in actions(env)] == ["student_reject"]
    assert records(env, "assignment") == []


def test_s11_explicit_approval_binds_payload_and_execution_leaves_real_evidence(env):
    action = present(env)
    assert action["payload"]["exercise_id"] != "Q03" and action["payload"]["knowledge_ids"] == ["K01"]
    url = f"/api/proactive/actions/{action['action_id']}"
    assert env[1].get(url, headers={"Authorization": "Bearer bob-token"}).status_code == 404
    assert approve(env, action, payload_hash="0" * 64).status_code == 409
    assert records(env, "assignment") == []
    approved = approve(env, action)
    assert approved.status_code == 200 and approved.json()["state"] == "scheduled", approved.text
    drain(env)
    finished, = actions(env)
    assignment, = records(env, "assignment")
    audit = env[1].get(f"/api/runs/{finished['run_id']}")
    assert audit.status_code == 200 and audit.json()["status"] == "success"
    assert finished["artifact"]["id"] == assignment["assignment_id"]
    exercise_id, = assignment["exercise_ids"]
    with env[2].transaction() as db:
        answer = get_entity(db, "exercise", exercise_id, public=True)["answer"]
    attempt = submit(env[1], ex=exercise_id, answer=answer, key="verified-probe", assignment=assignment["assignment_id"])
    assert attempt.status_code == 200 and attempt.json()["grading"]["correctness"] == "correct"
    drain(env)
    need, = [item for item in records(env, "candidate_need") if item["need_type"] == "repeated_error"]
    assert need["verification"]["observation"] == "correct_on_probe"
    assert need["verification"]["evidence"]["id"] == attempt.json()["grading"]["grading_id"]
    detail = env[1].get(url).json()
    assert detail["trace"]["run_id"] == finished["run_id"] and detail["trace"]["attributes"]["need_id"] == need["need_id"]
    assert {item["dimension"]: item["value"] for item in detail["feedback"]} == {
        "acceptance": "accepted", "execution": "succeeded", "completion": "completed", "outcome": "unknown"}
    assert records(env, "diagnosis") == []
    with env[2].transaction() as db:
        exercise = get_entity(db, "exercise", exercise_id, public=True)
        new_version = exercise["version"] + 1
        put_entity(db, "exercise", exercise_id, dict(exercise, version=new_version, verification_status="quarantined"))
        emit(db, env[3], Actor("S1"), "exercise_quarantined", {"exercise_id": exercise_id, "version": new_version})
    drain(env)
    detail = env[1].get(url).json()
    assert {item["dimension"]: item["value"] for item in detail["feedback"]}["completion"] == "unknown"
    assert "verification" not in next(item for item in records(env, "candidate_need") if item["need_id"] == need["need_id"])


@pytest.mark.parametrize("change", ["cancel", "revoke", "already_attempted", "unapproved", "unsupported"])
def test_s11_stale_or_unapproved_execution_has_no_assignment(env, change):
    action = present(env)
    if change not in {"unapproved", "unsupported"}:
        result = approve(env, action, execute_at="2026-12-13T11:00:00+08:00")
        assert result.status_code == 200, result.text
        action = result.json()
    if change == "cancel":
        response = env[1].post(f"/api/proactive/actions/{action['action_id']}/cancel",
            json={"expected_version": action["version"]})
        assert response.json()["reason"] == "student_cancel"
    elif change == "revoke":
        enable(env, monitor_learning=True)
    elif change == "already_attempted":
        assert submit(env[1], ex=action["payload"]["exercise_id"], answer="R", key="self-practice").status_code == 200
    else:
        with env[2].transaction() as db:
            forged = dict(action, state="scheduled", execute_at=env[3].now().isoformat(), version=action["version"] + 1)
            if change == "unsupported":
                forged["action_type"] = "update_plan"
            put_entity(db, "proactive_action", action["action_id"], forged, "S1", action["version"])
            enqueue(db, env[3], "proactive_execute", {"student_id": "S1", "action_id": action["action_id"],
                "version": forged["version"]}, "s11-unapproved")
    at(env, "2026-12-13T11:00:00+08:00")
    drain(env)
    action = next(item for item in actions(env) if item["action_id"] == action["action_id"])
    expected = {"cancel": "student_cancel", "revoke": "consent_changed", "unapproved": "approval_missing",
        "unsupported": "unsupported_action"}
    assert action["state"] == "cancelled", action
    if change == "already_attempted":
        assert action["reason"] in {"exercise_already_attempted", "need_changed"}
    else:
        assert action["reason"] == expected[change]
    assert records(env, "assignment") == []
    assert records(env, "plan") == []


def test_s11_worker_retries_without_duplicate_assignment_after_transaction_fault(env):
    action = present(env)
    assert approve(env, action).status_code == 200

    class Fault:
        fired = False

        def before_worker_commit(self, job):
            if job.task_type == "proactive_execute" and not self.fired:
                self.fired = True
                raise RuntimeError("abort assignment transaction")

    worker = env[0].state.worker
    worker.services.faults = fault = Fault()
    drain(env)
    assert fault.fired and records(env, "assignment") == [] and actions(env)[0]["state"] == "scheduled"
    env[3].current += timedelta(seconds=3)
    drain(env)
    assert len(records(env, "assignment")) == 1


@pytest.mark.postgres
def test_s11_claim_expiry_recovers_and_old_worker_cannot_commit(env, monkeypatch):
    action = present(env)
    approved = approve(env, action, execute_at="2026-12-13T10:00:00+08:00").json()
    drain(env)
    at(env, "2026-12-13T10:00:00+08:00")
    worker = env[0].state.worker
    old = worker.claim()
    assert old
    env[3].current += timedelta(seconds=151)
    new = worker.claim()
    assert new and new[0] == old[0] and new[1] != old[1]
    with monkeypatch.context() as patch:
        patch.setattr(worker, "claim", lambda: old)
        assert asyncio.run(worker.run_one())["status"] == "lost_lease"
        assert records(env, "assignment") == []
        patch.setattr(worker, "claim", lambda: new)
        assert asyncio.run(worker.run_one())["status"] == "success"
    with env[2].transaction() as db:
        enqueue(db, env[3], "proactive_execute", {"student_id": "S1", "action_id": action["action_id"],
            "version": approved["version"]}, "s11-crash-replay")
    drain(env)
    assert len(records(env, "assignment")) == 1


def test_s11_capacity_is_rechecked_and_defers_to_next_day(env):
    action = present(env)
    assert approve(env, action, execute_at="2026-12-13T10:00:00+08:00").status_code == 200
    for key in ("capacity-a", "capacity-b"):
        task(env, "2026-12-13", key)
    at(env, "2026-12-13T10:00:00+08:00")
    drain(env)
    deferred, = actions(env)
    assert deferred["state"] == "scheduled" and deferred["reason"] == "deferred_by_resources"
    assert records(env, "assignment") == []
    at(env, "2026-12-14T08:00:00+08:00")
    drain(env)
    assert len(records(env, "assignment")) == 1


def test_s11_resource_preparation_writes_only_private_draft(env):
    enable(env, monitor_learning=True, prepare_resources=True)
    exercise_task = task(env, "2026-12-14", kind="exercise")
    at(env, "2026-12-13T18:00:00+08:00")
    drain(env)
    action, = actions(env)
    assert action["action_type"] == "prepare_resources" and action["state"] == "succeeded"
    draft, = records(env, "proactive_draft")
    assert draft["task_id"] == exercise_task["task_id"] and records(env, "assignment") == []


def test_s11_model_policy_can_defer_without_creating_business_effects(env):
    opt_in(env, action_policy="model")

    class Reviewer:
        calls = 0

        async def complete(self, messages, tools, max_tokens):
            self.calls += 1
            assert not tools and json.loads(messages[-1]["content"])["current_independent_errors"] == 3
            return ModelReply({"role": "assistant", "content": '{"choice":"defer","reason":"等到下一次学习时段"}'},
                200, 22, "policy-fixture")

    env[0].state.worker.llm = model = Reviewer()
    candidate(env)
    with env[2].transaction() as db:
        debug_jobs = [(job.task_type, job.status, job.error) for job in db.scalars(select(JobRow))
            if job.task_type == "proactive_policy" or job.error]
    assert model.calls == 1, (debug_jobs, records(env, "proactive_policy_receipt"))
    assert actions(env) == [] and records(env, "assignment") == []
    assert [item["decision"] for item in records(env, "proactive_decision")] == ["defer"]
