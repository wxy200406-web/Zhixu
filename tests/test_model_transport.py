import asyncio
import json

import httpx

from education.config import Settings
from education.infrastructure.llm import OpenAICompatibleClient


def test_stream_reassembles_tool_arguments_and_provider_usage():
    settings = Settings(llm_api_key="test-secret", llm_model="test-model", llm_stream=True)
    frames = [
        {"model": "test-model", "choices": [{"delta": {"role": "assistant", "tool_calls": [
            {"index": 0, "id": "call-1", "type": "function", "function": {"name": "get_knowledge_detail", "arguments": '{"knowledge_ids":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '["K01"]}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 9}},
    ]

    def response(request):
        payload = json.loads(request.content)
        assert payload["stream"] is True and payload["stream_options"]["include_usage"] is True
        stream = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n"
        return httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})

    reply = asyncio.run(OpenAICompatibleClient(settings, transport=httpx.MockTransport(response)).complete(
        [{"role": "user", "content": "知识点"}], [], 100))
    assert reply.message["tool_calls"] == [{"id": "call-1", "type": "function", "function": {
        "name": "get_knowledge_detail", "arguments": '{"knowledge_ids":["K01"]}'}}]
    assert (reply.input_tokens, reply.output_tokens, reply.streamed) == (20, 9, True)
