"""Shared reminder windows, task eligibility and candidate need transitions."""
from datetime import datetime, time, timedelta

from education.business.common import fingerprint
from education.infrastructure.database import Entity, put_entity

OPEN_TASKS = {"pending", "in_progress", "overdue"}


def open_task(task):
    return task["status"] in OPEN_TASKS and not task.get("needs_replanning")


def allowed_time(now, preferences):
    start, end = preferences["quiet_start_minute"], preferences["quiet_end_minute"]
    minute = now.hour * 60 + now.minute
    quiet = start <= minute < end if start <= end else minute >= start or minute < end
    if not quiet:
        return now
    day = now.date() + timedelta(days=int(start > end and minute >= start))
    return datetime.combine(day, time(*divmod(end, 60)), now.tzinfo)


def save_need(db, actor, kind, scope, evidence, now, expiry, reason, event_id=None):
    identity = "need_" + fingerprint([actor.student_id, kind, scope])
    row = db.get(Entity, ("candidate_need", identity))
    if row and row.data["status"] == "observing" and row.data["evidence_refs"] == evidence:
        return identity
    value = {"need_id": identity, "need_type": kind, "scope": scope,
        "status": "observing", "description": reason, "evidence_refs": evidence,
        "source_event_id": event_id, "detected_at": row.data["detected_at"] if row else now.isoformat(),
        "last_seen_at": now.isoformat(), "expires_at": expiry.isoformat(), "version": row.version + 1 if row else 1}
    put_entity(db, "candidate_need", identity, value, actor.student_id)
    return identity


def close_need(db, actor, identity, status):
    row = db.get(Entity, ("candidate_need", identity))
    if row and row.student_id == actor.student_id and row.data["status"] == "observing":
        put_entity(db, "candidate_need", identity, dict(row.data, status=status, version=row.version + 1), actor.student_id)
