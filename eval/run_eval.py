"""StormDesk evaluation harness for the site_impact policy (docs/SPEC.md §2.11).

Freezes the harness and runs every labeled case through Decision 1.1 **twice**, then writes
``eval/reports/<UTC timestamp>.md`` with:

* accuracy, macro-F1, per-class precision/recall/F1 and the confusion matrix for ``action``
* stability: same action on run 1 vs run 2
* calibration: top action probability bucketed into deciles vs observed accuracy (+ ECE)
* automation rate vs error rate at 0.70 / 0.80 / 0.85 / 0.90 / 0.95, using the app's own
  :func:`stormdesk.services.decisions.apply_threshold_policy` (so cannot_tell, dispatch_crew and
  info_sufficient < 0.6 are never AUTO here either)
* p50/p95 latency and token usage / estimated cost
* optional ``--baseline``: the same cases through GPT-6.2 Sol with a JSON-schema-only prompt

Questions come from db/seed/policies.sql (``--policy-version``), the only home of question text.
Per-call predictions, including raw responses, go to ``<timestamp>.predictions.jsonl``.

    python eval/run_eval.py                      # needs FOUNDRY_ENDPOINT (azd env get-values)
    python eval/run_eval.py --include-reviews    # + eval/cases/from_reviews.jsonl
    python eval/run_eval.py --baseline           # + GPT-6.2 Sol baseline (needs LLM_BASE_URL)

Exception to the project rule "GPT is called only from services/briefings.py and care.py": the
``--baseline`` comparison is required by SPEC §2.11. It is offline, opt-in tooling, and it still
goes through ``LLMClient.generate_json`` with a strict JSON schema.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from stormdesk.clients.decision import (
    DEFAULT_POLICIES_SQL,
    ChoiceQuestion,
    DecisionAPIError,
    Question,
    seed_policy_questions,
    seed_policy_versions,
)
from stormdesk.clients.llm import LLMResult
from stormdesk.services.decisions import (
    INFO_SUFFICIENT_MIN,
    POLICY_NAME,
    REQUIRED_QUESTIONS,
    Decider,
    apply_threshold_policy,
)

log = logging.getLogger("stormdesk.eval")

ROOT: Final = Path(__file__).resolve().parents[1]
DEFAULT_CASES: Final = ROOT / "eval" / "cases" / "stormdesk_labeled.jsonl"
REVIEW_CASES: Final = ROOT / "eval" / "cases" / "from_reviews.jsonl"
REPORTS_DIR: Final = ROOT / "eval" / "reports"
THRESHOLDS: Final = (0.70, 0.80, 0.85, 0.90, 0.95)
RUNS: Final = 2
STATE_KEYS: Final = frozenset({"alert", "site", "ops_context"})

BASELINE_INSTRUCTIONS: Final = (
    "You are a baseline for an operations decision policy. Read `state` and answer `questions` "
    "(the same policy questions the decision model receives). For each choice question pick "
    "exactly one of its criteria keys. Report your probability that the chosen option is correct "
    "and your probability that the supplied information is sufficient. Respond with JSON only."
)


# --------------------------------------------------------------------------- data


class CaseError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    expected: str
    state: dict[str, Any]
    source: str
    note: str | None


@dataclass(frozen=True, slots=True)
class Prediction:
    case_id: str
    action: str | None
    action_prob: float | None
    info_prob: float | None
    latency_ms: int | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None
    raw: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.action is not None


def load_cases(paths: Iterable[Path], options: Sequence[str]) -> list[Case]:
    """Read JSONL cases; every expected_action must be one of the policy's action options."""
    cases: list[Case] = []
    seen: set[str] = set()
    for path in paths:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            where = f"{path.name}:{lineno}"
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as error:
                raise CaseError(f"{where}: invalid JSON ({error})") from error
            case_id, expected, state = obj.get("id"), obj.get("expected_action"), obj.get("state")
            if not isinstance(case_id, str) or not case_id:
                raise CaseError(f"{where}: missing id")
            if case_id in seen:
                raise CaseError(f"{where}: duplicate id {case_id!r}")
            if expected not in options:
                raise CaseError(f"{where}: expected_action {expected!r} not in {list(options)}")
            if not isinstance(state, dict) or set(state) != STATE_KEYS:
                raise CaseError(f"{where}: state must have exactly {sorted(STATE_KEYS)}")
            seen.add(case_id)
            note = obj.get("rationale") or obj.get("note") or None
            cases.append(Case(case_id, expected, state, str(obj.get("source", path.stem)), note))
    return cases


# --------------------------------------------------------------------------- runners


async def run_decision(
    decider: Decider,
    cases: Sequence[Case],
    questions: Mapping[str, Question],
    *,
    policy_label: str,
) -> list[Prediction]:
    """One pass over all cases; concurrency is bounded by the client's semaphore.

    DecisionClient already rejects any option key it did not send (DecisionAPIError).
    """

    async def one(case: Case) -> Prediction:
        try:
            result = await decider.decide(case.state, questions, policy=policy_label)
        except DecisionAPIError as error:
            log.warning("%s: Decision call failed: %s", case.id, error)
            raw = error.raw if isinstance(error.raw, dict) else None
            return Prediction(case.id, None, None, None, None, error=str(error), raw=raw)
        action = result.choice("action")
        return Prediction(
            case.id,
            action.choice,
            action.probability,
            result.noul("info_sufficient").probability,
            result.latency_ms,
            result.usage.input_tokens,
            result.usage.output_tokens,
            raw=result.raw,
        )

    return list(await asyncio.gather(*(one(case) for case in cases)))


class JsonGenerator(Protocol):
    async def generate_json(
        self,
        *,
        instructions: str,
        input: str | Sequence[Mapping[str, Any]],
        schema_name: str,
        schema: Mapping[str, Any],
    ) -> LLMResult: ...


def baseline_schema(options: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["action", "action_probability", "info_sufficient_probability"],
        "properties": {
            "action": {"type": "string", "enum": list(options)},
            "action_probability": {"type": "number"},
            "info_sufficient_probability": {"type": "number"},
        },
    }


async def run_baseline(
    llm: JsonGenerator,
    cases: Sequence[Case],
    questions: Mapping[str, Question],
    *,
    concurrency: int = 8,
) -> list[Prediction]:
    """GPT-6.2 Sol with a JSON schema; answers are validated like Decision answers."""
    action_question = questions["action"]
    if not isinstance(action_question, ChoiceQuestion):
        raise TypeError("site_impact.action must be a choice question")
    options = list(action_question.criteria)
    asked = {
        name: questions[name].model_dump(exclude_none=True)
        for name in ("action", "info_sufficient")
    }
    schema = baseline_schema(options)
    semaphore = asyncio.Semaphore(concurrency)

    async def one(case: Case) -> Prediction:
        payload = json.dumps({"state": case.state, "questions": asked}, ensure_ascii=False)
        async with semaphore:
            try:
                result = await llm.generate_json(
                    instructions=BASELINE_INSTRUCTIONS,
                    input=payload,
                    schema_name="site_impact_baseline",
                    schema=schema,
                )
            except Exception as error:  # LLMError or any openai.APIError: record, keep going
                log.warning("%s: baseline call failed: %r", case.id, error)
                return Prediction(case.id, None, None, None, None, error=repr(error))
        data = result.data
        action = data.get("action")
        prob = _probability(data.get("action_probability"))
        info = _probability(data.get("info_sufficient_probability"))
        if action not in options or prob is None or info is None:
            message = f"invalid baseline answer {data!r}"
            return Prediction(case.id, None, None, None, result.latency_ms, error=message, raw=data)
        return Prediction(
            case.id,
            str(action),
            prob,
            info,
            result.latency_ms,
            result.input_tokens,
            result.output_tokens,
            raw=result.raw,
        )

    return list(await asyncio.gather(*(one(case) for case in cases)))


def _probability(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1:
        return float(value)
    return None


# --------------------------------------------------------------------------- metrics


@dataclass(frozen=True, slots=True)
class ClassScore:
    label: str
    precision: float
    recall: float
    f1: float
    support: int


def accuracy(expected: Sequence[str], predicted: Sequence[str]) -> float:
    _same_length(expected, predicted)
    if not expected:
        return 0.0
    return sum(e == p for e, p in zip(expected, predicted, strict=True)) / len(expected)


def confusion_matrix(
    expected: Sequence[str], predicted: Sequence[str], labels: Sequence[str]
) -> dict[str, dict[str, int]]:
    """``matrix[expected][predicted]`` = count, for every label pair."""
    _same_length(expected, predicted)
    matrix = {e: dict.fromkeys(labels, 0) for e in labels}
    for e, p in zip(expected, predicted, strict=True):
        matrix[e][p] += 1
    return matrix


def class_scores(
    expected: Sequence[str], predicted: Sequence[str], labels: Sequence[str]
) -> list[ClassScore]:
    _same_length(expected, predicted)
    scores = []
    for label in labels:
        tp = sum(e == p == label for e, p in zip(expected, predicted, strict=True))
        predicted_n = sum(p == label for p in predicted)
        support = sum(e == label for e in expected)
        precision = tp / predicted_n if predicted_n else 0.0
        recall = tp / support if support else 0.0
        f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
        scores.append(ClassScore(label, precision, recall, f1, support))
    return scores


def macro_f1(expected: Sequence[str], predicted: Sequence[str], labels: Sequence[str]) -> float:
    """Unweighted mean F1 over the labels that occur in the expected or predicted values."""
    present = [label for label in labels if label in expected or label in predicted]
    scores = class_scores(expected, predicted, present)
    return sum(s.f1 for s in scores) / len(scores) if scores else 0.0


@dataclass(frozen=True, slots=True)
class Stability:
    compared: int
    same_action: int
    mean_abs_prob_delta: float | None
    flips: list[tuple[str, str, str]] = field(default_factory=list)
    """(case id, run-1 action, run-2 action) for every case whose action changed."""

    @property
    def rate(self) -> float:
        return self.same_action / self.compared if self.compared else 0.0


def stability(run1: Sequence[Prediction], run2: Sequence[Prediction]) -> Stability:
    """Compare cases that succeeded in both runs."""
    second = {p.case_id: p for p in run2 if p.ok}
    pairs = [(a, second[a.case_id]) for a in run1 if a.ok and a.case_id in second]
    deltas = [
        abs(a.action_prob - b.action_prob)
        for a, b in pairs
        if a.action == b.action and a.action_prob is not None and b.action_prob is not None
    ]
    flips = [(a.case_id, str(a.action), str(b.action)) for a, b in pairs if a.action != b.action]
    same = len(pairs) - len(flips)
    return Stability(len(pairs), same, sum(deltas) / len(deltas) if deltas else None, flips)


@dataclass(frozen=True, slots=True)
class CalibrationBin:
    low: float
    high: float
    count: int
    mean_confidence: float | None
    observed_accuracy: float | None


def calibration_table(
    confidences: Sequence[float], correct: Sequence[bool], bins: int = 10
) -> list[CalibrationBin]:
    """Reliability table: bucket ``i`` covers ``[i/bins, (i+1)/bins)``; the last includes 1.0."""
    _same_length(confidences, correct)
    members: list[list[int]] = [[] for _ in range(bins)]
    for i, confidence in enumerate(confidences):
        if not 0 <= confidence <= 1:
            raise ValueError(f"confidence {confidence} is not a probability")
        members[min(int(confidence * bins), bins - 1)].append(i)
    table = []
    for b, idx in enumerate(members):
        mean_conf = sum(confidences[i] for i in idx) / len(idx) if idx else None
        observed = sum(correct[i] for i in idx) / len(idx) if idx else None
        table.append(CalibrationBin(b / bins, (b + 1) / bins, len(idx), mean_conf, observed))
    return table


def expected_calibration_error(table: Sequence[CalibrationBin]) -> float:
    total = sum(b.count for b in table)
    if not total:
        return 0.0
    return sum(
        b.count / total * abs(b.mean_confidence - b.observed_accuracy)
        for b in table
        if b.mean_confidence is not None and b.observed_accuracy is not None
    )


@dataclass(frozen=True, slots=True)
class TradeoffRow:
    threshold: float
    cases: int
    auto: int
    auto_errors: int

    @property
    def review(self) -> int:
        return self.cases - self.auto

    @property
    def automation_rate(self) -> float:
        return self.auto / self.cases if self.cases else 0.0

    @property
    def auto_error_rate(self) -> float | None:
        """Share of auto-executed decisions whose action disagrees with the label."""
        return self.auto_errors / self.auto if self.auto else None

    @property
    def error_share(self) -> float:
        """Wrong actions executed with no human, as a share of all cases."""
        return self.auto_errors / self.cases if self.cases else 0.0


def threshold_tradeoff(
    predictions: Sequence[Prediction],
    expected: Mapping[str, str],
    thresholds: Sequence[float] = THRESHOLDS,
) -> list[TradeoffRow]:
    """Gate every successful prediction with the app's threshold policy at each threshold."""
    ok = [p for p in predictions if p.ok]
    rows = []
    for threshold in thresholds:
        auto = errors = 0
        for p in ok:
            gate = apply_threshold_policy(
                action=str(p.action),
                action_prob=p.action_prob if p.action_prob is not None else 0.0,
                info_sufficient_prob=p.info_prob if p.info_prob is not None else 0.0,
                auto_threshold=threshold,
            )
            if gate.status == "AUTO":
                auto += 1
                errors += p.action != expected[p.case_id]
        rows.append(TradeoffRow(threshold, len(ok), auto, errors))
    return rows


def percentile(values: Sequence[float], pct: float) -> float | None:
    """Nearest-rank percentile (no interpolation); None when there are no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(pct / 100 * len(ordered)), 1) - 1]


def _same_length(a: Sequence[object], b: Sequence[object]) -> None:
    if len(a) != len(b):
        raise ValueError(f"length mismatch: {len(a)} vs {len(b)}")


# --------------------------------------------------------------------------- report


@dataclass(frozen=True, slots=True)
class Prices:
    decision_per_1m_input: float | None = None
    llm_per_1m_input: float | None = None
    llm_per_1m_output: float | None = None


@dataclass(frozen=True, slots=True)
class Summary:
    calls: int
    errors: int
    accuracy: float
    macro_f1: float
    p50_ms: float | None
    p95_ms: float | None
    input_tokens: int | None
    output_tokens: int | None


def summarize(
    predictions: Sequence[Prediction], expected: Mapping[str, str], labels: Sequence[str]
) -> Summary:
    """Accuracy/F1 over successful calls only; failures are counted in ``errors``."""
    ok = [p for p in predictions if p.ok]
    exp = [expected[p.case_id] for p in ok]
    pred = [str(p.action) for p in ok]
    latencies = [float(p.latency_ms) for p in ok if p.latency_ms is not None]
    return Summary(
        calls=len(predictions),
        errors=len(predictions) - len(ok),
        accuracy=accuracy(exp, pred),
        macro_f1=macro_f1(exp, pred, labels),
        p50_ms=percentile(latencies, 50),
        p95_ms=percentile(latencies, 95),
        input_tokens=_token_sum(p.input_tokens for p in ok),
        output_tokens=_token_sum(p.output_tokens for p in ok),
    )


def estimated_cost(
    input_tokens: int | None,
    output_tokens: int | None,
    per_1m_input: float | None,
    per_1m_output: float | None = None,
) -> float | None:
    """None unless the token counts and the needed prices are known."""
    if input_tokens is None or per_1m_input is None:
        return None
    cost = input_tokens / 1_000_000 * per_1m_input
    if output_tokens:
        if per_1m_output is None:
            return None
        cost += output_tokens / 1_000_000 * per_1m_output
    return cost


def _token_sum(values: Iterable[int | None]) -> int | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.1%}"


def _num(value: float | None, fmt: str = ".0f") -> str:
    return "—" if value is None else format(value, fmt)


def _money(value: float | None) -> str:
    return "n/a (set prices)" if value is None else f"${value:.4f}"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_report(
    *,
    cases: Sequence[Case],
    runs: Sequence[Sequence[Prediction]],
    labels: Sequence[str],
    meta: Mapping[str, str],
    baseline: Sequence[Prediction] | None = None,
    prices: Prices | None = None,
    policy_threshold: float | None = None,
) -> str:
    prices = prices or Prices()
    expected = {c.id: c.expected for c in cases}
    notes = {c.id: c.note for c in cases}
    run1 = runs[0]
    ok1 = [p for p in run1 if p.ok]
    exp1, pred1 = [expected[p.case_id] for p in ok1], [str(p.action) for p in ok1]
    s1 = summarize(run1, expected, labels)
    all_calls = summarize([p for run in runs for p in run], expected, labels)
    stab = stability(run1, runs[1]) if len(runs) > 1 else None
    b = summarize(baseline, expected, labels) if baseline is not None else None
    # Priced on input tokens (DECISION_PRICE_PER_1M_INPUT); Decision emits ~3 output tokens.
    decision_cost = estimated_cost(s1.input_tokens, None, prices.decision_per_1m_input)
    llm_cost = (
        estimated_cost(b.input_tokens, b.output_tokens, prices.llm_per_1m_input,
                       prices.llm_per_1m_output) if b else None
    )  # fmt: skip

    out = [f"# StormDesk eval report — {meta.get('generated', '')}", "", "| | |", "|---|---|"]
    out += [f"| {k} | {_cell(v)} |" for k, v in meta.items() if k != "generated"]
    out += [
        f"| cases | {len(cases)} ({_counts(c.expected for c in cases)}) |",
        f"| Decision calls | {len(runs)} runs x {len(cases)} cases = {all_calls.calls}, "
        f"{all_calls.errors} failed |",
        "",
        "## Headline",
        "",
    ]
    headline: list[tuple[str, str, str]] = [
        ("Accuracy", _pct(s1.accuracy), _pct(b.accuracy) if b else ""),
        ("Macro-F1", f"{s1.macro_f1:.3f}", f"{b.macro_f1:.3f}" if b else ""),
        ("Stability (run 1 = run 2)", _pct(stab.rate) if stab else "—", "single run"),
        ("Latency p50 / p95 (ms)", f"{_num(s1.p50_ms)} / {_num(s1.p95_ms)}",
         f"{_num(b.p50_ms)} / {_num(b.p95_ms)}" if b else ""),
        ("Input / output tokens", f"{_num(s1.input_tokens)} / {_num(s1.output_tokens)}",
         f"{_num(b.input_tokens)} / {_num(b.output_tokens)}" if b else ""),
        ("Est. cost for one pass", _money(decision_cost), _money(llm_cost) if b else ""),
        ("Failed calls", str(s1.errors), str(b.errors) if b else ""),
    ]  # fmt: skip
    if b is None:
        out += ["| Metric | Decision 1.1 (run 1) |", "|---|---|"]
        out += [f"| {name} | {dec} |" for name, dec, _ in headline]
    else:
        out += ["| Metric | Decision 1.1 (run 1) | GPT-6.2 Sol baseline |", "|---|---|---|"]
        out += [f"| {name} | {dec} | {base} |" for name, dec, base in headline]

    out += ["", "## Confusion matrix — action (run 1; rows = expected, columns = predicted)", ""]
    matrix = confusion_matrix(exp1, pred1, labels)
    out += [
        "| expected \\ predicted | " + " | ".join(labels) + " |",
        "|---|" + "---|" * len(labels),
    ]
    for e in labels:
        cells = [f"**{n}**" if e == p and n else str(n) for p, n in matrix[e].items()]
        out.append(f"| {e} | " + " | ".join(cells) + " |")

    out += ["", "### Per-class (run 1)", "", "| action | precision | recall | F1 | support |"]
    out.append("|---|---|---|---|---|")
    out += [
        f"| {cs.label} | {cs.precision:.2f} | {cs.recall:.2f} | {cs.f1:.2f} | {cs.support} |"
        for cs in class_scores(exp1, pred1, labels)
    ]

    out += ["", "## Stability — run 1 vs run 2", ""]
    if stab is None:
        out.append("Only one run.")
    else:
        out.append(
            f"Same action on {stab.same_action}/{stab.compared} cases (**{_pct(stab.rate)}**); "
            "mean |Δ top probability| where the action matched: "
            f"{_num(stab.mean_abs_prob_delta, '.4f')}."
        )
        if stab.flips:
            out += ["", "| case | run 1 | run 2 | expected |", "|---|---|---|---|"]
            out += [f"| {cid} | {a1} | {a2} | {expected[cid]} |" for cid, a1, a2 in stab.flips]

    table = calibration_table(
        [p.action_prob if p.action_prob is not None else 0.0 for p in ok1],
        [a == e for a, e in zip(pred1, exp1, strict=True)],
    )
    out += [
        "",
        "## Calibration — top action probability (run 1)",
        "",
        "| bucket | cases | mean confidence | observed accuracy | gap |",
        "|---|---|---|---|---|",
    ]
    for cb in table:
        gap = (
            "—"
            if cb.mean_confidence is None or cb.observed_accuracy is None
            else f"{cb.observed_accuracy - cb.mean_confidence:+.1%}"
        )
        bracket = "]" if cb.high >= 1 else ")"
        out.append(
            f"| [{cb.low:.1f}, {cb.high:.1f}{bracket} | {cb.count} | {_pct(cb.mean_confidence)} "
            f"| {_pct(cb.observed_accuracy)} | {gap} |"
        )
    out += ["", f"Expected calibration error (ECE): **{expected_calibration_error(table):.3f}**"]

    out += [
        "",
        "## Automation rate vs error rate (run 1)",
        "",
        "Gated by the app's threshold policy: `cannot_tell`, `dispatch_crew` and "
        f"`info_sufficient < {INFO_SUFFICIENT_MIN}` always go to REVIEW. *AUTO error rate* is the "
        "share of auto-executed actions that disagree with the label; *errors / all cases* is "
        "wrong actions taken with no human in the loop.",
        "",
        "| threshold | AUTO | automation rate | REVIEW | AUTO errors | AUTO error rate "
        "| errors / all cases |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in threshold_tradeoff(run1, expected):
        active = policy_threshold is not None and math.isclose(row.threshold, policy_threshold)
        out.append(
            f"| {row.threshold:.2f}{' (active)' if active else ''} | {row.auto} "
            f"| {_pct(row.automation_rate)} | {row.review} | {row.auto_errors} "
            f"| {_pct(row.auto_error_rate)} | {_pct(row.error_share)} |"
        )

    out += [
        "",
        "## Latency",
        "",
        "| | successful calls | p50 ms | p95 ms |",
        "|---|---|---|---|",
        f"| Decision 1.1, run 1 | {len(ok1)} | {_num(s1.p50_ms)} | {_num(s1.p95_ms)} |",
        f"| Decision 1.1, all runs | {all_calls.calls - all_calls.errors} "
        f"| {_num(all_calls.p50_ms)} | {_num(all_calls.p95_ms)} |",
    ]
    if b is not None:
        out.append(
            f"| GPT-6.2 Sol baseline | {b.calls - b.errors} | {_num(b.p50_ms)} | {_num(b.p95_ms)} |"
        )
    out += ["", "Latency is the successful HTTP request (model + network), excluding retries."]

    if baseline is not None:
        decided = {p.case_id: p.action for p in ok1}
        both = [p for p in baseline if p.ok and p.case_id in decided]
        agree = sum(p.action == decided[p.case_id] for p in both)
        out += [
            "",
            "## GPT-6.2 Sol baseline",
            "",
            "Same cases, one run, JSON-schema-only prompt with the policy questions passed as "
            f"data. Agrees with Decision 1.1 on {agree}/{len(both)} cases "
            f"({_pct(agree / len(both) if both else None)}). Its probabilities are "
            "self-reported, so no calibration or threshold table is computed for it.",
        ]

    wrong = sorted((p for p in ok1 if p.action != expected[p.case_id]), key=lambda p: p.case_id)
    out += ["", f"## Misclassified cases (run 1): {len(wrong)}", ""]
    if wrong:
        out += ["| case | expected | predicted | p | label note |", "|---|---|---|---|---|"]
        out += [
            f"| {p.case_id} | {expected[p.case_id]} | {p.action} "
            f"| {_num(p.action_prob, '.2f')} | {_cell(notes[p.case_id] or '')} |"
            for p in wrong
        ]

    failed = [(f"run {i}", p) for i, run in enumerate(runs, 1) for p in run if not p.ok]
    failed += [("baseline", p) for p in baseline or [] if not p.ok]
    if failed:
        # Group identical errors (e.g. a burst of 429s) instead of repeating them per case.
        groups: dict[tuple[str, str], list[str]] = {}
        for run_label, p in failed:
            groups.setdefault((run_label, _cell(p.error or "")[:200]), []).append(p.case_id)
        out += ["", "## Failed calls", "", "| run | calls | error | cases |", "|---|---|---|---|"]
        out += [
            f"| {run_label} | {len(ids)} | {error} | {', '.join(sorted(ids))} |"
            for (run_label, error), ids in groups.items()
        ]
    return "\n".join(out) + "\n"


def _counts(values: Iterable[str]) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(Counter(values).items()))


# --------------------------------------------------------------------------- CLI


def site_impact_questions(version: int, policies: Path) -> dict[str, Question]:
    questions = seed_policy_questions(POLICY_NAME, version, policies)
    actual = {n: q.type for n, q in questions.items() if n in REQUIRED_QUESTIONS}
    if actual != REQUIRED_QUESTIONS:
        raise SystemExit(f"{POLICY_NAME} v{version} must define {REQUIRED_QUESTIONS}")
    return questions


def action_labels(questions: Mapping[str, Question]) -> list[str]:
    action = questions["action"]
    if not isinstance(action, ChoiceQuestion):
        raise TypeError("site_impact.action must be a choice question")
    return list(action.criteria)


def write_predictions(
    path: Path, runs: Sequence[Sequence[Prediction]], baseline: Sequence[Prediction] | None
) -> None:
    labeled: list[tuple[str, Sequence[Prediction]]] = [
        (f"decision-run{i}", run) for i, run in enumerate(runs, 1)
    ]
    if baseline is not None:
        labeled.append(("gpt-baseline", baseline))
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for name, predictions in labeled:
            for p in predictions:
                handle.write(json.dumps({"run": name, **asdict(p)}, ensure_ascii=False) + "\n")


async def amain(args: argparse.Namespace) -> int:
    from azure.identity import DefaultAzureCredential

    from stormdesk.clients.decision import DecisionClient
    from stormdesk.clients.llm import LLMClient
    from stormdesk.config import get_settings

    settings = get_settings()
    endpoint = args.endpoint or settings.foundry_endpoint
    if not endpoint:
        raise SystemExit("set FOUNDRY_ENDPOINT (azd env get-values) or pass --endpoint")
    if args.baseline and not settings.llm_base_url:
        raise SystemExit("--baseline needs LLM_BASE_URL (azd env get-values)")

    version = args.policy_version or max(seed_policy_versions(POLICY_NAME, args.policies))
    questions = site_impact_questions(version, args.policies)
    labels = action_labels(questions)
    paths: list[Path] = list(args.cases)
    if args.include_reviews and REVIEW_CASES.exists():
        paths.append(REVIEW_CASES)
    cases = load_cases(paths, labels)
    if args.limit:
        cases = cases[: args.limit]
    policy_label = f"{POLICY_NAME}@v{version}"
    print(f"evaluating {len(cases)} cases x {RUNS} runs on {settings.decision_deployment}")

    baseline: list[Prediction] | None = None
    with DefaultAzureCredential() as credential:
        # Patient retries: a full eval is a burst against the deployment's per-minute quota.
        async with DecisionClient(
            endpoint,
            settings.decision_deployment,
            credential,
            max_concurrency=args.concurrency,
            max_attempts=8,
            backoff_max_s=60,
        ) as client:
            runs: list[list[Prediction]] = []
            for i in range(RUNS):
                runs.append(await run_decision(client, cases, questions, policy_label=policy_label))
                print(f"  run {i + 1}: {sum(p.ok for p in runs[-1])}/{len(cases)} ok")
        if args.baseline and settings.llm_base_url:
            llm = LLMClient(
                settings.llm_base_url,
                settings.llm_deployment,
                credential,
                scope=settings.llm_token_scope,
                max_attempts=6,
                backoff_max_s=60,
            )
            try:
                baseline = await run_baseline(llm, cases, questions, concurrency=args.concurrency)
            finally:
                await llm.aclose()
            print(f"  baseline: {sum(p.ok for p in baseline)}/{len(cases)} ok")

    now = datetime.now(UTC)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    args.out.mkdir(parents=True, exist_ok=True)
    meta = {
        "generated": now.strftime("%Y-%m-%d %H:%M UTC"),
        "policy": f"{policy_label} (questions from {args.policies.name})",
        "decision deployment": settings.decision_deployment,
        "case files": ", ".join(p.name for p in paths),
    }
    if baseline is not None:
        meta["baseline deployment"] = settings.llm_deployment
    report = render_report(
        cases=cases,
        runs=runs,
        labels=labels,
        meta=meta,
        baseline=baseline,
        prices=Prices(
            settings.decision_price_per_1m_input,
            settings.llm_price_per_1m_input,
            settings.llm_price_per_1m_output,
        ),
        policy_threshold=settings.auto_threshold,
    )
    report_path = args.out / f"{stamp}.md"
    report_path.write_text(report, encoding="utf-8", newline="\n")
    write_predictions(args.out / f"{stamp}.predictions.jsonl", runs, baseline)

    summary = summarize(runs[0], {c.id: c.expected for c in cases}, labels)
    print(
        f"accuracy {summary.accuracy:.1%}  macro-F1 {summary.macro_f1:.3f}  "
        f"p50 {_num(summary.p50_ms)} ms  p95 {_num(summary.p95_ms)} ms"
    )
    print(f"report: {report_path}")
    return 1 if not any(p.ok for p in runs[0]) else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python eval/run_eval.py", description="StormDesk site_impact eval (SPEC §2.11)"
    )
    parser.add_argument("--cases", type=Path, nargs="+", default=[DEFAULT_CASES])
    parser.add_argument("--include-reviews", action="store_true", help=f"+ {REVIEW_CASES.name}")
    parser.add_argument(
        "--policy-version", type=int, default=0, help="seeded version (0 = newest in policies.sql)"
    )
    parser.add_argument("--policies", type=Path, default=DEFAULT_POLICIES_SQL)
    parser.add_argument("--endpoint", help="defaults to FOUNDRY_ENDPOINT")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="only the first N cases (0 = all)")
    parser.add_argument("--baseline", action="store_true", help="also run GPT-6.2 Sol JSON-only")
    parser.add_argument("--out", type=Path, default=REPORTS_DIR)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    return asyncio.run(amain(args))


if __name__ == "__main__":
    sys.exit(main())
