"""Versioned proactive decisions, approvals and transactional workflow execution."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from education.business.common import emit, enqueue, fingerprint
from education.business.proactive_rules import allowed_time, open_task
from education.core.contracts import entity_schema, validate
from education.core.types import Actor, DomainError, uid
from education.infrastructure.database import AttemptRow, Entity, GradingRow, get_entity, list_entities, put_entity


VERIFY = "verification_exercise"
PREPARE = "prepare_resources"
MINUTES = 5
ACTIVE = {"awaiting_approval", "scheduled"}


class ActionManager:
    def __init__(self, proactive):
        self.proactive = proactive
        self.clock, self.services = proactive.clock, proactive.services

    def assess(self, db, actor, preferences, now):
        if not (preferences.get("action_suggestions") or preferences.get("prepare_resources")):
            return
        actions = list_entities(db, "proactive_action", actor.student_id)
        needs = list_entities(db, "candidate_need", actor.student_id)
        current_needs = {need["need_id"]: need for need in needs}
        for action in actions:
            if action["action_type"] not in {VERIFY, PREPARE} or action["state"] not in ACTIVE:
                continue
            need = current_needs.get(action["need_id"])
            if now >= datetime.fromisoformat(action["expires_at"]):
                self.update(db, actor, action, "expired", "window_ended")
                action["state"] = "expired"
            elif action["state"] == "awaiting_approval" and (not need or need["status"] != "observing"
                    or need["version"] != action["need_version"] or action["consent_version"] != preferences["version"]):
                self.update(db, actor, action, "cancelled", "proposal_changed")
                action["state"] = "cancelled"
                action["reason"] = "proposal_changed"
        occupied = any(action["action_type"] == VERIFY and action["state"] in ACTIVE
            and action["consent_version"] == preferences["version"] for action in actions)
        for need in sorted(needs, key=lambda item: (item["need_type"] != "repeated_error",
                item["expires_at"], item["need_id"])):
            if need["status"] != "observing" or now >= datetime.fromisoformat(need["expires_at"]):
                continue
            existing = [action for action in actions if action["need_id"] == need["need_id"]
                and action["action_type"] in {VERIFY, PREPARE}]
            if any(action["state"] in ACTIVE | {"succeeded"} or action["reason"] in {"student_reject", "student_cancel"}
                    or action["need_version"] == need["version"] and action["consent_version"] == preferences["version"]
                    for action in existing):
                continue
            draft, reason = self.candidate(db, actor, need, preferences, now)
            if draft is None or occupied and draft["action_type"] == VERIFY:
                self.decision(db, actor, need, "defer" if draft or reason == "minutes_unavailable" else "observe",
                    "verification_slot_occupied" if draft else reason, preferences)
                continue
            if preferences.get("action_policy") == "model" and draft["action_type"] == VERIFY:
                day = now.date().isoformat()
                enqueue(db, self.clock, "proactive_policy", {"student_id": actor.student_id,
                    "day": day, "version": preferences["version"], "draft": draft},
                    "action-policy:" + fingerprint([actor.student_id, day, need["need_id"], need["version"], preferences["version"]]))
            else:
                self.propose(db, actor, need, draft, preferences, now)
            occupied = occupied or draft["action_type"] == VERIFY

    def candidate(self, db, actor, need, preferences, now):
        scope = need["scope"]
        task_id = None
        evidence = need["evidence_refs"]
        if need["need_type"] == "repeated_error" and preferences.get("action_suggestions"):
            action_type, knowledge_ids = VERIFY, {scope["knowledge_id"]}
            if len({ref.get("attempt_id") for ref in evidence if ref["kind"] == "grading"}) < 3:
                return None, "insufficient_independent_evidence"
            if not self.fits_time(db, actor, now.date().isoformat(), MINUTES):
                return None, "minutes_unavailable"
        elif need["need_type"] == "anticipatory" and preferences.get("prepare_resources"):
            action_type, task_id = PREPARE, scope["task_id"]
            task = db.get(Entity, ("task", task_id))
            if not task or task.student_id != actor.student_id or not open_task(task.data):
                return None, "task_changed"
            knowledge_ids = set(task.data["knowledge_ids"])
        else:
            return None, "no_supported_action"
        if not knowledge_ids or not self.evidence_current(db, actor, need, now):
            return None, "evidence_changed"
        tried = set(db.scalars(select(AttemptRow.exercise_id).where(AttemptRow.student_id == actor.student_id)))
        in_use = {exercise_id for assignment in list_entities(db, "assignment", actor.student_id)
            if assignment["status"] in {"pending", "in_progress"} for exercise_id in assignment["exercise_ids"]}
        candidates = [row for row in list_entities(db, "exercise", public=True)
            if row.get("owner_student_id") in {None, actor.student_id}
            and row["verification_status"] == "approved" and row["index_status"] == "ready"
            and row["exercise_id"] not in tried | in_use and knowledge_ids.intersection(row["knowledge_ids"])
            and row["question_type"] not in {"proof", "other"}]
        if not candidates:
            return None, "no_matching_exercise"
        exercise = min(candidates, key=lambda item: (len(set(item["knowledge_ids"]) - knowledge_ids), item["exercise_id"]))
        state = get_entity(db, "student_state", actor.student_id, actor.student_id)
        return {"action_type": action_type, "need_id": need["need_id"], "need_version": need["version"],
            "student_state_version": state["state_version"], "exercise_id": exercise["exercise_id"],
            "exercise_version": exercise["version"], "knowledge_ids": sorted(knowledge_ids),
            "task_id": task_id, "estimated_minutes": MINUTES if action_type == VERIFY else 0}, None

    def decision(self, db, actor, need, decision, reason, preferences):
        key = fingerprint([actor.student_id, need["need_id"], need["version"], decision, reason, preferences["version"]])
        if db.get(Entity, ("proactive_decision", key)) is None:
            put_entity(db, "proactive_decision", key, {"need_id": need["need_id"], "need_version": need["version"],
                "decision": decision, "reason": reason, "at": self.clock.now().isoformat()}, actor.student_id)

    def propose(self, db, actor, need, draft, preferences, now):
        identity = "action_" + fingerprint([actor.student_id, draft["action_type"], need["need_id"],
            need["version"], preferences["version"]])
        if db.get(Entity, ("proactive_action", identity)) is not None:
            return
        if draft["action_type"] == VERIFY and any(action["action_type"] == VERIFY and action["state"] in ACTIVE
                and action["consent_version"] == preferences["version"]
                for action in list_entities(db, "proactive_action", actor.student_id)):
            self.decision(db, actor, need, "defer", "verification_slot_occupied", preferences)
            return
        state = "awaiting_approval" if draft["action_type"] == VERIFY else "scheduled"
        action = {"action_id": identity, "need_id": need["need_id"], "need_version": need["version"],
            "action_type": draft["action_type"], "state": state, "version": 1, "consent_version": preferences["version"],
            "payload": draft, "payload_hash": fingerprint(draft), "created_at": now.isoformat(),
            "expires_at": need["expires_at"], "evidence_refs": need["evidence_refs"],
            "reason": "check_repeated_errors" if state == "awaiting_approval" else "prepare_tomorrow_exercise"}
        if state == "scheduled":
            self.schedule(db, actor, action, now)
        put_entity(db, "proactive_action", identity, action, actor.student_id)
        self.decision(db, actor, need, "propose" if state == "awaiting_approval" else "prepare", action["reason"], preferences)

    def command(self, db, actor, action_id, command, expected_version, payload_hash=None, execute_at=None):
        zone = self.proactive.lock_student(db, actor.student_id)
        action = get_entity(db, "proactive_action", action_id, actor.student_id)
        if action["version"] != expected_version:
            raise DomainError("version_conflict", "行动已更新，请重新查看")
        now = self.clock.now().astimezone(zone)
        if command in {"reject", "cancel"}:
            allowed = {"awaiting_approval"} if command == "reject" else ACTIVE
            if action["state"] not in allowed:
                raise DomainError("precondition_failed", "行动已结束或不能执行此操作")
            self.feedback(db, actor, action, "acceptance", "rejected" if command == "reject" else "withdrawn")
            return self.update(db, actor, action, "cancelled", "student_" + command)
        if action["state"] != "awaiting_approval" or action["action_type"] != VERIFY:
            raise DomainError("precondition_failed", "该行动当前不能批准")
        if payload_hash != action["payload_hash"] or payload_hash != fingerprint(action["payload"]):
            raise DomainError("version_conflict", "批准内容与当前行动不一致")
        preferences = self.proactive.preferences(db, actor.student_id)
        reason = self.invalid_reason(db, actor, action, preferences, now)
        if reason:
            return self.update(db, actor, action, "expired" if reason == "window_ended" else "cancelled", reason)
        when = allowed_time(max(now, execute_at.astimezone(zone)) if execute_at else now, preferences)
        if when >= datetime.fromisoformat(action["expires_at"]):
            raise DomainError("invalid_input", "执行时间须位于行动有效期内")
        approved = dict(action, approval={"action_version": expected_version, "payload_hash": payload_hash,
            "consent_version": preferences["version"], "at": now.isoformat()}, version=expected_version + 1,
            state="scheduled", reason="student_approved")
        self.schedule(db, actor, approved, when)
        put_entity(db, "proactive_action", action_id, approved, actor.student_id, expected_version)
        self.feedback(db, actor, approved, "acceptance", "accepted")
        emit(db, self.clock, actor, "action_approved", {"action_id": action_id, "version": approved["version"]})
        return approved

    def schedule(self, db, actor, action, when):
        action["execute_at"] = when.astimezone(timezone.utc).isoformat()
        enqueue(db, self.clock, "proactive_execute", {"student_id": actor.student_id,
            "action_id": action["action_id"], "version": action["version"]},
            f"execute:{action['action_id']}:{action['version']}", scheduled_at=when.astimezone(self.clock.now().tzinfo))

    def execute(self, db, job):
        payload = job.payload
        actor = Actor(payload["student_id"], role="proactive_worker")
        zone = self.proactive.lock_student(db, actor.student_id)
        action = get_entity(db, "proactive_action", payload["action_id"], actor.student_id)
        if action["state"] != "scheduled" or action["version"] != payload["version"]:
            return
        now = self.clock.now().astimezone(zone)
        preferences = self.proactive.preferences(db, actor.student_id)
        approval = action.get("approval") or {}
        if action["action_type"] == VERIFY and (approval.get("payload_hash") != action["payload_hash"]
                or approval.get("consent_version") != action["consent_version"]
                or not 0 < approval.get("action_version", 0) < action["version"]):
            self.update(db, actor, action, "cancelled", "approval_missing")
            return
        reason = self.invalid_reason(db, actor, action, preferences, now, lock=True)
        if reason:
            self.update(db, actor, action, "expired" if reason == "window_ended" else "cancelled", reason)
            return
        if now < datetime.fromisoformat(action["execute_at"]):
            return
        if action["action_type"] == VERIFY:
            when = self.next_slot(db, actor, preferences, now, action["payload"]["estimated_minutes"])
            if when > now:
                if when >= datetime.fromisoformat(action["expires_at"]):
                    self.update(db, actor, action, "expired", "resource_window_exhausted")
                    return
                deferred = dict(action, version=action["version"] + 1, reason="deferred_by_resources")
                self.schedule(db, actor, deferred, when)
                put_entity(db, "proactive_action", action["action_id"], deferred, actor.student_id, action["version"])
                return
            self.assign(db, actor, action, job, now)
        else:
            self.prepare(db, actor, action, job)

    def next_slot(self, db, actor, preferences, now, minutes):
        finished = [datetime.fromisoformat(action["finished_at"]).astimezone(now.tzinfo)
            for action in list_entities(db, "proactive_action", actor.student_id)
            if action["state"] == "succeeded" and action["action_type"] in {"send_reminder", VERIFY}]
        when = max([now, *(point + timedelta(hours=24) for point in finished)])
        if not self.fits_time(db, actor, when.date().isoformat(), minutes):
            when = (when + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
        return allowed_time(when, preferences)

    def fits_time(self, db, actor, day, minutes):
        profile = get_entity(db, "student_state", actor.student_id, actor.student_id)
        cap = profile.get("daily_available_minutes")
        if cap is None:
            return False
        committed = sum(task["minutes"] for task in list_entities(db, "task", actor.student_id)
            if task["date"] == day and task["status"] != "cancelled")
        return committed + minutes <= cap

    def invalid_reason(self, db, actor, action, preferences, now, lock=False):
        kind = action["action_type"]
        if kind not in {VERIFY, PREPARE}:
            return "unsupported_action"
        enabled = preferences.get("action_suggestions" if kind == VERIFY else "prepare_resources")
        if not self.proactive.settings.proactive_enabled or not enabled or preferences["version"] != action["consent_version"]:
            return "consent_changed"
        if now >= datetime.fromisoformat(action["expires_at"]):
            return "window_ended"
        draft = action["payload"]
        if fingerprint(draft) != action["payload_hash"]:
            return "payload_changed"
        need = db.get(Entity, ("candidate_need", action["need_id"]))
        if not need or need.student_id != actor.student_id or need.version != action["need_version"]:
            return "need_changed"
        if not self.evidence_current(db, actor, need.data, now, lock):
            return "evidence_changed"
        profile = self.entity(db, "student_state", actor.student_id, lock)
        if profile.version != draft["student_state_version"]:
            return "profile_changed"
        exercise = self.entity(db, "exercise", draft["exercise_id"], lock)
        if (not exercise or exercise.version != draft["exercise_version"]
                or exercise.data["verification_status"] != "approved" or exercise.data["index_status"] != "ready"
                or exercise.data.get("owner_student_id") not in {None, actor.student_id}):
            return "exercise_changed"
        if db.scalar(select(AttemptRow.attempt_id).where(AttemptRow.student_id == actor.student_id,
                AttemptRow.exercise_id == draft["exercise_id"]).limit(1)):
            return "exercise_already_attempted"
        for assignment in list_entities(db, "assignment", actor.student_id):
            if assignment["status"] in {"pending", "in_progress"} and (draft["exercise_id"] in assignment["exercise_ids"]
                    or draft["task_id"] and draft["task_id"] == assignment["learning_task_id"]):
                return "exercise_already_assigned"
        return None

    @staticmethod
    def entity(db, kind, record_id, lock):
        query = select(Entity).where(Entity.kind == kind, Entity.entity_id == record_id)
        if lock:
            query = query.with_for_update()
        return db.scalar(query.execution_options(populate_existing=True))

    def evidence_current(self, db, actor, need, now, lock=False):
        if need["status"] != "observing" or now >= datetime.fromisoformat(need["expires_at"]) or not need["evidence_refs"]:
            return False
        for ref in sorted(need["evidence_refs"], key=lambda item: item["id"]):
            if ref["kind"] == "task":
                row = self.entity(db, "task", ref["id"], lock)
                if not row or row.student_id != actor.student_id or row.version != ref["version"] or not open_task(row.data):
                    return False
            elif ref["kind"] == "grading":
                attempt = db.get(AttemptRow, ref["attempt_id"], with_for_update=lock)
                if (not attempt or attempt.student_id != actor.student_id
                        or now - datetime.fromisoformat(attempt.submitted_at) > timedelta(days=7)):
                    return False
                grade = db.scalar(select(GradingRow).where(GradingRow.attempt_id == attempt.attempt_id)
                    .order_by(GradingRow.version.desc()).limit(1))
                exercise = self.entity(db, "exercise", attempt.exercise_id, lock)
                if (not grade or grade.grading_id != ref["id"] or grade.version != ref["version"]
                        or grade.data["correctness"] != "incorrect" or grade.data["status"] != "graded"
                        or not exercise or exercise.data["verification_status"] != "approved"):
                    return False
            else:
                return False
        return True

    def assign(self, db, actor, action, job, now):
        draft = action["payload"]
        run_id = uid("run")
        session_id = "service_" + actor.student_id
        invocation = replace(actor, session_id=session_id, run_id=run_id)
        if db.get(Entity, ("session", session_id)) is None:
            put_entity(db, "session", session_id, {"session_id": session_id, "student_id": actor.student_id,
                "active_execution_id": None, "created_at": now.isoformat()}, actor.student_id)
        assignment = self.services.assign_exercises(db, invocation, [draft["exercise_id"]],
            "验证练习", "generic", action["action_id"])["assignment"]
        assignment_id = assignment["assignment_id"]
        put_entity(db, "proactive_assignment", assignment_id, {"action_id": action["action_id"]}, actor.student_id)
        run = {"run_id": run_id, "action_id": action["action_id"], "student_id": actor.student_id,
            "session_id": session_id, "execution_id": None, "status": "success", "stop_reason": None,
            "started_at": now.isoformat(), "finished_at": self.clock.now().isoformat(), "main_iterations": 0,
            "subagent_iterations": 0, "llm_calls": 0, "tool_calls": 1, "input_tokens": 0, "output_tokens": 0,
            "cost": None, "cost_currency": None, "loaded_modules": ["exercise"], "budget": {}}
        validate(entity_schema("RunState"), run)
        put_entity(db, "run", run_id, run, actor.student_id)
        self.finish(db, invocation, action, job, "assignment", assignment_id, run_id=run_id)
        self.feedback(db, actor, action, "completion", "unknown")
        self.feedback(db, actor, action, "outcome", "unknown")

    def prepare(self, db, actor, action, job):
        draft_id = "draft_" + fingerprint(action["action_id"])
        put_entity(db, "proactive_draft", draft_id, {"draft_id": draft_id, "task_id": action["payload"]["task_id"],
            "exercise_id": action["payload"]["exercise_id"]}, actor.student_id)
        self.finish(db, actor, action, job, "draft", draft_id)

    def finish(self, db, actor, action, job, artifact_type, artifact_id, run_id=None):
        link = {"kind": artifact_type, "id": artifact_id}
        result = dict(action, job_id=job.task_id, run_id=run_id, artifact=link)
        self.feedback(db, actor, action, "execution", "succeeded", link)
        self.update(db, actor, result, "succeeded", f"{artifact_type}_saved")

    def feedback(self, db, actor, action, dimension, value, evidence=None):
        identity = fingerprint([action["action_id"], dimension])
        feedback = {"action_id": action["action_id"], "dimension": dimension, "value": value,
            "evidence": evidence, "observed_at": self.clock.now().isoformat()}
        row = db.get(Entity, ("action_feedback", identity))
        if row and row.data["value"] == value and row.data["evidence"] == evidence:
            return
        put_entity(db, "action_feedback", identity, feedback, actor.student_id)

    def update(self, db, actor, action, state, reason):
        span = uid("span")
        now = self.clock.now().isoformat()
        value = dict(action, state=state, reason=reason, version=action["version"] + 1,
            finished_at=now if state not in ACTIVE else None, trace_span_id=span)
        trace_status = {"succeeded": "success", "failed": "error"}.get(state, "cancelled")
        put_entity(db, "trace", span, {"span_id": span, "trace_id": value.get("run_id") or value["action_id"],
            "parent_span_id": None, "run_id": value.get("run_id"), "student_id": actor.student_id,
            "kind": "workflow", "name": value["action_type"], "started_at": now, "finished_at": now,
            "status": trace_status, "error": reason if state == "failed" else None,
            "attributes": {"action_id": value["action_id"], "need_id": value["need_id"],
                "job_id": value.get("job_id"), "reason": reason, "artifact": value.get("artifact")}}, actor.student_id)
        put_entity(db, "proactive_action", action["action_id"], value, actor.student_id, action["version"])
        emit(db, self.clock, actor, "action_executed" if state == "succeeded" else "action_stopped",
            {"action_id": action["action_id"], "state": state, "reason": reason,
                "need_id": action["need_id"], "run_id": value.get("run_id"), "artifact": value.get("artifact")})
        return value

    def fail_job(self, db, job):
        if job.task_type != "proactive_execute":
            return
        actor = Actor(job.payload["student_id"])
        self.proactive.lock_student(db, actor.student_id)
        row = db.get(Entity, ("proactive_action", job.payload["action_id"]))
        if row and row.student_id == actor.student_id and row.version == job.payload["version"] and row.data["state"] == "scheduled":
            self.feedback(db, actor, row.data, "execution", "failed")
            self.update(db, actor, row.data, "failed", job.error)

    def route_feedback(self, db, event):
        kind = event.data["event_type"]
        payload = event.data["payload"]
        pairs = set()
        if kind in {"answer_graded", "grading_revised"}:
            attempt = db.get(AttemptRow, payload["attempt_id"])
            if attempt and attempt.student_id == event.student_id and attempt.assignment_id:
                pairs.add((attempt.student_id, attempt.assignment_id))
        elif kind == "exercise_quarantined":
            exercise_id = payload["exercise_id"]
            query = select(Entity).where(Entity.kind == "assignment_item", Entity.data["exercise_id"].as_string() == exercise_id)
            pairs.update((row.student_id, row.data["assignment_id"]) for row in db.scalars(query) if row.student_id)
        for student_id, assignment_id in sorted(pairs):
            link = db.get(Entity, ("proactive_assignment", assignment_id))
            if link and link.student_id == student_id:
                enqueue(db, self.clock, "verification_feedback", {"student_id": student_id,
                    "assignment_id": assignment_id}, "verification-feedback:" + fingerprint([event.event_id, assignment_id]))

    def observe_feedback(self, db, payload):
        actor = Actor(payload["student_id"])
        self.proactive.lock_student(db, actor.student_id)
        assignment_id = payload["assignment_id"]
        link = db.get(Entity, ("proactive_assignment", assignment_id))
        if not link or link.student_id != actor.student_id:
            return
        action = get_entity(db, "proactive_action", link.data["action_id"], actor.student_id)
        history = [item for item in self.services.attempt_history(db, actor)
            if item["assignment_id"] == assignment_id and item["grading_status"] == "graded"
            and item["eligible_for_diagnosis"]]
        latest = max(history, key=lambda item: (item["submitted_at"], item["attempt_id"]), default=None)
        need = db.get(Entity, ("candidate_need", action["need_id"]))
        if latest is None:
            self.feedback(db, actor, action, "completion", "unknown")
            if need and need.student_id == actor.student_id and need.data.get("verification", {}).get("action_id") == action["action_id"]:
                value = dict(need.data, version=need.version + 1)
                value.pop("verification")
                put_entity(db, "candidate_need", need.entity_id, value, actor.student_id, need.version)
            return
        grading = self.services.get_attempt(db, actor, latest["attempt_id"])["gradings"][0]
        ref = {"kind": "grading", "id": grading["grading_id"], "version": grading["version"],
            "attempt_id": latest["attempt_id"]}
        self.feedback(db, actor, action, "completion", "completed", ref)
        if need and need.student_id == actor.student_id:
            verification = {"action_id": action["action_id"], "evidence": ref,
                "observation": "correct_on_probe" if latest["correctness"] == "correct" else "difficulty_persisted"}
            if need.data.get("verification") != verification:
                put_entity(db, "candidate_need", need.entity_id, dict(need.data, verification=verification,
                    version=need.version + 1), actor.student_id, need.version)
