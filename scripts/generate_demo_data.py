"""Generate StormDesk demo data (docs/SPEC.md §2.10).

* db/seed/sites_contoso.csv: ~500 fictional Contoso sites across OH, IN, KY, WV, PA; each point
  lies inside its county polygon, and county_fips is the county's 6-digit NWS SAME code.
* replay/synthetic_derecho_ohio_valley.json: 60 synthetic alerts over 4 simulated hours in NWS
  GeoJSON shape (verified field names), as a bow-echo crosses IN -> OH -> WV.

County boundaries: US Census Bureau cartographic boundary files (public domain), via
https://raw.githubusercontent.com/plotly/datasets/master/geojson-counties-fips.json (cached in
.cache/). Output is deterministic: re-running produces identical files.

    python scripts/generate_demo_data.py [sites|derecho|all]
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final

import httpx
import shapely
from shapely.geometry import MultiPolygon, Point, Polygon, shape

from stormdesk.clients.nws import parse_alerts
from stormdesk.services.matching import match_sites_in_memory
from stormdesk.sites import CSV_COLUMNS, Site, read_sites_csv

ROOT: Final = Path(__file__).resolve().parents[1]
SITES_CSV: Final = ROOT / "db" / "seed" / "sites_contoso.csv"
DERECHO_JSON: Final = ROOT / "replay" / "synthetic_derecho_ohio_valley.json"
COUNTIES_URL: Final = (
    "https://raw.githubusercontent.com/plotly/datasets/master/geojson-counties-fips.json"
)
COUNTIES_CACHE: Final = ROOT / ".cache" / "geojson-counties-fips.json"
STATE_FIPS: Final = {"39": "OH", "18": "IN", "21": "KY", "54": "WV", "42": "PA"}

# ----------------------------------------------------------------------------- counties


@dataclass(frozen=True)
class County:
    fips5: str
    state: str
    name: str
    geom: Polygon | MultiPolygon

    @property
    def same(self) -> str:
        return "0" + self.fips5

    @property
    def ugc(self) -> str:
        return f"{self.state}C{self.fips5[2:]}"


def load_counties() -> dict[str, County]:
    if not COUNTIES_CACHE.exists():
        COUNTIES_CACHE.parent.mkdir(parents=True, exist_ok=True)
        response = httpx.get(COUNTIES_URL, timeout=120, follow_redirects=True)
        response.raise_for_status()
        COUNTIES_CACHE.write_bytes(response.content)
    data = json.loads(COUNTIES_CACHE.read_text(encoding="utf-8"))
    counties: dict[str, County] = {}
    for feature in data["features"]:
        props = feature["properties"]
        state = STATE_FIPS.get(props["STATE"])
        if state is None:
            continue
        geom = shape(feature["geometry"])
        if not geom.is_valid:
            geom = shapely.make_valid(geom)
        counties[feature["id"]] = County(feature["id"], state, props["NAME"], geom)
    expected = {"OH": 88, "IN": 92, "KY": 120, "WV": 55, "PA": 67}
    actual = Counter(c.state for c in counties.values())
    if actual != expected:
        raise SystemExit(f"unexpected county counts {dict(actual)} (expected {expected})")
    return counties


# ----------------------------------------------------------------------------- sites

SITE_SEED: Final = 20261208
STATE_QUOTA: Final = {"OH": 170, "IN": 110, "KY": 90, "WV": 60, "PA": 70}
METROS: Final = frozenset(
    {
        # OH: Columbus, Cleveland, Cincinnati, Dayton, Akron, Toledo, Canton, suburbs
        "39049", "39035", "39061", "39113", "39153", "39095", "39151", "39017", "39093",
        "39099", "39041", "39165", "39089",
        # IN: Indianapolis, Gary, Fort Wayne, Carmel, South Bend, Evansville, Lafayette
        "18097", "18089", "18003", "18057", "18141", "18163", "18157", "18105", "18035",
        # KY: Louisville, Lexington, N. Kentucky, Bowling Green, Owensboro
        "21111", "21067", "21117", "21015", "21227", "21059",
        # WV: Charleston, Martinsburg, Morgantown, Huntington, Parkersburg
        "54039", "54003", "54061", "54011", "54107",
        # PA: Pittsburgh region, Erie, Philadelphia region
        "42003", "42129", "42125", "42049", "42019", "42007", "42101", "42091",
    }
)  # fmt: skip
BROADCAST_TX: Final = (
    "39049", "39035", "39061", "39113", "39095", "39099", "39119", "39003",  # OH
    "18097", "18003", "18163", "18141",  # IN
    "21111", "21067", "21227",  # KY
    "54039", "54011", "54069",  # WV
    "42003", "42049",  # PA
)  # fmt: skip
DATA_CENTERS: Final = ("39089", "39049", "18097", "21111", "42003", "54061")


def _sample_point(county: County, rng: random.Random) -> tuple[float, float]:
    minx, miny, maxx, maxy = county.geom.bounds
    boundary = county.geom.boundary
    for _ in range(2000):
        point = Point(rng.uniform(minx, maxx), rng.uniform(miny, maxy))
        if county.geom.contains(point) and boundary.distance(point) > 0.005:  # ~500 m inside
            return round(point.y, 5), round(point.x, 5)
    raise SystemExit(f"could not sample a point inside {county.name} County, {county.state}")


def _elevation_ft(state: str, lat: float, lon: float, rng: random.Random) -> int:
    low, high = {
        "WV": (650, 3300),
        "KY": (750, 2200) if lon > -84.3 else (420, 1000),
        "PA": (900, 2200) if lon < -78.0 else (100, 1400),
        "OH": (620, 1350) if lon > -82.5 and lat < 40.5 else (560, 1250),
        "IN": (450, 1050),
    }[state]
    return int(rng.triangular(low, high, low + (high - low) * 0.35)) // 5 * 5


def _site_details(site_type: str, metro: bool, rng: random.Random) -> dict[str, Any]:
    if site_type == "broadcast_tx":
        return {
            "backup_power": rng.choices(["generator_fixed", "battery_4h"], [9, 1])[0],
            "tower_height_ft": rng.randrange(600, 1550, 10),
            "customers_served": None,
            "criticality": 4,  # EAS relay
        }
    if site_type == "data_center":
        return {
            "backup_power": "generator_fixed",
            "tower_height_ft": None,
            "customers_served": rng.randrange(120_000, 420_000, 1000),
            "criticality": 4,
        }
    if site_type == "cell_small":
        return {
            "backup_power": rng.choices(["none", "battery_4h"], [45, 55])[0],
            "tower_height_ft": rng.randrange(25, 61, 5),
            "customers_served": rng.randrange(300, 3600, 50),
            "criticality": rng.choices([1, 2], [6, 4])[0],
        }
    return {
        "backup_power": rng.choices(
            ["none", "battery_4h", "generator_fixed", "generator_portable"], [10, 50, 25, 15]
        )[0],
        "tower_height_ft": rng.randrange(100, 330, 10),
        "customers_served": rng.randrange(6000, 26000, 100)
        if metro
        else rng.randrange(1500, 12000, 100),
        "criticality": rng.choices([1, 2, 3, 4], [10, 45, 35, 10])[0],
    }


_LABEL: Final = {
    "cell_macro": "Macro",
    "cell_small": "Small Cell",
    "broadcast_tx": "TV Transmitter",
    "data_center": "Data Center",
}


def generate_sites(counties: dict[str, County]) -> list[Site]:
    rng = random.Random(SITE_SEED)
    planned: list[tuple[County, str]] = [(counties[f], "broadcast_tx") for f in BROADCAST_TX]
    planned += [(counties[f], "data_center") for f in DATA_CENTERS]
    for state, quota in STATE_QUOTA.items():
        pool = sorted((c for c in counties.values() if c.state == state), key=lambda c: c.fips5)
        remaining = quota - sum(1 for county, _ in planned if county.state == state)
        weights = [6.0 if c.fips5 in METROS else 1.0 for c in pool]
        for county in rng.choices(pool, weights, k=remaining):
            small_share = 0.4 if county.fips5 in METROS else 0.12
            planned.append((county, "cell_small" if rng.random() < small_share else "cell_macro"))

    planned.sort(key=lambda item: (item[0].state, item[0].fips5, item[1]))
    numbers = {
        state: iter(sorted(rng.sample(range(1, 1000), STATE_QUOTA[state]))) for state in STATE_QUOTA
    }
    per_county: Counter[tuple[str, str]] = Counter()
    sites: list[Site] = []
    for county, site_type in planned:
        lat, lon = _sample_point(county, rng)
        per_county[(county.fips5, site_type)] += 1
        sites.append(
            Site.model_validate(
                {
                    "site_code": f"CW-{county.state}-{next(numbers[county.state]):04d}",
                    "site_type": site_type,
                    "name": f"{county.name} County {_LABEL[site_type]} "
                    f"{per_county[(county.fips5, site_type)]:02d}",
                    "state_code": county.state,
                    "county_fips": county.same,
                    "latitude": lat,
                    "longitude": lon,
                    "elevation_ft": _elevation_ft(county.state, lat, lon, rng),
                    "flood_zone": rng.random() < (0.2 if county.state in ("KY", "WV") else 0.1),
                    **_site_details(site_type, county.fips5 in METROS, rng),
                }
            )
        )
    for site in sites:  # every point must be inside its own county
        county = counties[site.county_fips[1:]]
        if not county.geom.contains(Point(site.longitude, site.latitude)):
            raise SystemExit(f"{site.site_code} is outside {county.name} County")
    return sites


def write_sites(sites: list[Site]) -> None:
    with SITES_CSV.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(CSV_COLUMNS)
        for site in sites:
            row = site.model_dump()
            writer.writerow(
                [
                    int(row[c]) if c == "flood_zone" else ("" if row[c] is None else row[c])
                    for c in CSV_COLUMNS
                ]
            )
    print(f"wrote {SITES_CSV.relative_to(ROOT)}: {len(sites)} sites")
    print(f"  types {dict(Counter(s.site_type for s in sites))}")
    print(f"  states {dict(Counter(s.state_code for s in sites))}")
    print(f"  backup_power {dict(Counter(s.backup_power for s in sites))}")


# ----------------------------------------------------------------------------- derecho

EDT: Final = timezone(timedelta(hours=-4))
T0: Final = datetime(2026, 6, 29, 15, 0, tzinfo=EDT)
TRACK_START: Final = (-86.4, 40.45)  # (lon, lat) of the bow apex at t = 0
TRACK_END: Final = (-80.8, 39.6)  # at t = 240 min
DURATION_MIN: Final = 240
KM_PER_DEG_LAT: Final = 111.0


def _km_per_deg_lon(lat: float) -> float:
    return KM_PER_DEG_LAT * math.cos(math.radians(lat))


def _center(t: float) -> tuple[float, float]:
    f = t / DURATION_MIN
    return (
        TRACK_START[0] + (TRACK_END[0] - TRACK_START[0]) * f,
        TRACK_START[1] + (TRACK_END[1] - TRACK_START[1]) * f,
    )


_DX = (TRACK_END[0] - TRACK_START[0]) * _km_per_deg_lon(40.0)
_DY = (TRACK_END[1] - TRACK_START[1]) * KM_PER_DEG_LAT
_SPEED_KM_MIN = math.hypot(_DX, _DY) / DURATION_MIN
_MOTION = (_DX / math.hypot(_DX, _DY), _DY / math.hypot(_DX, _DY))  # unit vector, km east/north
_ALONG_LINE = (-_MOTION[1], _MOTION[0])  # unit vector along the squall line (points NNE)
SPEED_MPH: Final = round(_SPEED_KM_MIN * 60 / 1.609)


def _offset(lon: float, lat: float, east_km: float, north_km: float) -> tuple[float, float]:
    return (
        round(lon + east_km / _km_per_deg_lon(lat), 4),
        round(lat + north_km / KM_PER_DEG_LAT, 4),
    )


def _line_point(t: float, s_km: float, ahead_km: float = 0.0) -> tuple[float, float]:
    """Point on the bowed squall line at time t: s_km along the line, ahead_km in front of it."""
    lon, lat = _center(t)
    forward = 25.0 * max(0.0, 1 - (s_km / 160.0) ** 2) + ahead_km
    return _offset(
        lon,
        lat,
        _ALONG_LINE[0] * s_km + _MOTION[0] * forward,
        _ALONG_LINE[1] * s_km + _MOTION[1] * forward,
    )


def _ring(points: list[tuple[float, float]], clockwise: bool) -> list[list[float]]:
    ring = [list(p) for p in points]
    area2 = sum(
        x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1], strict=True)
    )
    if (area2 < 0) != clockwise:
        ring.reverse()
    return [*ring, ring[0]]


def _counties_in(polygon: Polygon, counties: dict[str, County]) -> list[County]:
    hits = [
        c
        for c in counties.values()
        if c.geom.intersects(polygon) and c.geom.intersection(polygon).area > 0.01 * polygon.area
    ]
    return sorted(hits, key=lambda c: -c.geom.centroid.y)


def _office(lon: float, lat: float) -> tuple[str, str]:
    if lat >= 40.9 and lon < -84.5:
        return "IWX", "NWS Northern Indiana"
    if lon < -85.2:
        return ("IND", "NWS Indianapolis IN") if lat >= 38.6 else ("LMK", "NWS Louisville KY")
    if lon < -82.6:
        if lat >= 40.6:
            return "CLE", "NWS Cleveland OH"
        return ("ILN", "NWS Wilmington OH") if lat >= 38.4 else ("JKL", "NWS Jackson KY")
    if lat >= 40.4:
        return "PBZ", "NWS Pittsburgh PA"
    return ("RLX", "NWS Charleston WV") if lat >= 38.3 else ("JKL", "NWS Jackson KY")


def _clock(dt: datetime) -> str:
    return f"{dt.hour % 12 or 12}:{dt.minute:02d}{'AM' if dt.hour < 12 else 'PM'}"


def _date(dt: datetime) -> str:
    return f"{dt:%B} {dt.day} at {_clock(dt)} EDT"


@dataclass
class _Draft:
    t: float
    event: str
    duration_min: int
    counties: list[County]
    polygon: Polygon | None
    clockwise: bool
    severity: str
    certainty: str
    urgency: str
    response: str
    description: str
    instruction: str
    parameters: dict[str, list[str]]


_CODES: Final = {
    "Severe Thunderstorm Warning": ("SVR", "SVW", "SV"),
    "Tornado Warning": ("TOR", "TOW", "TO"),
    "Flash Flood Warning": ("FFW", "FFW", "FF"),
    "High Wind Warning": ("HWW", "HWW", "HW"),
}


def _svr(
    t: float, s1: float, s2: float, i: int, counties: dict[str, County], rng: random.Random
) -> _Draft:
    reach = _SPEED_KM_MIN * 45 + 10
    mid = (s1 + s2) / 2
    polygon = Polygon(
        [
            _line_point(t, s1, -10),
            _line_point(t, mid, -10),
            _line_point(t, s2, -10),
            _line_point(t, s2, reach),
            _line_point(t, mid, reach),
            _line_point(t, s1, reach),
        ]
    )
    hit = _counties_in(polygon, counties)
    gust = rng.choice([60, 65, 70, 70, 75, 80, 80, 90])
    hail = rng.choice(["0.75", "0.75", "1.00", "1.00", "1.25"])
    sent = T0 + timedelta(minutes=t)
    params = {
        "maxWindGust": [f"{gust} MPH"],
        "maxHailSize": [hail],
        "windThreat": ["OBSERVED" if gust >= 80 else "RADAR INDICATED"],
        "hailThreat": ["RADAR INDICATED"],
    }
    if gust >= 80:
        params["thunderstormDamageThreat"] = ["CONSIDERABLE"]
    hail_text = {"0.75": "", "1.00": " and quarter size hail", "1.25": " and half dollar size hail"}
    source = (
        "Emergency management reported widespread trees down." if gust >= 80 else "Radar indicated."
    )
    return _Draft(
        t=t,
        event="Severe Thunderstorm Warning",
        duration_min=45,
        counties=hit,
        polygon=polygon,
        clockwise=i % 2 == 1,
        severity="Severe",
        certainty="Observed" if gust >= 80 else "Likely",
        urgency="Immediate",
        response="Shelter",
        description=f"At {_clock(sent)} EDT, a line of severe thunderstorms extended from near "
        f"{hit[0].name} County to near {hit[-1].name} County, moving east at {SPEED_MPH} mph."
        f"\n\nHAZARD...{gust} mph wind gusts{hail_text[hail]}.\n\nSOURCE...{source}\n\n"
        "IMPACT...Expect considerable tree damage. Damage is likely to mobile homes, roofs, and "
        "outbuildings. Widespread power outages are likely.",
        instruction="For your protection move to an interior room on the lowest floor of a "
        "building. Large hail and damaging winds are imminent.",
        parameters=params,
    )


def _tor(t: float, i: int, counties: dict[str, County], rng: random.Random) -> _Draft:
    s = rng.uniform(-30, 30)
    polygon = Polygon(
        [
            _line_point(t, s - 8, -3),
            _line_point(t, s + 8, -3),
            _line_point(t, s + 10, 30),
            _line_point(t, s - 6, 32),
        ]
    )
    hit = _counties_in(polygon, counties)
    sent = T0 + timedelta(minutes=t)
    return _Draft(
        t=t,
        event="Tornado Warning",
        duration_min=30,
        counties=hit,
        polygon=polygon,
        clockwise=i % 2 == 0,
        severity="Extreme",
        certainty="Observed",
        urgency="Immediate",
        response="Shelter",
        description=f"At {_clock(sent)} EDT, a severe thunderstorm capable of producing a tornado "
        f"was located near {hit[0].name} County, moving east at {SPEED_MPH} mph.\n\n"
        "HAZARD...Tornado.\n\nSOURCE...Radar indicated rotation.\n\n"
        "IMPACT...Flying debris will be dangerous to those caught without shelter. Mobile homes "
        "will be damaged or destroyed. Damage to roofs, windows, and vehicles will occur. Tree "
        "damage is likely.",
        instruction="TAKE COVER NOW! Move to a basement or an interior room on the lowest floor "
        "of a sturdy building. Avoid windows.",
        parameters={"tornadoDetection": ["RADAR INDICATED"], "maxHailSize": ["1.00"]},
    )


def _ffw(t: float, i: int, counties: dict[str, County], rng: random.Random) -> _Draft:
    s = rng.uniform(-130, -70)
    behind = rng.uniform(-70, -40)
    polygon = Polygon(
        [
            _line_point(t, s - 20, behind - 20),
            _line_point(t, s + 20, behind - 20),
            _line_point(t, s + 22, behind + 15),
            _line_point(t, s - 18, behind + 18),
        ]
    )
    hit = _counties_in(polygon, counties)
    sent = T0 + timedelta(minutes=t)
    rain = rng.choice(["2 and 3", "2 and 3", "3 and 4"])
    return _Draft(
        t=t,
        event="Flash Flood Warning",
        duration_min=180,
        counties=hit,
        polygon=polygon,
        clockwise=i % 2 == 1,
        severity="Severe",
        certainty="Likely",
        urgency="Immediate",
        response="Avoid",
        description=f"At {_clock(sent)} EDT, Doppler radar indicated thunderstorms producing "
        f"heavy rain behind the departing squall line. Between {rain} inches of rain have fallen. "
        "Flash flooding is ongoing or expected to begin shortly.\n\n"
        "HAZARD...Flash flooding caused by thunderstorms.\n\nSOURCE...Radar indicated.\n\n"
        "IMPACT...Flash flooding of small creeks and streams, urban areas, highways, streets and "
        "underpasses as well as other poor drainage and low-lying areas.",
        instruction="Turn around, don't drown when encountering flooded roads. Most flood deaths "
        "occur in vehicles.",
        parameters={"flashFloodDetection": ["RADAR INDICATED"]},
    )


def _hww(t: float, used: set[str], counties: dict[str, County], rng: random.Random) -> _Draft:
    target = Point(*_line_point(t, rng.uniform(-90, 90), -rng.uniform(50, 90)))
    nearest = sorted(
        (c for c in counties.values() if c.fips5 not in used),
        key=lambda c: c.geom.centroid.distance(target),
    )[: rng.randint(3, 5)]
    used.update(c.fips5 for c in nearest)
    chosen = sorted(nearest, key=lambda c: -c.geom.centroid.y)
    ends = T0 + timedelta(minutes=t + 360)
    gust = rng.choice([58, 60, 65])
    return _Draft(
        t=t,
        event="High Wind Warning",
        duration_min=360,
        counties=chosen,
        polygon=None,
        clockwise=False,
        severity="Severe",
        certainty="Likely",
        urgency="Expected",
        response="Prepare",
        description=f"* WHAT...West winds 30 to 40 mph with gusts up to {gust} mph in the wake "
        f"of the squall line.\n\n* WHERE...{', '.join(c.name for c in chosen)} Counties.\n\n"
        f"* WHEN...Until {_clock(ends)} EDT this evening.\n\n* IMPACTS...Damaging winds will "
        "blow down trees and power lines. Widespread power outages are expected. Travel will be "
        "difficult, especially for high profile vehicles.",
        instruction="People should avoid being outside in forested areas and around trees and "
        "branches. If possible, remain in the lower levels of your home during the windstorm.",
        parameters={"NWSheadline": [f"HIGH WIND WARNING IN EFFECT UNTIL {_clock(ends)} EDT"]},
    )


def generate_derecho(counties: dict[str, County]) -> dict[str, Any]:
    rng = random.Random(SITE_SEED + 1)
    drafts: list[_Draft] = []
    for step, t in enumerate(range(0, DURATION_MIN + 1, 15)):  # 17 steps x 2 segments = 34
        drafts.append(_svr(t, 5, 110, 2 * step, counties, rng))
        drafts.append(_svr(t, -110, -5, 2 * step + 1, counties, rng))
    for i, t in enumerate((35, 65, 95, 120, 150, 175, 200, 225)):
        drafts.append(_tor(t, i, counties, rng))
    for i, t in enumerate((135, 150, 165, 180, 195, 210, 225, 240)):
        drafts.append(_ffw(t, i, counties, rng))
    used: set[str] = set()
    for t in range(30, 211, 20):
        drafts.append(_hww(t, used, counties, rng))
    drafts.sort(key=lambda d: (d.t, d.event))

    etn: Counter[tuple[str, str]] = Counter()
    features = []
    for index, d in enumerate(drafts, start=1):
        if not d.counties:
            raise SystemExit(f"{d.event} at t={d.t} covers no county in the five states")
        sent = T0 + timedelta(minutes=d.t)
        ends = sent + timedelta(minutes=d.duration_min)
        anchor = d.polygon.centroid if d.polygon is not None else d.counties[0].geom.centroid
        office, sender_name = _office(anchor.x, anchor.y)
        same_code, nws_code, vtec_code = _CODES[d.event]
        etn[(office, vtec_code)] += 1
        urn = f"urn:oid:2.49.0.1.840.0.stormdesk-replay-derecho-{index:03d}.001.1"
        start_z = sent.astimezone(UTC).strftime("%y%m%dT%H%MZ")
        end_z = ends.astimezone(UTC).strftime("%y%m%dT%H%MZ")
        vtec = f"/O.NEW.K{office}.{vtec_code}.W.{100 + etn[(office, vtec_code)]:04d}.{start_z}-{end_z}/"  # noqa: E501
        geometry = None
        if d.polygon is not None:
            ring = _ring(list(d.polygon.exterior.coords)[:-1], d.clockwise)
            geometry = {"type": "Polygon", "coordinates": [ring]}
        features.append(
            {
                "id": f"https://api.weather.gov/alerts/{urn}",
                "type": "Feature",
                "geometry": geometry,
                "properties": {
                    "@id": f"https://api.weather.gov/alerts/{urn}",
                    "@type": "wx:Alert",
                    "id": urn,
                    "areaDesc": "; ".join(f"{c.name}, {c.state}" for c in d.counties),
                    "geocode": {
                        "SAME": [c.same for c in d.counties],
                        "UGC": [c.ugc for c in d.counties],
                    },
                    "affectedZones": [
                        f"https://api.weather.gov/zones/county/{c.ugc}" for c in d.counties
                    ],
                    "references": [],
                    "sent": sent.isoformat(),
                    "effective": sent.isoformat(),
                    "onset": sent.isoformat(),
                    "expires": ends.isoformat(),
                    "ends": ends.isoformat(),
                    "status": "Actual",
                    "messageType": "Alert",
                    "category": "Met",
                    "severity": d.severity,
                    "certainty": d.certainty,
                    "urgency": d.urgency,
                    "event": d.event,
                    "sender": "w-nws.webmaster@noaa.gov",
                    "senderName": sender_name,
                    "headline": f"{d.event} issued {_date(sent)} until {_date(ends)} "
                    f"by {sender_name}",
                    "description": d.description,
                    "instruction": d.instruction,
                    "response": d.response,
                    "parameters": {
                        **d.parameters,
                        "AWIPSidentifier": [f"{same_code}{office}"],
                        "VTEC": [vtec],
                        "eventEndingTime": [ends.isoformat()],
                    },
                    "scope": "Public",
                    "code": "IPAWSv1.0",
                    "language": "en-US",
                    "web": "http://www.weather.gov",
                    "eventCode": {"SAME": [same_code], "NationalWeatherService": [nws_code]},
                },
            }
        )
    return {
        "type": "FeatureCollection",
        "title": "SYNTHETIC derecho, Ohio Valley (StormDesk replay; not real NWS alerts)",
        "updated": (T0 + timedelta(minutes=DURATION_MIN)).isoformat(),
        "stormdesk": {
            "source": "replay",
            "synthetic": True,
            "scenario": "Bow-echo derecho crossing IN -> OH -> WV, 4 simulated hours",
            "generator": "scripts/generate_demo_data.py",
            "notes": "NWS GeoJSON shape. Polygon ring orientation alternates on purpose: the live "
            "feed sends clockwise rings, which SQL geography reads as inside-out.",
        },
        "features": features,
    }


def write_derecho(collection: dict[str, Any]) -> None:
    DERECHO_JSON.write_text(json.dumps(collection, indent=2) + "\n", encoding="utf-8")
    alerts = parse_alerts(collection, source="replay")
    sites = read_sites_csv(SITES_CSV)
    hit: Counter[str] = Counter()
    for alert in alerts:
        hit.update(m.site_code for m in match_sites_in_memory(alert, sites))
    polygons = sum(1 for a in alerts if a.has_polygon)
    print(f"wrote {DERECHO_JSON.relative_to(ROOT)}: {len(alerts)} alerts")
    print(f"  events {dict(Counter(a.event for a in alerts))}")
    print(f"  {polygons} polygon, {len(alerts) - polygons} zone-only")
    print(f"  span {alerts[-1].sent - alerts[0].sent}")
    print(f"  {len(hit)} distinct sites matched, {sum(hit.values())} alert x site pairs")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("what", nargs="?", choices=["sites", "derecho", "all"], default="all")
    what = parser.parse_args().what
    counties = load_counties()
    if what in ("sites", "all"):
        write_sites(generate_sites(counties))
    if what in ("derecho", "all"):
        write_derecho(generate_derecho(counties))


if __name__ == "__main__":
    main()
