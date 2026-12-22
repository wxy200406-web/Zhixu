"""Strict JSON replies and usage accounting for offline and online inference."""
from pydantic import BaseModel, ConfigDict, ValidationError

from education.core.types import DomainError


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


def parse_reply(reply, model):
    try:
        if reply.finish_reason == "length":
            raise ValueError("truncated")
        content = reply.message.get("content") or ""
        if len(content) > 40000:
            raise ValueError("oversized")
        # Some compatible providers put otherwise valid JSON in one fenced block.
        if content.strip().startswith("```json") and content.strip().endswith("```"):
            content = content.strip()[7:-3].strip()
        return model.model_validate_json(content)
    except (ValidationError, ValueError, TypeError):
        raise DomainError("validation_failed", "记忆模型输出不符合结构契约") from None


def usage(budget, *, completed=True):
    return {"llm_calls": budget.calls if completed else None, "llm_attempts": budget.calls,
        "input_tokens": budget.input_tokens if budget.usage_known else None,
        "output_tokens": budget.output_tokens if budget.usage_known else None,
        "usage_known": budget.usage_known, "reserved_tokens": budget.reserved_tokens, "cost": None}
