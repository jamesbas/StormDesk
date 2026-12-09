"""Matching against real SQL Server spatial types (LocalDB or STORMDESK_TEST_SQL)."""

import json
from pathlib import Path
from typing import Any

import pyodbc
import pytest
from shapely.geometry import Point

from stormdesk.clients.nws import Alert
from stormdesk.jobs.replay import load_replay_file
from stormdesk.services import alerts as alerts_service
from stormdesk.services.alerts import upsert_alert
from stormdesk.services.matching import alert_shape, match_sites, match_sites_in_memory
from stormdesk.sites import read_sites_csv

pytestmark = pytest.mark.sql

REPO_ROOT = Path(__file__).resolve().parents[2]
SITES = read_sites_csv(REPO_ROOT / "db" / "seed" / "sites_contoso.csv")
ANCHOR = SITES[0]


def _alert(alert_id: str, geometry: dict[str, Any] | None, same: list[str]) -> Alert:
    return Alert.from_feature(
        {
            "type": "Feature",
            "geometry": geometry,
            "properties": {
                "id": alert_id,
                "event": "Severe Thunderstorm Warning",
                "headline": "test",
                "sent": "2026-06-29T15:00:00-04:00",
                "expires": "2026-06-29T15:45:00-04:00",
                "geocode": {"SAME": same},
            },
        }
    )


def _store(conn: pyodbc.Connection, alert: Alert) -> None:
    upsert_alert(conn, alert)
    conn.commit()


def test_bootstrap_seeds_sites_and_policies_and_is_idempotent(
    sql_conn: pyodbc.Connection,
) -> None:
    import db_bootstrap as boot

    cursor = sql_conn.cursor()
    assert cursor.execute("SELECT COUNT(*) FROM dbo.sites").fetchone()[0] == len(SITES)
    policies = cursor.execute(
        "SELECT name, version FROM dbo.decision_policies WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    # The newest seeded version of each policy is active (site_impact v2 superseded v1).
    assert [(p.name, p.version) for p in policies] == [
        ("briefing_grounded", 1),
        ("photo_check", 1),
        ("site_impact", 2),
    ]
    lat, lon = cursor.execute(
        "SELECT location.Lat, location.Long FROM dbo.sites WHERE site_code = ?", ANCHOR.site_code
    ).fetchone()
    assert (round(lat, 5), round(lon, 5)) == (ANCHOR.latitude, ANCHOR.longitude)
    pending = boot.plan(boot.load_scripts(REPO_ROOT / "db"), boot.applied_scripts(sql_conn))
    assert pending == []


def test_inside_out_polygon_is_reoriented_by_the_sql_fallback(
    sql_conn: pyodbc.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    lat, lon = ANCHOR.latitude, ANCHOR.longitude
    clockwise = (
        f"POLYGON(({lon - 0.01} {lat + 0.01}, {lon + 0.01} {lat + 0.01}, "
        f"{lon + 0.01} {lat - 0.01}, {lon - 0.01} {lat - 0.01}, {lon - 0.01} {lat + 0.01}))"
    )
    # Bypass the Python-side orientation fix so SQL receives the raw inside-out ring.
    monkeypatch.setattr(alerts_service, "alert_polygon_wkt", lambda _: clockwise)
    _store(sql_conn, _alert("urn:test:inside-out", {"type": "Polygon"}, [ANCHOR.county_fips]))

    envelope, area_km2 = (
        sql_conn.cursor()
        .execute(
            "SELECT polygon.EnvelopeAngle(), polygon.STArea() / 1e6 FROM dbo.alerts "
            "WHERE alert_id = ?",
            "urn:test:inside-out",
        )
        .fetchone()
    )
    matches = match_sites(sql_conn, "urn:test:inside-out")

    assert envelope < 1
    assert area_km2 < 10
    assert ANCHOR.site_code in {m.site_code for m in matches}
    assert len(matches) < 5
    assert {m.method for m in matches} == {"polygon"}


def test_zone_only_alert_matches_all_sites_in_its_same_counties(
    sql_conn: pyodbc.Connection,
) -> None:
    counties = sorted({s.county_fips for s in SITES[:3]})
    _store(sql_conn, _alert("urn:test:zones", None, counties))

    matches = match_sites(sql_conn, "urn:test:zones")

    assert {m.site_code for m in matches} == {
        s.site_code for s in SITES if s.county_fips in counties
    }
    assert {m.method for m in matches} == {"same_code"}


def test_upsert_is_idempotent_by_nws_id(sql_conn: pyodbc.Connection) -> None:
    first = _alert("urn:test:upsert", None, ["039049"])
    _store(sql_conn, first)
    _store(sql_conn, first.model_copy(update={"headline": "updated"}))

    rows = (
        sql_conn.cursor()
        .execute(
            "SELECT headline, same_codes FROM dbo.alerts WHERE alert_id = ?", "urn:test:upsert"
        )
        .fetchall()
    )

    assert len(rows) == 1
    assert rows[0].headline == "updated"
    assert json.loads(rows[0].same_codes) == ["039049"]


def test_sql_and_in_memory_matching_agree_on_the_synthetic_derecho(
    sql_conn: pyodbc.Connection,
) -> None:
    """Identical except for sites hugging a polygon edge (geodesic vs planar edges)."""
    by_code = {s.site_code: s for s in SITES}
    for replay_alert in load_replay_file(
        REPO_ROOT / "replay" / "synthetic_derecho_ohio_valley.json"
    ):
        _store(sql_conn, replay_alert)
        in_sql = {(m.site_code, m.method) for m in match_sites(sql_conn, replay_alert.alert_id)}
        in_memory = {(m.site_code, m.method) for m in match_sites_in_memory(replay_alert, SITES)}
        shape = alert_shape(replay_alert.geometry)
        if shape is None:
            assert in_sql == in_memory, replay_alert.alert_id
            continue
        for code, _ in in_sql ^ in_memory:
            site = by_code[code]
            edge_km = shape.boundary.distance(Point(site.longitude, site.latitude)) * 85
            assert edge_km < 1.0, (replay_alert.alert_id, code, edge_km)
