"""Versioned derived evidence, validity fences and bounded invalidation on the existing outbox."""
from copy import deepcopy
import json
import unicodedata

from sqlalchemy import func, select

from education.business.common import emit, enqueue, fingerprint
from education.core.types import Actor, DomainError, uid
from education.infrastructure.database import AttemptRow, DeliveryRow, Entity, EventRow, GradingRow
from education.memory.models import MemoryDependency, MemoryEvidence, MemoryItem, MemoryRevision
from education.memory.snapshots import aware, snapshot


class MemoryLifecycle:
    def __init__(self, clock, settings):
        self.clock, self.settings = clock, settings

    def evidence(self, db, item, version=None):
        version = version or item.version
        return [row for cls in (MemoryEvidence, MemoryDependency) for row in db.scalars(select(cls).where(
            cls.memory_id == item.memory_id, cls.student_id == item.student_id, cls.memory_version == version))]

    def source_projection(self, db, evidence, seen=None):
        if evidence.validity != "valid":
            return None
        sid, identity, version = evidence.student_id, evidence.source_id, evidence.source_version
        if evidence.source_type == "message":
            row = db.get(Entity, ("message", identity))
            if not row or row.student_id != sid or row.version != version or row.data.get("role") != "user": return None
            loc = evidence.locator
            if row.data["content"][loc.get("start", 0):loc.get("end", 0)] != loc.get("quote"): return None
            return {"source_type": "message", "source_id": identity, "source_version": version,
                "content": loc["quote"], "root": ("message", identity)}
        if evidence.source_type in ("grading", "attempt"):
            grading = db.get(GradingRow, identity) if evidence.source_type == "grading" else None
            attempt = db.get(AttemptRow, grading.attempt_id if grading else identity)
            if not attempt or attempt.student_id != sid: return None
            exercise = db.get(Entity, ("exercise", attempt.exercise_id))
            if not exercise or exercise.data["verification_status"] in ("quarantined", "rejected"): return None
            if grading:
                latest = db.scalar(select(func.max(GradingRow.version)).where(GradingRow.attempt_id == attempt.attempt_id))
                if grading.student_id != sid or grading.version != version or latest != version or grading.data["status"] != "graded": return None
                projection = {k: grading.data[k] for k in ("attempt_id", "correctness", "error_pattern", "knowledge_ids", "created_at")}
            elif evidence.source_type == "grading" or version != 1:
                return None
            else:
                projection = {"attempt_id": attempt.attempt_id, "student_answer": attempt.student_answer}
            return {"source_type": evidence.source_type, "source_id": identity, "source_version": version,
                "data": projection, "root": ("attempt", attempt.attempt_id)}
        if evidence.source_type == "memory_revision":
            parent = db.get(MemoryItem, identity)
            if not parent or parent.student_id != sid or parent.version != version or not self.usable(db, parent, allow_candidates=True, seen=seen): return None
            return {"source_type": "memory_revision", "source_id": identity, "source_version": version,
                "content": parent.content, "uncertain": parent.status != "active" or parent.epistemic_type == "hypothesis"}
        if evidence.source_type in ("diagnosis", "business_state"):
            kind = "diagnosis" if evidence.source_type == "diagnosis" else "student_state"
            row = db.get(Entity, (kind, identity))
            if not row or row.student_id != sid or row.version != version or row.data.get("stale"): return None
            return {"source_type": evidence.source_type, "source_id": identity, "source_version": version,
                "data": deepcopy(row.data), "root": (kind, identity)}
        if evidence.source_type == "business_event":
            row = db.get(EventRow, identity)
            if not row or row.student_id != sid or version != 1: return None
            root = ("attempt", row.data["payload"]["attempt_id"]) if row.data["payload"].get("attempt_id") else ("business_event", identity)
            return {"source_type": "business_event", "source_id": identity, "source_version": 1,
                "data": deepcopy(row.data["payload"]), "root": root}
        return None

    def usable(self, db, item, *, allow_candidates=False, seen=None):
        seen = set(seen or ())
        node = (item.memory_id, item.version)
        if node in seen or len(seen) >= 128: return False
        seen.add(node)
        allowed = ("active", "candidate") if allow_candidates else ("active",)
        if item.status not in allowed or item.activity != "normal" or (not allow_candidates and item.epistemic_type == "hypothesis"):
            return False
        if item.valid_until and aware(item.valid_until) <= self.clock.now(): return False
        evidence = self.evidence(db, item)
        if not evidence: return False
        for ref in evidence:
            projected = self.source_projection(db, ref, seen)
            if projected is None or (item.status == "active" and projected.get("uncertain")): return False
        return True

    def read_current(self, db, actor, memory_id, version=None):
        item = db.scalar(select(MemoryItem).where(MemoryItem.memory_id == memory_id, MemoryItem.student_id == actor.student_id))
        privileged = actor.role in ("diagnostic", "policy")
        if not item or (version is not None and version != item.version) or not self.usable(db, item, allow_candidates=privileged):
            raise DomainError("forbidden_or_not_found", "记忆不存在、无权访问或当前不可用")
        return item

    def roots(self, db, item, version=None, seen=None):
        seen = set(seen or ())
        node = (item.memory_id, version or item.version)
        if node in seen: raise DomainError("validation_failed", "记忆证据依赖成环")
        seen.add(node)
        result = set()
        for ref in self.evidence(db, item, node[1]):
            if ref.relation != "supports": continue
            projection = self.source_projection(db, ref)
            if not projection: continue
            if ref.source_type == "memory_revision":
                parent = db.get(MemoryItem, ref.source_id)
                result |= self.roots(db, parent, ref.source_version, seen)
            else:
                result.add(tuple(projection["root"]))
        return result

    def append_revision(self, db, actor, item, operation, event_id, reason):
        db.add(MemoryRevision(memory_id=item.memory_id, student_id=actor.student_id, version=item.version,
            snapshot=snapshot(item), operation=operation, actor=actor.role, source_event_id=event_id,
            reason=reason, created_at=self.clock.now()))
        db.flush()

    def revise(self, db, actor, item, expected_version, operation, event_id, reason, changes=None, *, carry=True):
        if operation not in {"MERGE", "REINFORCE", "REFINE", "SUPERSEDE", "DEFER", "PROMOTE", "INVALIDATE", "SET_ACTIVITY"}:
            raise DomainError("invalid_input", "不支持的记忆版本操作")
        if item.student_id != actor.student_id: raise DomainError("forbidden_or_not_found", "无权修改记忆")
        if item.version != expected_version: raise DomainError("version_conflict", "记忆版本已变化，需重新判断关系")
        if changes and set(changes) - {"content", "scope", "status", "activity", "epistemic_type", "origin", "valid_until", "superseded_by", "metadata"}:
            raise DomainError("invalid_input", "不允许修改记忆管理字段")
        old_evidence = self.evidence(db, item)
        for name, value in (changes or {}).items():
            setattr(item, "attributes" if name == "metadata" else name, deepcopy(value))
        if item.status == "active" and item.epistemic_type == "hypothesis":
            raise DomainError("validation_failed", "假设不能直接晋升为事实")
        if not item.content.strip() or len(item.content) > 2000: raise DomainError("invalid_input", "记忆内容超限")
        if not isinstance(item.scope, dict) or set(item.scope) - {"topics", "conditions"} or not isinstance(item.scope.get("conditions", ""), str):
            raise DomainError("invalid_input", "记忆适用范围结构无效")
        topics = item.scope.get("topics", [])
        if not isinstance(topics, list) or len(topics) > 24 or any(not isinstance(t, str) or not 1 <= len(t) <= 80 for t in topics) or len(json.dumps(item.scope, ensure_ascii=False).encode()) > 16000:
            raise DomainError("invalid_input", "记忆适用范围超限，需拆成独立条件记录")
        if item.attributes.get("derivation") != "graded_pattern" and changes and ("content" in changes or "scope" in changes):
            item.content_key = fingerprint({"content": unicodedata.normalize("NFKC", item.content).strip(), "scope": item.scope})
        item.version += 1
        item.updated_at, item.index_status = self.clock.now(), "pending"
        db.flush()  # SQLAlchemy version_id_col enforces CAS even for concurrent stale sessions.
        self.append_revision(db, actor, item, operation, event_id, reason)
        if carry:
            for ref in old_evidence:
                values = {c.key: deepcopy(getattr(ref, c.key)) for c in ref.__table__.columns if c.key != "evidence_id"}
                values.update(evidence_id=uid("evidence"), memory_version=item.version)
                db.add(type(ref)(**values))
            db.flush()
        emit(db, self.clock, actor, "memory_invalidated" if item.status == "invalidated" else "memory_updated",
            {"memory_id": item.memory_id, "version": item.version, "operation": operation, "source_event_id": event_id})
        if item.status in ("active", "candidate") and self.settings.embedding_provider != "disabled":
            enqueue(db, self.clock, "index_memory", {"memory_id": item.memory_id, "student_id": actor.student_id,
                "version": item.version}, "index:memory:"+item.memory_id+":"+str(item.version))
        return item

    def add_message_evidence(self, db, item, source, quote, relation="supports"):
        if source["student_id"] != item.student_id or quote not in source["content"]:
            raise DomainError("validation_failed", "记忆证据不在授权原文中")
        existing = db.scalar(select(MemoryEvidence).where(MemoryEvidence.memory_id == item.memory_id,
            MemoryEvidence.memory_version == item.version, MemoryEvidence.source_id == source["message_id"],
            MemoryEvidence.source_version == source["source_version"]))
        if existing: return existing
        start = source["content"].index(quote)
        ref = MemoryEvidence(evidence_id=uid("evidence"), student_id=item.student_id, memory_id=item.memory_id,
            memory_version=item.version, source_type="message", source_id=source["message_id"], source_version=source["source_version"],
            locator={"start": start, "end": start+len(quote), "quote": quote}, relation=relation, validity="valid",
            observed_at=aware(source["created_at"]))
        db.add(ref)
        return ref

    def link(self, db, actor, item, source_type, source_id, source_version, *, relation="supports"):
        if item.student_id != actor.student_id: raise DomainError("forbidden_or_not_found", "无权写证据")
        fields = {}
        if source_type == "grading": fields = {"grading_id": source_id, "grading_version": source_version}
        elif source_type == "attempt": fields = {"attempt_id": source_id}
        elif source_type in ("diagnosis", "business_state"): fields = {"entity_kind": "diagnosis" if source_type == "diagnosis" else "student_state", "entity_id": source_id}
        elif source_type == "business_event": fields = {"event_id": source_id}
        elif source_type == "memory_revision":
            if source_id == item.memory_id or self.depends_on(db, source_id, item.memory_id):
                raise DomainError("validation_failed", "记忆证据依赖成环")
            fields = {"parent_memory_id": source_id, "parent_version": source_version}
        else: raise DomainError("invalid_input", "不支持的证据类型")
        ref = MemoryDependency(evidence_id=uid("evidence"), student_id=actor.student_id,
            memory_id=item.memory_id, memory_version=item.version, source_type=source_type,
            source_id=source_id, source_version=source_version, relation=relation, validity="valid",
            locator={}, observed_at=self.clock.now(), **fields)
        projection = self.source_projection(db, ref)
        if projection is None: raise DomainError("forbidden_or_not_found", "证据不存在、失效或无权访问")
        if item.status == "active" and projection.get("uncertain"):
            raise DomainError("validation_failed", "正式事实不能以未确认假设为依据")
        audit_projection = {k: deepcopy(v) for k, v in projection.items() if k != "root"}
        ref.locator = {"projection": audit_projection} if len(json.dumps(audit_projection, ensure_ascii=False).encode()) <= 16000 else {"projection_omitted": "size_bound"}
        db.add(ref)
        db.flush()
        return ref

    def depends_on(self, db, start_id, target_id, seen=None):
        seen = set(seen or ())
        if start_id == target_id: return True
        if start_id in seen: return False
        seen.add(start_id)
        parents = db.scalars(select(MemoryDependency.parent_memory_id).where(MemoryDependency.memory_id == start_id,
            MemoryDependency.source_type == "memory_revision"))
        return any(self.depends_on(db, parent, target_id, seen) for parent in parents)

    def invalidate(self, db, actor, memory_id, event_id, reason, seen=None):
        seen = set(seen or ())
        if memory_id in seen: return []
        seen.add(memory_id)
        item = db.get(MemoryItem, memory_id)
        if not item or item.student_id != actor.student_id: return []
        affected = []
        if item.status in ("active", "candidate"):
            self.revise(db, actor, item, item.version, "INVALIDATE", event_id, reason,
                {"status": "invalidated", "activity": "normal"})
            affected.append(memory_id)
        children = set(db.scalars(select(MemoryDependency.memory_id).join(MemoryItem,
            (MemoryItem.memory_id == MemoryDependency.memory_id) & (MemoryItem.version == MemoryDependency.memory_version)).where(
                MemoryDependency.parent_memory_id == memory_id, MemoryDependency.student_id == actor.student_id)))
        for child in sorted(children): affected += self.invalidate(db, actor, child, event_id, reason, seen)
        return affected

    def on_event(self, db, event):
        if not self.settings.memory_enabled: return
        kind, payload = event.data["event_type"], event.data["payload"]
        if kind not in ("answer_graded", "grading_revised", "exercise_quarantined", "diagnosis_invalidated",
                "learning_preferences_updated", "memory_updated", "memory_invalidated"):
            return
        if db.get(DeliveryRow, (event.event_id, "memory_lifecycle")): return
        db.add(DeliveryRow(event_id=event.event_id, subscriber="memory_lifecycle", data={"status": "success"}))
        affected = set()
        def current_ids(condition):
            return set(db.scalars(select(MemoryDependency.memory_id).join(MemoryItem,
                (MemoryItem.memory_id == MemoryDependency.memory_id) & (MemoryItem.version == MemoryDependency.memory_version)).where(condition)))
        if kind == "grading_revised":
            gradings = select(GradingRow.grading_id).where(GradingRow.attempt_id == payload["attempt_id"], GradingRow.version < payload["version"])
            affected |= current_ids((MemoryDependency.source_type == "grading") & MemoryDependency.source_id.in_(gradings))
        elif kind == "exercise_quarantined":
            attempts = select(AttemptRow.attempt_id).where(AttemptRow.exercise_id == payload["exercise_id"])
            gradings = select(GradingRow.grading_id).where(GradingRow.attempt_id.in_(attempts))
            affected |= current_ids(
                ((MemoryDependency.source_type == "grading") & MemoryDependency.source_id.in_(gradings)) |
                ((MemoryDependency.source_type == "attempt") & MemoryDependency.source_id.in_(attempts)))
        elif kind == "diagnosis_invalidated":
            affected |= current_ids((MemoryDependency.source_type == "diagnosis") & (MemoryDependency.source_id == payload["diagnosis_id"]))
        elif kind == "learning_preferences_updated":
            affected |= current_ids((MemoryDependency.source_type == "business_state") & (MemoryDependency.source_id == event.student_id) &
                (MemoryDependency.source_version < payload["state_version"]))
        elif kind in ("memory_updated", "memory_invalidated"):
            affected |= current_ids((MemoryDependency.source_type == "memory_revision") & (MemoryDependency.source_id == payload["memory_id"]) &
                (MemoryDependency.source_version < payload["version"]))
        for memory_id in sorted(affected):
            item = db.get(MemoryItem, memory_id)
            if item:
                actor = Actor(item.student_id, role="memory_worker")
                source_event = event.event_id
                if event.student_id != item.student_id:
                    source_event = emit(db, self.clock, actor, "memory_evidence_changed", {
                        "parent_event_id": event.event_id, "memory_id": item.memory_id})["event_id"]
                self.invalidate(db, actor, memory_id, source_event, "权威证据变化："+kind)
