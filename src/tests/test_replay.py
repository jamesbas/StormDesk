import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from stormdesk.clients.nws import Alert
from stormdesk.jobs.replay import InMemorySink, load_replay_file, rebase, run_replay
from stormdesk.services.matching import SiteMatch
from stormdesk.sites import read_sites_csv

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC = load_replay_file(REPO_ROOT / "replay" / "synthetic_derecho_ohio_valley.json")
T0 = datetime(2026, 6, 29, 19, 0, tzinfo=UTC)


def make_alert(minutes: int, duration_min: int = 45) -> Alert:
    sent = (T0 + timedelta(minutes=minutes)).isoformat()
    return Alert.from_feature(
        {
            "type": "Feature",
            "geometry": None,
            "properties": {
                "id": f"urn:replay:{minutes}",
                "event": "High Wind Warning",
                "sent": sent,
                "effective": sent,
                "expires": (T0 + timedelta(minutes=minutes + duration_min)).isoformat(),
                "geocode": {"SAME": ["039049"]},
            },
        },
        source="replay",
    )


class RecordingSink:
    def __init__(self) -> None:
        self.alerts: list[Alert] = []

    async def handle(self, alert: Alert) -> list[SiteMatch]:
        self.alerts.append(alert)
        return []


def test_synthetic_derecho_matches_the_scenario_spec() -> None:
    events = Counter(a.event for a in SYNTHETIC)
    polygons = sum(1 for a in SYNTHETIC if a.has_polygon)

    assert 50 <= len(SYNTHETIC) <= 70
    assert SYNTHETIC[-1].sent - SYNTHETIC[0].sent == timedelta(hours=4)
    assert set(events) == {
        "Severe Thunderstorm Warning",
        "Tornado Warning",
        "Flash Flood Warning",
        "High Wind Warning",
    }
    assert 0 < polygons < len(SYNTHETIC)  # mix of polygon and zone-only
    assert all(a.source == "replay" and a.same_codes for a in SYNTHETIC)
    assert len({a.alert_id for a in SYNTHETIC}) == len(SYNTHETIC)


def test_replay_honors_speed_and_rebases_times() -> None:
    alerts = [make_alert(25), make_alert(0), make_alert(10)]
    sink = RecordingSink()
    clock = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    wall_start = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    asyncio.run(
        run_replay(
            alerts,
            sink,
            speed=10,
            run_tag="t1",
            sleep=fake_sleep,
            monotonic=lambda: clock[0],
            now=lambda: wall_start,
        )
    )

    assert sleeps == [pytest.approx(60), pytest.approx(90)]  # 10 and 25 scenario min at 10x
    assert [a.alert_id for a in sink.alerts] == [
        "urn:replay:0.rt1",
        "urn:replay:10.rt1",
        "urn:replay:25.rt1",
    ]
    published = [a.sent for a in sink.alerts]
    assert published == [wall_start + timedelta(seconds=s) for s in (0, 60, 150)]
    assert all(
        a.expires is not None and a.expires - a.sent == timedelta(minutes=45) for a in sink.alerts
    )
    assert sink.alerts[1].raw["properties"]["sent"] == published[1].isoformat()


def test_rebase_keeps_ids_when_no_run_tag() -> None:
    alert = make_alert(0)

    assert rebase(alert, T0 + timedelta(days=1), None).alert_id == alert.alert_id


def test_rebase_rewrites_the_headline_times_in_nws_format() -> None:
    alert = SYNTHETIC[0]
    published = datetime(2026, 12, 8, 21, 5, tzinfo=UTC)  # 4:05 PM EST

    rebased = rebase(alert, published, "x")

    assert rebased.headline == (
        f"{alert.event} issued December 8 at 4:05PM EST until December 8 at 4:50PM EST "
        f"by {alert.sender_name}"
    )
    assert rebased.raw["properties"]["headline"] == rebased.headline


def test_dry_run_replay_of_the_synthetic_derecho_lights_up_sites() -> None:
    async def no_sleep(_: float) -> None:
        return None

    sites = read_sites_csv(REPO_ROOT / "db" / "seed" / "sites_contoso.csv")
    events = asyncio.run(
        run_replay(SYNTHETIC, InMemorySink(sites), speed=1000, run_tag=None, sleep=no_sleep)
    )

    hit = {m.site_code for e in events for m in e.matches}
    assert len(events) == len(SYNTHETIC)
    assert len(hit) >= 100
    assert {m.method for e in events for m in e.matches} == {"polygon", "same_code"}


def test_speed_must_be_positive() -> None:
    with pytest.raises(ValueError, match="speed"):
        asyncio.run(run_replay([make_alert(0)], RecordingSink(), speed=0, run_tag=None))
