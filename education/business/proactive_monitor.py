"""Derive candidate needs from current business evidence."""
from collections import defaultdict
from datetime import datetime, timedelta

from education.business.proactive_rules import close_need, open_task, save_need
from education.infrastructure.database import get_entity, list_entities


def graded_attempts(db, services, actor, now):
    earliest = now - timedelta(days=14)
    for attempt in services.attempt_history(db, actor):
        observed = datetime.fromisoformat(attempt["submitted_at"])
        if earliest <= observed <= now and attempt["eligible_for_diagnosis"] and attempt["grading_status"] == "graded":
            grading = services.get_attempt(db, actor, attempt["attempt_id"])["gradings"][0]
            exercise = get_entity(db, "exercise", attempt["exercise_id"], public=True)
            yield observed, grading, exercise


def grading_ref(grading):
    return {"kind": "grading", "id": grading["grading_id"], "version": grading["version"],
        "attempt_id": grading["attempt_id"]}


def observe_grading(db, services, actor, now, event=None):
    week_ago = now - timedelta(days=7)
    expiry = now + timedelta(days=7)
    errors, comparisons = defaultdict(list), defaultdict(lambda: ([], []))
    event_id = event.event_id if event else None
    for observed, grading, exercise in graded_attempts(db, services, actor, now):
        recent = observed >= week_ago
        for knowledge_id in grading["knowledge_ids"]:
            if recent and grading["correctness"] == "incorrect":
                errors[knowledge_id].append(grading_ref(grading))
            if exercise.get("difficulty") is not None:
                comparisons[(knowledge_id, exercise["difficulty"])][int(recent)].append(grading)

    seen = set()
    for knowledge_id, references in errors.items():
        if len(references) >= 3:
            seen.add(save_need(db, actor, "repeated_error", {"knowledge_id": knowledge_id},
                references, now, expiry, "最近七天该知识点至少有三次独立、有效的错误作答", event_id))
    for (knowledge_id, difficulty), (older, recent) in comparisons.items():
        if len(older) < 3 or len(recent) < 3:
            continue
        earlier_rate = sum(row["correctness"] == "correct" for row in older) / len(older)
        recent_rate = sum(row["correctness"] == "correct" for row in recent) / len(recent)
        if earlier_rate - recent_rate >= 1 / 3:
            seen.add(save_need(db, actor, "performance_decline", {"knowledge_id": knowledge_id, "difficulty": difficulty},
                [grading_ref(row) for row in older + recent], now, expiry,
                "同知识点和难度的两段七天记录各有至少三次作答，近期正确率下降至少三分之一", event_id))
    for need in list_entities(db, "candidate_need", actor.student_id):
        if need["need_type"] in {"repeated_error", "performance_decline"} and need["need_id"] not in seen:
            close_need(db, actor, need["need_id"], "resolved")
    return bool(seen)


def observe_schedule(db, actor, now):
    today = now.date()
    tomorrow = (today + timedelta(days=1)).isoformat()
    earliest = (today - timedelta(days=7)).isoformat()
    tasks = list_entities(db, "task", actor.student_id)
    plans = {plan["plan_id"] for plan in list_entities(db, "plan", actor.student_id) if plan["status"] == "active"}
    assigned = {row["learning_task_id"] for row in list_entities(db, "assignment", actor.student_id)
        if row["status"] != "cancelled"}
    past = defaultdict(list)
    seen = set()
    for task in tasks:
        reference = {"kind": "task", "id": task["task_id"], "version": task["version"]}
        if task["date"] == tomorrow and open_task(task) and task["type"] == "exercise" and task["task_id"] not in assigned:
            seen.add(save_need(db, actor, "anticipatory", {"task_id": task["task_id"], "date": tomorrow},
                [reference], now, now + timedelta(days=1), "次日练习任务尚无有效习题分配"))
        if earliest <= task["date"] < today.isoformat() and task["plan_id"] in plans and task["status"] != "cancelled":
            past[task["plan_id"]].append((reference, task["status"] == "completed"))
    for plan_id, observations in past.items():
        if len(observations) >= 3 and sum(done for _, done in observations) * 2 <= len(observations):
            seen.add(save_need(db, actor, "plan_deviation", {"plan_id": plan_id},
                [ref for ref, _ in observations], now, now + timedelta(days=2),
                "过去七天至少三项计划任务已到期，当前完成率不超过一半"))
    for need in list_entities(db, "candidate_need", actor.student_id):
        if need["need_type"] in {"anticipatory", "plan_deviation"} and need["need_id"] not in seen:
            close_need(db, actor, need["need_id"], "resolved")
    return bool(seen)
