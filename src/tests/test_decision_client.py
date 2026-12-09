import asyncio
import base64
import copy
import json
import re
import time
from collections.abc import Callable, Coroutine
from typing import Any

import httpx
import pytest
import respx
from azure.core.credentials import AccessToken

from stormdesk.clients.decision import (
    ChoiceQuestion,
    DecisionAPIError,
    DecisionClient,
    DecisionResult,
    image_asset,
    parse_questions,
    seed_policy_questions,
    seed_policy_versions,
)

ENDPOINT = "https://ais-test.services.ai.azure.com"
URL = f"{ENDPOINT}/providers/microsoft/v1/systemone"
STATE = {"alert": {"event": "Severe Thunderstorm Warning"}, "site": {"site_type": "cell_macro"}}
QUESTIONS: dict[str, Any] = {
    "action": {
        "type": "choice",
        "instructions": "Pick one.",
        "criteria": {"monitor": "m", "dispatch_crew": "d", "cannot_tell": "c"},
    },
    "impact": {"type": "score", "instructions": "How bad?", "criteria": ["Lo", "Mid", "Hi", "Max"]},
    "power_loss": {"type": "noul", "instructions": "Power loss?"},
}
# Shape of a live microsoft-decision-1.1 response (smoke test, 2026-12-08).
PAYLOAD: dict[str, Any] = {
    "model": "microsoft-decision-1.1",
    "answers": {
        "action": {
            "type": "choice",
            "choice": "monitor",
            "confidence": 0.81,
            "probabilities": {"monitor": 0.9, "dispatch_crew": 0.07, "cannot_tell": 0.03},
        },
        "impact": {
            "type": "score",
            "score": 1.4,
            "confidence": 0.6,
            "legend": {"0": "Lo", "1": "Mid", "2": "Hi", "3": "Max"},
            "probabilities": {"0": 0.1, "1": 0.45, "2": 0.4, "3": 0.05},
        },
        "power_loss": {"type": "noul", "noul": 0.72},
    },
    "usage": {"input_tokens": 812, "output_tokens": 3},
}


class FakeCredential:
    def __init__(self, expires_in_s: int = 3600) -> None:
        self.expires_in_s = expires_in_s
        self.calls = 0

    def get_token(self, *scopes: str, **_: Any) -> AccessToken:
        assert scopes == ("https://cognitiveservices.azure.com/.default",)
        self.calls += 1
        return AccessToken(f"tok-{self.calls}", int(time.time()) + self.expires_in_s)


class FakeAsyncCredential(FakeCredential):
    async def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:  # type: ignore[override]
        return FakeCredential.get_token(self, *scopes, **kwargs)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def client(credential: FakeCredential | None = None, **kwargs: Any) -> DecisionClient:
    return DecisionClient(
        ENDPOINT,
        "decision-11",
        credential or FakeCredential(),
        backoff_base_s=0,
        backoff_max_s=0,
        **kwargs,
    )


async def decide(c: DecisionClient, times: int = 1, **kwargs: Any) -> DecisionResult:
    async with c:
        for _ in range(times):
            result = await c.decide(STATE, QUESTIONS, **kwargs)
    return result


def ok(payload: dict[str, Any] = PAYLOAD) -> httpx.Response:
    return httpx.Response(200, json=payload)


@respx.mock
def test_decide_posts_spec_contract_and_returns_typed_answers() -> None:
    route = respx.post(URL).mock(return_value=ok())

    result = run(decide(client()))

    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer tok-1"
    assert json.loads(request.content) == {
        "model": "decision-11",
        "state": STATE,
        "questions": QUESTIONS,
    }
    assert request.extensions["timeout"]["read"] == 10.0
    action, impact, power = (
        result.choice("action"),
        result.score("impact"),
        result.noul("power_loss"),
    )
    assert (action.choice, action.probability) == ("monitor", 0.9)
    assert (impact.score, impact.level, impact.probabilities) == (
        1.4,
        "Mid",
        {"Lo": 0.1, "Mid": 0.45, "Hi": 0.4, "Max": 0.05},
    )
    assert power.probability == 0.72
    assert (result.usage.input_tokens, result.usage.output_tokens) == (812, 3)
    assert result.usage.total_tokens == 815
    assert result.raw == PAYLOAD
    assert result.model == "microsoft-decision-1.1"
    assert result.attempts == 1
    assert result.latency_ms >= 0


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def mutate(payload: dict[str, Any]) -> None:
        *parents, leaf = path.split(".")
        target = payload
        for key in parents:
            target = target[key]
        if value is _DELETE:
            del target[leaf]
        else:
            target[leaf] = value

    return mutate


_DELETE = object()


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (_set("answers.action.choice", "evacuate"), "option 'evacuate' was not sent"),
        (_set("answers.action.probabilities.evacuate", 0.0), "option 'evacuate' was not sent"),
        (_set("answers.power_loss.type", "score"), "answer type 'score'"),
        (_set("answers.impact", _DELETE), "no answer for question 'impact'"),
        (_set("answers.rationale", {"type": "noul", "noul": 1}), "not sent: ['rationale']"),
        (_set("answers.power_loss.noul", 1.3), "outside [0.0, 1.0]"),
        (_set("answers.power_loss.noul", True), "expected a number"),
        (_set("answers.impact.score", 3.5), "outside [0.0, 3.0]"),
        (_set("answers", _DELETE), "no 'answers' object"),
    ],
)
@respx.mock
def test_answers_not_matching_the_questions_sent_are_rejected(
    mutate: Callable[[dict[str, Any]], None], message: str
) -> None:
    payload = copy.deepcopy(PAYLOAD)
    mutate(payload)
    respx.post(URL).mock(return_value=ok(payload))

    with pytest.raises(DecisionAPIError, match=re.escape(message)) as excinfo:
        run(decide(client()))

    assert excinfo.value.raw == payload


@respx.mock
def test_missing_probabilities_field_fails_loudly_with_raw_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = copy.deepcopy(PAYLOAD)
    payload["answers"]["action"]["option_probs"] = payload["answers"]["action"].pop("probabilities")
    respx.post(URL).mock(return_value=ok(payload))

    with pytest.raises(DecisionAPIError, match="response format changed"):
        run(decide(client()))

    assert '"option_probs"' in caplog.text


@respx.mock
def test_retries_429_and_5xx_with_backoff_then_succeeds() -> None:
    route = respx.post(URL)
    route.side_effect = [httpx.Response(429), httpx.Response(503), ok()]

    result = run(decide(client()))

    assert route.call_count == 3
    assert result.attempts == 3


@respx.mock
def test_retries_transport_timeouts() -> None:
    route = respx.post(URL)
    route.side_effect = [httpx.ReadTimeout("slow"), ok()]

    assert run(decide(client())).attempts == 2


@respx.mock
def test_gives_up_after_max_attempts() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(503, text="busy"))

    with pytest.raises(DecisionAPIError, match="after 3 attempt") as excinfo:
        run(decide(client(max_attempts=3)))

    assert excinfo.value.status_code == 503
    assert route.call_count == 3


@respx.mock
def test_client_errors_are_not_retried() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(400, text="bad question type"))

    with pytest.raises(DecisionAPIError, match="HTTP 400: bad question type") as excinfo:
        run(decide(client()))

    assert excinfo.value.status_code == 400
    assert route.call_count == 1


@pytest.mark.parametrize(("expires_in_s", "fetches"), [(3600, 1), (60, 3)])
@respx.mock
def test_token_is_cached_and_refreshed_near_expiry(expires_in_s: int, fetches: int) -> None:
    respx.post(URL).mock(return_value=ok())
    credential = FakeCredential(expires_in_s)

    run(decide(client(credential), times=3))

    assert credential.calls == fetches


@respx.mock
def test_unauthorized_refreshes_token_once_and_resends() -> None:
    route = respx.post(URL)
    route.side_effect = [httpx.Response(401), ok()]
    credential = FakeCredential()

    result = run(decide(client(credential)))

    assert credential.calls == 2
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok-2"
    assert result.attempts == 1


@respx.mock
def test_async_credentials_are_supported() -> None:
    respx.post(URL).mock(return_value=ok())
    credential = FakeAsyncCredential()

    run(decide(client(credential)))

    assert credential.calls == 1


@respx.mock
def test_concurrent_requests_are_limited_by_semaphore() -> None:
    in_flight = peak = 0

    async def slow_ok(_: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        return ok()

    respx.post(URL).mock(side_effect=slow_ok)

    async def burst() -> None:
        async with client(max_concurrency=2) as c:
            await asyncio.gather(*(c.decide(STATE, QUESTIONS) for _ in range(6)))

    run(burst())

    assert peak == 2


@respx.mock
def test_image_assets_are_sent_and_redacted_in_the_stored_request() -> None:
    route = respx.post(URL).mock(return_value=ok())
    asset = image_asset("site.jpg", b"\xff\xd8jpeg-bytes", "jpg")

    result = run(decide(client(), assets=asset))

    sent = json.loads(route.calls.last.request.content)["assets"]["site.jpg"]
    assert sent == {
        "type": "image",
        "format": "jpeg",
        "data_base64": base64.b64encode(b"\xff\xd8jpeg-bytes").decode(),
    }
    assert result.request["assets"]["site.jpg"]["data_base64"] == "<16 base64 chars>"


@respx.mock
def test_more_than_eight_images_are_rejected_before_calling_the_api() -> None:
    route = respx.post(URL).mock(return_value=ok())
    assets = {k: v for i in range(9) for k, v in image_asset(f"p{i}.png", b"x", "png").items()}

    with pytest.raises(ValueError, match="at most 8 images"):
        run(decide(client(), assets=assets))

    assert route.call_count == 0


@pytest.mark.parametrize(
    ("name", "fmt", "message"),
    [("a.gif", "gif", "unsupported image format"), ("has space.png", "png", "asset name")],
)
def test_image_asset_validates_format_and_referenceable_name(
    name: str, fmt: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        image_asset(name, b"x", fmt)


def test_question_types_are_exactly_choice_score_noul() -> None:
    with pytest.raises(ValueError, match="multi"):
        parse_questions({"q": {"type": "multi", "instructions": "?"}})


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (
            "site_impact",
            {
                "action": "choice",
                "impact": "score",
                "power_loss": "noul",
                "info_sufficient": "noul",
            },
        ),
        (
            "photo_check",
            {
                "damage": "noul",
                "flooding": "noul",
                "downed_line": "noul",
                "severity": "score",
                "usable": "choice",
            },
        ),
        ("briefing_grounded", {"grounded": "noul", "tone_ok": "noul", "actionable": "score"}),
    ],
)
def test_seed_policies_are_valid_decision_questions(policy: str, expected: dict[str, str]) -> None:
    for version in seed_policy_versions(policy):
        questions = seed_policy_questions(policy, version)

        assert {name: q.type for name, q in questions.items()} == expected


def test_site_impact_v2_gives_info_sufficient_criteria_and_keeps_the_action_options() -> None:
    v1, v2 = seed_policy_questions("site_impact", 1), seed_policy_questions("site_impact", 2)
    v1_action, v2_action = v1["action"], v2["action"]

    assert seed_policy_versions("site_impact") == [1, 2]
    assert v1["info_sufficient"].criteria is None
    assert v2["info_sufficient"].criteria is not None
    assert set(v2["info_sufficient"].criteria) == {"true", "false"}
    assert isinstance(v1_action, ChoiceQuestion) and isinstance(v2_action, ChoiceQuestion)
    assert list(v2_action.criteria) == list(v1_action.criteria)
    assert v2["impact"] == v1["impact"] and v2["power_loss"] == v1["power_loss"]


def test_site_impact_action_options_match_spec() -> None:
    action = seed_policy_questions("site_impact", 1)["action"]

    assert action.type == "choice"
    assert list(action.criteria) == [
        "no_action",
        "monitor",
        "prestage_generator",
        "dispatch_crew",
        "cannot_tell",
    ]
    assert "this site's power" in action.criteria["no_action"]
