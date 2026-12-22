import asyncio
import json
from dataclasses import dataclass
from typing import Protocol

import httpx

from education.core.types import DomainError
from education.core.budget import answer_preview, request_units


@dataclass
class ModelReply:
    message: dict
    input_tokens: int | None
    output_tokens: int | None
    model: str
    streamed: bool = False
    finish_reason: str | None = None


class LLMClient(Protocol):
    async def complete(self, messages: list, tools: list, max_tokens: int) -> ModelReply: ...


class OpenAICompatibleClient:
    """Provider-neutral OpenAI-compatible transport. No fake fallback or private reasoning logs."""
    def __init__(self, settings, *, transport=None):
        self.settings = settings
        self.transport = transport
        self.usage_budget = None
        if settings.total_token_limit or settings.total_call_limit:
            from education.infrastructure.usage_budget import UsageBudget
            self.usage_budget = UsageBudget(settings)

    @property
    def configured(self):
        return bool(self.settings.llm_api_key and self.settings.llm_model)

    async def read_stream(self, client, payload, headers):
        message = {"role": "assistant", "content": ""}
        calls, usage, model, finish, done = {}, {}, self.settings.llm_model, None, False
        size = 0
        preview = answer_preview.get()
        async with client.stream("POST", self.settings.llm_base_url.rstrip("/") + "/chat/completions",
                headers=headers, json=payload) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    done = True
                    break
                size += len(data.encode("utf-8"))
                if size > payload["max_tokens"] * 256 + 65536:
                    raise ValueError("oversized provider stream")
                frame = json.loads(data)
                model = frame.get("model", model)
                if frame.get("usage"):
                    usage = frame["usage"]
                for choice in frame.get("choices", []):
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        message["content"] += delta["content"]
                    if preview:
                        if calls or delta.get("tool_calls"):
                            preview("")
                            preview = None
                        elif delta.get("content"):
                            preview(message["content"])
                    for part in delta.get("tool_calls") or []:
                        call = calls.setdefault(part["index"], {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        if part.get("id"):
                            call["id"] = part["id"]
                        function = part.get("function") or {}
                        for field in ("name", "arguments"):
                            if function.get(field):
                                call["function"][field] += function[field]
                    finish = choice.get("finish_reason") or finish
        if not done or not finish:
            raise ValueError("incomplete provider stream")
        if calls:
            message["tool_calls"] = [calls[index] for index in sorted(calls)]
        return {"model": model, "choices": [{"message": message, "finish_reason": finish}], "usage": usage}

    async def complete(self, messages, tools, max_tokens):
        s = self.settings
        if not s.llm_api_key or not s.llm_model:
            raise DomainError("precondition_failed", "尚未配置 LLM_API_KEY 和 LLM_MODEL；聊天未执行模型调用")
        payload = {"model": s.llm_model, "messages": messages, "max_tokens": max_tokens}
        if tools:
            payload["tools"] = tools
        if s.llm_thinking:
            payload["thinking"] = {"type": s.llm_thinking}
        if s.llm_stream:
            payload.update(stream=True, stream_options={"include_usage": True})
        receipt = None
        if self.usage_budget:
            # UTF-8 bytes upper-bound ordinary BPE input tokens; include chat framing margin.
            bound = request_units(payload) + 1024 + 64 * len(messages)
            receipt, allowed = self.usage_budget.reserve(bound, max_tokens)
            payload["max_tokens"] = allowed
        async with httpx.AsyncClient(timeout=s.llm_timeout, transport=self.transport) as client:
            try:
                headers = {"Authorization": f"Bearer {s.llm_api_key}"}
                if s.llm_stream:
                    body = await self.read_stream(client, payload, headers)
                else:
                    response = await client.post(s.llm_base_url.rstrip("/") + "/chat/completions", headers=headers, json=payload)
                    response.raise_for_status()
                    body = response.json()
                message = body["choices"][0]["message"]
                message = {k: v for k, v in message.items() if k in ("role", "content", "tool_calls")}
                usage = body.get("usage", {})
                if receipt:
                    self.usage_budget.settle(receipt, usage.get("prompt_tokens"), usage.get("completion_tokens"))
                return ModelReply(message, usage.get("prompt_tokens"), usage.get("completion_tokens"), body.get("model", s.llm_model),
                    streamed=s.llm_stream, finish_reason=body["choices"][0].get("finish_reason"))
            except httpx.HTTPStatusError as exc:
                raise DomainError("dependency_failed", f"模型服务返回 HTTP {exc.response.status_code}", retryable=exc.response.status_code in (429, 502, 503, 504)) from None
            except (httpx.HTTPError, KeyError, ValueError):
                raise DomainError("dependency_failed", "模型服务连接失败或返回格式错误", retryable=True) from None
            finally:
                if receipt:
                    self.usage_budget.settle(receipt)
