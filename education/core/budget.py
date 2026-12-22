import json
import time
from contextvars import ContextVar

from education.core.types import DomainError

# Scoped to a single foreground model call, never shared with other runs.
answer_preview = ContextVar("answer_preview", default=None)

# Soft exploration targets. Never expand the configured run or account limits.
TARGETS = {
    "general": (6000, 4), "math": (6000, 3), "profile": (8000, 4),
    "preferences": (10000, 5), "progress": (10000, 5), "grading": (12000, 5),
    "exercise": (15000, 6), "mistakes": (16000, 7),
    "diagnosis": (18000, 9), "planning": (20000, 10),
}


def request_units(payload):
    # Images are billed as vision inputs, not as literal base64 text. Reserve per photo
    # when the provider omits usage. The exact cost depends on the vision model.
    def compact(message):
        parts = message.get("content")
        if isinstance(parts, list) and message.get("role") == "user":
            return {**message, "content": [p for p in parts if p.get("type") != "image_url"]}
        return message
    messages = payload["messages"]
    short = [compact(m) for m in messages]
    photos = sum(len(m["content"]) - len(s["content"]) for m, s in zip(messages, short) if m is not s)
    return len(json.dumps({**payload, "messages": short}, ensure_ascii=False).encode("utf-8")) + 4096 * photos


def input_upper_bound(messages, tools):
    if any(isinstance(m.get("content"), list) for m in messages):
        return request_units({"messages": messages, "tools": tools}) + 256
    return len(json.dumps([messages, tools], ensure_ascii=False).encode("utf-8"))+256


class ModelBudget:
    """One shared budget for main and diagnostic model requests; known usage stays factual."""
    def __init__(self, max_calls=12, max_tokens=20000, seconds=180):
        self.max_calls, self.max_tokens, self.deadline = max_calls, max_tokens, time.monotonic()+seconds
        self.calls = self.input_tokens = self.output_tokens = self.reserved_tokens = 0
        self.usage_known = True
        self.hold_tokens = self.hold_calls = 0
        self.closing = None

    def route(self, task):
        tokens, calls = TARGETS[task.kind]
        if task.complex:
            tokens, calls = max(tokens + 4000, 15000), max(calls + 2, 6)
        self.target_tokens = min(tokens, self.max_tokens)
        self.target_calls = min(calls, self.max_calls)

    @property
    def used(self):
        return self.input_tokens + self.output_tokens + self.reserved_tokens

    def prepare(self, messages, tools, *, has_artifacts, ready):
        """Reserve synthesis and verification before spending on more tools."""
        remaining = self.max_tokens - self.used
        left = self.max_calls - self.calls
        pressure = max(self.used / self.target_tokens, self.calls / self.target_calls)
        bound = input_upper_bound(messages, tools)
        # A compact verifier needs about 1,200 input units plus up to 200 output.
        verify = min(2048, self.max_tokens // 5)
        reserve = min(4096, self.max_tokens // 4)
        if ready:
            self.closing = "result_ready"
        elif self.calls and (pressure >= .8 or (pressure >= .6 and has_artifacts)):
            self.closing = "target"
        elif (self.calls and (remaining < bound + 128 + reserve or (has_artifacts and left <= 2))
              or remaining < bound + 128):
            self.closing = "reserve"
        if self.closing:
            self.hold_tokens = verify if has_artifacts else 0
            self.hold_calls = int(has_artifacts)
            return []
        self.hold_tokens = min(reserve, max(0, remaining - bound - 128))
        self.hold_calls = min(2, max(0, left - 1))
        return tools

    def release(self):
        self.hold_tokens = self.hold_calls = 0

    async def complete(self, client, messages, tools, max_output=2000):
        if getattr(client, "configured", True) is False:
            raise DomainError("precondition_failed", "尚未配置 LLM_API_KEY 和 LLM_MODEL；未执行模型调用")
        bound = input_upper_bound(messages, tools)
        remaining = self.max_tokens - self.used - self.hold_tokens
        if self.calls + self.hold_calls >= self.max_calls or remaining < bound+128 or time.monotonic() > self.deadline:
            raise DomainError("budget_exhausted", "主执行者与诊断执行者共享的模型预算已耗尽")
        self.calls += 1
        try:
            reply = await client.complete(messages, tools, min(max_output, remaining-bound))
        except Exception:
            self.usage_known = False
            self.reserved_tokens += bound+min(max_output, remaining-bound)
            raise
        if reply.input_tokens is None or reply.output_tokens is None:
            self.usage_known = False
            self.reserved_tokens += bound+len(json.dumps(reply.message, ensure_ascii=False).encode())
        else:
            self.input_tokens += reply.input_tokens
            self.output_tokens += reply.output_tokens
        return reply
