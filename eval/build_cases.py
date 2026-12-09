"""Build the labeled eval set: eval/cases/stormdesk_labeled.jsonl (docs/SPEC.md §2.11).

80 alert x site cases in the exact site_impact state shape (§2.7), each with an expected action
and a one-line rationale. Labels apply this rubric (the site_impact action criteria, made
operational) to the state alone, never to model output:

  * Critical site = criticality 4 (scale 1-4). Long-duration backup = generator_fixed only.
  * no_action           the hazard type cannot interrupt power or damage structures
                        (fog, heat, frost, air quality)
  * monitor             power or structure could be affected, but commercial power loss is not
                        likely or the site has generator_fixed, and damage at a critical site is
                        not likely
  * prestage_generator  power loss likely (widespread outages expected, gusts >= 75 mph, ice
                        >= 1/2 inch), backup is none or battery_4h, and the site is not critical
  * dispatch_crew       critical site and physical damage or an extended outage likely (confirmed
                        tornado, observed destructive winds with structural damage, flood
                        emergency in a flood zone)
  * cannot_tell         no weather hazard described (test, administrative, outlook, follow-up),
                        conflicting reports, or backup/criticality/location missing (10 cases)

Production only decides sites matched to an alert, so ``inside_warning_polygon`` is true unless a
cannot_tell case deliberately omits the site's location.

Audit 2026-12-08 (before any per-case model comparison): the first draft put 22 sites outside
the warning (states production never sends), used criticality 4 in prestage cases (also meeting
the dispatch criteria), and labeled marginal in-warning storms no_action. Those archetypes were
corrected against the rubric above. Model disagreement alone is never a reason to relabel.

Deterministic (seeded): re-running produces the same file. Review overrides from the console
are appended separately to eval/cases/from_reviews.jsonl.

    python eval/build_cases.py
"""

from __future__ import annotations

import json
import random
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

OUT = Path(__file__).resolve().parent / "cases" / "stormdesk_labeled.jsonl"
SEED = 20261208

Case = dict[str, Any]


def alert(
    event: str,
    severity: str,
    certainty: str,
    urgency: str,
    description: str,
    instruction: str,
    expires: int,
    headline: str | None = None,
) -> dict[str, Any]:
    return {
        "event": event,
        "severity": severity,
        "certainty": certainty,
        "urgency": urgency,
        "headline": headline or f"{event} in effect for the area",
        "description": description,
        "instruction": instruction,
        "expires_in_minutes": expires,
    }


def site(
    rng: random.Random,
    site_type: str,
    backup: str | None,
    *,
    inside: bool,
    criticality: int,
    flood_zone: bool = False,
) -> dict[str, Any]:
    heights = {"cell_macro": (120, 300), "cell_small": (30, 60), "broadcast_tx": (700, 1500)}
    low, high = heights.get(site_type, (0, 0))
    return {
        "site_type": site_type,
        "backup_power": backup,
        "flood_zone": flood_zone,
        "tower_height_ft": rng.randrange(low, high, 10) if high else None,
        "criticality": criticality,
        "customers_served": rng.randrange(1500, 24000, 100)
        if site_type.startswith("cell")
        else None,
        "inside_warning_polygon": inside,
    }


def ops(
    rng: random.Random, *, daylight: bool | None = None, crews: int | None = None
) -> dict[str, Any]:
    is_day = rng.random() < 0.7 if daylight is None else daylight
    hour = rng.randrange(8, 19) if is_day else rng.choice([21, 22, 23, 0, 1, 2, 3, 4])
    return {
        "crews_available_in_region": rng.randint(1, 4) if crews is None else crews,
        "local_time": f"{hour:02d}:{rng.randrange(0, 60):02d}",
        "daylight": is_day,
    }


SVR_INSTR = "For your protection move to an interior room on the lowest floor of a building."
TOR_INSTR = "TAKE COVER NOW! Move to a basement or an interior room on the lowest floor of a sturdy building."
FFW_INSTR = "Turn around, don't drown when encountering flooded roads."
HWW_INSTR = "Secure outdoor objects. Avoid forested areas and stay away from downed power lines."


def svr(
    gust: int, hail: str, impact: str, expires: int, source: str = "Radar indicated."
) -> dict[str, Any]:
    return alert(
        "Severe Thunderstorm Warning", "Severe", "Observed" if "reported" in source.lower() else "Likely",
        "Immediate",
        f"HAZARD...{gust} mph wind gusts and {hail} size hail.\n\nSOURCE...{source}\n\nIMPACT...{impact}",
        SVR_INSTR, expires,
    )  # fmt: skip


# --------------------------------------------------------------------------- archetypes


def no_action(rng: random.Random, i: int) -> tuple[Case, str]:
    kind = i % 4
    if kind == 0:
        return (
            {"alert": alert("Frost Advisory", "Minor", "Likely", "Expected",
                            "* WHAT...Temperatures as low as 31 will result in frost formation.\n\n* IMPACTS...Frost could kill sensitive outdoor vegetation.",
                            "Take steps now to protect tender plants from the cold.", rng.randrange(360, 720)),
             "site": site(rng, rng.choice(["cell_macro", "broadcast_tx"]), rng.choice(["none", "battery_4h", "generator_fixed"]), inside=True, criticality=rng.choice([1, 2, 3, 4])),
             "ops_context": ops(rng, daylight=False)},
            "Frost affects vegetation only; no power or structural hazard.",
        )  # fmt: skip
    if kind == 1:
        return (
            {"alert": alert("Dense Fog Advisory", "Minor", "Observed", "Expected",
                            "Visibility one quarter mile or less in dense fog.", "Slow down and use low beams.", rng.randrange(120, 300)),
             "site": site(rng, rng.choice(["cell_macro", "cell_small"]), rng.choice(["battery_4h", "none"]), inside=True, criticality=rng.choice([1, 2, 3])),
             "ops_context": ops(rng, daylight=False)},
            "Dense fog does not threaten power or structures.",
        )  # fmt: skip
    if kind == 2:
        return (
            {"alert": alert("Heat Advisory", "Moderate", "Likely", "Expected",
                            "Heat index values up to 103 expected this afternoon.", "Drink plenty of fluids.", rng.randrange(240, 480)),
             "site": site(rng, "cell_macro", rng.choice(["generator_fixed", "battery_4h"]), inside=True, criticality=rng.choice([2, 3])),
             "ops_context": ops(rng, daylight=True)},
            "Heat advisory; no power-loss or structural hazard described for the site.",
        )  # fmt: skip
    return (
        {"alert": alert("Air Quality Alert", "Unknown", "Unknown", "Unknown",
                        "The Ohio EPA has issued an Air Quality Advisory for ozone. Sensitive groups should limit prolonged outdoor exertion.",
                        "", rng.randrange(600, 900)),
         "site": site(rng, rng.choice(["cell_macro", "broadcast_tx", "cell_small"]), rng.choice(["none", "battery_4h", "generator_fixed"]), inside=True, criticality=rng.choice([1, 2, 3, 4])),
         "ops_context": ops(rng, daylight=True)},
        "Air quality alert: health advisory, no power or structural hazard.",
    )  # fmt: skip


def monitor(rng: random.Random, i: int) -> tuple[Case, str]:
    kind = i % 4
    if kind == 0:
        return (
            {"alert": svr(rng.choice([60, 65, 70]), "quarter", "Expect damage to roofs, siding, and trees.", rng.randrange(25, 45)),
             "site": site(rng, rng.choice(["cell_macro", "cell_small"]), rng.choice(["battery_4h", "generator_fixed"]), inside=True, criticality=rng.choice([1, 2])),
             "ops_context": ops(rng)},
            "Inside a moderate warning; backup covers a short outage at a low-criticality site.",
        )  # fmt: skip
    if kind == 1:
        return (
            {"alert": alert("Tornado Warning", "Extreme", "Possible", "Immediate",
                            "HAZARD...Tornado.\n\nSOURCE...Radar indicated rotation.\n\nIMPACT...Flying debris will be dangerous. Damage to roofs and trees is possible.",
                            TOR_INSTR, rng.randrange(15, 30)),
             "site": site(rng, "cell_macro", "generator_fixed", inside=True, criticality=rng.choice([1, 2, 3])),
             "ops_context": ops(rng)},
            "Radar-indicated (unconfirmed) tornado; non-critical site with a fixed generator: monitor.",
        )  # fmt: skip
    if kind == 2:
        return (
            {"alert": alert("High Wind Warning", "Severe", "Likely", "Expected",
                            f"* WHAT...West winds 25 to 35 mph with gusts up to {rng.choice([55, 58])} mph.\n\n* IMPACTS...Tree limbs could be blown down.",
                            HWW_INSTR, rng.randrange(240, 480)),
             "site": site(rng, rng.choice(["cell_macro", "broadcast_tx"]), "generator_fixed", inside=True, criticality=rng.choice([2, 3, 4])),
             "ops_context": ops(rng)},
            "Gusty winds with a fixed generator on site: watch telemetry only.",
        )  # fmt: skip
    return (
        {"alert": alert("Flash Flood Warning", "Severe", "Likely", "Immediate",
                        "HAZARD...Flash flooding caused by thunderstorms. Between 1 and 2 inches of rain have fallen.\n\nIMPACT...Flooding of small creeks and streams.",
                        FFW_INSTR, rng.randrange(90, 180)),
         "site": site(rng, "cell_macro", rng.choice(["battery_4h", "generator_fixed"]), inside=True, criticality=rng.choice([1, 2, 3]), flood_zone=False),
         "ops_context": ops(rng)},
        "Inside a flash flood warning but not in a flood zone: monitor.",
    )  # fmt: skip


def prestage(rng: random.Random, i: int) -> tuple[Case, str]:
    kind = i % 3
    if kind == 0:
        return (
            {"alert": alert("High Wind Warning", "Severe", "Likely", "Expected",
                            f"* WHAT...West winds 35 to 45 mph with gusts up to {rng.choice([60, 65, 70])} mph.\n\n* IMPACTS...Damaging winds will blow down trees and power lines. Widespread power outages are expected.",
                            HWW_INSTR, rng.randrange(300, 600)),
             "site": site(rng, rng.choice(["cell_macro", "cell_small"]), rng.choice(["none", "battery_4h"]), inside=True, criticality=rng.choice([2, 3])),
             "ops_context": ops(rng)},
            "Hours of damaging wind with widespread outages expected; backup lasts at most 4 h.",
        )  # fmt: skip
    if kind == 1:
        return (
            {"alert": svr(rng.choice([75, 80]), "quarter", "Widespread power outages are likely. Expect considerable tree damage.", rng.randrange(30, 45)),
             "site": site(rng, "cell_macro", rng.choice(["none", "battery_4h"]), inside=True, criticality=3),
             "ops_context": ops(rng)},
            "Strong winds inside the polygon make power loss likely; site lacks long-duration backup.",
        )  # fmt: skip
    return (
        {"alert": alert("Ice Storm Warning", "Severe", "Likely", "Expected",
                        f"* WHAT...Significant icing. Total ice accumulations of {rng.choice(['one half', 'three quarters'])} of an inch.\n\n* IMPACTS...Power outages and tree damage are likely due to the ice.",
                        "Travel is strongly discouraged.", rng.randrange(600, 1200)),
         "site": site(rng, rng.choice(["cell_macro", "broadcast_tx"]), rng.choice(["none", "battery_4h"]), inside=True, criticality=rng.choice([2, 3])),
         "ops_context": ops(rng)},
        "Ice accretion makes long power outages likely; site needs a generator in place beforehand.",
    )  # fmt: skip


def dispatch(rng: random.Random, i: int) -> tuple[Case, str]:
    kind = i % 3
    if kind == 0:
        return (
            {"alert": alert("Tornado Warning", "Extreme", "Observed", "Immediate",
                            "HAZARD...Damaging tornado.\n\nSOURCE...Emergency management confirmed a tornado.\n\nIMPACT...Flying debris. Considerable damage to towers, roofs, and vehicles is occurring.",
                            TOR_INSTR, rng.randrange(5, 20), headline="Tornado Warning: confirmed tornado"),
             "site": site(rng, rng.choice(["cell_macro", "broadcast_tx"]), rng.choice(["battery_4h", "generator_fixed"]), inside=True, criticality=4),
             "ops_context": ops(rng, crews=rng.randint(1, 3))},
            "Confirmed tornado over a critical site: physical damage likely; send a crew once it passes.",
        )  # fmt: skip
    if kind == 1:
        return (
            {"alert": svr(rng.choice([85, 90, 100]), "golf ball",
                          "Widespread structural damage reported. Trees and power poles are down across the warned area.",
                          rng.randrange(5, 15), source="Law enforcement reported widespread wind damage."),
             "site": site(rng, rng.choice(["cell_macro", "broadcast_tx"]), rng.choice(["battery_4h", "generator_fixed", "none"]), inside=True, criticality=4),
             "ops_context": ops(rng, crews=rng.randint(1, 4))},
            "Observed destructive winds over a critical site with poles down: extended outage likely.",
        )  # fmt: skip
    return (
        {"alert": alert("Flash Flood Warning", "Extreme", "Observed", "Immediate",
                        "FLASH FLOOD EMERGENCY. HAZARD...Life-threatening flash flooding.\n\nSOURCE...Emergency management reported water rescues.\n\nIMPACT...Severe flooding of structures and equipment in low-lying areas.",
                        "Move to higher ground now.", rng.randrange(60, 180), headline="Flash Flood Emergency"),
         "site": site(rng, rng.choice(["cell_macro", "broadcast_tx"]), rng.choice(["battery_4h", "generator_fixed"]), inside=True, criticality=4, flood_zone=True),
         "ops_context": ops(rng)},
        "Flash flood emergency at a critical flood-zone site: equipment damage likely.",
    )  # fmt: skip


def cannot_tell(rng: random.Random, i: int) -> tuple[Case, str]:
    variants: list[tuple[dict[str, Any], dict[str, Any], str]] = [
        (
            alert("Special Weather Statement", "Unknown", "Unknown", "Unknown", "", "", 60),
            site(rng, "cell_macro", "battery_4h", inside=True, criticality=3),
            "Alert text describes no hazard.",
        ),
        (
            alert(
                "Test Message",
                "Unknown",
                "Unknown",
                "Unknown",
                "This is a test of the alerting system.",
                "",
                30,
            ),
            site(rng, "cell_small", "none", inside=True, criticality=2),
            "Test message: no hazard.",
        ),
        (
            alert("Severe Thunderstorm Warning", "Severe", "Likely", "Immediate", "...", "", 30),
            site(rng, "cell_macro", None, inside=True, criticality=4),
            "Truncated alert text and missing backup_power.",
        ),
        (
            svr(70, "quarter", "Damage to roofs and trees.", 35),
            {
                "site_type": None,
                "backup_power": None,
                "flood_zone": None,
                "tower_height_ft": None,
                "criticality": None,
                "customers_served": None,
                "inside_warning_polygon": None,
            },
            "Site data is entirely missing.",
        ),
        (
            alert(
                "Hydrologic Outlook",
                "Unknown",
                "Possible",
                "Future",
                "Information on river levels will be updated as needed.",
                "",
                720,
            ),
            site(rng, "cell_macro", "battery_4h", inside=True, criticality=2),
            "Outlook statement without a specific hazard.",
        ),
        (
            alert(
                "Severe Weather Statement",
                "Unknown",
                "Unknown",
                "Unknown",
                "The warning has been cancelled or allowed to expire for part of the area.",
                "",
                5,
            ),
            site(rng, "broadcast_tx", "generator_fixed", inside=True, criticality=4),
            "Follow-up statement; unclear whether the site's area is still warned.",
        ),
        (
            alert(
                "Tornado Warning",
                "Extreme",
                "Observed",
                "Immediate",
                "HAZARD...Tornado.",
                TOR_INSTR,
                20,
            ),
            {
                "site_type": "cell_macro",
                "backup_power": "unknown",
                "flood_zone": False,
                "tower_height_ft": None,
                "criticality": None,
                "customers_served": None,
                "inside_warning_polygon": None,
            },
            "Hazard is clear but the site's location relative to it and its criticality are unknown.",
        ),
        (
            alert(
                "Administrative Message",
                "Unknown",
                "Unknown",
                "Unknown",
                "NOAA Weather Radio transmitter maintenance tonight.",
                "",
                240,
            ),
            site(rng, "cell_macro", "battery_4h", inside=True, criticality=2),
            "Administrative message, not a weather hazard.",
        ),
        (
            alert(
                "Flood Warning",
                "Unknown",
                "Unknown",
                "Unknown",
                "Flooding is possible. Details to follow.",
                "",
                600,
            ),
            site(rng, "cell_macro", None, inside=None, criticality=None),  # type: ignore[arg-type]
            "Vague alert and missing site attributes.",
        ),
        (
            alert(
                "Severe Thunderstorm Warning",
                "Severe",
                "Observed",
                "Immediate",
                "HAZARD...60 mph wind gusts. A second report indicates 100 mph gusts. Reports are conflicting.",
                SVR_INSTR,
                30,
            ),
            {
                "site_type": "cell_macro",
                "backup_power": None,
                "flood_zone": None,
                "tower_height_ft": 180,
                "criticality": 3,
                "customers_served": 9000,
                "inside_warning_polygon": None,
            },
            "Conflicting hazard reports and unknown site backup/location.",
        ),
    ]
    a, s, why = variants[i % len(variants)]
    return {"alert": a, "site": s, "ops_context": ops(rng)}, why


PLAN: list[tuple[str, int, Callable[[random.Random, int], tuple[Case, str]]]] = [
    ("no_action", 16, no_action),
    ("monitor", 18, monitor),
    ("prestage_generator", 18, prestage),
    ("dispatch_crew", 18, dispatch),
    ("cannot_tell", 10, cannot_tell),
]


def build() -> list[dict[str, Any]]:
    rng = random.Random(SEED)
    drafted = []
    for label, count, make in PLAN:
        for i in range(count):
            state, rationale = make(rng, i)
            drafted.append({"expected_action": label, "rationale": rationale, "state": state})
    rng.shuffle(drafted)  # avoid label-ordered files
    return [
        {"id": f"case-{n:03d}", "source": "drafted", **case} for n, case in enumerate(drafted, 1)
    ]


def main() -> None:
    cases = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="\n") as handle:
        for case in cases:
            handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"wrote {OUT.relative_to(OUT.parents[2])}: {len(cases)} cases")
    print(f"  {dict(Counter(c['expected_action'] for c in cases))}")


if __name__ == "__main__":
    main()
