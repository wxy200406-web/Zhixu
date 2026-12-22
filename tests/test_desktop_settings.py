import asyncio
import json
from urllib.parse import urlencode

import httpx
from starlette.requests import Request

from desktop_settings import Profiles, balance
from education.config import Settings


def request(**fields):
    async def receive():
        return {"type": "http.request", "body": urlencode(fields).encode()}
    return Request({"type": "http", "method": "POST"}, receive)


def test_balance_and_legacy_profile(tmp_path, monkeypatch):
    path = tmp_path / "profile"
    path.write_bytes(json.dumps(["DeepSeek", "https://api.deepseek.com", "m", "fixture-only"]).encode())
    profiles = Profiles(Settings(), path, lambda raw, *args: raw)
    assert profiles.settings.llm_stream
    assert b"fixture-only" not in profiles.page().body

    def reply(req):
        assert str(req.url) == "https://api.deepseek.com/user/balance"
        assert req.headers["authorization"] == "Bearer fixture-only"
        return httpx.Response(200, json={"is_available": True, "balance_infos": [
            {"currency": "CNY", "total_balance": "42.18"}, {"currency": "USD", "total_balance": "3.00"}]})

    monkeypatch.setattr("desktop_settings.balance", lambda key: balance(key, httpx.MockTransport(reply)))
    page = asyncio.run(profiles.handle(request(action="balance", id="legacy")))
    assert b"CNY 42.18" in page.body and b"USD 3.00" in page.body and b"fixture-only" not in page.body
    assert isinstance(json.loads(path.read_bytes()), list)


def test_no_secret_reuse_on_changed_endpoint(tmp_path, monkeypatch):
    path = tmp_path / "profile"
    profiles = Profiles(Settings(), path, lambda raw, *args: raw)
    profiles.save({"a": dict(provider="DeepSeek", base="https://api.deepseek.com",
                             key="fixture-only", model="m", stream=True)}, "a")
    before = path.read_bytes()
    calls = []
    monkeypatch.setattr("desktop_settings.OpenAICompatibleClient", lambda s: calls.append(s))
    response = asyncio.run(profiles.handle(request(action="save", id="a", provider="DeepSeek",
        base="https://api.deepseek.com/v1", model="x")))
    assert not calls and path.read_bytes() == before and b"fixture-only" not in response.body
    assert profiles.settings.llm_model == "m"
    asyncio.run(profiles.handle(request(action="remove", id="a")))
    assert not profiles.settings.llm_api_key and not profiles.items


def test_desktop_switches_are_independent_and_preserve_consent(env):
    from desktop_settings import load_features, save_features
    from education.bootstrap import seed_student
    from education.core.types import Actor

    app, _, database, clock = env
    with database.transaction() as db:
        seed_student(db, clock, "local")
    cfg = app.state.runtime.settings
    worker = app.state.worker
    load_features(app)
    assert not cfg.memory_enabled and not cfg.proactive_enabled and cfg.max_tokens == 24000
    save_features(app, True, False, 20000)
    assert worker.memory.settings.memory_enabled and not worker.proactive.settings.proactive_enabled
    assert cfg.max_tokens == 20000 and cfg.memory_max_tokens == 20000
    save_features(app, False, True, 24000)
    assert not worker.memory.settings.memory_enabled and worker.proactive.settings.proactive_enabled
    with database.transaction() as db:
        prefs = worker.proactive.preferences(db, "local")
        assert prefs["task_reminders"] and prefs["monitor_learning"] and prefs["action_suggestions"]
        assert prefs["action_policy"] == "rules" and not prefs["open_analysis"]
        worker.proactive.configure(db, Actor("local"), expected_version=prefs["version"], task_reminders=False)
    save_features(app, False, False, 24000)
    save_features(app, True, True, 24000)
    with database.transaction() as db:
        prefs = worker.proactive.preferences(db, "local")
        assert prefs["version"] == 2 and not prefs["task_reminders"]
    assert cfg.max_tokens == 24000 and cfg.max_calls == 12
    save_features(app, True, True, 37501)
    cfg.max_tokens = 24000
    load_features(app)
    assert cfg.max_tokens == 37501
    assert Settings().max_tokens == 20000


def test_invalid_desktop_limit_never_applied(tmp_path):
    profiles = Profiles(Settings(), tmp_path/"model", lambda raw, *args: raw)
    response = asyncio.run(profiles.handle(request(action="features", max_tokens="999999", memory="on")))
    assert "请选择有效" in response.body.decode()
    assert not profiles.settings.memory_enabled and profiles.settings.max_tokens == 20000
