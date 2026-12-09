"""Decision persistence and review API against real SQL Server (LocalDB or STORMDESK_TEST_SQL)."""

import asyncio
import json
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pyodbc
import pytest
from fakes import FakeDecider
from fastapi.testclient import TestClient

from stormdesk.clients.decision import seed_policy_versions
from stormdesk.clients.nws import Alert
from stormdesk.config import Settings, get_settings
from stormdesk.jobs.replay import load_replay_file
from stormdesk.services.decisions import (
    AlertOutcome,
    DecisionRecord,
    SiteImpactPipeline,
    SqlDecisionStore,
)
from stormdesk.web.api import get_db
from stormdesk.web.app import create_app

pytestmark = pytest.mark.sql

REPO_ROOT = Path(__file__).resolve().parents[2]
POLYGON_ALERTS = [
    a
    for a in load_replay_file(REPO_ROOT / "replay" / "synthetic_derecho_ohio_valley.json")
    if a.has_polygon
]


def fresh_alert(tag: str, index: int = 0) -> Alert:
    alert = POLYGON_ALERTS[index]
    return alert.model_copy(update={"alert_id": f"{alert.alert_id}.{tag}"})


def ingest(conn: pyodbc.Connection, alert: Alert, decider: FakeDecider) -> AlertOutcome:
    pipeline = SiteImpactPipeline(
        SqlDecisionStore(conn), decider, now=lambda: alert.sent + timedelta(minutes=5)
    )
    return asyncio.run(pipeline.ingest(alert))


def statuses(conn: pyodbc.Connection, alert_id: str) -> dict[int, str]:
    rows = (
        conn.cursor()
        .execute("SELECT decision_id, status FROM dbo.decisions WHERE alert_id = ?", alert_id)
        .fetchall()
    )
    return {int(r.decision_id): str(r.status) for r in rows}


def test_active_policy_is_the_newest_seeded_site_impact_version(
    sql_conn: pyodbc.Connection,
) -> None:
    policy = SqlDecisionStore(sql_conn).active_policy("site_impact")

    assert (policy.version, policy.auto_threshold) == (
        max(seed_policy_versions("site_impact")),
        0.85,
    )
    assert list(policy.questions) == ["action", "impact", "power_loss", "info_sufficient"]


def test_pipeline_persists_one_decision_per_site_and_is_idempotent(
    sql_conn: pyodbc.Connection,
) -> None:
    alert = fresh_alert("idem")
    decider = FakeDecider(("dispatch_crew", 0.96, 0.9), ("monitor", 0.91, 0.9))

    first = ingest(sql_conn, alert, decider)
    second = ingest(sql_conn, alert, decider)

    assert len(first.matches) >= 2
    assert len(decider.calls) == len(first.matches)
    assert sorted(statuses(sql_conn, alert.alert_id).values()) == sorted(
        ["REVIEW"] + ["AUTO"] * (len(first.matches) - 1)
    )
    assert (second.decisions, second.already_decided) == ([], len(first.matches))
    row = (
        sql_conn.cursor()
        .execute(
            "SELECT TOP 1 request_json, response_json, latency_ms, input_tokens, action_prob "
            "FROM dbo.decisions WHERE alert_id = ?",
            alert.alert_id,
        )
        .fetchone()
    )
    assert set(json.loads(row.request_json)["state"]) == {"alert", "site", "ops_context"}
    assert json.loads(row.response_json)["model"] == "microsoft-decision-1.1"
    assert (row.latency_ms, row.input_tokens) == (87, 640)


def test_duplicate_insert_returns_none(sql_conn: pyodbc.Connection) -> None:
    alert = fresh_alert("dup")
    ingest(sql_conn, alert, FakeDecider())
    existing = (
        sql_conn.cursor()
        .execute(
            "SELECT TOP 1 site_id, policy_id FROM dbo.decisions WHERE alert_id = ?", alert.alert_id
        )
        .fetchone()
    )
    record = DecisionRecord(
        alert.alert_id, existing.site_id, existing.policy_id, "monitor", 0.9, 1.0, 0.5, 0.9,
        "AUTO", 10, None, "{}", "{}",
    )  # fmt: skip

    assert SqlDecisionStore(sql_conn).insert_decision(record) is None


def test_threshold_only_policy_bump_gates_new_alerts_without_redeciding_old_ones(
    sql_conn: pyodbc.Connection,
) -> None:
    old, new = fresh_alert("bump-old", 0), fresh_alert("bump-new", 1)
    ingest(sql_conn, old, FakeDecider(("monitor", 0.9, 0.9)))
    active = SqlDecisionStore(sql_conn).active_policy("site_impact").version
    cursor = sql_conn.cursor()
    cursor.execute(
        "INSERT INTO dbo.decision_policies (name, version, questions_json, auto_threshold, is_active) "  # noqa: E501
        "SELECT name, (SELECT MAX(version) + 1 FROM dbo.decision_policies WHERE name = 'site_impact'), "  # noqa: E501
        "questions_json, 0.950, 0 FROM dbo.decision_policies "
        "WHERE name = 'site_impact' AND is_active = 1; "
        "UPDATE dbo.decision_policies SET is_active = CASE WHEN version = "
        "(SELECT MAX(version) FROM dbo.decision_policies WHERE name = 'site_impact') THEN 1 ELSE 0 END "  # noqa: E501
        "WHERE name = 'site_impact';"
    )
    sql_conn.commit()
    try:
        again = FakeDecider(("monitor", 0.9, 0.9))
        assert ingest(sql_conn, old, again).decisions == []
        assert again.calls == []

        outcome = ingest(sql_conn, new, FakeDecider(("monitor", 0.9, 0.9)))
        assert {d.status for d in outcome.decisions} == {"REVIEW"}  # 0.90 < 0.95
    finally:
        cursor.execute(
            "UPDATE dbo.decision_policies SET is_active = CASE WHEN version = ? THEN 1 ELSE 0 END "
            "WHERE name = 'site_impact';",
            active,
        )
        sql_conn.commit()


# --------------------------------------------------------------------------- review API


@pytest.fixture
def api(sql_conn: pyodbc.Connection, tmp_path: Path) -> Iterator[tuple[TestClient, Path]]:
    reviews_file = tmp_path / "from_reviews.jsonl"
    app = create_app()

    def db() -> Iterator[pyodbc.Connection]:
        yield sql_conn

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, eval_reviews_file=reviews_file
    )
    yield TestClient(app), reviews_file


@pytest.fixture
def review_and_auto(sql_conn: pyodbc.Connection, request: pytest.FixtureRequest) -> tuple[int, int]:
    alert = fresh_alert(f"api-{request.node.name}", 2)
    ingest(sql_conn, alert, FakeDecider(("dispatch_crew", 0.96, 0.9), ("monitor", 0.91, 0.9)))
    by_status = {status: id_ for id_, status in statuses(sql_conn, alert.alert_id).items()}
    return by_status["REVIEW"], by_status["AUTO"]


def test_list_decisions_filters_by_status(
    api: tuple[TestClient, Path], review_and_auto: tuple[int, int]
) -> None:
    client, _ = api
    review_id, _ = review_and_auto

    response = client.get("/api/decisions", params={"status": "REVIEW", "limit": 500})

    assert response.status_code == 200
    body = response.json()
    assert {d["status"] for d in body} == {"REVIEW"}
    mine = next(d for d in body if d["decision_id"] == review_id)
    assert mine["action"] == "dispatch_crew"
    assert mine["site_code"].startswith("CW-")
    assert mine["event"] and mine["policy"] == "site_impact"
    assert client.get("/api/decisions", params={"status": "PENDING"}).status_code == 422


def test_approve_moves_review_to_approved_once(
    api: tuple[TestClient, Path], review_and_auto: tuple[int, int]
) -> None:
    client, _ = api
    review_id, auto_id = review_and_auto

    approved = client.post(
        f"/api/decisions/{review_id}/approve",
        headers={"X-MS-CLIENT-PRINCIPAL-NAME": "duty.manager@contoso.example"},
    )

    assert approved.status_code == 200, approved.json()
    assert approved.json()["status"] == "APPROVED"
    assert approved.json()["reviewed_by"] == "duty.manager@contoso.example"
    assert client.post(f"/api/decisions/{review_id}/approve").status_code == 409
    assert client.post(f"/api/decisions/{auto_id}/approve").status_code == 409
    assert client.post("/api/decisions/999999999/approve").status_code == 404


def test_override_records_the_human_label_and_appends_an_eval_case(
    api: tuple[TestClient, Path], review_and_auto: tuple[int, int]
) -> None:
    client, reviews_file = api
    _, auto_id = review_and_auto

    response = client.post(
        f"/api/decisions/{auto_id}/override",
        json={"action": "prestage_generator", "reviewed_by": "ops1", "note": "feeder lost"},
    )

    assert response.status_code == 200
    assert (response.json()["status"], response.json()["override_action"]) == (
        "OVERRIDDEN",
        "prestage_generator",
    )
    (case,) = [json.loads(line) for line in reviews_file.read_text(encoding="utf-8").splitlines()]
    assert case["id"] == f"review-{auto_id}"
    assert case["expected_action"] == "prestage_generator"
    assert case["model"] == {"action": "monitor", "action_prob": 0.91, "status": "AUTO"}
    assert set(case["state"]) == {"alert", "site", "ops_context"}
    active = max(seed_policy_versions("site_impact"))
    assert (case["reviewed_by"], case["note"], case["policy_version"]) == (
        "ops1",
        "feeder lost",
        active,
    )
    again = client.post(f"/api/decisions/{auto_id}/override", json={"action": "no_action"})
    assert again.status_code == 409


@pytest.mark.parametrize(
    ("action", "message"),
    [("evacuate", "unknown action 'evacuate'"), ("dispatch_crew", "approve it instead")],
)
def test_override_rejects_unknown_or_unchanged_actions(
    api: tuple[TestClient, Path], review_and_auto: tuple[int, int], action: str, message: str
) -> None:
    client, reviews_file = api
    review_id, _ = review_and_auto

    response = client.post(f"/api/decisions/{review_id}/override", json={"action": action})

    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert not reviews_file.exists()
