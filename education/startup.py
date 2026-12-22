"""Shared process wiring. HTTP and task execution stay in their own entry points."""
from dataclasses import dataclass

from education.bootstrap import initialize
from education.business.services import Services
from education.config import Settings
from education.core.types import Clock, SystemClock
from education.infrastructure.database import Database
from education.infrastructure.llm import LLMClient, OpenAICompatibleClient
from education.infrastructure.retrieval import EmbeddingClient
from education.infrastructure.worker import Worker


@dataclass
class Components:
    settings: Settings
    database: Database
    clock: Clock
    services: Services
    llm: LLMClient

    def worker(self):
        return Worker(self.database, self.clock, self.services, self.llm, settings=self.settings)


def build_components(settings=None, *, database=None, clock=None, llm=None):
    settings = settings if settings is not None else Settings.from_env()
    clock = clock if clock is not None else SystemClock()
    database = database if database is not None else initialize(settings)
    services = Services(clock, EmbeddingClient(settings), settings.timezone)
    client = llm if llm is not None else OpenAICompatibleClient(settings)
    return Components(settings, database, clock, services, client)
