from collections import Counter
from pathlib import Path

import pytest

from stormdesk.config import Settings
from stormdesk.sites import read_sites_csv

SITES = read_sites_csv(Path(__file__).resolve().parents[2] / "db" / "seed" / "sites_contoso.csv")
STATES = {
    # state: (SAME prefix "0" + state FIPS, (min lat, max lat), (min lon, max lon))
    "OH": ("039", (38.4, 42.0), (-84.9, -80.5)),
    "IN": ("018", (37.7, 41.8), (-88.1, -84.7)),
    "KY": ("021", (36.4, 39.2), (-89.6, -81.9)),
    "WV": ("054", (37.2, 40.7), (-82.7, -77.7)),
    "PA": ("042", (39.7, 42.3), (-80.6, -74.6)),
}


def test_seed_sites_are_plausible_contoso_inventory() -> None:
    types = Counter(s.site_type for s in SITES)

    assert 450 <= len(SITES) <= 550
    assert 15 <= types["broadcast_tx"] <= 25
    assert {s.backup_power for s in SITES} == {
        "none",
        "battery_4h",
        "generator_fixed",
        "generator_portable",
    }
    assert len({s.site_code for s in SITES}) == len(SITES)
    assert all(s.criticality == 4 for s in SITES if s.site_type == "broadcast_tx")


@pytest.mark.parametrize("state", sorted(STATES))
def test_seed_sites_have_state_same_codes_and_coordinates(state: str) -> None:
    prefix, (lat_min, lat_max), (lon_min, lon_max) = STATES[state]
    in_state = [s for s in SITES if s.state_code == state]

    assert in_state
    for s in in_state:
        assert s.site_code.startswith(f"CW-{state}-")
        assert s.county_fips.startswith(prefix)
        assert lat_min <= s.latitude <= lat_max
        assert lon_min <= s.longitude <= lon_max


def test_settings_treat_unfilled_price_placeholders_as_unset() -> None:
    settings = Settings(
        _env_file=None,
        decision_price_per_1m_input="<fill from Azure pricing page>",
        nws_areas="oh, in ,KY",
    )

    assert settings.decision_price_per_1m_input is None
    assert settings.nws_area_list == ["OH", "IN", "KY"]
