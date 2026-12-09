"""Console routes against real SQL Server (LocalDB or STORMDESK_TEST_SQL)."""

import asyncio
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyodbc
import pytest
import respx
from fakes import FakeDecider
from fastapi.testclient import TestClient
from test_briefings import (
    BROKEN,
    CLEAN,
    DECISION_URL,
    ENDPOINT,
    Credential,
    FakeLLM,
    decision_verifier,
)
from test_web_ui import PNG

from stormdesk.clients.decision import (
    ChoiceAnswer,
    DecisionClient,
    DecisionResult,
    NoulAnswer,
    Question,
    ScoreAnswer,
    Usage,
)
from stormdesk.clients.nws import Alert
from stormdesk.config import Settings, get_settings
from stormdesk.jobs.replay import load_replay_file, rebase
from stormdesk.services.decisions import SiteImpactPipeline, SqlDecisionStore, policy_versions
from stormdesk.web.api import get_db
from stormdesk.web.app import create_app
from stormdesk.web.services import AppServices, get_services

pytestmark = pytest.mark.sql

REPO_ROOT = Path(__file__).resolve().parents[2]
POLYGON_ALERTS = [
    a
    for a in load_replay_file(REPO_ROOT / "replay" / "synthetic_derecho_ohio_valley.json")
    if a.has_polygon
]


class PhotoDecider:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, Mapping[str, Any] | None]] = []

    async def decide(
        self,
        state: str | Mapping[str, Any],
        questions: Mapping[str, Question | Mapping[str, Any]],
        assets: Mapping[str, Mapping[str, str]] | None = None,
        *,
        policy: str | None = None,
    ) -> DecisionResult:
        self.calls.append((state, assets))
        return DecisionResult(
            answers={
                "damage": NoulAnswer(0.81),
                "flooding": NoulAnswer(0.07),
                "downed_line": NoulAnswer(0.64),
                "severity": ScoreAnswer(2.2, ("None", "Cosmetic", "Functional", "Unsafe"), None),
                "usable": ChoiceAnswer("usable", {"usable": 0.95}),
            },
            raw={"model": "microsoft-decision-1.1", "answers": {}},
            request={"state": state, "assets": {"site.png": {"data_base64": "<redacted>"}}},
            latency_ms=140,
            attempts=1,
            usage=Usage(1800, None, None, {"input_tokens": 1800}),
            model="microsoft-decision-1.1",
        )


def live_alert(tag: str, index: int) -> Alert:
    """A synthetic polygon alert re-based to now, so it is active on the map."""
    alert = POLYGON_ALERTS[index]
    return rebase(alert, datetime.now(UTC) - timedelta(minutes=1), tag)


def decide(conn: pyodbc.Connection, alert: Alert, *answers: Any) -> None:
    pipeline = SiteImpactPipeline(SqlDecisionStore(conn), FakeDecider(*answers))
    assert asyncio.run(pipeline.ingest(alert)).decisions


@pytest.fixture
def services(tmp_path: Path) -> AppServices:
    return AppServices(
        Settings(
            _env_file=None,
            eval_reviews_file=tmp_path / "from_reviews.jsonl",
            decision_price_per_1m_input=0.5,
            llm_price_per_1m_input=2.0,
            llm_price_per_1m_output=8.0,
        )
    )


@pytest.fixture
def client(sql_conn: pyodbc.Connection, services: AppServices) -> TestClient:
    app = create_app()

    def db() -> Iterator[pyodbc.Connection]:
        yield sql_conn

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_services] = lambda: services
    app.dependency_overrides[get_settings] = lambda: services.settings
    return TestClient(app)


def status_of(conn: pyodbc.Connection, decision_id: int) -> tuple[str, str | None]:
    row = (
        conn.cursor()
        .execute(
            "SELECT status, override_action FROM dbo.decisions WHERE decision_id = ?", decision_id
        )
        .fetchone()
    )
    return row.status, row.override_action


def ids_by_status(conn: pyodbc.Connection, alert_id: str) -> dict[str, int]:
    rows = (
        conn.cursor()
        .execute("SELECT decision_id, status FROM dbo.decisions WHERE alert_id = ?", alert_id)
        .fetchall()
    )
    return {r.status: int(r.decision_id) for r in rows}


def test_feed_map_and_review_flow(client: TestClient, sql_conn: pyodbc.Connection) -> None:
    alert = live_alert("ui-review", 0)  # a severe thunderstorm warning covering many sites
    decide(sql_conn, alert, ("dispatch_crew", 0.97, 0.9), ("prestage_generator", 0.93, 0.9))
    ids = ids_by_status(sql_conn, alert.alert_id)

    feed = client.get("/ui/feed").text
    assert 'hx-trigger="every 3s"' in feed
    assert "NEEDS REVIEW" in feed and "prestage generator" in feed

    sites = client.get("/api/map/sites").json()
    lit = {s["site_code"]: s for s in sites if s["action"]}
    assert {s["action"] for s in lit.values()} >= {"dispatch_crew", "prestage_generator"}
    alerts = client.get("/api/map/alerts").json()
    mine = [f for f in alerts["features"] if f["properties"]["alert_id"] == alert.alert_id]
    assert mine and mine[0]["geometry"]["type"] == "Polygon"

    review = client.get("/ui/review").text
    assert f"/ui/review/{ids['REVIEW']}/approve" in review
    assert "crew dispatch always needs human approval" in review

    bad = client.post(f"/ui/review/{ids['AUTO']}/override", data={"action": "evacuate"}).text
    assert "unknown action" in bad
    client.post(
        f"/ui/review/{ids['REVIEW']}/approve", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "lead"}
    )
    ok = client.post(
        f"/ui/review/{ids['AUTO']}/override", data={"action": "dispatch_crew", "note": "tower lean"}
    ).text
    assert "saved as an eval case" in ok
    assert status_of(sql_conn, ids["REVIEW"]) == ("APPROVED", None)
    assert status_of(sql_conn, ids["AUTO"]) == ("OVERRIDDEN", "dispatch_crew")


def test_threshold_slider_writes_a_new_policy_version(
    client: TestClient, sql_conn: pyodbc.Connection
) -> None:
    store = SqlDecisionStore(sql_conn)
    before = store.active_policy("site_impact")
    next_version = max(v.version for v in policy_versions(sql_conn)) + 1
    try:
        preview = client.get("/admin/threshold/preview", params={"threshold": 0.95}).text
        assert "stored decisions would run automatically" in preview

        saved = client.post("/admin/threshold", data={"threshold": "0.93"}).text
        after = store.active_policy("site_impact")
        assert f"site_impact v{after.version} is active" in saved
        assert (after.version, after.auto_threshold) == (next_version, 0.93)
        assert after.questions_json == before.questions_json
        assert client.post("/admin/threshold", data={"threshold": "0.2"}).status_code == 422
        assert "auto_threshold" in client.get("/admin").text
    finally:
        sql_conn.cursor().execute(
            "UPDATE dbo.decision_policies SET is_active = CASE WHEN version = ? THEN 1 ELSE 0 END "
            "WHERE name = 'site_impact';",
            before.version,
        )
        sql_conn.commit()


def test_photo_check_returns_five_answers_and_counts_as_a_decision_call(
    client: TestClient, services: AppServices, sql_conn: pyodbc.Connection
) -> None:
    decider = PhotoDecider()
    services.decider = decider
    site_code = sql_conn.cursor().execute("SELECT TOP 1 site_code FROM dbo.sites").fetchone()[0]
    before = client.get("/ui/economics").text

    result = client.post(
        "/ui/photo", files={"photo": ("site.png", PNG, "image/png")}, data={"site_code": site_code}
    ).text

    state, assets = decider.calls[0]
    assert "image:site.png" in state and site_code in state
    assert assets is not None and assets["site.png"]["format"] == "png"
    assert all(v in result for v in ("0.81", "0.07", "0.64", "2.20", "usable", "Functional"))
    row = (
        sql_conn.cursor()
        .execute(
            "SELECT TOP 1 usable, input_tokens, damage_prob "
            "FROM dbo.photo_checks ORDER BY check_id DESC"
        )
        .fetchone()
    )
    assert (row.usable, row.input_tokens, float(row.damage_prob)) == ("usable", 1800, 0.81)
    assert (
        "JPEG or PNG"
        in client.post("/ui/photo", files={"photo": ("x.gif", b"GIF89a", "image/gif")}).text
    )
    assert before != client.get("/ui/economics").text  # the photo call is counted


def test_economics_panel_uses_configured_prices(client: TestClient) -> None:
    panel = client.get("/ui/economics").text

    assert 'hx-trigger="every 5s"' in panel
    assert "Decision 1.1 calls" in panel and "LLM calls avoided" in panel
    assert "$0.5/1M input" in panel
    assert "price not set" not in panel


def test_generated_briefing_shows_regeneration_and_the_tamper_test_is_caught(
    client: TestClient, services: AppServices, sql_conn: pyodbc.Connection
) -> None:
    alert = live_alert("ui-brief", 7)
    decide(sql_conn, alert, ("prestage_generator", 0.9, 0.9, 1.2))  # below threshold: no LLM yet

    async def run(path: str) -> str:
        async with DecisionClient(
            ENDPOINT, "decision-11", Credential(), backoff_base_s=0, backoff_max_s=0
        ) as decider:
            services.decider, services.llm = decider, FakeLLM(BROKEN, CLEAN)
            response = await asyncio.to_thread(client.post, path, data={"alert_id": alert.alert_id})
            return response.text

    # TestClient talks to the app in-process, so respx only intercepts the Decision calls.
    with respx.mock as router:
        router.post(DECISION_URL).mock(side_effect=decision_verifier)
        generated = asyncio.run(run("/ui/briefings/generate"))
        tamper = asyncio.run(run("/ui/briefings/tamper"))

    assert "Generated with 2 LLM call(s)" in generated
    assert "regenerated" in generated and "Attempt 1 was FLAGGED" in generated
    assert "Caught" in tamper and "grounded 0.03" in tamper
    trigger = (
        sql_conn.cursor()
        .execute("SELECT reason FROM dbo.briefing_triggers WHERE alert_id = ?", alert.alert_id)
        .fetchone()
    )
    assert trigger.reason == "manual"
    assert json.loads(json.dumps(client.get("/ui/briefings").text)).count("PUBLISHED") >= 3
