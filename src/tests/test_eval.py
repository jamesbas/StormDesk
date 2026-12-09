"""Eval harness (eval/run_eval.py): metrics, gating parity with the app, and the report."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeDecider, api_error

import run_eval
from run_eval import (
    Case,
    CaseError,
    Prediction,
    calibration_table,
    confusion_matrix,
    expected_calibration_error,
    macro_f1,
    percentile,
    stability,
    threshold_tradeoff,
)
from stormdesk.clients.decision import seed_policy_questions
from stormdesk.clients.llm import LLMResult

LABELS = ["no_action", "monitor", "prestage_generator", "dispatch_crew", "cannot_tell"]
CASES_FILE = Path(__file__).resolve().parents[2] / "eval" / "cases" / "stormdesk_labeled.jsonl"


def p(case_id: str, action: str | None, prob: float = 0.9, info: float = 0.9) -> Prediction:
    error = None if action else "HTTP 503"
    return Prediction(case_id, action, prob if action else None, info, 80, error=error)


def test_labeled_set_matches_spec() -> None:
    cases = run_eval.load_cases([CASES_FILE], LABELS)
    counts = {label: sum(c.expected == label for c in cases) for label in LABELS}
    assert len(cases) == 80
    assert counts["cannot_tell"] == 10
    assert all(counts[label] >= 10 for label in LABELS)
    assert all(set(c.state["alert"]) >= {"event", "expires_in_minutes"} for c in cases)


def test_load_cases_rejects_unknown_action_and_duplicates(tmp_path: Path) -> None:
    state: dict[str, Any] = {"alert": {}, "site": {}, "ops_context": {}}
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps({"id": "a", "expected_action": "evacuate", "state": state}) + "\n")
    with pytest.raises(CaseError, match="evacuate"):
        run_eval.load_cases([bad], LABELS)
    dup = tmp_path / "dup.jsonl"
    row = json.dumps({"id": "a", "expected_action": "monitor", "state": state})
    dup.write_text(f"{row}\n{row}\n")
    with pytest.raises(CaseError, match="duplicate"):
        run_eval.load_cases([dup], LABELS)


def test_accuracy_f1_and_confusion() -> None:
    expected = ["monitor", "monitor", "dispatch_crew", "no_action"]
    predicted = ["monitor", "no_action", "dispatch_crew", "no_action"]
    matrix = confusion_matrix(expected, predicted, LABELS)
    assert matrix["monitor"] == {**dict.fromkeys(LABELS, 0), "monitor": 1, "no_action": 1}
    assert run_eval.accuracy(expected, predicted) == 0.75
    # monitor: P=1 R=.5 F1=2/3; dispatch: 1; no_action: P=.5 R=1 F1=2/3; absent labels excluded
    assert macro_f1(expected, predicted, LABELS) == pytest.approx((2 / 3 + 1 + 2 / 3) / 3)


def test_stability_compares_only_cases_that_succeeded_twice() -> None:
    run1 = [p("a", "monitor", 0.9), p("b", "monitor"), p("c", None), p("d", "no_action")]
    run2 = [p("a", "monitor", 0.8), p("b", "dispatch_crew"), p("c", "monitor"), p("d", None)]
    result = stability(run1, run2)
    assert (result.compared, result.same_action) == (2, 1)
    assert result.flips == [("b", "monitor", "dispatch_crew")]
    assert result.mean_abs_prob_delta == pytest.approx(0.1)


def test_calibration_deciles_and_ece() -> None:
    table = calibration_table([0.05, 0.95, 1.0, 0.92, 0.55], [False, True, True, False, True])
    assert [b.count for b in table] == [1, 0, 0, 0, 0, 1, 0, 0, 0, 3]
    top = table[-1]
    assert top.observed_accuracy == pytest.approx(2 / 3)
    assert top.mean_confidence == pytest.approx((0.95 + 1.0 + 0.92) / 3)
    expected_ece = (1 * 0.05 + 1 * 0.45 + 3 * abs(2 / 3 - 2.87 / 3)) / 5
    assert expected_calibration_error(table) == pytest.approx(expected_ece)
    with pytest.raises(ValueError, match="probability"):
        calibration_table([1.2], [True])


def test_threshold_tradeoff_uses_the_app_gate() -> None:
    expected = {"a": "monitor", "b": "monitor", "c": "dispatch_crew", "d": "cannot_tell",
                "e": "no_action", "f": "monitor"}  # fmt: skip
    preds = [
        p("a", "monitor", 0.97),  # AUTO at every threshold, correct
        p("b", "no_action", 0.88),  # wrong; AUTO only up to 0.85
        p("c", "dispatch_crew", 0.99),  # never AUTO
        p("d", "cannot_tell", 0.99),  # never AUTO
        p("e", "no_action", 0.99, info=0.4),  # info_sufficient < 0.6 -> REVIEW
        p("f", None),  # failed call: excluded
    ]
    rows = {r.threshold: r for r in threshold_tradeoff(preds, expected)}
    assert (rows[0.85].cases, rows[0.85].auto, rows[0.85].auto_errors) == (5, 2, 1)
    assert rows[0.85].auto_error_rate == 0.5
    assert rows[0.85].error_share == pytest.approx(0.2)
    assert (rows[0.90].auto, rows[0.90].auto_errors, rows[0.90].review) == (1, 0, 4)
    assert rows[0.95].automation_rate == pytest.approx(0.2)


def test_percentile_nearest_rank() -> None:
    values = [float(v) for v in range(1, 101)]
    assert percentile(values, 50) == 50
    assert percentile(values, 95) == 95
    assert percentile([7.0], 95) == 7
    assert percentile([], 50) is None


def test_run_decision_and_report_end_to_end() -> None:
    questions = seed_policy_questions("site_impact", 1)
    cases = run_eval.load_cases([CASES_FILE], LABELS)[:4]
    decider = FakeDecider(
        (cases[0].expected, 0.97, 0.9),
        ("no_action", 0.6, 0.9),
        api_error(),
        ("cannot_tell", 0.99, 0.3),
    )
    run1 = asyncio.run(
        run_eval.run_decision(decider, cases, questions, policy_label="site_impact@v1")
    )
    # FakeDecider answers by call order; gather starts the calls in case order.
    assert [x.ok for x in run1] == [True, True, False, True]
    assert run1[2].error is not None and "503" in run1[2].error
    assert decider.calls[0] == cases[0].state

    run2 = [*run1[:3], Prediction(cases[3].id, "monitor", 0.7, 0.9, 95)]
    report = run_eval.render_report(
        cases=cases,
        runs=[run1, run2],
        labels=LABELS,
        meta={"generated": "now"},
        policy_threshold=0.85,
    )
    headings = [
        "## Headline",
        "## Confusion matrix",
        "## Stability",
        "## Calibration",
        "## Automation rate vs error rate",
        "## Latency",
        "## Failed calls",
    ]
    assert all(h in report for h in headings)
    assert "| run 1 | 1 | HTTP 503: busy" in report
    assert "| 0.85 (active) |" in report
    assert "Same action on 2/3 cases" in report
    for threshold in ("0.70", "0.80", "0.90", "0.95"):
        assert f"| {threshold} |" in report


class FakeLLM:
    def __init__(self, data: list[dict[str, Any]]) -> None:
        self.data = data
        self.calls: list[dict[str, Any]] = []

    async def generate_json(self, **kwargs: Any) -> LLMResult:
        self.calls.append(kwargs)
        return LLMResult(self.data[len(self.calls) - 1], {}, 900, 1200, 40, "r", "gpt", 1)


def test_baseline_uses_strict_schema_and_rejects_unknown_actions() -> None:
    questions = seed_policy_questions("site_impact", 1)
    state: dict[str, Any] = {"alert": {}, "site": {}, "ops_context": {}}
    cases = [Case("a", "monitor", state, "t", None), Case("b", "monitor", state, "t", None)]
    answer = {"action_probability": 0.8, "info_sufficient_probability": 0.9}
    llm = FakeLLM([{"action": "monitor", **answer}, {"action": "evacuate", **answer}])
    preds = asyncio.run(run_eval.run_baseline(llm, cases, questions, concurrency=1))
    assert preds[0].ok and preds[0].input_tokens == 1200
    assert not preds[1].ok and "evacuate" in str(preds[1].error)
    schema = llm.calls[0]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["action"]["enum"] == LABELS
    assert set(json.loads(llm.calls[0]["input"])["questions"]) == {"action", "info_sufficient"}


def test_estimated_cost_needs_prices() -> None:
    assert run_eval.estimated_cost(2_000_000, None, 0.5) == pytest.approx(1.0)
    assert run_eval.estimated_cost(1_000_000, 100_000, 2.0, 8.0) == pytest.approx(2.8)
    assert run_eval.estimated_cost(1_000_000, 100_000, 2.0) is None
    assert run_eval.estimated_cost(None, None, 2.0) is None
