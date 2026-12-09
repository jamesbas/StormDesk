"""Test doubles for the site_impact pipeline."""

import asyncio
import json
from collections.abc import Callable, Mapping
from typing import Any

from stormdesk.clients.decision import (
    ChoiceAnswer,
    DecisionAPIError,
    DecisionResult,
    NoulAnswer,
    Question,
    ScoreAnswer,
    Usage,
)
from stormdesk.clients.nws import Alert
from stormdesk.services.decisions import DecisionRecord, MatchedSite, Policy

Answer = tuple[str, float, float] | tuple[str, float, float, float]
"""(action, action probability, info_sufficient probability[, impact score])"""


def decision_result(
    state: Mapping[str, Any], action: str, prob: float, info: float, impact: float = 1.6
) -> DecisionResult:
    return DecisionResult(
        answers={
            "action": ChoiceAnswer(action, {action: prob}),
            "impact": ScoreAnswer(impact, ("Negligible", "Minor", "Outage", "Extended"), None),
            "power_loss": NoulAnswer(0.7),
            "info_sufficient": NoulAnswer(info),
        },
        raw={"model": "microsoft-decision-1.1", "answers": {"action": {"choice": action}}},
        request={"model": "decision-11", "state": dict(state)},
        latency_ms=87,
        attempts=1,
        usage=Usage(640, None, None, {"input_tokens": 640}),
        model="microsoft-decision-1.1",
    )


class FakeDecider:
    """Answers by call order (``answers[i]``, last one repeats); tracks concurrency."""

    def __init__(self, *answers: Answer | Exception) -> None:
        self.answers = list(answers) or [("monitor", 0.9, 0.9)]
        self.calls: list[dict[str, Any]] = []
        self.in_flight = 0
        self.peak = 0

    async def decide(
        self,
        state: str | Mapping[str, Any],
        questions: Mapping[str, Question | Mapping[str, Any]],
        assets: Mapping[str, Mapping[str, str]] | None = None,
        *,
        policy: str | None = None,
    ) -> DecisionResult:
        assert isinstance(state, Mapping)
        assert set(questions) >= {"action", "impact", "power_loss", "info_sufficient"}
        answer = self.answers[min(len(self.calls), len(self.answers) - 1)]
        self.calls.append(dict(state))
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0.01)
        self.in_flight -= 1
        if isinstance(answer, Exception):
            raise answer
        return decision_result(state, *answer)


class FakeStore:
    def __init__(
        self, policy: Policy, matched: list[MatchedSite], decided: set[int] | None = None
    ) -> None:
        self.policy = policy
        self.matched = matched
        self.decided = decided or set()
        self.upserts: list[Alert] = []
        self.records: list[DecisionRecord] = []

    def upsert_alert(self, alert: Alert) -> None:
        self.upserts.append(alert)

    def active_policy(self, name: str) -> Policy:
        assert name == "site_impact"
        return self.policy

    def matched_sites(self, alert_id: str) -> list[MatchedSite]:
        return self.matched

    def decided_site_ids(self, alert_id: str, policy: Policy) -> set[int]:
        return self.decided

    def insert_decision(self, record: DecisionRecord) -> int | None:
        self.records.append(record)
        return len(self.records)


def seed_site_impact_policy(auto_threshold: float = 0.85, policy_id: int = 1) -> Policy:
    from stormdesk.clients.decision import seed_policy_questions

    questions = seed_policy_questions("site_impact", 1)
    questions_json = json.dumps({n: q.model_dump(exclude_none=True) for n, q in questions.items()})
    return Policy.from_row(policy_id, "site_impact", 1, questions_json, auto_threshold)


def api_error(message: str = "HTTP 503: busy") -> DecisionAPIError:
    return DecisionAPIError(message, status_code=503)


AnswerFn = Callable[[Mapping[str, Any]], Answer]
