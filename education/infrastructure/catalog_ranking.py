"""Rank already eligible records. Callers retain filtering, permissions and pagination."""
from education.infrastructure.retrieval import exercise_document, postgres_dense_scores, postgres_document_scores, rank


def knowledge(query, items, embedding):
    return rank(query, [i["name"] + " " + i["definition"] for i in items], "keyword", embedding)


def exercises(db, query, items, retrieval_mode, embedding):
    native = None
    if query and retrieval_mode != "keyword" and db.bind.dialect.name == "postgresql":
        native = postgres_dense_scores(db, embedding, query, items)
    return rank(query, [exercise_document(x) for x in items],
        retrieval_mode, embedding, dense_scores=native)


def mistakes(db, student_id, query, values, documents, retrieval_mode, embedding):
    native = None
    if values and query and retrieval_mode != "keyword" and db.bind.dialect.name == "postgresql":
        records = [{"id": m["mistake_id"], "document": doc, "version": m.get("version", 1)} for m, doc in zip(values, documents, strict=True)]
        native = postgres_document_scores(db, embedding, query, records, "mistake", student_id)
    return rank(query, documents, retrieval_mode, embedding, dense_scores=native) if values else ([], [])
