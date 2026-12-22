import hashlib
import math
import re
import json
from collections import Counter

import httpx
import numpy as np
from sqlalchemy import bindparam, select, text

from pathlib import Path

from education.core.types import DomainError
from education.infrastructure.database import EmbeddingRow


def tokenize(text):
    # jieba preserves Chinese words; supplement math symbols/numbers rather than deleting them.
    import jieba
    return [t.lower() for t in jieba.cut(text) if t.strip()]


def bm25(query, documents):
    corpus = [tokenize(d) for d in documents]
    terms = tokenize(query)
    n = len(corpus)
    average = sum(map(len, corpus)) / max(n, 1) or 1
    frequencies = Counter(t for doc in corpus for t in set(doc))
    scores = []
    for doc in corpus:
        counts = Counter(doc)
        scores.append(sum(math.log(1 + (n - frequencies[t] + .5) / (frequencies[t] + .5)) *
            counts[t] * 2.5 / (counts[t] + 1.5 * (.25 + .75 * len(doc) / average))
            for t in terms if counts[t]))
    return scores


class EmbeddingClient:
    def __init__(self, settings):
        self.settings, self._model = settings, None

    @property
    def signature(self):
        return self.settings.embedding_model, self.settings.embedding_revision or "configured-default"

    def encode(self, texts):
        s = self.settings
        if s.embedding_provider == "local":
            if self._model is None:
                if s.embedding_path and not Path(s.embedding_path).is_dir():
                    raise DomainError("precondition_failed", "EMBEDDING_PATH 必须指向本地模型目录")
                try:
                    from sentence_transformers import SentenceTransformer
                    self._model = SentenceTransformer(s.embedding_path or s.embedding_model,
                        revision=None if s.embedding_path else s.embedding_revision or None,
                        cache_folder=s.embedding_cache_dir, trust_remote_code=False, token=False)
                except ImportError:
                    raise DomainError("precondition_failed", "本地向量依赖缺失，请检查 local-embedding") from None
                except (ValueError, OSError, RuntimeError):
                    raise DomainError("dependency_failed", "本地模型加载失败，请检查模型、版本和缓存") from None
            vectors = self._model.encode(texts, normalize_embeddings=True).tolist()
        elif s.embedding_provider == "api":
            if not s.embedding_base_url or not s.embedding_api_key:
                raise DomainError("precondition_failed", "Embedding API 未配置")
            try:
                with httpx.Client(timeout=45) as client:
                    r = client.post(s.embedding_base_url.rstrip("/") + "/embeddings",
                        headers={"Authorization": "Bearer " + s.embedding_api_key},
                        json={"model": s.embedding_model, "input": texts})
                    r.raise_for_status()
                    data = sorted(r.json()["data"], key=lambda x: x["index"])
                    vectors = [item["embedding"] for item in data]
            except (httpx.HTTPError, KeyError, ValueError):
                raise DomainError("dependency_failed", "Embedding 服务不可用") from None
        else:
            raise DomainError("precondition_failed", "未启用真实 Embedding；可选择 keyword 检索")
        matrix = np.asarray(vectors, dtype=float)
        if matrix.shape != (len(texts), s.embedding_dimension) or not np.isfinite(matrix).all() or np.any(np.linalg.norm(matrix, axis=1) <= 1e-12):
            raise DomainError("validation_failed", "Embedding 维度/数值与配置不一致，需重建索引")
        return vectors


def exercise_document(exercise):
    return exercise["question"] + " " + " ".join(exercise.get("tested_skills", []))


def content_hash(document):
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def store_vector(db, client, exercise, vector, *, source_version=None):
    record = {"id": exercise["exercise_id"], "document": exercise_document(exercise), "version": source_version or exercise["version"]}
    store_document_vector(db, client, record, vector, "exercise", None)


def store_document_vector(db, client, record, vector, entity_type, student_id):
    model, revision = client.signature
    fields = {"id": record["id"], "type": entity_type, "student": student_id, "model": model, "revision": revision,
        "dimension": len(vector), "hash": content_hash(record["document"]), "source_version": record["version"], "vector": json.dumps(vector)}
    if db.bind.dialect.name == "postgresql":
        db.execute(text("INSERT INTO embedding_records "
            "(entity_type, entity_id, model, model_version, student_id, dimension, vector, content_hash, source_version, vector_native) "
            "VALUES (:type, :id, :model, :revision, :student, :dimension, CAST(CAST(:vector AS TEXT) AS JSON), :hash, :source_version, CAST(CAST(:vector AS TEXT) AS vector)) "
            "ON CONFLICT (entity_type, entity_id, model, model_version) DO UPDATE SET "
            "dimension=EXCLUDED.dimension, vector=EXCLUDED.vector, vector_native=EXCLUDED.vector_native, "
            "content_hash=EXCLUDED.content_hash, source_version=EXCLUDED.source_version"), fields)
    else:
        key = (entity_type, fields["id"], model, revision)
        row = db.get(EmbeddingRow, key)
        values = {"student_id": student_id, "dimension": len(vector), "vector": vector,
            "content_hash": fields["hash"], "source_version": fields["source_version"]}
        if row:
            for name, value in values.items():
                setattr(row, name, value)
        else:
            db.add(EmbeddingRow(entity_type=entity_type, entity_id=fields["id"], model=model, model_version=revision, **values))
        db.flush()


def postgres_dense_scores(db, client, query, exercises):
    """Exact cosine retrieval inside PostgreSQL, after service eligibility/ownership filters."""
    documents = [{"id": e["exercise_id"], "document": exercise_document(e), "version": e["version"]} for e in exercises]
    return postgres_document_scores(db, client, query, documents, "exercise", None)


def postgres_document_scores(db, client, query, documents, entity_type, student_id):
    model, revision = client.signature
    dimension = client.settings.embedding_dimension
    ids = [e["id"] for e in documents]
    records = {r.entity_id: r for r in db.scalars(select(EmbeddingRow).where(
        EmbeddingRow.entity_type == entity_type, EmbeddingRow.student_id == student_id, EmbeddingRow.entity_id.in_(ids),
        EmbeddingRow.model == model, EmbeddingRow.model_version == revision))}
    owner = "student_id IS NULL" if student_id is None else "student_id=:student"
    parameters = {"type": entity_type, "student": student_id, "model": model, "revision": revision, "ids": ids}
    present_statement = text("SELECT entity_id FROM embedding_records WHERE entity_type=:type AND entity_id IN :ids AND " + owner +
        " AND model=:model AND model_version=:revision AND vector_native IS NOT NULL").bindparams(bindparam("ids", expanding=True))
    present = set(db.scalars(present_statement, parameters))
    missing = [e for e in documents if e["id"] not in present or (r := records.get(e["id"])) is None or r.dimension != dimension
        or r.source_version != e["version"] or r.content_hash != content_hash(e["document"])]
    if missing:
        vectors = client.encode([e["document"] for e in missing])
        for document, vector in zip(missing, vectors, strict=True):
            store_document_vector(db, client, document, vector, entity_type, student_id)
    vector = client.encode([query])[0]
    statement = text("SELECT entity_id, 1 - (vector_native <=> CAST(:query AS vector)) AS score "
        "FROM embedding_records WHERE entity_type=:type AND entity_id IN :ids AND " + owner + " "
        "AND model=:model AND model_version=:revision AND dimension=:dimension "
        "ORDER BY vector_native <=> CAST(:query AS vector), entity_id").bindparams(bindparam("ids", expanding=True))
    scores = dict(db.execute(statement, parameters | {"query": json.dumps(vector), "dimension": dimension}).all())
    if any(eid not in scores or scores[eid] is None or not math.isfinite(scores[eid]) for eid in ids):
        raise DomainError("validation_failed", "向量索引缺失或包含无效距离，未返回推测排序")
    return [scores[eid] for eid in ids]


def cosine_scores(rows):
    vectors = np.asarray(rows, dtype=float)
    norms = np.linalg.norm(vectors, axis=1)
    return (vectors[1:] @ vectors[0] / np.maximum(norms[1:] * norms[0], 1e-12)).tolist()


def rank(query, documents, mode, embedding_client, *, k=60, dense_scores=None):
    if not query:
        return list(range(len(documents))), [0.0] * len(documents)
    sparse = bm25(query, documents) if mode != "semantic" else [0.] * len(documents)
    dense = [0.] * len(documents)
    if mode != "keyword" and dense_scores is not None:
        dense = dense_scores
    elif mode != "keyword":
        dense = cosine_scores(embedding_client.encode([query, *documents]))
    if mode == "hybrid":
        scores = [0.] * len(documents)
        for values in (sparse, dense):
            for position, idx in enumerate(sorted(range(len(values)), key=lambda i: (-values[i], i)), 1):
                scores[idx] += 1 / (k + position)
    else:
        scores = sparse if mode == "keyword" else dense
    return sorted(range(len(scores)), key=lambda i: (-scores[i], i)), scores
