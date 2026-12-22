import json
from functools import lru_cache

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

from education.config import RESOURCES
from education.core.types import DomainError


def read_resource(relative):
    path = RESOURCES / relative
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    raise RuntimeError(f"Missing or invalid JSON resource: {path}")


@lru_cache
def documents():
    from jsonschema.exceptions import SchemaError

    docs = {}
    for name in ("api.schema.json", "entities.schema.json", "tools.json"):
        doc = docs[name] = read_resource(f"schemas/{name}")
        if name == "tools.json":
            tools = doc.get("tools")
            if (not isinstance(tools, list) or not tools
                    or not all(isinstance(t, dict) and isinstance(t.get("name"), str)
                               and t["name"] and "input_schema" in t and "result_schema" in t for t in tools)
                    or len({t["name"] for t in tools}) != len(tools)):
                raise RuntimeError("Invalid tools.json catalog")
        else:
            try:
                if not doc.get("$schema") or not doc.get("$defs"):
                    raise ValueError
                Draft202012Validator.check_schema(doc)
            except (ValueError, SchemaError):
                raise RuntimeError(f"Invalid schema: {name}") from None
    return docs


@lru_cache
def registry():
    # Local resources only. Unregistered URIs fail; no network retrieval.
    return Registry().with_resources((name, Resource.from_contents(doc))
        for name, doc in documents().items() if "$schema" in doc)


def validate(schema, value, *, resources=None):
    errors = sorted(Draft202012Validator(schema, registry=registry() if resources is None else resources,
        format_checker=FormatChecker()).iter_errors(value), key=lambda e: str(e.path))
    if errors:
        e = errors[0]
        raise DomainError("invalid_input", f"{'/'.join(map(str, e.path))}: {e.message}")


@lru_cache
def tool_catalog():
    return {t["name"]: t for t in documents()["tools.json"]["tools"]}


def entity_schema(name):
    return {"$ref": f"entities.schema.json#/$defs/{name}"}
