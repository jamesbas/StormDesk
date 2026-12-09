"""Read-only queries behind the console views (map, feed counters, briefings board)."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

import pyodbc
import shapely
from shapely.geometry import mapping

# Latest site_impact decision per site, for alerts that have not expired; sites without one are
# returned with NULL action (drawn grey).
_MAP_SITES_SQL: Final = """
WITH latest AS (
    SELECT d.site_id, COALESCE(d.override_action, d.action) AS action, d.status, d.impact_score,
           a.event,
           ROW_NUMBER() OVER (PARTITION BY d.site_id ORDER BY d.created_utc DESC, d.decision_id DESC) AS rn
    FROM dbo.decisions AS d
    JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
    JOIN dbo.alerts AS a ON a.alert_id = d.alert_id
    WHERE p.name = 'site_impact' AND d.site_id IS NOT NULL
      AND (a.expires_utc IS NULL OR a.expires_utc > SYSUTCDATETIME())
)
SELECT s.site_code, s.name, s.site_type, s.location.Lat AS lat, s.location.Long AS lon,
       l.action, l.status, l.impact_score, l.event
FROM dbo.sites AS s
LEFT JOIN latest AS l ON l.site_id = s.site_id AND l.rn = 1;
"""  # noqa: E501

_ACTIVE_ALERTS_SQL: Final = """
SELECT alert_id, event, headline, expires_utc, polygon.STAsText() AS wkt
FROM dbo.alerts
WHERE expires_utc IS NULL OR expires_utc > SYSUTCDATETIME();
"""

_STATUS_COUNTS_SQL: Final = """
SELECT d.status, COUNT(*) AS n
FROM dbo.decisions AS d JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
WHERE p.name = 'site_impact'
GROUP BY d.status;
"""

_BRIEFED_ALERTS_SQL: Final = """
SELECT TOP (?) b.alert_id, a.event, a.headline, t.reason, MAX(b.created_utc) AS last_utc
FROM dbo.briefings AS b
JOIN dbo.alerts AS a ON a.alert_id = b.alert_id
LEFT JOIN dbo.briefing_triggers AS t ON t.alert_id = b.alert_id
GROUP BY b.alert_id, a.event, a.headline, t.reason
ORDER BY last_utc DESC;
"""

_BRIEFING_ROWS_SQL: Final = """
SELECT alert_id, kind, content_md, grounded_prob, attempt, status, created_utc
FROM dbo.briefings
WHERE alert_id IN (SELECT value FROM OPENJSON(?))
ORDER BY alert_id, kind, attempt, briefing_id;
"""

_UNBRIEFED_SQL: Final = """
SELECT TOP (?) a.alert_id, a.event, a.headline, t.reason, t.max_impact_score
FROM dbo.alerts AS a
JOIN dbo.briefing_triggers AS t ON t.alert_id = a.alert_id
WHERE NOT EXISTS (SELECT 1 FROM dbo.briefings AS b WHERE b.alert_id = a.alert_id)
ORDER BY t.updated_utc DESC;
"""


def map_sites(conn: pyodbc.Connection) -> list[dict[str, Any]]:
    rows = conn.cursor().execute(_MAP_SITES_SQL).fetchall()
    return [
        {
            "site_code": r.site_code,
            "name": r.name,
            "site_type": r.site_type,
            "lat": float(r.lat),
            "lon": float(r.lon),
            "action": r.action,
            "status": r.status,
            "impact": None if r.impact_score is None else float(r.impact_score),
            "event": r.event,
        }
        for r in rows
    ]


def active_alerts_geojson(conn: pyodbc.Connection) -> dict[str, Any]:
    """Active polygon alerts as GeoJSON (orientation already fixed in SQL); zone-only counted."""
    features, zone_only = [], 0
    for r in conn.cursor().execute(_ACTIVE_ALERTS_SQL).fetchall():
        if r.wkt is None:
            zone_only += 1
            continue
        features.append(
            {
                "type": "Feature",
                "geometry": mapping(shapely.from_wkt(r.wkt)),
                "properties": {
                    "alert_id": r.alert_id,
                    "event": r.event,
                    "headline": r.headline,
                    "expires_utc": None if r.expires_utc is None else r.expires_utc.isoformat(),
                },
            }
        )
    return {"type": "FeatureCollection", "features": features, "zone_only_alerts": zone_only}


def decision_status_counts(conn: pyodbc.Connection) -> dict[str, int]:
    return {r.status: int(r.n) for r in conn.cursor().execute(_STATUS_COUNTS_SQL).fetchall()}


@dataclass(slots=True)
class BriefingRow:
    kind: str
    content_md: str
    grounded_prob: float | None
    attempt: int
    status: str
    created_utc: datetime


@dataclass(slots=True)
class AlertBriefings:
    alert_id: str
    event: str
    headline: str | None
    trigger_reason: str | None
    attempts: dict[str, list[BriefingRow]] = field(default_factory=dict)
    """kind -> rows in attempt order; the last one is current."""


def briefing_board(conn: pyodbc.Connection, limit: int = 10) -> list[AlertBriefings]:
    cursor = conn.cursor()
    alerts = cursor.execute(_BRIEFED_ALERTS_SQL, limit).fetchall()
    if not alerts:
        return []
    rows = cursor.execute(_BRIEFING_ROWS_SQL, json.dumps([a.alert_id for a in alerts])).fetchall()
    by_alert: dict[str, dict[str, list[BriefingRow]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        by_alert[r.alert_id][r.kind].append(
            BriefingRow(
                r.kind,
                r.content_md,
                None if r.grounded_prob is None else float(r.grounded_prob),
                int(r.attempt),
                r.status,
                r.created_utc,
            )
        )
    order = ("noc_briefing", "customer_notice", "onair_crawl")
    return [
        AlertBriefings(
            a.alert_id,
            a.event,
            a.headline,
            a.reason,
            {k: by_alert[a.alert_id][k] for k in order if k in by_alert[a.alert_id]},
        )
        for a in alerts
    ]


def unbriefed_alerts(conn: pyodbc.Connection, limit: int = 8) -> list[dict[str, Any]]:
    rows = conn.cursor().execute(_UNBRIEFED_SQL, limit).fetchall()
    return [
        {
            "alert_id": r.alert_id,
            "event": r.event,
            "headline": r.headline,
            "reason": r.reason,
            "max_impact": None if r.max_impact_score is None else float(r.max_impact_score),
        }
        for r in rows
    ]
