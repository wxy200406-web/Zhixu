import asyncio
import json

import httpx
import pytest

from education.bootstrap import migrate
from education.config import Settings
from education.core.types import DomainError
from education.infrastructure.llm import OpenAICompatibleClient


def test_paid_call_limit_survives_new_clients(tmp_path):
    url = "sqlite:///" + (tmp_path / "budget.db").as_posix()
    migrate(url)
    settings = Settings(database_url=url, llm_api_key="test-secret", llm_model="test-model",
        total_token_limit=500000, total_call_limit=2, budget_account="acceptance")

    def response(request):
        assert json.loads(request.content)["max_tokens"] == 32
        return httpx.Response(200, json={"model": "test-model", "choices": [{"message": {
            "role": "assistant", "content": "ok"}}], "usage": {"prompt_tokens": 20, "completion_tokens": 2}})

    async def run():
        for _ in range(2):
            client = OpenAICompatibleClient(settings, transport=httpx.MockTransport(response))
            reply = await client.complete([{"role": "user", "content": "hello"}], [], 32)
            assert reply.input_tokens == 20 and reply.output_tokens == 2
        with pytest.raises(DomainError, match="budget|预算") as exc:
            await OpenAICompatibleClient(settings, transport=httpx.MockTransport(response)).complete(
                [{"role": "user", "content": "hello"}], [], 32)
        assert exc.value.code == "budget_exhausted"

    asyncio.run(run())


def test_unknown_usage_and_network_failures_keep_full_reservation(tmp_path):
    url = "sqlite:///" + (tmp_path / "unknown.db").as_posix()
    migrate(url)
    settings = Settings(database_url=url, llm_api_key="test-secret", llm_model="test-model",
        total_token_limit=2000, total_call_limit=10, budget_account="unknown")

    def timeout(request):
        raise httpx.ReadTimeout("provider timeout", request=request)

    async def run():
        client = OpenAICompatibleClient(settings, transport=httpx.MockTransport(timeout))
        with pytest.raises(DomainError) as error:
            await client.complete([{"role": "user", "content": "hello"}], [], 1000)
        assert error.value.code == "dependency_failed"
        restarted = OpenAICompatibleClient(settings, transport=httpx.MockTransport(timeout))
        with pytest.raises(DomainError) as error:
            await restarted.complete([{"role": "user", "content": "hello"}], [], 1000)
        assert error.value.code == "budget_exhausted"
        assert restarted.usage_budget.snapshot()["used_tokens"] == 2000

    asyncio.run(run())


def test_concurrent_clients_cannot_reserve_the_same_allowance(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    url = "sqlite:///" + (tmp_path / "concurrent.db").as_posix()
    migrate(url)
    settings = Settings(database_url=url, llm_api_key="test-secret", llm_model="test-model",
        total_token_limit=3000, total_call_limit=10, budget_account="parallel")

    def failure(request):
        raise httpx.ReadTimeout("unknown usage", request=request)

    def request(_):
        client = OpenAICompatibleClient(settings, transport=httpx.MockTransport(failure))
        try:
            asyncio.run(client.complete([{"role": "user", "content": "hello"}], [], 3000))
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(request, range(4)))
    assert outcomes.count("dependency_failed") == 1
    assert outcomes.count("budget_exhausted") == 3
