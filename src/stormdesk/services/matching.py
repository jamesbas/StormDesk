"""Match alerts to sites (docs/SPEC.md §2.3, §2.6).

Two paths, chosen by whether the alert has a polygon:

1. Polygon present: ``sites.location.STIntersects(alerts.polygon) = 1``.
2. Zone-only (polygon NULL, the common case): ``sites.county_fips`` in ``alerts.same_codes``
   via ``OPENJSON``.

Inside-out polygons: SQL ``geography`` treats the side to the *left* of a ring's direction as
its interior, so a clockwise ring (which NWS sends; verified on live data) becomes the whole
Earth minus the warning area. :func:`alert_polygon_wkt` orients exterior rings counter-clockwise
before sending, and ``services/alerts.py`` repeats the guard in SQL (``MakeValid`` then
``ReorientObject`` when ``EnvelopeAngle() > 90``) as the fallback.

:func:`match_sites_in_memory` mirrors the SQL semantics with shapely for dry-run replay and tests.
It uses planar lon/lat edges, while SQL geography edges are great-circle arcs; on ~100 km warning
edges these differ by up to a few hundred meters, so sites hugging an edge can differ. SQL is the
production path.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

import pyodbc
import shapely
from shapely.geometry import MultiPolygon, Point, Polygon, shape
from shapely.geometry.polygon import orient

from stormdesk.clients.nws import Alert
from stormdesk.sites import Site

log = logging.getLogger(__name__)

MatchMethod = Literal["polygon", "same_code"]
WKT_PRECISION: Final = 6


@dataclass(frozen=True, slots=True)
class SiteMatch:
    site_id: int | None
    site_code: str
    method: MatchMethod


def alert_shape(geometry: Mapping[str, Any] | None) -> Polygon | MultiPolygon | None:
    """GeoJSON -> valid shapely (Multi)Polygon with CCW exterior rings, or None if unusable."""
    if geometry is None:
        return None
    try:
        geom = shape(geometry)
    except (ValueError, TypeError, AttributeError) as error:
        log.warning("unparseable alert geometry (%s); matching by SAME code", error)
        return None
    if not geom.is_valid:
        geom = shapely.make_valid(geom)
    polygons = _polygons(geom)
    if not polygons:
        log.warning("alert geometry has no polygon area; matching by SAME code")
        return None
    oriented = [orient(p, sign=1.0) for p in polygons]
    return oriented[0] if len(oriented) == 1 else MultiPolygon(oriented)


def _polygons(geom: shapely.Geometry) -> list[Polygon]:
    if isinstance(geom, Polygon):
        return [geom] if not geom.is_empty else []
    if hasattr(geom, "geoms"):  # MultiPolygon / GeometryCollection from make_valid
        return [p for part in geom.geoms for p in _polygons(part)]
    return []


def alert_polygon_wkt(geometry: Mapping[str, Any] | None) -> str | None:
    """WKT (lon lat order, as SQL geography expects) with SQL-geography-safe ring orientation."""
    geom = alert_shape(geometry)
    if geom is None:
        return None
    wkt: str = shapely.to_wkt(geom, rounding_precision=WKT_PRECISION, trim=True)
    return wkt


def match_sites_in_memory(alert: Alert, sites: Sequence[Site]) -> list[SiteMatch]:
    geom = alert_shape(alert.geometry)
    if geom is not None:
        shapely.prepare(geom)
        return [
            SiteMatch(site.site_id, site.site_code, "polygon")
            for site in sites
            if geom.intersects(Point(site.longitude, site.latitude))
        ]
    codes = set(alert.same_codes)
    return [
        SiteMatch(site.site_id, site.site_code, "same_code")
        for site in sites
        if site.county_fips in codes
    ]


MATCH_SITES_SQL: Final = """
SELECT s.site_id, s.site_code, CAST('polygon' AS VARCHAR(10)) AS method
FROM dbo.alerts AS a
JOIN dbo.sites AS s ON s.location.STIntersects(a.polygon) = 1
WHERE a.alert_id = ? AND a.polygon IS NOT NULL
UNION ALL
SELECT s.site_id, s.site_code, CAST('same_code' AS VARCHAR(10))
FROM dbo.alerts AS a
JOIN dbo.sites AS s
  ON EXISTS (SELECT 1 FROM OPENJSON(a.same_codes) AS j WHERE j.value = s.county_fips)
WHERE a.alert_id = ? AND a.polygon IS NULL
ORDER BY site_code;
"""


def match_sites(conn: pyodbc.Connection, alert_id: str) -> list[SiteMatch]:
    """Sites affected by a stored alert (see ``services.alerts.upsert_alert``)."""
    rows = conn.cursor().execute(MATCH_SITES_SQL, alert_id, alert_id).fetchall()
    return [SiteMatch(int(row.site_id), str(row.site_code), row.method) for row in rows]
