"""Read-only projections shared by lifecycle, ingestion and retrieval."""
from copy import deepcopy
from datetime import datetime, timezone


def aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def snapshot(item):
    names = ("memory_id", "student_id", "content", "memory_type", "epistemic_type", "origin",
        "status", "activity", "scope", "confidence", "importance", "tags", "version", "index_status",
        "observed_at", "created_at", "updated_at", "valid_until", "superseded_by")
    result = {k: deepcopy(getattr(item, k)) for k in names}
    for key in ("observed_at", "created_at", "updated_at", "valid_until"):
        result[key] = aware(result[key]).isoformat() if result[key] is not None else None
    result["metadata"] = deepcopy(item.attributes)
    if item.layer:
        result.update(layer=item.layer, scenarios=list(item.scenarios or []), event_at=item.event_at,
                      source_ids=list(item.attributes.get("source_ids", [])))
    result["uncertain"] = item.status != "active" or item.epistemic_type == "hypothesis"
    return result
