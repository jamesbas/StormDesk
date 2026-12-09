"""Ingest job entrypoint (Container Apps Job, cron ``*/2 * * * *``); docs/SPEC.md §2.3.

One run: pull active NWS alerts for ``NWS_AREAS``, upsert each into dbo.alerts, match sites, and
decide every (alert, site) pair that has no decision yet. Re-runs are cheap: already-decided pairs
are skipped, so only new alerts, updates (new NWS ids), and earlier failures call Decision 1.1.
When LLM_BASE_URL is set, alerts with new decisions go through the briefing cost guard
(services/briefings.py).

Exit code 1 if NWS fails or any decision fails (failed pairs are retried on the next run).

    python -m stormdesk.jobs.ingest
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections import Counter

from azure.identity import DefaultAzureCredential

from stormdesk.clients.decision import DecisionClient
from stormdesk.clients.llm import LLMClient
from stormdesk.clients.nws import NWSClient
from stormdesk.config import Settings, get_settings
from stormdesk.db import connect
from stormdesk.services.briefings import BriefingService, SqlBriefingStore, brief_after_decisions
from stormdesk.services.decisions import AlertOutcome, SiteImpactPipeline, SqlDecisionStore

log = logging.getLogger(__name__)


def _require(settings: Settings) -> tuple[str, str]:
    endpoint, sql_server = settings.foundry_endpoint, settings.sql_server
    missing = [
        name
        for name, value in (
            ("FOUNDRY_ENDPOINT", endpoint),
            ("SQL_SERVER", sql_server),
            ("NWS_USER_AGENT", settings.nws_user_agent),
        )
        if not value
    ]
    if missing or not endpoint or not sql_server:
        raise SystemExit(f"missing settings: {', '.join(missing)} (see .env.example)")
    return endpoint, sql_server


def summarize(outcomes: list[AlertOutcome]) -> Counter[str]:
    totals: Counter[str] = Counter()
    for outcome in outcomes:
        totals["alerts"] += 1
        totals["skipped_alerts"] += outcome.skipped_reason is not None
        totals["matched_pairs"] += len(outcome.matches)
        totals["already_decided"] += outcome.already_decided
        totals["failures"] += len(outcome.failures)
        totals.update(f"decisions_{d.status.lower()}" for d in outcome.decisions)
    return totals


async def run_ingest(settings: Settings) -> Counter[str]:
    endpoint, sql_server = _require(settings)
    credential = DefaultAzureCredential()
    async with NWSClient.from_settings(settings) as nws:
        alerts = await nws.active_alerts(settings.nws_area_list)
    log.info("NWS returned %d active alert(s) for %s", len(alerts), settings.nws_areas)

    conn = await asyncio.to_thread(connect, sql_server, settings.sql_database, credential)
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
        log.warning("LLM_BASE_URL is not set: briefings are disabled for this run")
    totals: Counter[str] = Counter()
    outcomes: list[AlertOutcome] = []
    try:
        async with DecisionClient(endpoint, settings.decision_deployment, credential) as client:
            pipeline = SiteImpactPipeline(
                SqlDecisionStore(conn), client, crews_available=settings.crews_available_in_region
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
            for alert in alerts:
                outcome = await pipeline.ingest(alert)
                outcomes.append(outcome)
                if outcome.decisions or outcome.failures:
                    log.info(
                        "%s %s: %d new decision(s), %d failure(s)",
                        alert.event,
                        alert.alert_id,
                        len(outcome.decisions),
                        len(outcome.failures),
                    )
                briefing = await brief_after_decisions(briefings, outcome)
                if briefing is not None:
                    totals["llm_calls"] += briefing.llm_calls
                    totals["llm_calls_avoided"] += not briefing.trigger.triggered
                    totals.update(f"briefings_{r.status.lower()}" for r in briefing.final.values())
    finally:
        conn.close()
        if llm is not None:
            await llm.aclose()
    return summarize(outcomes) + totals


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    totals = asyncio.run(run_ingest(get_settings()))
    log.info("ingest done: %s", dict(totals))
    return 1 if totals["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
