"""Briefing persistence, cost-guard accounting and v_economics against real SQL Server."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pyodbc
import pytest
import respx
from fakes import FakeDecider
from test_briefings import (
    BROKEN,
    CLEAN,
    DECISION_URL,
    ENDPOINT,
    Credential,
    FakeLLM,
    decision_verifier,
)

from stormdesk.clients.decision import DecisionClient
from stormdesk.clients.nws import Alert
from stormdesk.jobs.replay import load_replay_file
from stormdesk.services import reviews
from stormdesk.services.briefings import BriefingOutcome, BriefingService, SqlBriefingStore
from stormdesk.services.decisions import SiteImpactPipeline, SqlDecisionStore

pytestmark = pytest.mark.sql

REPO_ROOT = Path(__file__).resolve().parents[2]
POLYGON_ALERTS = [
    a
    for a in load_replay_file(REPO_ROOT / "replay" / "synthetic_derecho_ohio_valley.json")
    if a.has_polygon
]


def decided_alert(conn: pyodbc.Connection, tag: str, index: int, impact: float) -> Alert:
    alert = POLYGON_ALERTS[index].model_copy(
        update={"alert_id": f"{POLYGON_ALERTS[index].alert_id}.{tag}"}
    )
    pipeline = SiteImpactPipeline(
        SqlDecisionStore(conn),
        FakeDecider(("prestage_generator", 0.9, 0.9, impact)),
        now=lambda: alert.sent + timedelta(minutes=5),
    )
    assert asyncio.run(pipeline.ingest(alert)).decisions
    return alert


def maybe_brief(conn: pyodbc.Connection, alert_id: str, llm: FakeLLM) -> BriefingOutcome:
    async def go() -> BriefingOutcome:
        async with DecisionClient(
            ENDPOINT, "decision-11", Credential(), backoff_base_s=0, backoff_max_s=0
        ) as decider:
            service = BriefingService(SqlBriefingStore(conn), llm, decider, impact_threshold=1.5)
            return await service.maybe_brief(alert_id)

    with respx.mock:
        respx.post(DECISION_URL).mock(side_effect=decision_verifier)
        return asyncio.run(go())


def economics(conn: pyodbc.Connection) -> dict[str, tuple[int, int]]:
    rows = (
        conn.cursor().execute("SELECT call_type, calls, in_tokens FROM dbo.v_economics").fetchall()
    )
    return {r.call_type: (int(r.calls), int(r.in_tokens)) for r in rows}


def test_briefing_context_comes_from_stored_alert_and_decisions(
    sql_conn: pyodbc.Connection,
) -> None:
    alert = decided_alert(sql_conn, "ctx", 3, 1.7)

    ctx = SqlBriefingStore(sql_conn).briefing_context(alert.alert_id)

    assert ctx is not None
    assert ctx.max_impact == 1.7
    assert ctx.alert["event"] == alert.event
    assert ctx.alert["issued_by"] == alert.sender_name
    assert ctx.alert["expires_local"].endswith(("EDT", "EST"))
    assert ctx.alert["affected_sites_total"] == len(ctx.sites)
    assert {s["decided_action"] for s in ctx.sites} == {"prestage_generator"}
    assert {s["decision_status"] for s in ctx.sites} == {"automatic"}
    assert all(s["site_code"].startswith("CW-") for s in ctx.sites)
    assert SqlBriefingStore(sql_conn).briefing_context("urn:missing") is None


def test_briefings_persist_once_and_count_one_llm_call_per_generation(
    sql_conn: pyodbc.Connection,
) -> None:
    alert = decided_alert(sql_conn, "persist", 4, 1.6)
    before = economics(sql_conn)

    outcome = maybe_brief(sql_conn, alert.alert_id, FakeLLM(BROKEN, CLEAN))
    again = maybe_brief(sql_conn, alert.alert_id, FakeLLM(CLEAN))

    cursor = sql_conn.cursor()
    rows = cursor.execute(
        "SELECT kind, attempt, status, grounded_prob, llm_latency_ms FROM dbo.briefings "
        "WHERE alert_id = ? ORDER BY briefing_id",
        alert.alert_id,
    ).fetchall()
    assert [(r.kind, r.attempt, r.status) for r in rows] == [
        ("noc_briefing", 1, "FLAGGED"),
        ("customer_notice", 1, "PUBLISHED"),
        ("onair_crawl", 1, "PUBLISHED"),
        ("noc_briefing", 2, "PUBLISHED"),
    ]
    assert float(rows[0].grounded_prob) == 0.03
    assert [r.llm_latency_ms is not None for r in rows] == [True, False, False, True]
    checks = cursor.execute(
        "SELECT d.status, d.site_id FROM dbo.decisions AS d JOIN dbo.decision_policies AS p "
        "ON p.policy_id = d.policy_id WHERE d.alert_id = ? AND p.name = 'briefing_grounded' "
        "ORDER BY d.decision_id",
        alert.alert_id,
    ).fetchall()
    assert [(c.status, c.site_id) for c in checks] == [
        ("REVIEW", None), ("AUTO", None), ("AUTO", None), ("AUTO", None),
    ]  # fmt: skip
    trigger = cursor.execute(
        "SELECT triggered, reason FROM dbo.briefing_triggers WHERE alert_id = ?", alert.alert_id
    ).fetchone()
    assert (bool(trigger.triggered), trigger.reason) == (True, "impact_threshold")
    assert (outcome.llm_calls, again.skipped_reason) == (2, "already_briefed")

    after = economics(sql_conn)
    assert after["llm"][0] - before["llm"][0] == 2  # not 4 rows, not 6 kinds
    assert after["llm"][1] - before["llm"][1] == 1501 + 1502
    assert after["decision"][0] - before["decision"][0] == 4  # the grounding checks
    review_queue = reviews.list_decisions(sql_conn, "REVIEW", 500)
    assert all(d.policy == "site_impact" for d in review_queue)


def test_alerts_below_the_impact_threshold_count_as_llm_calls_avoided(
    sql_conn: pyodbc.Connection,
) -> None:
    alert = decided_alert(sql_conn, "quiet", 5, 1.2)
    before = economics(sql_conn)["llm_avoided"][0]

    outcome = maybe_brief(sql_conn, alert.alert_id, FakeLLM(CLEAN))

    assert (outcome.skipped_reason, outcome.llm_calls) == ("below_threshold", 0)
    assert economics(sql_conn)["llm_avoided"][0] == before + 1
