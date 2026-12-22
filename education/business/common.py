import hashlib
import json
from copy import deepcopy

from sqlalchemy import select

from education.core.types import DomainError, uid
from education.infrastructure.database import (Entity, EventRow, Idempotency, JobRow,
    get_entity, list_entities, put_entity)


class PartialResult(dict):
    def __init__(self, data, unresolved):
        super().__init__(data)
        self.unresolved = unresolved


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def once(db, actor, operation, key, payload, fn):
    if not key or len(key) > 200:
        raise DomainError("invalid_input", "幂等键必填，最长200字符")
    # Serialize writes for the same student in PostgreSQL. SQLite serializes writers.
    db.scalar(select(Entity).where(Entity.kind == "student", Entity.entity_id == actor.student_id).with_for_update())
    identity = (actor.student_id, operation, key)
    saved = db.get(Idempotency, identity)
    digest = fingerprint(payload)
    if saved:
        if saved.fingerprint != digest:
            raise DomainError("duplicate_conflict", "同一幂等键不能用于不同请求内容")
        return deepcopy(saved.result)
    result = fn()
    db.add(Idempotency(student_id=actor.student_id, operation=operation, key=key,
        fingerprint=digest, result=deepcopy(result)))
    db.flush()
    return result


def enqueue(db, clock, task_type, payload, key, *, scheduled_at=None):
    task_id = uid("job")
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    db.execute(insert(JobRow).values(task_id=task_id, task_type=task_type, payload=payload,
        idempotency_key=key, status="pending", retry_count=0, max_retries=3,
        scheduled_at=scheduled_at or clock.now()).on_conflict_do_nothing(index_elements=["idempotency_key"]))
    row = db.scalar(select(JobRow).where(JobRow.idempotency_key == key))
    if row.task_type != task_type or row.payload != payload:
        raise DomainError("duplicate_conflict", "后台任务幂等键对应不同类型或内容")
    return row.task_id


def emit(db, clock, actor, event_type, payload, source="business"):
    event_id = uid("event")
    data = {"event_id": event_id, "event_type": event_type, "student_id": actor.student_id,
        "timestamp": clock.now().isoformat(), "source": source, "run_id": actor.run_id,
        "payload": payload, "schema_version": 1, "dispatch_status": "pending"}
    db.add(EventRow(event_id=event_id, student_id=actor.student_id, data=data, dispatched=False))
    db.flush()
    enqueue(db, clock, "dispatch_event", {"event_id": event_id}, "dispatch:" + event_id)
    return data


def page(items, limit=10, cursor=None):
    try:
        offset = int(cursor or 0)
        if offset < 0: raise ValueError()
    except ValueError:
        raise DomainError("invalid_input", "无效分页游标") from None
    limit = min(max(limit, 1), 100)
    return items[offset:offset+limit], str(offset+limit) if len(items) > offset+limit else None


def check_ids(ids):
    if not ids or len(ids) > 20 or len(set(ids)) != len(ids):
        raise DomainError("invalid_input", "ID 数量应为1至20，且不能重复")


def check_version(data, expected):
    if expected != data.get("version", 1):
        raise DomainError("version_conflict", "数据版本已变更，请重新读取")
