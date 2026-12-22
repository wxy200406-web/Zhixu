"""Shared memory recall on the existing BM25/dense/RRF implementation, after hard filters."""
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError

from education.core.types import Actor, DomainError
from education.infrastructure.fusion import weighted_rrf
from education.infrastructure.database import EmbeddingRow
from education.infrastructure.retrieval import content_hash, cosine_scores, postgres_document_scores, rank
from education.memory.models import MemoryItem


def memory_document(item):
    import json
    if item.layer:
        return item.content
    return item.content+"\n适用条件："+json.dumps(item.scope, ensure_ascii=False, sort_keys=True)


def rank_memory(query, docs, embedding, alpha, provider, dense_scores, trace):
    """Return document positions. Load vectors lazily and record the actual fallback."""
    sparse, scores = rank(query, docs, "keyword", embedding)
    dense = []
    if alpha and provider == "disabled":
        trace["fallback"] = "embedding_disabled"
    elif alpha:
        try:
            similarities = dense_scores()
            dense, _ = rank(query, docs, "semantic", embedding, dense_scores=similarities)
        except (DomainError, SQLAlchemyError, ImportError, OSError, RuntimeError, ValueError):
            trace["fallback"] = "embedding_unavailable"
    if trace["fallback"]:
        trace["mode"] = "keyword"
        order = [i for i in sparse if scores[i] > 0]
    else:
        order, _ = weighted_rrf(sparse, dense, alpha)
    return order


class MemoryRetrieval:
    def __init__(self, lifecycle, embedding, *, rank_memory=rank_memory):
        self.rank_memory = rank_memory
        self.lifecycle, self.embedding = lifecycle, embedding

    def eligible_items(self, db, actor, *, memory_types=None, topics=None):
        allow_candidates = actor.role in ("diagnostic", "policy")
        query = select(MemoryItem).where(MemoryItem.student_id == actor.student_id,
            MemoryItem.status.in_(["active", "candidate"] if allow_candidates else ["active"]),
            MemoryItem.activity == "normal", or_(MemoryItem.valid_until.is_(None), MemoryItem.valid_until > self.lifecycle.clock.now()))
        if memory_types: query = query.where(MemoryItem.memory_type.in_(memory_types))
        if not allow_candidates: query = query.where(MemoryItem.epistemic_type != "hypothesis")
        items = list(db.scalars(query.order_by(MemoryItem.memory_id)))
        return [item for item in items if (not topics or set(topics) & set(item.scope.get("topics", []))) and
            self.lifecycle.usable(db, item, allow_candidates=allow_candidates)]

    def _dense_scores(self, db, user_id, query, items, docs):
        if db.bind.dialect.name == "postgresql":
            with db.begin_nested():
                return postgres_document_scores(db, self.embedding, query,
                    [dict(id=m.memory_id, document=d, version=m.version) for m,d in zip(items, docs)],
                    "memory", user_id)
        # Reuse worker-indexed vectors. A new turn can arrive before its index job finishes.
        model, revision = self.embedding.signature
        rows = db.scalars(select(EmbeddingRow).where(EmbeddingRow.student_id==user_id,
            EmbeddingRow.entity_type=="memory", EmbeddingRow.entity_id.in_([m.memory_id for m in items]),
            EmbeddingRow.model==model, EmbeddingRow.model_version==revision,
            EmbeddingRow.dimension==self.embedding.settings.embedding_dimension))
        cached = {(r.entity_id, r.source_version, r.content_hash):r.vector for r in rows}
        vectors = [cached.get((m.memory_id, m.version, content_hash(d))) for m,d in zip(items, docs)]
        missing = [i for i,v in enumerate(vectors) if v is None]
        q, *fresh = self.embedding.encode([query, *(docs[i] for i in missing)])
        for i, v in zip(missing, fresh, strict=True):
            vectors[i] = v
        return cosine_scores([q, *vectors])

    def retrieve(self, db, user_id, query):
        """One student-scoped top K for answering and extraction. Scenarios are metadata only."""
        cfg = self.lifecycle.settings
        if not cfg.memory_enabled:
            raise DomainError("precondition_failed", "长期记忆已关闭")
        if not user_id:
            raise DomainError("forbidden_or_not_found", "缺少记忆所属用户")
        if not query.strip():
            raise DomainError("invalid_input", "无效的记忆召回参数")
        items = self.eligible_items(db, Actor(user_id))
        return self._rank(db, user_id, query, items, cfg.memory_top_k, cfg.memory_alpha)

    def _rank(self, db, user_id, query, items, top_k, alpha):
        settings = self.lifecycle.settings
        trace = dict(mode="weighted_rrf", alpha=alpha, top_k=top_k, pool_size=len(items),
                     fallback=None)
        if not items:
            return [], trace
        docs = [memory_document(item) for item in items]
        order = self.rank_memory(query, docs, self.embedding, alpha, settings.embedding_provider,
                             lambda: self._dense_scores(db, user_id, query, items, docs), trace)
        return [items[i] for i in order[:top_k]], trace
