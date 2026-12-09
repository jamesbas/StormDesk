import asyncio
import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import pytest
import respx

from stormdesk.clients.decision import DecisionClient, seed_policy_questions
from stormdesk.clients.llm import LLMResult
from stormdesk.services.briefings import (
    BriefingContext,
    BriefingOutcome,
    BriefingRecord,
    BriefingService,
    Trigger,
    VerificationRecord,
    evaluate_trigger,
    format_problems,
)
from stormdesk.services.decisions import Policy

ENDPOINT = "https://ais-test.services.ai.azure.com"
DECISION_URL = f"{ENDPOINT}/providers/microsoft/v1/systemone"
UNGROUNDED = "Winds of 120 mph have flattened towers across the county."

CONTEXT = BriefingContext(
    alert_id="urn:test:svr",
    alert={
        "event": "Severe Thunderstorm Warning",
        "description": "HAZARD...60 mph wind gusts and quarter size hail.",
        "areas": "Franklin, OH",
        "expires_local": "Mon Jun 29 6:20 PM EDT",
        "affected_sites_total": 2,
    },
    sites=[
        {"site_code": "CW-OH-0412", "decided_action": "prestage_generator", "impact_score": 2.1},
        {"site_code": "CW-OH-0413", "decided_action": "monitor", "impact_score": 1.2},
    ],
    max_impact=2.1,
)
CLEAN = {
    "noc_briefing": "**Severe Thunderstorm Warning**, Franklin County, until 6:20 PM EDT. "
    "60 mph gusts and quarter size hail. CW-OH-0412: prestage_generator. CW-OH-0413: monitor.",
    "customer_notice": "Severe storms with 60 mph gusts may affect service in Franklin County.",
    "onair_crawl": "Severe Thunderstorm Warning for Franklin County until 6:20 PM: 60 mph gusts.",
}
BROKEN = {**CLEAN, "noc_briefing": f"{CLEAN['noc_briefing']} {UNGROUNDED}"}


def grounding_policy(threshold: float = 0.80) -> Policy:
    questions = seed_policy_questions("briefing_grounded", 1)
    questions_json = json.dumps({n: q.model_dump(exclude_none=True) for n, q in questions.items()})
    return Policy.from_row(7, "briefing_grounded", 1, questions_json, threshold)


class FakeLLM:
    def __init__(self, *drafts: dict[str, str]) -> None:
        self.drafts = list(drafts)
        self.inputs: list[list[dict[str, str]]] = []

    async def generate_json(
        self,
        *,
        instructions: str,
        input: str | Sequence[Mapping[str, Any]],
        schema_name: str,
        schema: Mapping[str, Any],
    ) -> LLMResult:
        assert "Never invent wind speeds" in instructions  # the §2.8 system prompt
        assert schema["required"] == ["noc_briefing", "customer_notice", "onair_crawl"]
        self.inputs.append([] if isinstance(input, str) else [dict(m) for m in input])
        draft = self.drafts[min(len(self.inputs), len(self.drafts)) - 1]
        n = len(self.inputs)
        return LLMResult(
            dict(draft),
            {"id": f"resp_{n}"},
            900 + n,
            1500 + n,
            300 + n,
            f"resp_{n}",
            "gpt-6.2-sol",
            1,
        )


class FakeStore:
    def __init__(self, ctx: BriefingContext = CONTEXT, *, briefed: bool = False) -> None:
        self.ctx = ctx
        self.briefed = briefed
        self.triggers: list[Trigger] = []
        self.saved: list[tuple[list[BriefingRecord], list[VerificationRecord]]] = []

    def briefing_context(self, alert_id: str) -> BriefingContext | None:
        return self.ctx if alert_id == self.ctx.alert_id else None

    def active_policy(self, name: str) -> Policy:
        assert name == "briefing_grounded"
        return grounding_policy()

    def has_briefings(self, alert_id: str) -> bool:
        return self.briefed

    def record_trigger(self, alert_id: str, trigger: Trigger) -> None:
        self.triggers.append(trigger)

    def save(
        self, briefings: Sequence[BriefingRecord], verifications: Sequence[VerificationRecord]
    ) -> None:
        self.saved.append((list(briefings), list(verifications)))


def decision_verifier(request: httpx.Request) -> httpx.Response:
    """Mocked Decision 1.1: 'grounded' is low iff the briefing makes the 120 mph claim."""
    body = json.loads(request.content)
    assert set(body["questions"]) == {"grounded", "tone_ok", "actionable"}
    assert set(body["state"]) == {"source_alert", "site_summary", "generated_briefing"}
    grounded = 0.03 if "120 mph" in body["state"]["generated_briefing"] else 0.94
    return httpx.Response(
        200,
        json={
            "model": "microsoft-decision-1.1",
            "answers": {
                "grounded": {"type": "noul", "noul": grounded},
                "tone_ok": {"type": "noul", "noul": 0.9},
                "actionable": {"type": "score", "score": 2.2},
            },
            "usage": {"input_tokens": 950},
        },
    )


class Credential:
    def get_token(self, *scopes: str, **_: Any) -> Any:
        from azure.core.credentials import AccessToken

        return AccessToken("t", 4102444800)


def brief(
    llm: FakeLLM, store: FakeStore, *, manual: bool = False, threshold: float = 1.5
) -> BriefingOutcome:
    async def go() -> BriefingOutcome:
        async with DecisionClient(
            ENDPOINT, "decision-11", Credential(), backoff_base_s=0, backoff_max_s=0, max_attempts=2
        ) as decider:
            service = BriefingService(store, llm, decider, impact_threshold=threshold)
            return await (service.brief if manual else service.maybe_brief)(CONTEXT.alert_id)

    return asyncio.run(go())


@respx.mock
def test_ungrounded_claim_is_caught_and_regenerated_once_with_feedback() -> None:
    decision = respx.post(DECISION_URL).mock(side_effect=decision_verifier)
    llm, store = FakeLLM(BROKEN, CLEAN), FakeStore()

    outcome = brief(llm, store)

    # Attempt 1: the 120 mph claim is caught by Decision 1.1; the other two kinds publish.
    first = {r.kind: r for r in outcome.briefings if r.attempt == 1}
    assert UNGROUNDED in first["noc_briefing"].content_md
    assert (first["noc_briefing"].status, first["noc_briefing"].grounded_prob) == ("FLAGGED", 0.03)
    assert {first["customer_notice"].status, first["onair_crawl"].status} == {"PUBLISHED"}
    # One regeneration, with feedback naming only the failed kind and its probability.
    assert outcome.llm_calls == 2
    feedback = llm.inputs[1][-1]["content"]
    assert llm.inputs[1][1] == {
        "role": "assistant",
        "content": json.dumps(BROKEN, separators=(",", ":")),
    }
    assert "noc_briefing" in feedback and "0.03" in feedback
    assert "customer_notice" not in feedback
    # Attempt 2 regenerates only the failed kind and it now passes.
    second = [r for r in outcome.briefings if r.attempt == 2]
    assert [(r.kind, r.status, r.grounded_prob) for r in second] == [
        ("noc_briefing", "PUBLISHED", 0.94)
    ]
    assert {k: r.status for k, r in outcome.final.items()} == dict.fromkeys(CLEAN, "PUBLISHED")
    # 3 + 1 Decision verifications, each persisted with its own latency/tokens and request.
    assert decision.call_count == 4
    (briefings, verifications) = store.saved[0]
    assert [v.status for v in verifications] == ["REVIEW", "AUTO", "AUTO", "AUTO"]
    assert "120 mph" in json.loads(verifications[0].request_json)["state"]["generated_briefing"]
    assert all(v.input_tokens == 950 for v in verifications)
    # LLM latency/tokens only on the first row of each LLM call (counted once in v_economics).
    assert [(b.attempt, b.llm_latency_ms, b.input_tokens) for b in briefings] == [
        (1, 901, 1501), (1, None, None), (1, None, None), (2, 902, 1502),
    ]  # fmt: skip


@respx.mock
def test_still_ungrounded_after_one_regeneration_is_flagged() -> None:
    respx.post(DECISION_URL).mock(side_effect=decision_verifier)
    llm = FakeLLM(BROKEN, BROKEN)

    outcome = brief(llm, FakeStore())

    assert outcome.llm_calls == 2  # never a third attempt
    assert outcome.final["noc_briefing"].status == "FLAGGED"
    assert outcome.final["noc_briefing"].attempt == 2
    assert outcome.final["customer_notice"].status == "PUBLISHED"


@respx.mock
def test_grounded_briefing_is_published_with_one_llm_call() -> None:
    decision = respx.post(DECISION_URL).mock(side_effect=decision_verifier)

    outcome = brief(FakeLLM(CLEAN), FakeStore())

    assert outcome.llm_calls == 1
    assert decision.call_count == 3
    assert {r.status for r in outcome.briefings} == {"PUBLISHED"}


@respx.mock
def test_format_violations_trigger_regeneration_even_when_grounded() -> None:
    respx.post(DECISION_URL).mock(side_effect=decision_verifier)
    too_long = {**CLEAN, "onair_crawl": "Storm warning near CW-OH-0412. " * 10}
    llm = FakeLLM(too_long, CLEAN)

    outcome = brief(llm, FakeStore())

    assert outcome.llm_calls == 2
    assert "onair_crawl has" in llm.inputs[1][-1]["content"]
    assert outcome.final["onair_crawl"].status == "PUBLISHED"


@respx.mock
def test_verifier_outage_flags_without_regenerating() -> None:
    respx.post(DECISION_URL).mock(return_value=httpx.Response(503, text="busy"))
    store = FakeStore()

    outcome = brief(FakeLLM(CLEAN), store)

    assert outcome.llm_calls == 1
    assert {(r.status, r.grounded_prob) for r in outcome.briefings} == {("FLAGGED", None)}
    assert store.saved[0][1] == []


@respx.mock
def test_cost_guard_skips_the_llm_below_threshold_but_a_human_can_ask() -> None:
    decision = respx.post(DECISION_URL).mock(side_effect=decision_verifier)
    quiet = BriefingContext(CONTEXT.alert_id, CONTEXT.alert, CONTEXT.sites, max_impact=1.2)

    llm, store = FakeLLM(CLEAN), FakeStore(quiet)
    skipped = brief(llm, store)
    assert (skipped.skipped_reason, skipped.llm_calls, decision.call_count) == (
        "below_threshold",
        0,
        0,
    )
    assert store.triggers == [Trigger(False, "below_threshold", 1.2)]
    assert store.saved == []

    manual = brief(llm, store, manual=True)
    assert manual.trigger.reason == "manual"
    assert manual.llm_calls == 1


def test_alerts_are_briefed_once_automatically() -> None:
    outcome = brief(FakeLLM(CLEAN), FakeStore(briefed=True))

    assert outcome.skipped_reason == "already_briefed"
    assert outcome.llm_calls == 0


@pytest.mark.parametrize(
    ("max_impact", "manual", "expected"),
    [
        (1.5, False, Trigger(True, "impact_threshold", 1.5)),  # boundary is inclusive
        (1.49, False, Trigger(False, "below_threshold", 1.49)),
        (None, False, Trigger(False, "no_decisions", None)),
        (0.2, True, Trigger(True, "manual", 0.2)),
    ],
)
def test_trigger_rules(max_impact: float | None, manual: bool, expected: Trigger) -> None:
    assert evaluate_trigger(max_impact, 1.5, manual=manual) == expected


def test_format_problems() -> None:
    assert format_problems("onair_crawl", "x" * 200) == []
    assert format_problems("onair_crawl", "x" * 201) == [
        "onair_crawl has 201 characters; the limit is 200"
    ]
    assert format_problems("customer_notice", "Outage at CW-OH-0412.") == [
        "customer_notice contains internal site codes; remove them"
    ]
    assert format_problems("noc_briefing", "CW-OH-0412 " + "word " * 179) == []  # codes OK
    assert format_problems("noc_briefing", "word " * 181) == [
        "noc_briefing has 181 words; the limit is 180"
    ]
