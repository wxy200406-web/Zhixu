"""Offline startup contracts. Never load the operator's .env or database."""
import asyncio
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.engine import make_url

import worker_main
from education import bootstrap, config
from education.api.app import create_app
from education.config import Settings
from education.core import contracts
from education.core.types import DomainError
from education.infrastructure.retrieval import EmbeddingClient

ROOT = config.ROOT


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    with patch.dict(os.environ, {}, clear=True):
        yield tmp_path


def test_precedence_and_reload(project, monkeypatch):
    path = project / ".env"
    path.write_text("LLM_MAX_CALLS=4\nLLM_MODEL='local'\nLLM_MODEL=second", "utf-8-sig")
    monkeypatch.setenv("LLM_MAX_CALLS", "8")
    first = Settings.from_env()
    assert (first.max_calls, first.llm_model) == (8, "local")
    assert "LLM_MODEL" not in os.environ
    path.write_text("LLM_MODEL=new", "utf8")
    assert Settings.from_env().llm_model == "new"
    assert Settings().max_calls == 12


def test_template_and_defaults(project):
    default = Settings.from_env()
    assert not default.llm_stream and not default.total_call_limit and not default.total_token_limit
    assert not default.memory_enabled and not default.proactive_enabled
    (project / ".env").write_bytes((ROOT / ".env.example").read_bytes())
    sample = Settings.from_env()
    assert sample.llm_stream and (sample.total_call_limit, sample.total_token_limit) == (300, 500000)
    assert sample.auth_tokens == {"replace-with-a-long-random-token": "local-student"}
    assert sample.embedding_provider == "disabled"


@pytest.mark.parametrize("key,value", [
    ("LLM_STREAM", "tru"), ("MEMORY_ALPHA", "nan"), ("AUTH_TOKENS", "secret"),
    ("AUTH_TOKENS", '{"token": 1}'), ("DATABASE_URL", "bad://secret"),
    ("APP_TIMEZONE", "Invalid/Zone"), ("LLM_TOTAL_CALL_LIMIT", "10"),
    ("EMBEDDING_PROVIDER", "typo"), ("EMBEDDING_DIMENSION", "0"),
    ("LLM_TIMEOUT_SECONDS", "secret"),
])
def test_invalid_configuration(project, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key) as caught:
        Settings.from_env()
    assert "secret" not in str(caught.value)


def test_paths(project, monkeypatch):
    other = project / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.setenv("EMBEDDING_PATH", "model")
    monkeypatch.setenv("LLM_BUDGET_DATABASE_URL", "sqlite:///budget.db?timeout=3")
    settings = Settings.from_env()
    assert Path(make_url(settings.database_url).database) == project / "education.db"
    budget = make_url(settings.budget_database_url)
    assert Path(budget.database) == project / "budget.db" and budget.query["timeout"] == "3"
    assert Path(settings.embedding_path) == project / "model"
    assert Path(settings.embedding_cache_dir) == project / ".cache/huggingface"
    for url in ("sqlite:///:memory:", "postgresql+psycopg://user:secret@db/app"):
        monkeypatch.setenv("DATABASE_URL", url)
        assert Settings.from_env().database_url == url
        assert "secret" not in repr(Settings.from_env())


def test_bad_catalog_before_migration(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts, "RESOURCES", tmp_path)
    with patch.object(bootstrap, "migrate") as migrate, patch.object(bootstrap, "registry"):
        with pytest.raises(RuntimeError, match="catalog.json"):
            bootstrap.initialize(Settings())
        (tmp_path / "data").mkdir()
        (tmp_path / "data/catalog.json").write_text("{}", "utf8")
        with pytest.raises(RuntimeError, match="catalog.json"):
            bootstrap.initialize(Settings())
        migrate.assert_not_called()


def test_missing_schema(tmp_path, monkeypatch):
    monkeypatch.setattr(contracts, "RESOURCES", tmp_path)
    with pytest.raises(RuntimeError, match="api.schema.json"):
        contracts.documents.__wrapped__()


def test_local_model_preconditions(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    for path, message in ((tmp_path / "missing", "EMBEDDING_PATH"), (tmp_path, "local-embedding")):
        client = EmbeddingClient(Settings(embedding_provider="local", embedding_path=str(path)))
        with pytest.raises(DomainError, match=message):
            client.encode(["test"])


def test_shared_startup(project, monkeypatch):
    foreign = project / "foreign"
    foreign.mkdir()
    monkeypatch.chdir(foreign)
    (project / ".env").write_text("APP_TIMEZONE=UTC", "utf8")
    app = create_app()
    settings = app.state.services.embedding.settings
    assert settings is app.state.worker.memory.settings and settings.timezone == "UTC"
    assert (project / "education.db").is_file()
    asyncio.run(worker_main.main(once=True))
    assert not (foreign / "education.db").exists()
    app.state.database.engine.dispose()
