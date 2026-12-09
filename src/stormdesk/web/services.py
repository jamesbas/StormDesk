"""App-scoped services for the web process: model clients and the in-process replay runner.

Created once in the FastAPI lifespan (see web/app.py). Clients are optional: without
FOUNDRY_ENDPOINT / LLM_BASE_URL the console still renders and says what is not configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pyodbc
from azure.core.credentials import TokenCredential
from fastapi import Request

from stormdesk import db
from stormdesk.clients.nws import Alert
from stormdesk.config import Settings
from stormdesk.jobs.replay import SqlSink, load_replay_file, run_replay
from stormdesk.services.briefings import BriefingService, JsonLLM, SqlBriefingStore
from stormdesk.services.decisions import Decider, SiteImpactPipeline, SqlDecisionStore
from stormdesk.services.matching import SiteMatch

log = logging.getLogger(__name__)

ReplayState = Literal["idle", "running", "finished", "stopped", "failed"]


class NotConfiguredError(RuntimeError):
    pass


class ReplayError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ReplayRequest:
    file: Path
    speed: float
    keep_ids: bool = False


@dataclass(slots=True)
class ReplayStatus:
    state: ReplayState = "idle"
    file: str | None = None
    speed: float | None = None
    total: int = 0
    processed: int = 0
    sites: set[str] = field(default_factory=set)
    stats: Counter[str] = field(default_factory=Counter)
    started_utc: datetime | None = None
    finished_utc: datetime | None = None
    error: str | None = None

    @property
    def percent(self) -> int:
        return round(100 * self.processed / self.total) if self.total else 0


ReplayRunner = Callable[[ReplayRequest, ReplayStatus], Awaitable[None]]


class ReplayController:
    """At most one replay per web process, run as a background task."""

    def __init__(self, runner: ReplayRunner) -> None:
        self._runner = runner
        self._task: asyncio.Task[None] | None = None
        self.status = ReplayStatus()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, request: ReplayRequest) -> ReplayStatus:
        """Schedule a replay on the running event loop (call from async code only)."""
        if self.running:
            raise ReplayError("a replay is already running; stop it first")
        loop = asyncio.get_running_loop()  # fails loudly outside the event loop
        status = ReplayStatus(
            state="running",
            file=request.file.name,
            speed=request.speed,
            started_utc=datetime.now(UTC),
        )
        # Publish the status only once the task exists, so a failure can't leave "running".
        self._task = loop.create_task(self._run(request, status))
        self.status = status
        return status

    async def _run(self, request: ReplayRequest, status: ReplayStatus) -> None:
        try:
            await self._runner(request, status)
            status.state = "finished"
        except asyncio.CancelledError:
            status.state = "stopped"
            raise
        except Exception as error:  # surfaced on the admin page, not swallowed
            log.exception("replay failed")
            status.state, status.error = "failed", str(error)
        finally:
            status.finished_utc = datetime.now(UTC)

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        # A task cancelled before it first ran never reaches _run's handlers.
        if self.status.state == "running":
            self.status.state = "stopped"
            self.status.finished_utc = datetime.now(UTC)


class _ProgressSink:
    def __init__(self, inner: SqlSink, status: ReplayStatus) -> None:
        self._inner = inner
        self._status = status

    async def handle(self, alert: Alert) -> list[SiteMatch]:
        matches = await self._inner.handle(alert)
        self._status.processed += 1
        self._status.sites.update(m.site_code for m in matches)
        return matches


@dataclass
class AppServices:
    settings: Settings
    credential: TokenCredential | None = None
    decider: Decider | None = None
    llm: JsonLLM | None = None
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    replay: ReplayController = field(init=False)

    def __post_init__(self) -> None:
        self.replay = ReplayController(self._run_replay)

    def connect(self) -> pyodbc.Connection:
        if not self.settings.sql_server or self.credential is None:
            raise NotConfiguredError("SQL_SERVER is not configured")
        return db.connect(self.settings.sql_server, self.settings.sql_database, self.credential)

    def briefing_service(self, conn: pyodbc.Connection) -> BriefingService:
        if self.decider is None or self.llm is None:
            raise NotConfiguredError("FOUNDRY_ENDPOINT and LLM_BASE_URL must be configured")
        return BriefingService(
            SqlBriefingStore(conn),
            self.llm,
            self.decider,
            impact_threshold=self.settings.briefing_impact_threshold,
        )

    def replay_files(self) -> list[Path]:
        folder = self.settings.replay_file.parent
        return sorted(folder.glob("*.json")) if folder.is_dir() else []

    async def _run_replay(self, request: ReplayRequest, status: ReplayStatus) -> None:
        if self.decider is None:
            raise NotConfiguredError("FOUNDRY_ENDPOINT is not configured")
        alerts = await asyncio.to_thread(load_replay_file, request.file)
        status.total = len(alerts)
        conn = await asyncio.to_thread(self.connect)
        try:
            pipeline = SiteImpactPipeline(
                SqlDecisionStore(conn),
                self.decider,
                crews_available=self.settings.crews_available_in_region,
            )
            briefings = self.briefing_service(conn) if self.llm is not None else None
            sink = SqlSink(conn, pipeline, briefings)
            status.stats = sink.stats
            run_tag = None if request.keep_ids else datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
            await run_replay(
                alerts, _ProgressSink(sink, status), speed=request.speed, run_tag=run_tag
            )
        finally:
            conn.close()

    async def aclose(self) -> None:
        await self.replay.stop()
        for close in self.closers:
            await close()


def build_services(settings: Settings) -> AppServices:
    from azure.identity import DefaultAzureCredential

    from stormdesk.clients.decision import DecisionClient
    from stormdesk.clients.llm import LLMClient

    configured = settings.sql_server or settings.foundry_endpoint or settings.llm_base_url
    credential = DefaultAzureCredential() if configured else None
    services = AppServices(settings, credential)
    if settings.foundry_endpoint and credential is not None:
        decision_client = DecisionClient(
            settings.foundry_endpoint, settings.decision_deployment, credential
        )
        services.decider = decision_client
        services.closers.append(decision_client.aclose)
    if settings.llm_base_url and credential is not None:
        llm_client = LLMClient(
            settings.llm_base_url,
            settings.llm_deployment,
            credential,
            scope=settings.llm_token_scope,
        )
        services.llm = llm_client
        services.closers.append(llm_client.aclose)
    return services


def get_services(request: Request) -> AppServices:
    services: AppServices = request.app.state.services
    return services
