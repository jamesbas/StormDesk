"""Persist NWS alerts to ``dbo.alerts``, idempotently by NWS id (docs/SPEC.md §2.6, §2.12)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Final

import pyodbc

from stormdesk.clients.nws import Alert
from stormdesk.services.matching import alert_polygon_wkt

# The polygon is built server-side so SQL applies its own validity/orientation fallback even if
# the WKT it receives is inside-out (EnvelopeAngle > 90 means the ring wraps the rest of the globe).
UPSERT_ALERT_SQL: Final = """
DECLARE @alert_id VARCHAR(200) = ?, @event NVARCHAR(100) = ?, @severity VARCHAR(20) = ?,
        @certainty VARCHAR(20) = ?, @urgency VARCHAR(20) = ?, @headline NVARCHAR(500) = ?,
        @description NVARCHAR(MAX) = ?, @instruction NVARCHAR(MAX) = ?,
        @area_desc NVARCHAR(1000) = ?, @same_codes NVARCHAR(MAX) = ?, @wkt NVARCHAR(MAX) = ?,
        @sent DATETIME2 = ?, @effective DATETIME2 = ?, @expires DATETIME2 = ?,
        @source VARCHAR(10) = ?, @raw NVARCHAR(MAX) = ?;
DECLARE @polygon GEOGRAPHY = NULL;
IF @wkt IS NOT NULL
BEGIN
    SET @polygon = geography::STGeomFromText(@wkt, 4326);
    IF @polygon.STIsValid() = 0 SET @polygon = @polygon.MakeValid();
    IF @polygon.EnvelopeAngle() > 90 SET @polygon = @polygon.ReorientObject();
END;
MERGE dbo.alerts AS t
USING (SELECT @alert_id AS alert_id) AS s ON t.alert_id = s.alert_id
WHEN MATCHED THEN UPDATE SET
    event = @event, severity = @severity, certainty = @certainty, urgency = @urgency,
    headline = @headline, description = @description, instruction = @instruction,
    area_desc = @area_desc, same_codes = @same_codes, polygon = @polygon,
    sent_utc = @sent, effective_utc = @effective, expires_utc = @expires,
    source = @source, raw_json = @raw
WHEN NOT MATCHED THEN INSERT
    (alert_id, event, severity, certainty, urgency, headline, description, instruction,
     area_desc, same_codes, polygon, sent_utc, effective_utc, expires_utc, source, raw_json)
VALUES
    (@alert_id, @event, @severity, @certainty, @urgency, @headline, @description, @instruction,
     @area_desc, @same_codes, @polygon, @sent, @effective, @expires, @source, @raw);
"""


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC).replace(tzinfo=None)


def _clip(value: str | None, length: int) -> str | None:
    return None if value is None else value[:length]


def upsert_alert(conn: pyodbc.Connection, alert: Alert) -> None:
    """Insert or update one alert; the caller commits."""
    conn.cursor().execute(
        UPSERT_ALERT_SQL,
        alert.alert_id,
        _clip(alert.event, 100),
        _clip(alert.severity, 20),
        _clip(alert.certainty, 20),
        _clip(alert.urgency, 20),
        _clip(alert.headline, 500),
        alert.description,
        alert.instruction,
        _clip(alert.area_desc, 1000),
        json.dumps(list(alert.same_codes)),
        alert_polygon_wkt(alert.geometry),
        _utc(alert.sent),
        _utc(alert.effective),
        _utc(alert.expires),
        alert.source,
        json.dumps(alert.raw),
    )
