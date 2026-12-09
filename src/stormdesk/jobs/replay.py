"""Replay a recorded or synthetic outbreak at ``REPLAY_SPEED`` (docs/SPEC.md §2.2, §2.10).

Alerts are published in ``sent`` order. Alert *i* is handled ``(sent_i - sent_0) / speed`` seconds
after the replay starts, then re-based to "now": its sent/effective/onset/expires/ends all shift by
the same offset, so durations (and expires_in_minutes in Decision state) stay realistic while the
outbreak plays faster. Each run suffixes alert ids with a run tag so a replay produces fresh alerts;
``--keep-ids`` reuses the file's ids (idempotent re-run).

    python -m stormdesk.jobs.replay                  # SQL: upsert, match, decide every pair
    python -m stormdesk.jobs.replay --no-decisions   # SQL: upsert alerts + match sites only
    python -m stormdesk.jobs.replay --dry-run        # no SQL: match against the seed sites CSV
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

import pyodbc
from azure.identity import DefaultAzureCredential

from stormdesk.clients.decision import DecisionClient
from stormdesk.clients.llm import LLMClient
from stormdesk.clients.nws import Alert, parse_alerts
from stormdesk.config import Settings, get_settings
from stormdesk.db import connect as db_connect
from stormdesk.services.alerts import upsert_alert
from stormdesk.services.briefings import BriefingService, SqlBriefingStore, brief_after_decisions
from stormdesk.services.decisions import SiteImpactPipeline, SqlDecisionStore
from stormdesk.services.matching import SiteMatch, match_sites, match_sites_in_memory
from stormdesk.sites import EASTERN, Site, read_sites_csv

log = logging.getLogger(__name__)

_TIME_FIELDS: Final = ("sent", "effective", "onset", "expires", "ends")


class AlertSink(Protocol):
    async def handle(self, alert: Alert) -> list[SiteMatch]: ...


@dataclass(frozen=True, slots=True)
class ReplayEvent:
    alert: Alert
    scenario_offset_s: float
    matches: list[SiteMatch]


def load_replay_file(path: Path) -> list[Alert]:
    alerts = parse_alerts(json.loads(path.read_text(encoding="utf-8")), source="replay")
    if not alerts:
        raise ValueError(f"{path} contains no alerts")
    return sorted(alerts, key=lambda a: a.sent)


def rebase(alert: Alert, published_at: datetime, run_tag: str | None) -> Alert:
    """Shift every timestamp so ``sent == published_at``; optionally make the id run-unique."""
    offset = published_at - alert.sent
    alert_id = f"{alert.alert_id}.r{run_tag}" if run_tag else alert.alert_id
    times = {
        field: value + offset
        for field in _TIME_FIELDS
        if (value := getattr(alert, field)) is not None
    }
    raw: dict[str, Any] = json.loads(json.dumps(alert.raw))
    props = raw.setdefault("properties", {})
    props["id"] = alert_id
    for field, value in times.items():
        props[field] = value.isoformat()
    update: dict[str, Any] = {"alert_id": alert_id, "raw": raw, **times}
    # The headline embeds issue/expiry times; rebuild it (NWS format) so it matches the new times.
    if alert.headline and alert.sender_name and "expires" in times:
        update["headline"] = props["headline"] = (
            f"{alert.event} issued {_nws_time(times['sent'])} "
            f"until {_nws_time(times['expires'])} by {alert.sender_name}"
        )
    return alert.model_copy(update=update)


def _nws_time(value: datetime) -> str:
    """NWS headline style, e.g. "June 29 at 6:20PM EDT" (Eastern: all replay WFOs are Eastern)."""
    local = value.astimezone(EASTERN)
    return f"{local:%B} {local.day} at {local:%I:%M%p}".replace(" 0", " ") + f" {local:%Z}"


async def run_replay(
    alerts: Sequence[Alert],
    sink: AlertSink,
    *,
    speed: float,
    run_tag: str | None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[ReplayEvent]:
    if speed <= 0:
        raise ValueError("speed must be > 0")
    ordered = sorted(alerts, key=lambda a: a.sent)
    if not ordered:
        return []
    t0 = ordered[0].sent
    started_mono, started_wall = monotonic(), now()
    events: list[ReplayEvent] = []
    for alert in ordered:
        scenario_offset_s = (alert.sent - t0).total_seconds()
        due_s = scenario_offset_s / speed
        delay = due_s - (monotonic() - started_mono)
        if delay > 0:
            await sleep(delay)
        published = rebase(alert, started_wall + timedelta(seconds=due_s), run_tag)
        matches = await sink.handle(published)
        events.append(ReplayEvent(published, scenario_offset_s, matches))
        log.info(
            "[+%s] %s %s -> %d site(s)%s",
            timedelta(seconds=round(scenario_offset_s)),
            published.event,
            "polygon" if published.has_polygon else f"zones {list(published.same_codes)}",
            len(matches),
            f" via {matches[0].method}" if matches else "",
        )
    return events


class InMemorySink:
    """Dry run: no SQL; matches against the seed CSV with shapely."""

    def __init__(self, sites: Sequence[Site]) -> None:
        self._sites = list(sites)

    async def handle(self, alert: Alert) -> list[SiteMatch]:
        return match_sites_in_memory(alert, self._sites)


class SqlSink:
    """Upsert each alert and match sites in SQL; with a pipeline, also decide (and brief)."""

    def __init__(
        self,
        conn: pyodbc.Connection,
        pipeline: SiteImpactPipeline | None = None,
        briefings: BriefingService | None = None,
    ) -> None:
        self._conn = conn
        self._pipeline = pipeline
        self._briefings = briefings
        self.stats: Counter[str] = Counter()

    async def handle(self, alert: Alert) -> list[SiteMatch]:
        if self._pipeline is None:
            return await asyncio.to_thread(self._upsert_and_match, alert)
        outcome = await self._pipeline.ingest(alert)
        statuses = Counter(d.status for d in outcome.decisions)
        self.stats.update(decisions_auto=statuses["AUTO"], decisions_review=statuses["REVIEW"])
        self.stats["decision_failures"] += len(outcome.failures)
        log.info(
            "    decisions: %d AUTO, %d REVIEW, %d failed",
            statuses["AUTO"],
            statuses["REVIEW"],
            len(outcome.failures),
        )
        briefing = await brief_after_decisions(self._briefings, outcome)
        if briefing is not None:
            self.stats["llm_calls"] += briefing.llm_calls
            self.stats["llm_calls_avoided"] += not briefing.trigger.triggered
        return outcome.matches

    def _upsert_and_match(self, alert: Alert) -> list[SiteMatch]:
        upsert_alert(self._conn, alert)
        self._conn.commit()
        return match_sites(self._conn, alert.alert_id)


async def _replay_into_sql(
    alerts: Sequence[Alert], settings: Settings, *, speed: float, run_tag: str | None, decide: bool
) -> list[ReplayEvent]:
    if not settings.sql_server:
        raise SystemExit("SQL_SERVER is not set; run `azd env get-values > .env` or use --dry-run")
    if decide and not settings.foundry_endpoint:
        raise SystemExit("FOUNDRY_ENDPOINT is not set; set it or pass --no-decisions")
    credential = DefaultAzureCredential()
    conn = await asyncio.to_thread(
        db_connect, settings.sql_server, settings.sql_database, credential
    )
    try:
        if not decide or not settings.foundry_endpoint:
            return await run_replay(alerts, SqlSink(conn), speed=speed, run_tag=run_tag)
        llm = (
            LLMClient(
                settings.llm_base_url,
                settings.llm_deployment,
                credential,
                scope=settings.llm_token_scope,
            )
            if settings.llm_base_url
            else None
        )
        if llm is None:
            log.warning("LLM_BASE_URL is not set: briefings are disabled for this replay")
        try:
            async with DecisionClient(
                settings.foundry_endpoint, settings.decision_deployment, credential
            ) as client:
                pipeline = SiteImpactPipeline(
                    SqlDecisionStore(conn),
                    client,
                    crews_available=settings.crews_available_in_region,
                )
                briefings = (
                    BriefingService(
                        SqlBriefingStore(conn),
                        llm,
                        client,
                        impact_threshold=settings.briefing_impact_threshold,
                    )
                    if llm
                    else None
                )
                sink = SqlSink(conn, pipeline, briefings)
                return await run_replay(alerts, sink, speed=speed, run_tag=run_tag)
        finally:
            if llm is not None:
                await llm.aclose()
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(prog="python -m stormdesk.jobs.replay")
    parser.add_argument("--file", type=Path, default=settings.replay_file)
    parser.add_argument("--speed", type=float, default=settings.replay_speed)
    parser.add_argument("--dry-run", action="store_true", help="no SQL; match against sites CSV")
    parser.add_argument("--no-decisions", action="store_true", help="SQL upsert + match only")
    parser.add_argument("--keep-ids", action="store_true", help="reuse alert ids (idempotent)")
    parser.add_argument("--limit", type=int, default=None, help="replay only the first N alerts")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    alerts = load_replay_file(args.file)[: args.limit]
    run_tag = None if args.keep_ids else datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    span_s = (alerts[-1].sent - alerts[0].sent).total_seconds()
    log.info(
        "replaying %d alerts spanning %s at %gx (~%s wall clock)",
        len(alerts),
        timedelta(seconds=round(span_s)),
        args.speed,
        timedelta(seconds=round(span_s / args.speed)),
    )

    if args.dry_run:
        sink = InMemorySink(read_sites_csv(settings.sites_csv))
        events = asyncio.run(run_replay(alerts, sink, speed=args.speed, run_tag=run_tag))
    else:
        events = asyncio.run(
            _replay_into_sql(
                alerts, settings, speed=args.speed, run_tag=run_tag, decide=not args.no_decisions
            )
        )
    hit = {m.site_code for e in events for m in e.matches}
    log.info("done: %d alerts, %d distinct sites matched", len(events), len(hit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
