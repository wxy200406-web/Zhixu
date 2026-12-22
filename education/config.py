import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import get_origin
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

ROOT = Path(__file__).resolve().parents[1]
RESOURCES = ROOT / "education" / "resources"
DEFAULT_TIMEZONE = "Asia/Shanghai"

# All other settings use the uppercase field name.
_ENV_NAMES = {
    "max_calls": "LLM_MAX_CALLS",
    "max_tokens": "LLM_MAX_TOKENS",
    "llm_timeout": "LLM_TIMEOUT_SECONDS",
    "total_token_limit": "LLM_TOTAL_TOKEN_LIMIT",
    "total_call_limit": "LLM_TOTAL_CALL_LIMIT",
    "budget_account": "LLM_BUDGET_ACCOUNT",
    "budget_database_url": "LLM_BUDGET_DATABASE_URL",
    "timezone": "APP_TIMEZONE",
}


def _dotenv(path):
    """Read a local KEY=value file without exporting credentials to other processes."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ValueError("Cannot read .env as UTF-8") from None
    values = {}
    for number, line in enumerate(lines, 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"Invalid .env assignment on line {number}")
        value = value.strip()
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f"Unclosed quote on .env line {number}")
            value = value[1:-1]
        # Preserve the original first-definition-wins behavior.
        values.setdefault(key.strip(), value)
    return values


def _parse(key, kind, raw):
    try:
        if kind is bool:
            return {"true": True, "false": False}[raw.strip().lower()]
        if get_origin(kind) is dict:
            return json.loads(raw)
        return kind(raw)
    except (ValueError, TypeError, KeyError):
        expected = {bool: "true or false", dict: "a JSON object"}.get(get_origin(kind) or kind, kind.__name__)
        raise ValueError(f"{key} must be {expected}") from None


def _database_url(key, raw):
    try:
        url = make_url(raw)
        if url.get_backend_name() not in ("sqlite", "postgresql"):
            raise ValueError
    except (ValueError, ArgumentError):
        raise ValueError(f"{key} must be a SQLite or PostgreSQL URL") from None
    # SQLite memory databases and file: URIs have their own semantics.
    if (url.get_backend_name() == "sqlite" and url.database
            and url.database != ":memory:" and not url.database.startswith("file:")
            and not Path(url.database).is_absolute()):
        return url.set(database=(ROOT / url.database).resolve().as_posix()).render_as_string(hide_password=False)
    return raw


@dataclass
class Settings:
    database_url: str = field(default="sqlite:///./education.db", repr=False)
    auth_tokens: dict[str, str] = field(default_factory=dict, repr=False)
    seed_demo: bool = True
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    max_calls: int = 12
    max_tokens: int = 20000
    llm_timeout: int = 45
    llm_thinking: str = ""
    llm_stream: bool = False
    total_token_limit: int = 0
    total_call_limit: int = 0
    budget_account: str = "phase1"
    budget_database_url: str = field(default="", repr=False)
    embedding_provider: str = "disabled"
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    embedding_dimension: int = 512
    embedding_base_url: str = ""
    embedding_api_key: str = field(default="", repr=False)
    embedding_revision: str = ""
    embedding_path: str = ""
    embedding_cache_dir: str = ".cache/huggingface"
    timezone: str = DEFAULT_TIMEZONE
    memory_enabled: bool = False
    memory_batch_size: int = 10
    memory_overlap_size: int = 3
    memory_top_k: int = 5
    memory_alpha: float = .7
    memory_batch_hours: int = 24
    memory_max_tokens: int = 20000
    proactive_enabled: bool = False

    def __post_init__(self):
        if not isinstance(self.auth_tokens, dict) or not all(
            isinstance(v, str) and v.strip() for pair in self.auth_tokens.items() for v in pair
        ):
            raise ValueError("AUTH_TOKENS must map nonempty tokens to student IDs")
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Invalid APP_TIMEZONE or missing time zone data (tzdata)") from None
        if self.embedding_provider not in ("disabled", "local", "api"):
            raise ValueError("EMBEDDING_PROVIDER must be disabled, local or api")
        for name in ("max_calls", "max_tokens", "llm_timeout", "embedding_dimension",
                     "memory_batch_size", "memory_top_k"):
            if getattr(self, name) < 1:
                raise ValueError(f"{_ENV_NAMES.get(name, name.upper())} must be positive")
        for name in ("memory_overlap_size", "memory_batch_hours",
                     "memory_max_tokens", "total_token_limit", "total_call_limit"):
            if getattr(self, name) < 0:
                raise ValueError(f"{_ENV_NAMES.get(name, name.upper())} cannot be negative")
        if not 0 <= self.memory_alpha <= 1:
            raise ValueError("MEMORY_ALPHA must be between 0 and 1")
        if (self.total_call_limit or self.total_token_limit) and not (
            self.total_call_limit and self.total_token_limit and self.budget_account.strip()
        ):
            raise ValueError("Set both LLM_TOTAL_CALL_LIMIT and LLM_TOTAL_TOKEN_LIMIT with LLM_BUDGET_ACCOUNT")

    @classmethod
    def from_env(cls):
        """Process environment overrides the project .env, then dataclass defaults."""
        values = _dotenv(ROOT / ".env")
        values.update(os.environ)
        if values.get("MEMORY_PIPELINE", "v1") != "v1":
            raise ValueError("MEMORY_PIPELINE: only v1 is supported. Review pending legacy jobs before switching.")
        kwargs = {}
        for item in fields(cls):
            key = _ENV_NAMES.get(item.name, item.name.upper())
            if key in values:
                kwargs[item.name] = _parse(key, item.type, values[key])
        settings = cls(**kwargs)
        settings.database_url = _database_url("DATABASE_URL", settings.database_url)
        if settings.budget_database_url:
            settings.budget_database_url = _database_url("LLM_BUDGET_DATABASE_URL", settings.budget_database_url)
        for name in ("embedding_path", "embedding_cache_dir"):
            path = getattr(settings, name)
            if path and not Path(path).is_absolute():
                setattr(settings, name, str((ROOT / path).resolve()))
        return settings
