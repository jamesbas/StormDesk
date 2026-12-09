from typing import Any

import shapely

from stormdesk.clients.nws import Alert
from stormdesk.services.matching import alert_polygon_wkt, alert_shape, match_sites_in_memory
from stormdesk.sites import Site

# A ~1.1 km square around (lon -83.0, lat 40.0), clockwise like the live NWS feed.
CW_SQUARE = [[-83.01, 40.01], [-82.99, 40.01], [-82.99, 39.99], [-83.01, 39.99], [-83.01, 40.01]]
CCW_SQUARE = list(reversed(CW_SQUARE))


def polygon(ring: list[list[float]]) -> dict[str, Any]:
    return {"type": "Polygon", "coordinates": [ring]}


def alert(geometry: dict[str, Any] | None, same: list[str], alert_id: str = "urn:test:1") -> Alert:
    return Alert.from_feature(
        {
            "type": "Feature",
            "geometry": geometry,
            "properties": {
                "id": alert_id,
                "event": "Severe Thunderstorm Warning",
                "sent": "2026-06-29T15:00:00-04:00",
                "geocode": {"SAME": same},
            },
        }
    )


def site(code: str, lat: float, lon: float, fips: str = "039049") -> Site:
    return Site(
        site_code=code,
        site_type="cell_macro",
        name=code,
        state_code="OH",
        county_fips=fips,
        latitude=lat,
        longitude=lon,
        backup_power="battery_4h",
        criticality=2,
    )


INSIDE = site("CW-OH-0001", 40.0, -83.0)
OUTSIDE_SAME_COUNTY = site("CW-OH-0002", 40.1, -83.1)
OTHER_COUNTY = site("CW-OH-0003", 41.5, -81.7, fips="039035")


def test_inside_out_clockwise_ring_is_reoriented_for_sql_geography() -> None:
    wkt = alert_polygon_wkt(polygon(CW_SQUARE))

    assert wkt is not None
    parsed = shapely.from_wkt(wkt)
    assert parsed.exterior.is_ccw
    assert parsed.equals(shapely.geometry.shape(polygon(CW_SQUARE)))
    assert wkt.startswith("POLYGON ((-83.01 40.01")  # lon lat order, as geography WKT expects


def test_counter_clockwise_ring_is_kept() -> None:
    wkt = alert_polygon_wkt(polygon(CCW_SQUARE))

    assert wkt is not None
    assert shapely.from_wkt(wkt).exterior.is_ccw


def test_self_intersecting_ring_is_made_valid() -> None:
    bowtie = [[-85.0, 39.0], [-84.0, 40.0], [-84.0, 39.0], [-85.0, 40.0], [-85.0, 39.0]]

    geom = alert_shape(polygon(bowtie))

    assert geom is not None
    assert geom.is_valid
    assert geom.geom_type == "MultiPolygon"
    assert all(part.exterior.is_ccw for part in geom.geoms)


def test_zone_only_or_unsupported_geometry_has_no_polygon() -> None:
    assert alert_polygon_wkt(None) is None
    assert alert(None, ["039049"]).geometry is None
    assert alert({"type": "Point", "coordinates": [-83, 40]}, ["039049"]).geometry is None


def test_polygon_alert_matches_sites_inside_the_polygon_only() -> None:
    matches = match_sites_in_memory(
        alert(polygon(CW_SQUARE), ["039049"]), [INSIDE, OUTSIDE_SAME_COUNTY, OTHER_COUNTY]
    )

    assert [(m.site_code, m.method) for m in matches] == [("CW-OH-0001", "polygon")]


def test_zone_only_alert_matches_by_same_code() -> None:
    matches = match_sites_in_memory(
        alert(None, ["039049", "039041"]), [INSIDE, OUTSIDE_SAME_COUNTY, OTHER_COUNTY]
    )

    assert {(m.site_code, m.method) for m in matches} == {
        ("CW-OH-0001", "same_code"),
        ("CW-OH-0002", "same_code"),
    }
