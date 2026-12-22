"""Optional bounded policy review. The model selects among program-owned choices."""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from education.business.common import fingerprint
from education.core.budget import ModelBudget
from education.core.types import Actor, DomainError
from education.infrastructure.database import Entity, JobRow, put_entity
from education.memory.extractor import parse_reply


class PolicyChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    choice: Literal["propose", "observe", "defer"]
    reason: str = Field(min_length=1, max_length=300)


async def review(worker, task_id, token):
    manager = worker.proactive.actions
    with worker.database.transaction() as db:
        job = db.get(JobRow, task_id)
        if not worker.owns_lease(job, token):
            return {"task_id": task_id, "status": "lost_lease"}
        actor = Actor(job.payload["student_id"], role="policy")
        zone = worker.proactive.lock_student(db, actor.student_id)
        now = worker.clock.now().astimezone(zone)
        settings = worker.proactive.preferences(db, actor.student_id)
        day = job.payload["day"]
        draft = job.payload["draft"]
        need = db.get(Entity, ("candidate_need", draft["need_id"]))
        receipt_id = fingerprint([actor.student_id, day])
        candidate, _ = manager.candidate(db, actor, need.data, settings, now) if need and need.student_id == actor.student_id else (None, None)
        if (not worker.proactive.settings.proactive_enabled or settings["version"] != job.payload["version"]
                or settings["action_policy"] != "model" or now.date().isoformat() != day or candidate != draft
                or db.get(Entity, ("proactive_policy_receipt", receipt_id)) or getattr(worker.llm, "configured", True) is False):
            job.status, job.locked_by, job.lease_until = "success", None, None
            return {"task_id": task_id, "status": "success"}
        job_version = settings["version"]
        facts = {"need_type": need.data["need_type"], "current_independent_errors": len(need.data["evidence_refs"]),
            "knowledge_ids": draft["knowledge_ids"], "estimated_minutes": draft["estimated_minutes"]}
        put_entity(db, "proactive_policy_receipt", receipt_id, {"date": day, "need_id": need.entity_id,
            "status": "started"}, actor.student_id)
    budget = ModelBudget(max_calls=1, max_tokens=3500, seconds=60)
    choice, reason = "observe", "provider_unavailable"
    try:
        reply = await budget.complete(worker.llm, [
            {"role": "system", "content": "你是高中数学学习策略评审者。系统已核对一组同知识点的错误作答，"
                "候选方案是一道从未做过的同知识点题目，只有学生批准后才会分配。"
                "比较继续观察、延后和展示这道题的建议。仅返回符合以下结构的 JSON。"
                + json.dumps(PolicyChoice.model_json_schema(), ensure_ascii=False)},
            {"role": "user", "content": json.dumps(facts, ensure_ascii=False)}
        ], [], 400)
        result = parse_reply(reply, PolicyChoice)
        choice, reason = result.choice, result.reason.strip()
    except DomainError as exc:
        reason = exc.code
    with worker.database.transaction() as db:
        job = db.scalar(select(JobRow).where(JobRow.task_id == task_id).with_for_update())
        if not worker.owns_lease(job, token):
            return {"task_id": task_id, "status": "lost_lease"}
        worker.proactive.lock_student(db, actor.student_id)
        now = worker.clock.now().astimezone(zone)
        settings = worker.proactive.preferences(db, actor.student_id)
        need = db.get(Entity, ("candidate_need", draft["need_id"]))
        candidate, _ = manager.candidate(db, actor, need.data, settings, now) if need and need.student_id == actor.student_id else (None, None)
        if (worker.proactive.settings.proactive_enabled and settings["version"] == job_version
                and now.date().isoformat() == day and candidate == draft):
            manager.decision(db, actor, need.data, choice, reason, settings)
            if choice == "propose":
                manager.propose(db, actor, need.data, draft, settings, now)
        else:
            choice, reason = "observe", "input_changed"
        put_entity(db, "proactive_policy_receipt", receipt_id, {"date": day, "need_id": draft["need_id"],
            "status": choice, "reason": reason, "calls": budget.calls,
            "input_tokens": budget.input_tokens if budget.usage_known else None,
            "output_tokens": budget.output_tokens if budget.usage_known else None}, actor.student_id)
        job.status, job.locked_by, job.lease_until = "success", None, None
    return {"task_id": task_id, "status": "success"}
