"""Typed async client for Microsoft Decision 1.1 (docs/SPEC.md §2.7, §2.12).

``POST {FOUNDRY_ENDPOINT}/providers/microsoft/v1/systemone`` with a Microsoft Entra token for
``https://cognitiveservices.azure.com/.default``. The body is ``{model: <deployment name>, state,
assets?, questions}``; question types are exactly ``choice``, ``score`` and ``noul``. Decision 1.1
returns typed decisions with probabilities and no rationale text.

Every answer is validated against the question that was sent: an option key, answer name, or
answer type the client did not send raises :class:`DecisionAPIError`.

Smoke test (one choice, one score and one noul question from ``site_impact`` v1)::

    python -m stormdesk.clients.decision --smoke
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import inspect
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Annotated, Any, Final, Literal, Self, TypeVar, cast

import httpx
from azure.core.credentials import AccessToken, TokenCredential
from azure.core.credentials_async import AsyncTokenCredential
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

log = logging.getLogger(__name__)
_tracer = trace.get_tracer(__name__)

TOKEN_SCOPE: Final = "https://cognitiveservices.azure.com/.default"  # noqa: S105 (OAuth scope)
DECISION_PATH: Final = "/providers/microsoft/v1/systemone"
MAX_IMAGES_PER_CALL: Final = 8
DEFAULT_TIMEOUT_S: Final = 10.0
DEFAULT_MAX_CONCURRENCY: Final = 16
TOKEN_REFRESH_MARGIN_S: Final = 300
MAX_RETRY_AFTER_S: Final = 30.0
# Formats shown in the docs (SPEC §2.7: jpeg; Learn sample: png). Others are unconfirmed.
IMAGE_FORMATS: Final = frozenset({"jpeg", "png"})

# Confirmed (SPEC §2.7 + Microsoft Learn sample): answers.<name>.type, .choice, .noul.
# Field names confirmed against a live microsoft-decision-1.1 response (2026-12-08 smoke test):
#   choice: {"type", "choice", "confidence", "probabilities": {option: p}}
#   score:  {"type", "score", "confidence", "legend": {"0": level, ...}, "probabilities": {"0": p}}
#   noul:   {"type", "noul"}
#   top level: {"model", "answers", "usage": {"input_tokens", "output_tokens"}}
# `confidence` is a separate model output (not the selected option's probability); the SPEC §2.7
# gate uses the selected option's probability, so `confidence` is kept only in the raw JSON.
_PROBABILITY_FIELDS: Final = ("probabilities",)
_SCORE_FIELDS: Final = ("score",)
_USAGE_FIELDS: Final = ("usage",)
_INPUT_TOKEN_FIELDS: Final = ("input_tokens",)
_OUTPUT_TOKEN_FIELDS: Final = ("output_tokens",)
_TOTAL_TOKEN_FIELDS: Final = ("total_tokens",)  # not returned today; total is derived below

_ASSET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PROBABILITY_TOLERANCE: Final = 1e-6


# --------------------------------------------------------------------------- questions


class ChoiceQuestion(BaseModel):
    """Pick exactly one option; ``criteria`` maps option key -> description."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["choice"] = "choice"
    instructions: str = Field(min_length=1)
    criteria: dict[str, str]

    @field_validator("criteria")
    @classmethod
    def _two_or_more_named_options(cls, criteria: dict[str, str]) -> dict[str, str]:
        if len(criteria) < 2 or any(not key.strip() for key in criteria):
            raise ValueError("a choice question needs at least two non-empty option keys")
        return criteria


class ScoreQuestion(BaseModel):
    """Place the state on an ordered scale; ``criteria`` lists levels from lowest to highest."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["score"] = "score"
    instructions: str = Field(min_length=1)
    criteria: list[str]

    @field_validator("criteria")
    @classmethod
    def _two_or_more_distinct_levels(cls, levels: list[str]) -> list[str]:
        if len(levels) < 2 or len(set(levels)) != len(levels):
            raise ValueError("a score question needs at least two distinct levels")
        return levels


class NoulQuestion(BaseModel):
    """Yes/no gate; the answer is the probability that the statement is true."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: Literal["noul"] = "noul"
    instructions: str = Field(min_length=1)
    criteria: dict[Literal["true", "false"], str] | None = None

    @field_validator("criteria")
    @classmethod
    def _both_conditions(
        cls, criteria: dict[Literal["true", "false"], str] | None
    ) -> dict[Literal["true", "false"], str] | None:
        if criteria is not None and set(criteria) != {"true", "false"}:
            raise ValueError("noul criteria must define both 'true' and 'false'")
        return criteria


Question = Annotated[ChoiceQuestion | ScoreQuestion | NoulQuestion, Field(discriminator="type")]
_QUESTIONS: Final = TypeAdapter(dict[str, Question])


def parse_questions(
    questions: str | Mapping[str, Question | Mapping[str, Any]],
) -> dict[str, Question]:
    """Validate a ``questions`` object (e.g. ``decision_policies.questions_json``)."""
    if isinstance(questions, str):
        return _QUESTIONS.validate_json(questions)
    plain = {
        name: q.model_dump() if isinstance(q, BaseModel) else dict(q)
        for name, q in questions.items()
    }
    return _QUESTIONS.validate_python(plain)


# --------------------------------------------------------------------------- results


@dataclass(frozen=True, slots=True)
class ChoiceAnswer:
    choice: str
    probabilities: Mapping[str, float]

    @property
    def probability(self) -> float:
        """Probability of the selected option (the AUTO/REVIEW gate input)."""
        return self.probabilities[self.choice]


@dataclass(frozen=True, slots=True)
class ScoreAnswer:
    score: float
    """Probability-weighted average of level indexes, 0 .. len(levels) - 1."""
    levels: tuple[str, ...]
    probabilities: Mapping[str, float] | None

    @property
    def level(self) -> str:
        return self.levels[min(max(round(self.score), 0), len(self.levels) - 1)]


@dataclass(frozen=True, slots=True)
class NoulAnswer:
    probability: float


Answer = ChoiceAnswer | ScoreAnswer | NoulAnswer
_A = TypeVar("_A", ChoiceAnswer, ScoreAnswer, NoulAnswer)


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    raw: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class DecisionResult:
    answers: Mapping[str, Answer]
    raw: dict[str, Any]
    """Unmodified response JSON; persist as decisions.response_json."""
    request: dict[str, Any]
    """Request body with image data redacted; persist as decisions.request_json."""
    latency_ms: int
    """Duration of the successful HTTP request (model + network; excludes retries and queueing)."""
    attempts: int
    usage: Usage
    model: str | None

    def choice(self, name: str) -> ChoiceAnswer:
        return self._answer(name, ChoiceAnswer)

    def score(self, name: str) -> ScoreAnswer:
        return self._answer(name, ScoreAnswer)

    def noul(self, name: str) -> NoulAnswer:
        return self._answer(name, NoulAnswer)

    def _answer(self, name: str, kind: type[_A]) -> _A:
        answer = self.answers[name]
        if not isinstance(answer, kind):
            raise TypeError(f"{name!r} is a {type(answer).__name__}, not a {kind.__name__}")
        return answer


class DecisionAPIError(RuntimeError):
    """The Decision API failed, or its response did not match the questions that were sent."""

    def __init__(
        self, message: str, *, status_code: int | None = None, raw: object | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.raw = raw


class _RetryableStatusError(DecisionAPIError):
    def __init__(self, message: str, *, status_code: int, retry_after_s: float | None) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after_s = retry_after_s


# --------------------------------------------------------------------------- parsing


def parse_answers(payload: object, questions: Mapping[str, Question]) -> dict[str, Answer]:
    """Validate ``payload["answers"]`` strictly against the questions that were sent."""
    if not isinstance(payload, dict):
        raise DecisionAPIError("response is not a JSON object", raw=payload)
    answers = payload.get("answers")
    if not isinstance(answers, dict):
        raise DecisionAPIError("response has no 'answers' object", raw=payload)
    unexpected = sorted(set(answers) - set(questions))
    if unexpected:
        raise DecisionAPIError(
            f"answers for questions that were not sent: {unexpected}", raw=payload
        )

    parsed: dict[str, Answer] = {}
    for name, question in questions.items():
        answer = answers.get(name)
        if not isinstance(answer, dict):
            raise DecisionAPIError(f"no answer for question {name!r}", raw=payload)
        if answer.get("type") != question.type:
            raise DecisionAPIError(
                f"{name}: answer type {answer.get('type')!r} != question type {question.type!r}",
                raw=payload,
            )
        try:
            parsed[name] = _parse_answer(name, question, answer)
        except DecisionAPIError as error:
            error.raw = payload
            raise
    return parsed


def _parse_answer(name: str, question: Question, answer: Mapping[str, Any]) -> Answer:
    if isinstance(question, ChoiceQuestion):
        choice = answer.get("choice")
        if not isinstance(choice, str) or choice not in question.criteria:
            raise DecisionAPIError(
                f"{name}: option {choice!r} was not sent (sent: {list(question.criteria)})"
            )
        probabilities = _distribution(name, answer, list(question.criteria), index_keys=False)
        if probabilities is None:
            raise DecisionAPIError(
                f"{name}: no per-option probabilities in {list(_PROBABILITY_FIELDS)}; "
                "the Decision response format changed"
            )
        if choice not in probabilities:
            raise DecisionAPIError(f"{name}: no probability for the selected option {choice!r}")
        return ChoiceAnswer(choice=choice, probabilities=probabilities)

    if isinstance(question, ScoreQuestion):
        top = len(question.criteria) - 1
        field, value = _first_present(answer, _SCORE_FIELDS)
        if field is None:
            raise DecisionAPIError(
                f"{name}: no score value in {list(_SCORE_FIELDS)}; "
                "the Decision response format changed"
            )
        score = _number(f"{name}.{field}", value, low=0.0, high=float(top))
        probabilities = _distribution(name, answer, question.criteria, index_keys=True)
        if probabilities is None:
            log.warning("%s: score answer has no per-level probabilities", name)
        return ScoreAnswer(
            score=score, levels=tuple(question.criteria), probabilities=probabilities
        )

    return NoulAnswer(probability=_number(f"{name}.noul", answer.get("noul"), low=0.0, high=1.0))


def _first_present(answer: Mapping[str, Any], fields: tuple[str, ...]) -> tuple[str | None, Any]:
    for field in fields:
        if answer.get(field) is not None:
            return field, answer[field]
    return None, None


def _distribution(
    name: str, answer: Mapping[str, Any], labels: list[str], *, index_keys: bool
) -> dict[str, float] | None:
    field, value = _first_present(answer, _PROBABILITY_FIELDS)
    if field is None:
        return None
    where = f"{name}.{field}"
    if isinstance(value, list):
        if len(value) != len(labels):
            raise DecisionAPIError(f"{where}: {len(value)} probabilities for {len(labels)} options")
        pairs = list(zip(labels, value, strict=True))
    elif isinstance(value, dict):
        pairs = [(_label(where, key, labels, index_keys), prob) for key, prob in value.items()]
    else:
        raise DecisionAPIError(f"{where}: expected an object or array, got {type(value).__name__}")
    probabilities = {label: _number(f"{where}.{label}", p, low=0.0, high=1.0) for label, p in pairs}
    total = sum(probabilities.values())
    if not math.isclose(total, 1.0, abs_tol=0.02):
        log.warning("%s: probabilities sum to %.4f, not 1", where, total)
    return probabilities


def _label(where: str, key: str, labels: list[str], index_keys: bool) -> str:
    if key in labels:
        return key
    if index_keys and key.isdigit() and int(key) < len(labels):
        return labels[int(key)]
    raise DecisionAPIError(f"{where}: option {key!r} was not sent (sent: {labels})")


def _number(where: str, value: object, *, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or math.isnan(value):
        raise DecisionAPIError(f"{where}: expected a number, got {value!r}")
    number = float(value)
    if not low - _PROBABILITY_TOLERANCE <= number <= high + _PROBABILITY_TOLERANCE:
        raise DecisionAPIError(f"{where}: {number} is outside [{low}, {high}]")
    return min(max(number, low), high)


def parse_usage(payload: Mapping[str, Any]) -> Usage:
    _, usage = _first_present(payload, _USAGE_FIELDS)
    if not isinstance(usage, dict):
        log.warning("response has no usage object in %s", _USAGE_FIELDS)
        return Usage(None, None, None, None)

    def tokens(fields: tuple[str, ...]) -> int | None:
        _, value = _first_present(usage, fields)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    input_tokens, output_tokens = tokens(_INPUT_TOKEN_FIELDS), tokens(_OUTPUT_TOKEN_FIELDS)
    total = tokens(_TOTAL_TOKEN_FIELDS)
    if total is None and input_tokens is not None and output_tokens is not None:
        total = input_tokens + output_tokens
    parsed = Usage(input_tokens, output_tokens, total, usage)
    if parsed.input_tokens is None and parsed.total_tokens is None:
        log.warning("unrecognized usage fields %s", sorted(usage))
    return parsed


_sampled_types: set[str] = set()


def _log_raw_sample_per_type(payload: Mapping[str, Any], questions: Mapping[str, Question]) -> None:
    """Log one raw answer per question type per process, to confirm field names (SPEC §2.7)."""
    answers = payload.get("answers", {})
    for name, question in questions.items():
        if question.type not in _sampled_types:
            _sampled_types.add(question.type)
            log.info(
                "raw Decision %s answer %r: %s; usage: %s",
                question.type,
                name,
                json.dumps(answers.get(name)),
                json.dumps(payload.get("usage")),
            )


# --------------------------------------------------------------------------- assets


def image_asset(name: str, data: bytes, fmt: str) -> dict[str, dict[str, str]]:
    """Build an ``assets`` entry; reference it in state or instructions as ``image:<name>``.

    Merge several with ``{**image_asset(...), **image_asset(...)}`` (max 8 per call).
    """
    normalized = "jpeg" if fmt.lower() == "jpg" else fmt.lower()
    if normalized not in IMAGE_FORMATS:
        raise ValueError(f"unsupported image format {fmt!r}; use one of {sorted(IMAGE_FORMATS)}")
    if not _ASSET_NAME.match(name):
        raise ValueError(
            f"asset name {name!r} must be 1-128 chars of letters, digits, '.', '_', '-'"
        )
    if not data:
        raise ValueError("image data is empty")
    return {
        name: {
            "type": "image",
            "format": normalized,
            "data_base64": base64.b64encode(data).decode("ascii"),
        }
    }


def _validate_assets(
    assets: Mapping[str, Mapping[str, str]] | None,
    state: str | Mapping[str, Any],
    questions: Mapping[str, Question],
) -> dict[str, dict[str, str]] | None:
    if not assets:
        return None
    if len(assets) > MAX_IMAGES_PER_CALL:
        raise ValueError(f"Decision 1.1 accepts at most {MAX_IMAGES_PER_CALL} images per call")
    text = json.dumps(state) + json.dumps({n: q.model_dump() for n, q in questions.items()})
    for name, asset in assets.items():
        if not _ASSET_NAME.match(name):
            raise ValueError(f"invalid asset name {name!r}")
        if asset.get("type") != "image" or asset.get("format") not in IMAGE_FORMATS:
            raise ValueError(f"asset {name!r} must be an image in {sorted(IMAGE_FORMATS)}")
        if not asset.get("data_base64"):
            raise ValueError(f"asset {name!r} has no data_base64")
        if f"image:{name}" not in text:
            log.warning("asset %r is not referenced as image:%s in state or questions", name, name)
    return {name: dict(asset) for name, asset in assets.items()}


def _redact_assets(body: Mapping[str, Any]) -> dict[str, Any]:
    redacted = dict(body)
    if "assets" in body:
        redacted["assets"] = {
            name: {**asset, "data_base64": f"<{len(asset['data_base64'])} base64 chars>"}
            for name, asset in body["assets"].items()
        }
    return redacted


# --------------------------------------------------------------------------- client


def _retry_after_s(response: httpx.Response) -> float | None:
    for header, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        value = response.headers.get(header)
        if value is not None:
            try:
                return max(float(value) * scale, 0.0)
            except ValueError:
                continue
    return None


def _is_retryable(error: BaseException) -> bool:
    return isinstance(error, _RetryableStatusError | httpx.TransportError)


class DecisionClient:
    """Async Decision 1.1 client: token caching, retries with jitter, timeout, concurrency limit.

    ``credential`` may be sync (e.g. ``azure.identity.DefaultAzureCredential``; token fetches run
    in a worker thread and are cached) or async (``azure.identity.aio``).
    """

    def __init__(
        self,
        endpoint: str,
        deployment: str,
        credential: TokenCredential | AsyncTokenCredential,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        max_attempts: int = 4,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 8.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not endpoint.startswith("https://"):
            raise ValueError("endpoint must be an https:// Foundry resource URL")
        if not deployment:
            raise ValueError("deployment (the Decision deployment name) is required")
        if max_concurrency < 1 or max_attempts < 1:
            raise ValueError("max_concurrency and max_attempts must be >= 1")
        self._url = endpoint.rstrip("/") + DECISION_PATH
        self._deployment = deployment
        self._credential = credential
        self._timeout = httpx.Timeout(timeout_s)
        self._max_attempts = max_attempts
        self._jitter = wait_random_exponential(multiplier=backoff_base_s, max=backoff_max_s)
        self._http = http_client or httpx.AsyncClient(timeout=self._timeout)
        self._owns_http = http_client is None
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._token: AccessToken | None = None
        self._token_lock = asyncio.Lock()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def decide(
        self,
        state: str | Mapping[str, Any],
        questions: Mapping[str, Question | Mapping[str, Any]],
        assets: Mapping[str, Mapping[str, str]] | None = None,
        *,
        policy: str | None = None,
    ) -> DecisionResult:
        parsed_questions = parse_questions(questions)
        if not parsed_questions:
            raise ValueError("at least one question is required")
        body: dict[str, Any] = {
            "model": self._deployment,
            "state": state,
            "questions": {n: q.model_dump(exclude_none=True) for n, q in parsed_questions.items()},
        }
        checked_assets = _validate_assets(assets, state, parsed_questions)
        if checked_assets:
            body["assets"] = checked_assets

        with _tracer.start_as_current_span("decision.decide", kind=trace.SpanKind.CLIENT) as span:
            span.set_attribute("decision.deployment", self._deployment)
            span.set_attribute("decision.question_count", len(parsed_questions))
            span.set_attribute("decision.asset_count", len(checked_assets or {}))
            if policy:
                span.set_attribute("policy", policy)

            raw, latency_ms, attempts = await self._send(body)
            span.set_attribute("latency_ms", latency_ms)
            span.set_attribute("decision.attempts", attempts)

            try:
                answers = parse_answers(raw, parsed_questions)
            except DecisionAPIError:
                log.error("Decision response failed validation; raw response: %s", json.dumps(raw))
                raise
            usage = parse_usage(raw)
            if usage.input_tokens is not None:
                span.set_attribute("decision.input_tokens", usage.input_tokens)
            _log_raw_sample_per_type(raw, parsed_questions)

        model = raw.get("model")
        return DecisionResult(
            answers=answers,
            raw=raw,
            request=_redact_assets(body),
            latency_ms=latency_ms,
            attempts=attempts,
            usage=usage,
            model=model if isinstance(model, str) else None,
        )

    async def _send(self, body: Mapping[str, Any]) -> tuple[dict[str, Any], int, int]:
        attempts = 0
        result: tuple[dict[str, Any], int] | None = None
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=self._wait,
                retry=retry_if_exception(_is_retryable),
                reraise=True,
            ):
                with attempt:
                    attempts += 1
                    result = await self._attempt(body)
        except httpx.TransportError as error:
            raise DecisionAPIError(
                f"Decision request failed after {attempts} attempt(s): {error!r}"
            ) from error
        except _RetryableStatusError as error:
            raise DecisionAPIError(
                f"{error} (gave up after {attempts} attempt(s))", status_code=error.status_code
            ) from error
        if result is None:  # unreachable: AsyncRetrying either sets result or raises
            raise DecisionAPIError("Decision request produced no response")
        raw, latency_ms = result
        return raw, latency_ms, attempts

    def _wait(self, state: RetryCallState) -> float:
        delay = float(self._jitter(state))
        error = state.outcome.exception() if state.outcome else None
        if isinstance(error, _RetryableStatusError) and error.retry_after_s is not None:
            delay = max(delay, min(error.retry_after_s, MAX_RETRY_AFTER_S))
        return delay

    async def _attempt(self, body: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
        token = await self._bearer()
        async with self._semaphore:
            started = time.perf_counter()
            response = await self._post(body, token)
            if response.status_code == httpx.codes.UNAUTHORIZED:
                token = await self._bearer(stale=token)
                started = time.perf_counter()
                response = await self._post(body, token)
            latency_ms = round((time.perf_counter() - started) * 1000)
        return self._json(response), latency_ms

    async def _post(self, body: Mapping[str, Any], token: str) -> httpx.Response:
        return await self._http.post(
            self._url,
            json=body,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=self._timeout,
        )

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        status = response.status_code
        if status == httpx.codes.TOO_MANY_REQUESTS or status >= 500:
            raise _RetryableStatusError(
                f"Decision API returned HTTP {status}: {response.text[:500]}",
                status_code=status,
                retry_after_s=_retry_after_s(response),
            )
        if not response.is_success:
            raise DecisionAPIError(
                f"Decision API returned HTTP {status}: {response.text[:1000]}", status_code=status
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise DecisionAPIError(
                "Decision API returned invalid JSON", status_code=status, raw=response.text
            ) from error
        if not isinstance(payload, dict):
            raise DecisionAPIError("response is not a JSON object", status_code=status, raw=payload)
        return cast(dict[str, Any], payload)

    async def _bearer(self, *, stale: str | None = None) -> str:
        async with self._token_lock:
            token = self._token
            if (
                token is None
                or token.token == stale
                or token.expires_on - time.time() < TOKEN_REFRESH_MARGIN_S
            ):
                token = self._token = await self._fetch_token()
            return token.token

    async def _fetch_token(self) -> AccessToken:
        if inspect.iscoroutinefunction(self._credential.get_token):
            return await cast(AsyncTokenCredential, self._credential).get_token(TOKEN_SCOPE)
        sync_credential = cast(TokenCredential, self._credential)
        return await asyncio.to_thread(sync_credential.get_token, TOKEN_SCOPE)


# --------------------------------------------------------------------------- seed policies

DEFAULT_POLICIES_SQL: Final = Path(__file__).resolve().parents[3] / "db" / "seed" / "policies.sql"
_SEED_ROW = re.compile(
    r"\(\s*'(?P<name>[a-z_]+)'\s*,\s*(?P<version>\d+)\s*,\s*[\d.]+\s*,\s*N'(?P<json>(?:[^']|'')*)'\s*\)"
)


def seed_policy_questions(
    name: str, version: int = 1, path: Path = DEFAULT_POLICIES_SQL
) -> dict[str, Question]:
    """Read one policy's questions from db/seed/policies.sql (the only home of question text)."""
    for row in _SEED_ROW.finditer(path.read_text(encoding="utf-8")):
        if row["name"] == name and int(row["version"]) == version:
            return parse_questions(row["json"].replace("''", "'"))
    raise KeyError(f"policy {name} v{version} not found in {path}")


def seed_policy_versions(name: str, path: Path = DEFAULT_POLICIES_SQL) -> list[int]:
    """Seeded versions of ``name`` in db/seed/policies.sql, ascending."""
    text = path.read_text(encoding="utf-8")
    return sorted(int(r["version"]) for r in _SEED_ROW.finditer(text) if r["name"] == name)


# --------------------------------------------------------------------------- smoke test

_SMOKE_QUESTIONS: Final = ("action", "impact", "power_loss")  # one choice, one score, one noul
_SMOKE_STATE: Final[dict[str, Any]] = {
    "alert": {
        "event": "Severe Thunderstorm Warning",
        "severity": "Severe",
        "certainty": "Observed",
        "urgency": "Immediate",
        "headline": "Severe Thunderstorm Warning issued for Franklin County, OH until 6:20 PM EDT",
        "description": "At 5:41 PM EDT, a severe thunderstorm was located near Hilliard, moving "
        "east at 45 mph. HAZARD: 70 MPH wind gusts and quarter size hail. IMPACT: Expect "
        "considerable tree damage. Power outages are likely.",
        "instruction": "For your protection move to an interior room on the lowest floor.",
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


async def _smoke(endpoint: str, deployment: str, policies: Path) -> int:
    from azure.identity import DefaultAzureCredential

    site_impact = seed_policy_questions("site_impact", 1, policies)
    questions = {name: site_impact[name] for name in _SMOKE_QUESTIONS}
    with DefaultAzureCredential() as credential:
        async with DecisionClient(endpoint, deployment, credential, max_attempts=2) as client:
            try:
                result = await client.decide(_SMOKE_STATE, questions, policy="site_impact")
            except DecisionAPIError as error:
                if error.raw is not None:
                    print("RAW RESPONSE:")
                    print(json.dumps(error.raw, indent=2))
                print(f"\nFAILED: {error}", file=sys.stderr)
                return 1

    print("RAW RESPONSE:")
    print(json.dumps(result.raw, indent=2))
    action, impact, power = (
        result.choice("action"),
        result.score("impact"),
        result.noul("power_loss"),
    )
    print(f"\nlatency_ms={result.latency_ms} attempts={result.attempts} model={result.model}")
    print(f"usage={result.usage.raw}")
    print(f"action={action.choice} p={action.probability:.3f} all={dict(action.probabilities)}")
    print(f"impact={impact.score:.3f} ({impact.level})")
    print(f"power_loss p={power.probability:.3f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m stormdesk.clients.decision")
    parser.add_argument("--smoke", action="store_true", help="send one choice/score/noul question")
    parser.add_argument("--endpoint", default=os.environ.get("FOUNDRY_ENDPOINT"))
    parser.add_argument(
        "--deployment", default=os.environ.get("DECISION_DEPLOYMENT", "decision-11")
    )
    parser.add_argument("--policies", type=Path, default=DEFAULT_POLICIES_SQL)
    args = parser.parse_args(argv)
    if not args.smoke:
        parser.print_help()
        return 2
    if not args.endpoint:
        parser.error("set FOUNDRY_ENDPOINT (e.g. from `azd env get-values`) or pass --endpoint")
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_smoke(args.endpoint, args.deployment, args.policies))


if __name__ == "__main__":
    sys.exit(main())
