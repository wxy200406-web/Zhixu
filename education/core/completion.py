"""Registered completion predicates; model-supplied strings cannot mark success."""
from copy import deepcopy
import re

from education.core.types import DomainError
from education.infrastructure.database import Entity, get_entity, put_entity

CRITERIA = {
    "assignment_saved": {"assign_exercises", "update_exercise_assignment"},
    "grading_saved": {"grade_attempt", "revise_grading"},
    "diagnosis_saved": {"diagnose_student"},
    "plan_saved": {"save_learning_plan"},
    "tasks_saved": {"save_learning_tasks", "generate_daily_tasks"},
    "annotation_saved": {"update_mistake_annotation"},
    "preferences_updated": {"update_learning_preferences"},
    "knowledge_read": {"get_knowledge_detail"},
    "progress_read": {"get_learning_progress"},
}
REQUIRED_ARTIFACT = {"assignment_saved": "Assignment", "grading_saved": "Attempt", "diagnosis_saved": "Diagnosis",
    "plan_saved": "LearningPlan", "tasks_saved": "LearningTask", "annotation_saved": "Mistake", "preferences_updated": "StudentState"}


def requested_count(goal):
    match = re.search(r"([0-9]+|[一二两三四五六七八九十])(?:道|题)", goal)
    if not match:
        return None
    value = match[1]
    return int(value) if value.isdigit() else {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}[value]


def parse_criterion(value):
    parts = value.split("|")
    if parts[0] not in CRITERIA:
        return None, {}
    constraints = {}
    for part in parts[1:]:
        key, separator, argument = part.partition("=")
        if not separator or key not in ("count", "knowledge") or key in constraints:
            return None, {}
        if key == "count":
            if not argument.isdigit() or not 1 <= int(argument) <= 100:
                return None, {}
            constraints[key] = int(argument)
        else:
            if not re.fullmatch(r"K[0-9]+(?:,K[0-9]+)*", argument):
                return None, {}
            constraints[key] = argument.split(",")
    return parts[0], constraints


class CompletionChecker:
    def satisfied(self, db, actor, criterion, task, execution, evidence, result):
        name, constraints = parse_criterion(criterion)
        if name is None or not set(evidence["tools"]) & CRITERIA[name]:
            return False
        refs = task["artifact_refs"]
        if name in REQUIRED_ARTIFACT and not any(r["entity_type"] == REQUIRED_ARTIFACT[name] for r in refs):
            return False
        knowledge = set(constraints.get("knowledge", re.findall(r"K[0-9]+", task["goal"])))
        if name == "assignment_saved":
            ids = set()
            for ref in refs:
                if ref["entity_type"] != "Assignment":
                    continue
                assignment = get_entity(db, "assignment", ref["entity_id"], actor.student_id)
                if assignment["status"] == "cancelled" or assignment["version"] != ref["version"]:
                    return False
                for eid in assignment["exercise_ids"]:
                    exercise = get_entity(db, "exercise", eid, public=True)
                    eligible = exercise["verification_status"] == "approved" and exercise["index_status"] == "ready" or (
                        exercise["verification_status"] == "validated" and exercise.get("owner_student_id") == actor.student_id)
                    if not eligible or knowledge and not knowledge <= set(exercise["knowledge_ids"]):
                        return False
                    ids.add(eid)
            count = constraints.get("count") or requested_count(task["goal"]) or requested_count(execution["goal"])
            if count is not None and len(ids) != count:
                return False
        elif name == "knowledge_read" and knowledge:
            if not knowledge <= {r.get("knowledge_id") for r in (result or {}).get("results", [])}:
                return False
        return True

    def active(self, db, actor):
        if not actor.session_id: return None
        session = get_entity(db, "session", actor.session_id, actor.student_id)
        eid = session.get("active_execution_id")
        return get_entity(db, "execution", eid, actor.student_id) if eid else None

    def before(self, db, actor, module):
        execution = self.active(db, actor)
        if not execution or execution["status"] != "running": return
        candidates = [t for t in execution["tasks"] if t.get("business") == module and t["status"] != "success"]
        successful = {t["id"] for t in execution["tasks"] if t["status"] == "success"}
        if candidates and not any(set(t["dependencies"]) <= successful for t in candidates):
            raise DomainError("dependency_failed", "当前业务依赖的子任务尚未满足完成条件", suggested_tools=["get_task_plan"])

    def after(self, db, actor, module, tool, refs, result_id, result=None):
        execution = self.active(db, actor)
        if not execution or execution["status"] != "running": return
        successful = {t["id"] for t in execution["tasks"] if t["status"] == "success"}
        changed = False
        for task in execution["tasks"]:
            if task.get("business") != module or task["status"] == "success" or not set(task["dependencies"]) <= successful: continue
            key = execution["execution_id"] + ":" + task["id"]
            row = db.get(Entity, ("execution_evidence", key))
            evidence = deepcopy(row.data) if row else {"tools": [], "result_ids": []}
            evidence["tools"] = sorted(set(evidence["tools"]) | {tool})
            evidence["result_ids"].append(result_id)
            put_entity(db, "execution_evidence", key, evidence, actor.student_id)
            task["artifact_refs"] = list({(r["entity_type"], r["entity_id"]): r for r in task["artifact_refs"]+refs}.values())
            criteria = task["completion_criteria"]
            unknown = [c for c in criteria if parse_criterion(c)[0] is None]
            if criteria and not unknown and all(self.satisfied(db, actor, c, task, execution, evidence, result) for c in criteria):
                task["status"], task["unresolved_items"] = "success", []
            else:
                task["status"] = "partial"
                task["unresolved_items"] = ["尚无注册验证器："+c for c in unknown] or ["完成条件尚未全部满足"]
            changed = True
            # One tool result cannot silently complete multiple sibling goals.
            break
        if changed:
            execution["artifact_refs"] = list({(r["entity_type"], r["entity_id"]): r for t in execution["tasks"] for r in t["artifact_refs"]}.values())
            execution["version"] += 1
            if all(t["status"] == "success" for t in execution["tasks"]):
                execution["status"] = "success"
                session = get_entity(db, "session", actor.session_id, actor.student_id)
                session["active_execution_id"] = None
                put_entity(db, "session", actor.session_id, session, actor.student_id)
            put_entity(db, "execution", execution["execution_id"], execution, actor.student_id)

    def revalidate(self, db, actor, execution):
        kinds = {"Assignment": ("assignment", "assignment_id"), "LearningPlan": ("plan", "plan_id"),
            "LearningTask": ("task", "task_id"), "Diagnosis": ("diagnosis", "diagnosis_id")}
        for task in execution["tasks"]:
            for ref in task["artifact_refs"]:
                if ref["entity_type"] not in kinds: continue
                kind, _ = kinds[ref["entity_type"]]
                row = db.get(Entity, (kind, ref["entity_id"]))
                invalid = not row or row.student_id != actor.student_id
                if not invalid:
                    data = row.data
                    invalid = data.get("status") == "cancelled" or data.get("stale") or data.get("needs_replanning") or data.get("version", 1) != ref.get("version", 1)
                if invalid:
                    task["status"] = "partial"
                    task["unresolved_items"] = ["已有产物失效或版本变化，需重新核验："+ref["entity_id"]]
        return execution
