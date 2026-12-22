from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import re

from sqlalchemy import select

from education.core.receipts import current_receipts
from education.business.request_scope import check_write_scope
from education.config import DEFAULT_TIMEZONE

from education.business.common import (check_ids, check_version, emit, fingerprint,
    once, page, enqueue)
from education.business.math_verify import equivalence, normalize, verify_math
from education.core.types import Actor, DomainError, uid
from education.infrastructure.database import (AttemptRow, Entity, GradingRow, JobRow,
    get_entity, list_entities, put_entity)
from education.infrastructure import catalog_ranking
from education.business.planning import PlanningMixin
from education.business.diagnosis import DiagnosisMixin
from education.business.candidate_verify import domain_certificate, problem_key


class Services(PlanningMixin, DiagnosisMixin):
    """All education invariants live here, shared by API, adapters and workflows."""
    def __init__(self, clock, embedding, timezone=DEFAULT_TIMEZONE):
        self.clock, self.embedding, self.timezone = clock, embedding, timezone

    def owned(self, db, actor, kind, entity_id):
        return get_entity(db, kind, entity_id, actor.student_id)

    def all_owned(self, db, actor, kind):
        return list_entities(db, kind, actor.student_id)

    def today(self, db, actor):
        student = self.owned(db, actor, "student", actor.student_id)
        return self.clock.now().astimezone(ZoneInfo(student.get("timezone", self.timezone))).date().isoformat()

    def search_knowledge(self, db, actor, query, chapter=None, limit=10):
        items = list_entities(db, "knowledge", public=True)
        if chapter: items = [i for i in items if i.get("chapter") == chapter]
        order, _ = catalog_ranking.knowledge(query, items, self.embedding)
        return {"results": [{"knowledge_id": items[i]["knowledge_id"], "name": items[i]["name"],
            "summary": items[i].get("summary", items[i]["definition"])[:240]} for i in order[:limit]]}

    def get_knowledge_detail(self, db, actor, knowledge_ids):
        check_ids(knowledge_ids)
        return {"results": [get_entity(db, "knowledge", k, public=True) for k in knowledge_ids]}

    def get_knowledge_dependencies(self, db, actor, knowledge_ids, direction="prerequisite", depth=1):
        check_ids(knowledge_ids)
        nodes = {x["knowledge_id"]: x for x in list_entities(db, "knowledge", public=True)}
        if any(k not in nodes for k in knowledge_ids):
            raise DomainError("forbidden_or_not_found", "知识点不存在")
        all_edges = []
        for k, node in nodes.items():
            all_edges.extend({"from_id": p, "to_id": k, "type": "prerequisite"} for p in node["prerequisite_ids"])
            all_edges.extend({"from_id": k, "to_id": p, "type": "related"} for p in node.get("related_ids", []))
        seen, frontier, edges = set(knowledge_ids), set(knowledge_ids), []
        for _ in range(depth):
            new = set()
            for edge in all_edges:
                matches = ((direction in ("prerequisite", "all") and edge["to_id"] in frontier and edge["type"] == "prerequisite") or
                    (direction in ("successor", "all") and edge["from_id"] in frontier and edge["type"] == "prerequisite") or
                    (direction in ("related", "all") and edge["type"] == "related" and ({edge["from_id"], edge["to_id"]} & frontier)))
                if matches:
                    if edge not in edges: edges.append(edge)
                    new.update((edge["from_id"], edge["to_id"]))
            frontier = new - seen
            seen |= new
        return {"nodes": [{"knowledge_id": k, "name": nodes[k]["name"]} for k in sorted(seen)], "edges": edges}

    def exercise(self, db, actor, exercise_id, *, deliver=False):
        ex = get_entity(db, "exercise", exercise_id, public=True)
        approved = ex["verification_status"] == "approved" and ex["index_status"] == "ready"
        private = ex.get("owner_student_id") == actor.student_id and ex["verification_status"] == "validated"
        if not (approved or private):
            # Quarantined history can be accessed only through an owned attempt/mistake.
            raise DomainError("forbidden_or_not_found", "题目不存在或当前不可交付")
        return ex

    def search_exercises(self, db, actor, query="", knowledge_ids=None, difficulty=None,
        question_types=None, source_types=None, exclude_recent_attempts=False, recent_days=7,
        exclude_attempted=False, retrieval_mode="keyword", limit=10):
        items = [x for x in list_entities(db, "exercise", public=True)
            if x["verification_status"] == "approved" and x["index_status"] == "ready"]
        attempts = self.attempt_history(db, actor)
        if exclude_recent_attempts:
            cutoff = self.clock.now() - timedelta(days=recent_days)
            attempts = [a for a in attempts if datetime.fromisoformat(a["submitted_at"]) >= cutoff]
        excluded = {a["exercise_id"] for a in attempts} if exclude_recent_attempts or exclude_attempted else set()
        items = [x for x in items if x["exercise_id"] not in excluded
            and (not knowledge_ids or set(knowledge_ids) & set(x["knowledge_ids"]))
            and (not difficulty or x["difficulty"] in difficulty)
            and (not question_types or x["question_type"] in question_types)
            and (not source_types or x["source_type"] in source_types)]
        if not items: return {"results": []}
        order, scores = catalog_ranking.exercises(db, query, items, retrieval_mode, self.embedding)
        # Eligibility/fit filtering happens before human source preference.
        order.sort(key=lambda i: items[i]["source_type"] != "human")
        return {"results": [{k: items[i][k] for k in ("exercise_id", "knowledge_ids", "difficulty", "question_type", "source_type")}
            | {"summary": items[i]["question"][:200], "rank_score": scores[i],
               "tested_skills": items[i].get("tested_skills", []), "target_error_patterns": items[i].get("target_error_patterns", [])}
            for i in order[:limit]]}

    def get_exercise(self, db, actor, exercise_ids, include_answer=False, include_solution=False):
        check_ids(exercise_ids)
        if include_answer or include_solution:
            raise DomainError("precondition_failed", "参考答案仅通过批改/错题的授权视图提供")
        return {"results": [{k: v for k, v in self.exercise(db, actor, e).items() if k not in
            ("answer", "solution", "validation")} for e in exercise_ids]}

    def verify_math(self, db, actor, **kwargs):
        return verify_math(**kwargs)

    def save_exercise(self, db, actor, candidate, idempotency_key):
        """Fail closed until independent online math/process checks can certify a candidate."""
        def write():
            for k in candidate["knowledge_ids"]:
                get_entity(db, "knowledge", k, public=True)
            try:
                certificate = domain_certificate(candidate)
            except (ValueError, SyntaxError, ZeroDivisionError, OverflowError) as exc:
                raise DomainError("validation_failed", "候选未通过独立在线验证：" + str(exc)) from None
            # A public knowledge-row lock serializes same-family candidates across students in PostgreSQL.
            db.scalar(select(Entity).where(Entity.kind == "knowledge", Entity.entity_id == "K01").with_for_update())
            for existing in list_entities(db, "exercise", public=True):
                if existing["verification_status"] not in ("validated", "approved") or problem_key(existing["question"]) != certificate["canonical_key"]:
                    continue
                if existing["verification_status"] == "validated" and existing.get("owner_student_id") == actor.student_id:
                    job = db.scalar(select(JobRow).where(JobRow.idempotency_key == "review:" + existing["exercise_id"]))
                    if job:
                        return {"exercise_id": existing["exercise_id"], "verification_status": "validated",
                            "validation": existing["validation"], "background_task_id": job.task_id}
                raise DomainError("duplicate_conflict", "相同数学模板已存在，请检索现有题或换用不同约束", suggested_tools=["search_exercises"])
            ex_id = uid("exercise")
            ex = deepcopy(candidate) | {"exercise_id": ex_id, "source_type": "ai", "source": "agent_candidate",
                "verification_status": "validated", "index_status": "not_ready", "owner_student_id": actor.student_id,
                "review_level": "online", "validation": certificate,
                "version": 1, "created_at": self.clock.now().isoformat(), "updated_at": self.clock.now().isoformat()}
            put_entity(db, "exercise", ex_id, ex)
            task = enqueue(db, self.clock, "deep_review", {"exercise_id": ex_id}, "review:" + ex_id)
            emit(db, self.clock, actor, "exercise_validated", {"exercise_id": ex_id})
            return {"exercise_id": ex_id, "verification_status": "validated", "validation": ex["validation"], "background_task_id": task}
        return once(db, actor, "save_exercise", idempotency_key, candidate, write)

    def assignment_preconditions(self, db, actor, purpose, learning_task_id=None, knowledge_ids=None):
        if purpose != "generic" or actor.intent in ("personalized", "plan_based"):
            state = self.owned(db, actor, "student_state", actor.student_id)
            diagnosis_id = state.get("latest_diagnosis_id")
            diagnosis = self.owned(db, actor, "diagnosis", diagnosis_id) if diagnosis_id else None
            if not diagnosis or diagnosis.get("stale") or state.get("diagnosis_stale"):
                raise DomainError("precondition_failed", "个性化分配需要最新有效诊断", suggested_tools=["diagnose_student"])
            if purpose == "plan_based" or actor.intent == "plan_based":
                if not any(p["status"] == "active" for p in self.all_owned(db, actor, "plan")):
                    raise DomainError("precondition_failed", "需要有效学习计划", suggested_tools=["get_learning_plan"])
            # Runtime must have actually provided the current evidence, not just called a tool name.
            if actor.run_id:
                receipts = current_receipts(db, self.clock, actor, state_version=state["state_version"], knowledge_ids=knowledge_ids)
                if not any("mastery" in r.get("fields", []) for r in receipts):
                    raise DomainError("precondition_failed", "执行者尚未获得当前范围、版本且对本人可见的掌握信息", suggested_tools=["get_student_state"])
                if purpose == "plan_based" or actor.intent == "plan_based":
                    plan_receipts = current_receipts(db, self.clock, actor)
                    if not any(v["kind"] == "plan" for r in plan_receipts for v in r.get("versions", [])):
                        raise DomainError("precondition_failed", "尚未获得有效计划的当前版本", suggested_tools=["get_learning_plan"])
        if learning_task_id:
            task = self.owned(db, actor, "task", learning_task_id)
            if task["status"] in ("completed", "cancelled") or task.get("needs_replanning"):
                raise DomainError("precondition_failed", "关联任务已结束或需要重新规划")
            if task["type"] not in ("exercise", "test"):
                raise DomainError("precondition_failed", "该学习任务不能通过习题自动完成")

    def assign_exercises(self, db, actor, exercise_ids, title, purpose, idempotency_key, learning_task_id=None):
        def write():
            check_ids(exercise_ids)
            exercises = [self.exercise(db, actor, e, deliver=True) for e in exercise_ids]
            knowledge_ids = sorted({k for e in exercises for k in e["knowledge_ids"]})
            self.assignment_preconditions(db, actor, purpose, learning_task_id, knowledge_ids)
            assignment_id = uid("assignment")
            item = {"assignment_id": assignment_id, "student_id": actor.student_id,
                "learning_task_id": learning_task_id, "exercise_ids": exercise_ids, "title": title,
                "status": "pending", "version": 1, "affected_exercise_ids": [],
                "created_at": self.clock.now().isoformat(), "updated_at": self.clock.now().isoformat()}
            put_entity(db, "assignment", assignment_id, item, actor.student_id)
            for position, ex_id in enumerate(exercise_ids):
                self.add_item(db, actor, assignment_id, ex_id, position)
            emit(db, self.clock, actor, "exercises_assigned", {"assignment_id": assignment_id, "version": 1})
            return {"assignment": item}
        return once(db, actor, "assign_exercises", idempotency_key,
            {"exercise_ids": exercise_ids, "title": title, "purpose": purpose, "learning_task_id": learning_task_id}, write)

    def add_item(self, db, actor, assignment_id, ex_id, position):
        ex = self.exercise(db, actor, ex_id)
        value = {"assignment_id": assignment_id, "exercise_id": ex_id, "position": position,
            "exercise_version": ex.get("version", 1), "status": "active", "added_at": self.clock.now().isoformat(), "removed_at": None}
        put_entity(db, "assignment_item", assignment_id + ":" + ex_id, value, actor.student_id)

    def completed_exercise_ids(self, db, actor, assignment_id):
        return {a["exercise_id"] for a in self.attempt_history(db, actor)
            if a["assignment_id"] == assignment_id and a["grading_status"] == "graded" and a["eligible_for_diagnosis"]}

    def get_assigned_exercises(self, db, actor, assignment_id=None, learning_task_id=None, status=None, limit=10, cursor=None):
        values = self.all_owned(db, actor, "assignment")
        values = [x for x in values if (not assignment_id or x["assignment_id"] == assignment_id)
            and (not learning_task_id or x["learning_task_id"] == learning_task_id) and (not status or x["status"] in status)]
        values, next_cursor = page(values, limit, cursor)
        for a in values:
            a["completed_count"] = len(self.completed_exercise_ids(db, actor, a["assignment_id"]) & set(a["exercise_ids"]))
            a["total_count"] = len(a["exercise_ids"])
        return {"assignments": values, "next_cursor": next_cursor}

    def update_exercise_assignment(self, db, actor, assignment_id, reason, expected_version, purpose,
        remove_exercise_ids=None, add_exercise_ids=None, ordered_exercise_ids=None, learning_task_id=None):
        a = self.owned(db, actor, "assignment", assignment_id)
        check_version(a, expected_version)
        if a["status"] in ("completed", "cancelled"):
            raise DomainError("precondition_failed", "已结束的分配不可修改")
        task_id = learning_task_id if learning_task_id is not None else a["learning_task_id"]
        removes, adds = remove_exercise_ids or [], add_exercise_ids or []
        answered = {x.exercise_id for x in db.scalars(select(AttemptRow).where(
            AttemptRow.student_id == actor.student_id, AttemptRow.assignment_id == assignment_id))}
        if answered & set(removes):
            raise DomainError("precondition_failed", "已作答题目不可删除")
        if not set(removes) <= set(a["exercise_ids"]):
            raise DomainError("invalid_input", "移除列表包含未分配题目")
        ids = [x for x in a["exercise_ids"] if x not in removes] + adds
        check_ids(ids)
        if ordered_exercise_ids is not None:
            if len(ordered_exercise_ids) != len(ids) or set(ordered_exercise_ids) != set(ids):
                raise DomainError("invalid_input", "排序列表必须恰好包含全部当前题目")
            ids = ordered_exercise_ids
        exercises = [self.exercise(db, actor, ex_id) for ex_id in ids]
        self.assignment_preconditions(db, actor, purpose, task_id, sorted({k for ex in exercises for k in ex["knowledge_ids"]}))
        put_entity(db, "assignment_history", assignment_id + ":" + str(a["version"]), a, actor.student_id)
        a.update(exercise_ids=ids, learning_task_id=task_id, reason=reason, version=a["version"]+1,
            updated_at=self.clock.now().isoformat())
        put_entity(db, "assignment", assignment_id, a, actor.student_id, expected_version)
        for ex_id in removes:
            item = self.owned(db, actor, "assignment_item", assignment_id + ":" + ex_id)
            item.update(status="removed", removed_at=self.clock.now().isoformat())
            put_entity(db, "assignment_item", assignment_id + ":" + ex_id, item, actor.student_id)
        for pos, ex_id in enumerate(ids):
            if ex_id in adds: self.add_item(db, actor, assignment_id, ex_id, pos)
            else:
                item = self.owned(db, actor, "assignment_item", assignment_id + ":" + ex_id)
                item["position"] = pos
                put_entity(db, "assignment_item", assignment_id + ":" + ex_id, item, actor.student_id)
        emit(db, self.clock, actor, "exercise_assignment_updated", {"assignment_id": assignment_id, "version": a["version"]})
        return {"assignment": a}

    def cancel_exercise_assignment(self, db, actor, assignment_id, reason, expected_version):
        a = self.owned(db, actor, "assignment", assignment_id)
        check_version(a, expected_version)
        if a["status"] == "completed":
            raise DomainError("precondition_failed", "已完成分配保留历史")
        if a["status"] != "cancelled":
            a.update(status="cancelled", reason=reason, version=a["version"]+1, updated_at=self.clock.now().isoformat())
            put_entity(db, "assignment", assignment_id, a, actor.student_id, expected_version)
            emit(db, self.clock, actor, "exercise_assignment_cancelled", {"assignment_id": assignment_id, "version": a["version"]})
        return {"assignment": a}

    def attempt(self, db, actor, attempt_id):
        row = db.get(AttemptRow, attempt_id)
        if not row or row.student_id != actor.student_id:
            raise DomainError("forbidden_or_not_found", "记录不存在或无权访问")
        gradings = list(db.scalars(select(GradingRow).where(GradingRow.attempt_id == attempt_id).order_by(GradingRow.version)))
        latest = gradings[-1].data if gradings else None
        exercise = get_entity(db, "exercise", row.exercise_id, public=True)
        return {"attempt_id": row.attempt_id, "exercise_id": row.exercise_id, "student_id": row.student_id,
            "assignment_id": row.assignment_id, "student_answer": row.student_answer, "submitted_at": row.submitted_at,
            "idempotency_key": row.idempotency_key, "exercise_version": row.exercise_version,
            "grading_status": latest["status"] if latest else "pending",
            "correctness": latest["correctness"] if latest else "unknown", "grading_version": latest["version"] if latest else 0,
            "eligible_for_diagnosis": exercise["verification_status"] not in ("quarantined", "rejected")}, [deepcopy(g.data) for g in gradings]

    def attempt_history(self, db, actor):
        ids = db.scalars(select(AttemptRow.attempt_id).where(AttemptRow.student_id == actor.student_id).order_by(AttemptRow.submitted_at))
        return [self.attempt(db, actor, i)[0] for i in ids]

    def get_attempt(self, db, actor, attempt_id, include_grading_history=False):
        attempt, gradings = self.attempt(db, actor, attempt_id)
        return {"attempt": attempt, "gradings": gradings if include_grading_history else gradings[-1:]}

    def get_attempt_history(self, db, actor, time_range=None, knowledge_ids=None, limit=10, cursor=None,
        exercise_id=None, correctness=None, assignment_id=None):
        values = [a for a in self.attempt_history(db, actor)
            if (not exercise_id or a["exercise_id"] == exercise_id) and
            (not assignment_id or a["assignment_id"] == assignment_id) and
            (not correctness or a["correctness"] in correctness) and
            (not knowledge_ids or set(knowledge_ids) & set(get_entity(db, "exercise", a["exercise_id"], public=True)["knowledge_ids"]))]
        values = self.in_date_range(db, actor, values, "submitted_at", time_range)
        values, next_cursor = page(values, limit, cursor)
        return {"attempts": values, "next_cursor": next_cursor}

    def in_date_range(self, db, actor, items, field, time_range):
        if not time_range: return items
        if time_range["start"] > time_range["end"]:
            raise DomainError("invalid_input", "起止日期顺序错误")
        student = self.owned(db, actor, "student", actor.student_id)
        tz = ZoneInfo(student.get("timezone", self.timezone))
        def local_date(item):
            value = item[field]
            return datetime.fromisoformat(value).astimezone(tz).date().isoformat() if "T" in value else value
        return [a for a in items if time_range["start"] <= local_date(a) <= time_range["end"]]

    def submit_answer(self, db, actor, exercise_id, student_answer, assignment_id, idempotency_key):
        def write():
            ex = self.exercise(db, actor, exercise_id)
            if assignment_id:
                a = self.owned(db, actor, "assignment", assignment_id)
                if a["status"] == "cancelled" or exercise_id not in a["exercise_ids"]:
                    raise DomainError("precondition_failed", "该题不在有效分配中")
            attempt_id = uid("attempt")
            db.add(AttemptRow(attempt_id=attempt_id, student_id=actor.student_id, exercise_id=exercise_id,
                exercise_version=ex.get("version", 1), assignment_id=assignment_id, student_answer=student_answer,
                submitted_at=self.clock.now().isoformat(), idempotency_key=idempotency_key))
            db.flush()
            emit(db, self.clock, actor, "answer_submitted", {"attempt_id": attempt_id, "exercise_id": exercise_id})
            return self.grade_attempt(db, actor, attempt_id)
        return once(db, actor, "submit_answer", idempotency_key,
            {"exercise_id": exercise_id, "student_answer": student_answer, "assignment_id": assignment_id}, write)

    def grade_attempt(self, db, actor, attempt_id):
        attempt, gradings = self.attempt(db, actor, attempt_id)
        if gradings:
            return {"attempt": attempt, "grading": gradings[-1],
                "mistake_id": self.mistake_for_attempt(db, actor, attempt_id)}
        return self.perform_grading(db, actor, attempt, 1)

    def mistake_for_attempt(self, db, actor, attempt_id):
        value = next((m for m in self.all_owned(db, actor, "mistake") if m["attempt_id"] == attempt_id and m["status"] == "active"), None)
        return value["mistake_id"] if value else None

    def perform_grading(self, db, actor, attempt, version, reason=None):
        ex = get_entity(db, "exercise", attempt["exercise_id"], public=True)
        verdict, method = equivalence(attempt["student_answer"], ex["answer"])
        if ex["question_type"] in ("proof", "other") or not attempt["eligible_for_diagnosis"]:
            verdict, method = "unknown", "requires_review"
        now = self.clock.now().isoformat()
        grading = {"grading_id": uid("grading"), "attempt_id": attempt["attempt_id"], "student_id": actor.student_id,
            "version": version, "correctness": verdict, "status": "needs_review" if verdict == "unknown" else "graded",
            "error_analysis": "结果与参考答案不等价。参考解析：" + ex["solution"] if verdict == "incorrect" else None,
            "error_pattern": "答案不等价" if verdict == "incorrect" else None,
            "knowledge_ids": ex["knowledge_ids"], "feedback": "答案正确，与参考答案等价。" if verdict == "correct" else
                "当前无法可靠判断，需要进一步复核。" if verdict == "unknown" else "答案不正确。正确答案：" + ex["answer"] + "。参考解析：" + ex["solution"],
            "created_at": now, "verification": {"method": method}, "revision_reason": reason}
        db.add(GradingRow(grading_id=grading["grading_id"], attempt_id=attempt["attempt_id"],
            student_id=actor.student_id, version=version, data=grading))
        db.flush()
        existing = next((m for m in self.all_owned(db, actor, "mistake") if m["attempt_id"] == attempt["attempt_id"]), None)
        mistake_id = existing["mistake_id"] if existing else "mistake_" + attempt["attempt_id"]
        old = db.get(Entity, ("mistake", mistake_id))
        if verdict == "incorrect":
            if old:
                m = deepcopy(old.data)
                put_entity(db, "mistake_history", mistake_id + ":" + str(m["version"]), m, actor.student_id)
                m.update(status="active", grading_version=version, version=m["version"]+1, updated_at=now)
            else:
                m = {"mistake_id": mistake_id, "student_id": actor.student_id, "attempt_id": attempt["attempt_id"],
                    "exercise_id": ex["exercise_id"], "knowledge_ids": ex["knowledge_ids"], "error_pattern": "答案不等价",
                    "error_analysis": grading["error_analysis"], "status": "active", "annotation": None,
                    "grading_version": version, "version": 1, "created_at": now, "updated_at": now}
            put_entity(db, "mistake", mistake_id, m, actor.student_id)
            emit(db, self.clock, actor, "mistake_created" if not old else "mistake_updated", {"mistake_id": mistake_id, "grading_version": version})
        elif old:
            m = deepcopy(old.data)
            put_entity(db, "mistake_history", mistake_id + ":" + str(m["version"]), m, actor.student_id)
            m.update(status="corrected" if verdict == "correct" else "quarantined", grading_version=version,
                version=m["version"]+1, updated_at=now)
            put_entity(db, "mistake", mistake_id, m, actor.student_id)
            emit(db, self.clock, actor, "mistake_corrected", {"mistake_id": mistake_id, "grading_version": version})
        if version > 1:
            self.invalidate_diagnoses(db, actor, attempt["attempt_id"])
        self.update_completion(db, actor, attempt["assignment_id"])
        emit(db, self.clock, actor, "answer_graded" if version == 1 else "grading_revised",
            {"attempt_id": attempt["attempt_id"], "grading_id": grading["grading_id"], "version": version})
        return {"attempt": self.attempt(db, actor, attempt["attempt_id"])[0], "grading": grading,
            "mistake_id": mistake_id if verdict == "incorrect" else None}

    def revise_grading(self, db, actor, attempt_id, reason, expected_grading_version):
        db.scalar(select(AttemptRow.attempt_id).where(AttemptRow.attempt_id == attempt_id,
            AttemptRow.student_id == actor.student_id).with_for_update())
        attempt, _ = self.attempt(db, actor, attempt_id)
        if attempt["grading_version"] != expected_grading_version:
            raise DomainError("version_conflict", "批改版本已变化")
        return self.perform_grading(db, actor, attempt, expected_grading_version+1, reason)

    def invalidate_diagnoses(self, db, actor, attempt_id):
        attempt = db.get(AttemptRow, attempt_id)
        if not attempt or attempt.student_id != actor.student_id:
            return []
        exercise = get_entity(db, "exercise", attempt.exercise_id, public=True)
        affected = []
        for d in self.all_owned(db, actor, "diagnosis"):
            scope = d.get("scope_knowledge_ids") or [m["knowledge_id"] for m in d.get("mastery", [])]
            if scope and not set(scope) & set(exercise["knowledge_ids"]):
                continue
            if d.get("time_range") and not self.in_date_range(db, actor, [{"submitted_at": attempt.submitted_at}], "submitted_at", d["time_range"]):
                continue
            if d.get("stale"):
                continue
            d["stale"] = True
            put_entity(db, "diagnosis", d["diagnosis_id"], d, actor.student_id)
            affected.append(d["diagnosis_id"])
            emit(db, self.clock, actor, "diagnosis_invalidated", {"diagnosis_id": d["diagnosis_id"], "attempt_id": attempt_id})
        state = self.owned(db, actor, "student_state", actor.student_id)
        if state.get("latest_diagnosis_id") in affected and not state.get("diagnosis_stale"):
            old_version = state["state_version"]
            state.update(diagnosis_stale=True, state_version=old_version+1)
            put_entity(db, "student_state", actor.student_id, state, actor.student_id, old_version)
        return affected

    def update_completion(self, db, actor, assignment_id):
        if not assignment_id: return
        a = self.owned(db, actor, "assignment", assignment_id)
        if a["status"] == "cancelled": return
        done = self.completed_exercise_ids(db, actor, assignment_id) & set(a["exercise_ids"])
        status = "completed" if len(done) == len(a["exercise_ids"]) else "in_progress"
        if a["status"] != status:
            expected = a["version"]
            a.update(status=status, version=expected+1, updated_at=self.clock.now().isoformat())
            put_entity(db, "assignment", assignment_id, a, actor.student_id, expected)
            emit(db, self.clock, actor, "exercise_assignment_updated", {"assignment_id": assignment_id, "version": a["version"]})
        if a["learning_task_id"]:
            task = self.owned(db, actor, "task", a["learning_task_id"])
            all_done = set()
            for other in self.all_owned(db, actor, "assignment"):
                if other["learning_task_id"] == task["task_id"] and other["status"] != "cancelled":
                    all_done |= {(other["assignment_id"], e) for e in self.completed_exercise_ids(db, actor, other["assignment_id"])}
            required = task.get("required_count") or 1
            if task["status"] not in ("completed", "cancelled") and (len(all_done) >= required if task["type"] == "exercise" else bool(all_done)):
                self.complete_task(db, actor, task, "automatic")

    def search_mistakes(self, db, actor, query="", time_range=None, knowledge_ids=None, limit=10,
        cursor=None, error_patterns=None, status=None, retrieval_mode="keyword"):
        values = self.filtered_mistakes(db, actor, time_range, knowledge_ids, status)
        values = [m for m in values if not error_patterns or m["error_pattern"] in error_patterns]
        documents = []
        for mistake in values:
            attempt, _ = self.attempt(db, actor, mistake["attempt_id"])
            exercise = get_entity(db, "exercise", mistake["exercise_id"], public=True)
            documents.append(exercise["question"] + " " + attempt["student_answer"] + " " + (mistake.get("error_analysis") or mistake["error_pattern"]))
        order, _ = catalog_ranking.mistakes(
            db, actor.student_id, query, values, documents, retrieval_mode, self.embedding)
        values, nxt = page([values[i] for i in order], limit, cursor)
        return {"results": [{k: m[k] for k in ("mistake_id", "attempt_id", "knowledge_ids", "error_pattern", "status")}
            | {"summary": m.get("error_analysis") or m["error_pattern"]} for m in values], "next_cursor": nxt}

    def filtered_mistakes(self, db, actor, time_range=None, knowledge_ids=None, status=None):
        values = [m for m in self.all_owned(db, actor, "mistake") if m["status"] in (status or ["active"])
            and (not knowledge_ids or set(knowledge_ids) & set(m["knowledge_ids"]))]
        return self.in_date_range(db, actor, values, "created_at", time_range)

    def get_mistake_details(self, db, actor, mistake_ids):
        check_ids(mistake_ids)
        result = []
        for mid in mistake_ids:
            m = self.owned(db, actor, "mistake", mid)
            attempt, history = self.attempt(db, actor, m["attempt_id"])
            result.append({"mistake": m, "exercise": get_entity(db, "exercise", m["exercise_id"], public=True),
                "attempt": attempt, "grading": history[-1]})
        return {"results": result}

    def get_mistake_statistics(self, db, actor, time_range=None, knowledge_ids=None, limit=10, cursor=None):
        values = self.filtered_mistakes(db, actor, time_range, knowledge_ids)
        by_k = Counter(k for m in values for k in m["knowledge_ids"])
        by_e = Counter(m["error_pattern"] for m in values)
        return {"total": len(values), "by_knowledge": [{"knowledge_id": k, "count": v} for k, v in sorted(by_k.items())],
            "by_error_pattern": [{"error_pattern": k, "count": v} for k, v in sorted(by_e.items())]}

    def update_mistake_annotation(self, db, actor, mistake_id, annotation, expected_version):
        m = self.owned(db, actor, "mistake", mistake_id)
        check_version(m, expected_version)
        put_entity(db, "mistake_history", mistake_id + ":" + str(m["version"]), m, actor.student_id)
        m.update(annotation=annotation, version=m["version"]+1, updated_at=self.clock.now().isoformat())
        put_entity(db, "mistake", mistake_id, m, actor.student_id, expected_version)
        emit(db, self.clock, actor, "mistake_annotation_updated", {"mistake_id": mistake_id, "version": m["version"]})
        return {"mistake": m}

    def get_student_state(self, db, actor, fields=None, knowledge_ids=None, time_range=None, limit=10, cursor=None):
        state = self.owned(db, actor, "student_state", actor.student_id)
        fields = fields if fields is not None else ["profile", "mastery", "preferences"]
        keys = {"student_id", "state_version"}
        if "profile" in fields: keys |= {"grade", "goal", "daily_available_minutes", "latest_diagnosis_id", "diagnosis_stale", "updated_at"}
        if "mastery" in fields: keys.add("mastery")
        if "preferences" in fields: keys.add("preferences")
        result = {"state": {k: v for k, v in state.items() if k in keys}}
        if "mastery" in result["state"] and knowledge_ids:
            result["state"]["mastery"] = [m for m in state["mastery"] if m["knowledge_id"] in knowledge_ids]
        if "diagnoses" in fields:
            diagnoses = self.in_date_range(db, actor, self.all_owned(db, actor, "diagnosis"), "created_at", time_range)
            result["diagnoses"], result["next_cursor"] = page(diagnoses, limit, cursor)
        return result

    def update_learning_preferences(self, db, actor, expected_state_version, **changes):
        if not actor.preferences_authorized:
            raise DomainError("precondition_failed", "更新默认学习偏好需要学生明确授权")
        check_write_scope(actor, "update_learning_preferences", changes)
        state = self.owned(db, actor, "student_state", actor.student_id)
        if state["state_version"] != expected_state_version:
            raise DomainError("version_conflict", "画像版本已变化")
        if (actor.request_scope or {}).get("teaching_preference_only") and "preferences" in changes:
            changes["preferences"] = state["preferences"] | changes["preferences"]
        # Preserve the authoritative preference version; memory must not become its history store.
        history_id = "state_history_" + fingerprint({"student_id": actor.student_id, "version": state["state_version"]})
        put_entity(db, "student_state_history", history_id, state, actor.student_id)
        state.update(changes, state_version=state["state_version"]+1, updated_at=self.clock.now().isoformat())
        put_entity(db, "student_state", actor.student_id, state, actor.student_id, expected_state_version)
        emit(db, self.clock, actor, "learning_preferences_updated", {"state_version": state["state_version"]})
        return {"state": state}

    def get_learning_plan(self, db, actor, plan_id=None, status=None, include_versions=False, limit=10, cursor=None):
        values = [p for p in self.all_owned(db, actor, "plan") if (not plan_id or p["plan_id"] == plan_id)
            and (not status or p["status"] in status)]
        if include_versions: values += [p for p in self.all_owned(db, actor, "plan_history") if not plan_id or p["plan_id"] == plan_id]
        values, nxt = page(values, limit, cursor)
        return {"plans": values, "next_cursor": nxt}

    def get_learning_tasks(self, db, actor, plan_id=None, task_ids=None, time_range=None, status=None, limit=10, cursor=None):
        today = self.today(db, actor)
        values = self.all_owned(db, actor, "task")
        for task in values:
            if task["date"] < today and task["status"] in ("pending", "in_progress"):
                old = task["version"]
                task.update(status="overdue", version=old+1)
                put_entity(db, "task", task["task_id"], task, actor.student_id, old)
                emit(db, self.clock, actor, "learning_task_overdue", {"task_id": task["task_id"], "version": task["version"]})
        values = [t for t in values if (not plan_id or t["plan_id"] == plan_id)
            and (not task_ids or t["task_id"] in task_ids) and (not status or t["status"] in status)]
        values = self.in_date_range(db, actor, values, "date", time_range)
        values, nxt = page(sorted(values, key=lambda t: (t["date"], t["task_id"])), limit, cursor)
        return {"tasks": values, "next_cursor": nxt}

    def get_learning_progress(self, db, actor, plan_id=None, as_of=None, time_range=None):
        as_of = as_of or self.today(db, actor)
        tasks = self.in_date_range(db, actor, self.all_owned(db, actor, "task"), "date", time_range)
        tasks = [t for t in tasks if t["status"] != "cancelled" and (not plan_id or t["plan_id"] == plan_id)]
        due = [t for t in tasks if t["date"] <= as_of]
        completed = [t for t in due if t["status"] == "completed"]
        counts = Counter(t["date"] for t in tasks)
        return {"as_of": as_of, "plan_id": plan_id, "due_count": len(due), "completed_count": len(completed),
            "completion_rate": len(completed)/len(due) if due else None,
            "overdue_count": sum(t["date"] < as_of and t["status"] != "completed" for t in due),
            "future_count": len(tasks)-len(due), "by_date": [{"date": d, "total": n,
                "completed": sum(t["status"] == "completed" and t["date"] == d for t in tasks)} for d, n in sorted(counts.items())],
            "mastery_note": "完成率表示任务进度，不表示知识掌握率。"}

    def complete_task(self, db, actor, task, source):
        old = task["version"]
        put_entity(db, "task_history", task["task_id"] + ":" + str(old), task, actor.student_id)
        task.update(status="completed", completion_source=source, completion_at=self.clock.now().isoformat(), version=old+1)
        put_entity(db, "task", task["task_id"], task, actor.student_id, old)
        emit(db, self.clock, actor, "learning_task_completed", {"task_id": task["task_id"], "version": task["version"]})

    def confirm_task_completion(self, db, actor, task_id, confirmation, expected_version):
        if not actor.confirmation_authorized or not confirmation.strip():
            raise DomainError("precondition_failed", "需要学生明确确认")
        task = self.owned(db, actor, "task", task_id)
        check_version(task, expected_version)
        if task["type"] in ("exercise", "test") or task["status"] == "cancelled":
            raise DomainError("precondition_failed", "该任务由有效作答自动确认，或已取消")
        if task["status"] != "completed": self.complete_task(db, actor, task, "student")
        return {"task": task}
