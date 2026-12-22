from sqlalchemy import select

from education.memory.lifecycle import MemoryLifecycle
from education.memory.models import MemoryDependency
from education.memory.batches import request_flush
from education.memory.layered import Record, append_records
from education.business.common import emit, fingerprint, once
from education.core.types import DomainError, uid
from education.infrastructure.database import (Entity, append_message,
                                               get_entity, put_entity)
from education.memory.snapshots import aware, snapshot
from education.memory.models import MemoryEvidence, MemoryItem, MemoryRevision, MemorySource


class MemoryService:
    def __init__(self, clock, settings):
        self.clock, self.settings = clock, settings

    def require_enabled(self):
        if not self.settings.memory_enabled:
            raise DomainError("precondition_failed", "长期记忆功能尚未启用")

    def owned(self, db, actor, memory_id):
        item = db.scalar(select(MemoryItem).where(MemoryItem.memory_id == memory_id,
            MemoryItem.student_id == actor.student_id))
        if not item:
            raise DomainError("forbidden_or_not_found", "记录不存在或无权访问")
        return item

    def list(self, db, actor, limit=20, offset=0):
        self.require_enabled()
        items = list(db.scalars(select(MemoryItem).where(MemoryItem.student_id == actor.student_id)
            .order_by(MemoryItem.created_at, MemoryItem.memory_id).offset(offset).limit(limit+1)))
        return {"memories": [snapshot(m) for m in items[:limit]],
            "next_offset": offset+limit if len(items) > limit else None, "purpose": "owner_management"}

    def detail(self, db, actor, memory_id):
        self.require_enabled()
        item = self.owned(db, actor, memory_id)
        revisions = list(db.scalars(select(MemoryRevision).where(MemoryRevision.memory_id == memory_id,
            MemoryRevision.student_id == actor.student_id).order_by(MemoryRevision.version)))
        evidence = []
        for row in db.scalars(select(MemoryEvidence).where(MemoryEvidence.memory_id == memory_id,
                MemoryEvidence.student_id == actor.student_id).order_by(MemoryEvidence.evidence_id)):
            source = get_entity(db, "message", row.source_id, actor.student_id)
            raw = db.get(Entity, ("message", row.source_id))
            loc = row.locator
            valid = row.validity == "valid" and raw.version == row.source_version and (
                source["content"][loc["start"]:loc["end"]] == loc["quote"])
            evidence.append({"evidence_id": row.evidence_id, "memory_version": row.memory_version,
                "source_type": row.source_type, "source_id": row.source_id, "source_version": row.source_version,
                "locator": loc, "relation": row.relation, "validity": row.validity if valid else "stale",
                "session_id": source["session_id"], "observed_at": aware(row.observed_at).isoformat()})
        lifecycle = MemoryLifecycle(self.clock, self.settings)
        for ref in db.scalars(select(MemoryDependency).where(MemoryDependency.memory_id == memory_id,
                MemoryDependency.student_id == actor.student_id).order_by(MemoryDependency.evidence_id)):
            projection = lifecycle.source_projection(db, ref)
            evidence.append({"evidence_id": ref.evidence_id, "memory_version": ref.memory_version,
                "source_type": ref.source_type, "source_id": ref.source_id, "source_version": ref.source_version,
                "relation": ref.relation, "validity": ref.validity if projection else "stale",
                "observed_at": aware(ref.observed_at).isoformat(), "projection": projection,
                "historical_projection": ref.locator.get("projection") if not projection else None})
        current = snapshot(item)
        current["usable_now"] = lifecycle.usable(db, item, allow_candidates=True)
        current["uncertain"] = current["uncertain"] or not current["usable_now"]
        return {"memory": current, "revisions": [{"version": r.version, "operation": r.operation,
            "actor": r.actor, "source_event_id": r.source_event_id, "reason": r.reason,
            "created_at": aware(r.created_at).isoformat(), "snapshot": r.snapshot} for r in revisions],
            "evidence": evidence, "purpose": "owner_management"}

    def validate_sources(self, db, actor, message_ids):
        if not message_ids or len(message_ids) > 20 or len(set(message_ids)) != len(message_ids):
            raise DomainError("invalid_input", "来源应为1至20条不重复的本人用户消息")
        get_entity(db, "student", actor.student_id, actor.student_id)
        for message_id in message_ids:
            message = get_entity(db, "message", message_id, actor.student_id)
            if message.get("role") != "user":
                raise DomainError("invalid_input", "仅提取原始用户消息")
            row = db.get(Entity, ("message", message_id))
            done = db.get(MemorySource, message_id)
            digest = fingerprint(message)
            if done:
                if done.student_id != actor.student_id or done.source_version != row.version or done.source_hash != digest:
                    raise DomainError("version_conflict", "已处理原文发生变化，需来源重评")

    def request_extraction(self, db, actor, message_ids, idempotency_key):
        self.require_enabled()
        self.validate_sources(db, actor, message_ids)
        def write():
            return request_flush(db, self.clock, self.settings, actor.student_id, message_ids)
        return once(db, actor, "memory_extraction", idempotency_key, {"message_ids": sorted(message_ids)}, write)

    def retire(self, db, actor, item, expected_version, event_id, reason):
        if item.status not in ("active","candidate"):
            raise DomainError("version_conflict", "该记忆已失效")
        # Free a preference key for a later explicit statement. Preserve the historical row.
        if item.layer in ("L1","L2"):
            item.content_key = fingerprint(["retired", item.memory_id])
        lifecycle = MemoryLifecycle(self.clock, self.settings)
        lifecycle.revise(db, actor, item, expected_version, "INVALIDATE", event_id, reason,
                         {"status":"invalidated","activity":"normal"}, carry=False)
        return lifecycle

    def delete(self, db, actor, memory_id, expected_version, idempotency_key):
        self.require_enabled()
        item = self.owned(db, actor, memory_id)
        def write():
            event = emit(db, self.clock, actor, "memory_deletion_requested", {"memory_id":memory_id})
            self.retire(db, actor, item, expected_version, event["event_id"], "用户主动删除")
            return {"memory_id":memory_id, "version":item.version, "status":item.status}
        return once(db, actor, "memory_delete", idempotency_key,
                    {"memory_id":memory_id, "expected_version":expected_version}, write)

    def correct(self, db, actor, memory_id, content, expected_version, idempotency_key):
        self.require_enabled()
        # Check ownership even on an idempotent retry.
        self.owned(db, actor, memory_id)
        def write():
            item = self.owned(db, actor, memory_id)
            if item.version != expected_version:
                raise DomainError("version_conflict", "记忆版本已变化")
            session_id, message_id = uid("memory_correction"), uid("message")
            now = self.clock.now()
            put_entity(db, "session", session_id, {"session_id": session_id, "student_id": actor.student_id,
                "active_execution_id": None, "purpose": "memory_correction", "created_at": now.isoformat()}, actor.student_id)
            append_message(db, {"message_id": message_id, "student_id": actor.student_id,
                "session_id": session_id, "role": "user", "content": content, "created_at": now.isoformat(), "run_id": None})
            event = emit(db, self.clock, actor, "memory_correction_requested",
                {"memory_id": memory_id, "version": expected_version, "message_ids": [message_id]})
            if len(content) > 2000:
                raise DomainError("invalid_input", "单条记忆正文最多2000字符")
            lifecycle = self.retire(db, actor, item, expected_version, event["event_id"], "用户主动更正")
            record = Record(content=content, layer=item.layer or "L3", scenarios=item.scenarios or [],
                            source_ids=[message_id])
            replacement, = append_records(db, actor, lifecycle, [record], [message_id], event["event_id"])
            return {"memory_id":memory_id, "version":item.version, "replacement_id":replacement,
                    "message_id":message_id, "event_id":event["event_id"], "status":"corrected"}
        return once(db, actor, "memory_correction", idempotency_key, {"memory_id": memory_id,
            "content": content, "expected_version": expected_version}, write)
