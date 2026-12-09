import asyncio
import itertools
import json
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeDecider, FakeStore, api_error, seed_site_impact_policy

from stormdesk.clients.nws import Alert
from stormdesk.services.decisions import (
    MatchedSite,
    Policy,
    PolicyError,
    SiteImpactPipeline,
    apply_threshold_policy,
    build_site_impact_state,
    is_daylight,
)
from stormdesk.services.matching import SiteMatch
from stormdesk.sites import Site

NOW = datetime(2026, 6, 29, 21, 42, tzinfo=UTC)  # 17:42 EDT


# --------------------------------------------------------------------------- threshold policy


@pytest.mark.parametrize(
    ("action", "prob", "info", "threshold", "status", "reason"),
    [
        # Rule 1: cannot_tell -> REVIEW, however confident.
        ("cannot_tell", 0.99, 0.99, 0.85, "REVIEW", "cannot_tell"),
        # Rule 1: info_sufficient < 0.6 -> REVIEW, even for a confident, benign action.
        ("monitor", 0.99, 0.59, 0.85, "REVIEW", "info_insufficient"),
        # Rule 1 boundary: exactly 0.6 is sufficient.
        ("monitor", 0.99, 0.60, 0.85, "AUTO", "confident"),
        # Rule 2: dispatch_crew -> REVIEW always.
        ("dispatch_crew", 0.99, 0.99, 0.85, "REVIEW", "dispatch_crew_needs_human"),
        # Rules apply in order: rule 1 wins over rule 2.
        ("dispatch_crew", 0.99, 0.10, 0.85, "REVIEW", "info_insufficient"),
        # Rule 3: top probability >= auto_threshold -> AUTO (boundary is inclusive).
        ("prestage_generator", 0.85, 0.90, 0.85, "AUTO", "confident"),
        ("no_action", 0.97, 0.90, 0.85, "AUTO", "confident"),
        # Rule 4: otherwise -> REVIEW.
        ("monitor", 0.8499, 0.90, 0.85, "REVIEW", "below_auto_threshold"),
        # The threshold is a parameter (from the active policy row), not a constant.
        ("monitor", 0.90, 0.90, 0.95, "REVIEW", "below_auto_threshold"),
        ("monitor", 0.90, 0.90, 0.70, "AUTO", "confident"),
    ],
)
def test_threshold_policy_rules(
    action: str, prob: float, info: float, threshold: float, status: str, reason: str
) -> None:
    gate = apply_threshold_policy(
        action=action, action_prob=prob, info_sufficient_prob=info, auto_threshold=threshold
    )

    assert (gate.status, gate.reason) == (status, reason)


@pytest.mark.parametrize("action", ["dispatch_crew", "cannot_tell"])
def test_dispatch_crew_and_cannot_tell_are_never_auto(action: str) -> None:
    grid = [0.0, 0.5, 0.6, 0.85, 0.99, 1.0]
    for prob, info, threshold in itertools.product(grid, grid, [0.01, 0.5, 0.85, 1.0]):
        gate = apply_threshold_policy(
            action=action, action_prob=prob, info_sufficient_prob=info, auto_threshold=threshold
        )
        assert gate.status == "REVIEW", (prob, info, threshold)


def test_site_impact_policy_must_define_the_gated_questions() -> None:
    policy = seed_site_impact_policy()
    questions = json.loads(policy.questions_json)
    del questions["info_sufficient"]

    with pytest.raises(PolicyError, match="info_sufficient"):
        Policy.from_row(1, "site_impact", 2, json.dumps(questions), 0.85)


# --------------------------------------------------------------------------- state


def make_alert(**props: object) -> Alert:
    return Alert.from_feature(
        {
            "type": "Feature",
            "geometry": None,
            "properties": {
                "id": "urn:test:alert",
                "event": "Severe Thunderstorm Warning",
                "severity": "Severe",
                "certainty": "Observed",
                "urgency": "Immediate",
                "headline": "SVR until 6:20 PM EDT",
                "description": "70 MPH wind gusts and quarter size hail.",
                "instruction": "Move to an interior room.",
                "sent": (NOW - timedelta(minutes=5)).isoformat(),
                "expires": (NOW + timedelta(minutes=38)).isoformat(),
                "geocode": {"SAME": ["039049"]},
                **props,
            },
        }
    )


def make_site(site_id: int, county_fips: str = "039049", **fields: object) -> Site:
    return Site.model_validate(
        {
            "site_id": site_id,
            "site_code": f"CW-OH-{site_id:04d}",
            "site_type": "cell_macro",
            "name": f"Site {site_id}",
            "state_code": "OH",
            "county_fips": county_fips,
            "latitude": 39.96,
            "longitude": -83.0,
            "backup_power": "battery_4h",
            "flood_zone": False,
            "tower_height_ft": 180,
            "customers_served": 14200,
            "criticality": 3,
            **fields,
        }
    )


def test_state_matches_the_spec_shape() -> None:
    state = build_site_impact_state(
        make_alert(), make_site(1), inside_warning_polygon=True, now=NOW, crews_available=2
    )

    assert state == {
        "alert": {
            "event": "Severe Thunderstorm Warning",
            "severity": "Severe",
            "certainty": "Observed",
            "urgency": "Immediate",
            "headline": "SVR until 6:20 PM EDT",
            "description": "70 MPH wind gusts and quarter size hail.",
            "instruction": "Move to an interior room.",
            "expires_in_minutes": 38,
        },
        "site": {
            "site_type": "cell_macro",
            "backup_power": "battery_4h",
            "flood_zone": False,
            "tower_height_ft": 180,
            "criticality": 3,
            "customers_served": 14200,
            "inside_warning_polygon": True,
        },
        "ops_context": {"crews_available_in_region": 2, "local_time": "17:42", "daylight": True},
    }


def test_state_uses_the_sites_local_time_zone() -> None:
    evansville = make_site(2, county_fips="018163", latitude=37.97, longitude=-87.57)

    state = build_site_impact_state(
        make_alert(), evansville, inside_warning_polygon=False, now=NOW, crews_available=0
    )

    assert state["ops_context"]["local_time"] == "16:42"  # Central time
    assert state["site"]["inside_warning_polygon"] is False


@pytest.mark.parametrize(
    ("when", "daylight"),
    [
        (datetime(2026, 6, 29, 21, 42, tzinfo=UTC), True),  # 17:42 EDT, summer
        (datetime(2026, 6, 30, 7, 0, tzinfo=UTC), False),  # 03:00 EDT
        (datetime(2026, 12, 21, 22, 30, tzinfo=UTC), False),  # 17:30 EST, after winter sunset
        (datetime(2026, 12, 21, 18, 0, tzinfo=UTC), True),  # 13:00 EST
    ],
)
def test_daylight_in_columbus(when: datetime, daylight: bool) -> None:
    assert is_daylight(39.96, -83.0, when) is daylight


# --------------------------------------------------------------------------- pipeline


def matched(*sites: Site, method: str = "polygon") -> list[MatchedSite]:
    return [
        MatchedSite(SiteMatch(s.site_id, s.site_code, method), s)  # type: ignore[arg-type]
        for s in sites
    ]


def run_pipeline(store: FakeStore, decider: FakeDecider, alert: Alert | None = None):  # type: ignore[no-untyped-def]
    pipeline = SiteImpactPipeline(store, decider, crews_available=2, now=lambda: NOW)
    return asyncio.run(pipeline.ingest(alert or make_alert()))


def test_pipeline_decides_new_sites_concurrently_gates_and_persists() -> None:
    store = FakeStore(
        seed_site_impact_policy(0.85),
        matched(make_site(1), make_site(2), make_site(3)),
        decided={3},
    )
    decider = FakeDecider(("monitor", 0.92, 0.9), ("dispatch_crew", 0.97, 0.95))

    outcome = run_pipeline(store, decider)

    assert len(store.upserts) == 1
    assert len(decider.calls) == 2
    assert decider.peak == 2
    assert outcome.already_decided == 1
    assert [(r.site_id, r.action, r.status) for r in store.records] == [
        (1, "monitor", "AUTO"),
        (2, "dispatch_crew", "REVIEW"),
    ]
    record = store.records[0]
    assert json.loads(record.request_json)["state"]["site"]["inside_warning_polygon"] is True
    assert json.loads(record.response_json)["model"] == "microsoft-decision-1.1"
    assert (record.latency_ms, record.input_tokens, record.policy_id) == (87, 640, 1)
    assert [d.reason for d in outcome.decisions] == ["confident", "dispatch_crew_needs_human"]
    assert [d.decision_id for d in outcome.decisions] == [1, 2]


def test_zone_only_county_match_is_inside_the_warning() -> None:
    store = FakeStore(seed_site_impact_policy(0.85), matched(make_site(1), method="same_code"))
    decider = FakeDecider(("monitor", 0.92, 0.9))

    run_pipeline(store, decider)

    assert decider.calls[0]["site"]["inside_warning_polygon"] is True


def test_pipeline_uses_the_active_policy_rows_threshold() -> None:
    store = FakeStore(seed_site_impact_policy(0.95), matched(make_site(1)))

    run_pipeline(store, FakeDecider(("monitor", 0.92, 0.9)))

    assert store.records[0].status == "REVIEW"


def test_failed_decisions_are_reported_and_not_persisted() -> None:
    store = FakeStore(seed_site_impact_policy(), matched(make_site(1), make_site(2)))

    outcome = run_pipeline(store, FakeDecider(api_error(), ("monitor", 0.9, 0.9)))

    assert list(outcome.failures) == ["CW-OH-0001"]
    assert [r.site_id for r in store.records] == [2]


@pytest.mark.parametrize(
    ("props", "reason"),
    [
        ({"messageType": "Cancel"}, "cancelled"),
        ({"expires": (NOW - timedelta(minutes=1)).isoformat()}, "expired"),
        ({"status": "Test"}, "status Test"),
    ],
)
def test_cancelled_expired_or_test_alerts_are_not_decided(
    props: dict[str, object], reason: str
) -> None:
    store = FakeStore(seed_site_impact_policy(), matched(make_site(1), method="same_code"))
    decider = FakeDecider()

    outcome = run_pipeline(store, decider, make_alert(**props))

    assert outcome.skipped_reason == reason
    assert len(outcome.matches) == 1
    assert decider.calls == []
    assert store.records == []
