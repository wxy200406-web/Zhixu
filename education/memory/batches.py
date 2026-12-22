"""One durable FIFO of completed turns per student, with a delayed job for the tail."""
from copy import deepcopy
from datetime import timedelta

from sqlalchemy import select

from education.business.common import emit, enqueue, fingerprint
from education.core.budget import ModelBudget
from education.core.types import Actor, DomainError
from education.infrastructure.database import Entity, JobRow, get_entity, put_entity
from education.memory.extractor import usage
from education.memory.layered import append_records, infer
from education.memory.models import MemorySource
from education.memory.needs import scenarios_for
from education.memory.retrieval import MemoryRetrieval
from education.memory.snapshots import aware


def cursor(db, sid):
    db.scalar(select(Entity).where(Entity.kind=="student", Entity.entity_id==sid).with_for_update())
    if not db.get(Entity, ("memory_cursor", sid)):
        return dict(processed=0, pending=[], overlap=[], job_id=None)
    return deepcopy(get_entity(db, "memory_cursor", sid, sid))


def schedule(db, clock, cfg, sid, state, *, flush=False):
    pending = state["pending"]
    if pending:
        first, assistant = pending[0]
        due = aware(get_entity(db, "message", assistant, sid)["created_at"]) + timedelta(hours=cfg.memory_batch_hours)
        # SQLite stores JobRow wall times without offsets. Match the worker's clock.
        due = due.astimezone(clock.now().tzinfo)
        if flush or len(pending) >= cfg.memory_batch_size:
            due = clock.now()
        if not state["job_id"]:
            state["job_id"] = enqueue(db, clock, "memory_batch", {"student_id":sid},
                                      "memory_batch:"+first, scheduled_at=due)
        else:
            job = db.get(JobRow, state["job_id"], with_for_update=True)
            if job.status == "failed":
                job.status, job.retry_count = "pending", 0
                due = clock.now()
            if job.status == "pending" and (flush or not job.retry_count):
                job.scheduled_at = due
    put_entity(db, "memory_cursor", sid, state, sid)


def register_turn(db, clock, cfg, actor, assistant_id):
    sid = actor.student_id
    user_id = db.scalars(select(Entity.entity_id).where(Entity.kind=="message", Entity.student_id==sid,
        Entity.data["run_id"].as_string()==actor.run_id, Entity.data["role"].as_string()=="user")).one()
    state = cursor(db, sid)
    if db.get(MemorySource, user_id) or any(p[0]==user_id for p in state["pending"]):
        return
    state["pending"].append([user_id, assistant_id])
    schedule(db, clock, cfg, sid, state)


def request_flush(db, clock, cfg, sid, message_ids):
    state = cursor(db, sid)
    if not set(message_ids) <= {p[0] for p in state["pending"][:cfg.memory_batch_size]}:
        raise DomainError("invalid_input", "只能提前处理当前待提取批次中的完整交互")
    schedule(db, clock, cfg, sid, state, flush=True)
    return {"task_id":state["job_id"], "status":"queued"}


def turn(db, sid, pair):
    user, assistant = [get_entity(db, "message", mid, sid) for mid in pair]
    if (user["role"]!="user" or assistant["role"]!="assistant" or not user.get("run_id")
            or user["run_id"]!=assistant["run_id"] or user["session_id"]!=assistant["session_id"]):
        raise DomainError("validation_failed", "记忆轮次不完整")
    return {"user":{"id":pair[0], "content":user["content"]},
            "assistant":{"id":pair[1], "content":assistant["content"]},
            "scenarios":scenarios_for(user["content"])}


def check_job(worker, job, token, state):
    cfg = worker.memory.settings
    if (not cfg.memory_enabled or not worker.owns_lease(job, token)
            or state["job_id"]!=job.task_id or not state["pending"]):
        raise DomainError("version_conflict", "记忆批次或租约已变化")


async def process(worker, task_id, token):
    cfg = worker.memory.settings
    with worker.database.transaction() as db:
        job = db.get(JobRow, task_id)
        sid = job.payload["student_id"]
        actor = Actor(sid, role="memory_worker")
        state = get_entity(db, "memory_cursor", sid, sid)
        check_job(worker, job, token, state)
        pairs = state["pending"][:cfg.memory_batch_size]
        previous = state["overlap"][-cfg.memory_overlap_size:] if cfg.memory_overlap_size else []
        overlap = [turn(db, sid, p) for p in previous]
        batch = [turn(db, sid, p) for p in pairs]
        query = "\n".join(t[role]["content"] for t in batch for role in ("user", "assistant"))
        reader = MemoryRetrieval(worker.memory_lifecycle, worker.services.embedding)
        recalled, trace = reader.retrieve(db, sid, query)
        existing = [dict(layer=m.layer or "L3", content=m.content, scenarios=m.scenarios,
                         event_at=m.event_at, scope=m.scope if not m.layer else None) for m in recalled]
        versions = [(m.memory_id, m.version) for m in recalled]

    budget = ModelBudget(max_calls=1, max_tokens=cfg.memory_max_tokens, seconds=145)
    records = await infer(worker.llm, budget, existing, overlap, batch)

    with worker.database.transaction() as db:
        state = cursor(db, sid)
        job = db.get(JobRow, task_id, with_for_update=True)
        check_job(worker, job, token, state)
        if (state["pending"][:len(pairs)] != pairs or batch != [turn(db, sid, p) for p in pairs]
                or (previous and (state["overlap"][-len(previous):] != previous
                                  or overlap != [turn(db, sid, p) for p in previous]))):
            raise DomainError("version_conflict", "提取期间轮次已变更")
        for mid, version in versions:
            worker.memory_lifecycle.read_current(db, actor, mid, version)
        ids = [p[0] for p in pairs]
        event = emit(db, worker.clock, actor, "memory_batch_extracted",
                     dict(message_ids=ids, usage=usage(budget), retrieval=trace), source="memory")
        # Overlap is evidence, not new work. Only new turns get processing receipts.
        evidence_ids = set(ids).union(user_id for user_id, _ in previous)
        written = append_records(db, actor, worker.memory_lifecycle, records, evidence_ids, event["event_id"])
        for mid in ids:
            row = db.get(Entity, ("message", mid))
            db.add(MemorySource(source_id=mid, student_id=sid, source_version=row.version,
                source_hash=fingerprint(row.data), processed_at=worker.clock.now(),
                result={"event_id":event["event_id"], "memory_ids":[i for i,r in zip(written, records) if mid in r.source_ids]}))
        state["processed"] += len(pairs)
        state["overlap"] = (state["overlap"] + pairs)[-cfg.memory_overlap_size:] if cfg.memory_overlap_size else []
        state["pending"] = state["pending"][len(pairs):]
        state["job_id"] = None
        schedule(db, worker.clock, cfg, sid, state)
        if getattr(worker.services, "faults", None):
            worker.services.faults.before_worker_commit(job)
        if not worker.owns_lease(job, token):
            raise DomainError("version_conflict", "记忆提交租约已失效")
        job.status, job.locked_by, job.lease_until, job.error = "success", None, None, None
    return {"task_id":task_id, "status":"success"}
