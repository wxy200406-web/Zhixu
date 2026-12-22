from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import uuid4
from typing import Any


def uid(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self):
        return datetime.now(timezone.utc)


class VirtualClock:
    def __init__(self, current: str | datetime):
        self.current = datetime.fromisoformat(current) if isinstance(current, str) else current
        if self.current.tzinfo is None:
            raise ValueError("Clock requires timezone")

    def now(self):
        return self.current


@dataclass(frozen=True)
class Actor:
    student_id: str
    session_id: str | None = None
    run_id: str | None = None
    role: str = "main"
    preferences_authorized: bool = False
    confirmation_authorized: bool = False
    intent: str = "generic"
    budget: Any = None
    request_scope: dict | None = None
    parent_span_id: str | None = None


class DomainError(Exception):
    def __init__(self, code, message, *, suggested_tools=None, retryable=False):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable
        self.suggested_tools = suggested_tools or []

    def wire(self):
        return {"code": self.code, "message": self.message, "retryable": self.retryable,
                "suggested_tools": self.suggested_tools}
