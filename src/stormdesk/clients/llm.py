"""GPT-6.2 Sol client: OpenAI SDK -> Foundry's OpenAI-compatible v1 endpoint (docs/SPEC.md §2.8).

* Base URL ``https://<resource>.openai.azure.com/openai/v1/`` (LLM_BASE_URL), ``model`` = the
  deployment name (``gpt-62-sol``).
* Microsoft Entra ID only: the SDK's ``api_key`` is an async bearer-token provider backed by
  ``azure-identity`` (cached, refreshed 5 min before expiry). No API keys.
* Responses API only, and only through :meth:`LLMClient.generate_json`, which always sends a
  strict JSON-schema ``text.format``. Responses are not stored server-side (``store=False``).
* Retries 429/5xx/connection errors with jittered backoff (tenacity; SDK retries disabled),
  60 s timeout, and records latency_ms + token usage in an OpenTelemetry span.

Project rule: only services/briefings.py and services/care.py may call this client.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

import httpx2  # the OpenAI SDK's HTTP stack (an openai dependency); typed for http_client
import openai
from azure.core.credentials import AccessToken, TokenCredential
from azure.core.credentials_async import AsyncTokenCredential
from openai import AsyncOpenAI
from openai.types.responses import ResponseInputParam
from opentelemetry import trace
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

log = logging.getLogger(__name__)
_tracer = trace.get_tracer(__name__)

DEFAULT_TOKEN_SCOPE: Final = "https://ai.azure.com/.default"  # noqa: S105 (OAuth scope)
DEFAULT_TIMEOUT_S: Final = 60.0
TOKEN_REFRESH_MARGIN_S: Final = 300
MAX_RETRY_AFTER_S: Final = 60.0

_RETRYABLE: Final = (
    openai.RateLimitError,
    openai.InternalServerError,
    openai.APIConnectionError,  # includes APITimeoutError
)


class LLMError(RuntimeError):
    """The model returned no usable JSON (incomplete, refused, or not parseable)."""

    def __init__(self, message: str, *, raw: object | None = None) -> None:
        super().__init__(message)
        self.raw = raw


@dataclass(frozen=True, slots=True)
class LLMResult:
    data: dict[str, Any]
    """The parsed JSON object (matches the requested schema)."""
    raw: dict[str, Any]
    latency_ms: int
    """Duration of the successful request (excludes retries)."""
    input_tokens: int | None
    output_tokens: int | None
    response_id: str | None
    model: str | None
    attempts: int


class EntraTokenProvider:
    """Async bearer-token callable for ``AsyncOpenAI(api_key=...)``; caches and refreshes."""

    def __init__(
        self, credential: TokenCredential | AsyncTokenCredential, scope: str = DEFAULT_TOKEN_SCOPE
    ) -> None:
        self._credential = credential
        self._scope = scope
        self._token: AccessToken | None = None
        self._lock = asyncio.Lock()

    async def __call__(self) -> str:
        async with self._lock:
            token = self._token
            if token is None or token.expires_on - time.time() < TOKEN_REFRESH_MARGIN_S:
                token = self._token = await self._fetch()
            return token.token

    async def _fetch(self) -> AccessToken:
        if inspect.iscoroutinefunction(self._credential.get_token):
            return await cast(AsyncTokenCredential, self._credential).get_token(self._scope)
        sync_credential = cast(TokenCredential, self._credential)
        return await asyncio.to_thread(sync_credential.get_token, self._scope)


class LLMClient:
    def __init__(
        self,
        base_url: str,
        deployment: str,
        credential: TokenCredential | AsyncTokenCredential,
        *,
        scope: str = DEFAULT_TOKEN_SCOPE,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_attempts: int = 3,
        backoff_base_s: float = 1.0,
        backoff_max_s: float = 20.0,
        max_output_tokens: int = 2000,
        http_client: httpx2.AsyncClient | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("LLM_BASE_URL must be the https:// OpenAI v1 endpoint")
        self._deployment = deployment
        self._max_attempts = max_attempts
        self._max_output_tokens = max_output_tokens
        self._jitter = wait_random_exponential(multiplier=backoff_base_s, max=backoff_max_s)
        self._client = client or AsyncOpenAI(
            base_url=base_url,
            api_key=EntraTokenProvider(credential, scope),
            timeout=timeout_s,
            max_retries=0,
            http_client=http_client,
        )

    async def aclose(self) -> None:
        await self._client.close()

    async def generate_json(
        self,
        *,
        instructions: str,
        input: str | Sequence[Mapping[str, Any]],
        schema_name: str,
        schema: Mapping[str, Any],
    ) -> LLMResult:
        """One Responses API call with a strict JSON-schema output; returns the parsed object."""
        with _tracer.start_as_current_span("llm.generate_json", kind=trace.SpanKind.CLIENT) as span:
            span.set_attribute("llm.deployment", self._deployment)
            span.set_attribute("llm.schema", schema_name)
            attempts = 0
            result: tuple[Any, int] | None = None
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=self._wait,
                retry=retry_if_exception(lambda e: isinstance(e, _RETRYABLE)),
                reraise=True,
            ):
                with attempt:
                    attempts += 1
                    started = time.perf_counter()
                    response = await self._client.responses.create(
                        model=self._deployment,
                        instructions=instructions,
                        input=_as_input(input),
                        text={
                            "format": {
                                "type": "json_schema",
                                "name": schema_name,
                                "schema": dict(schema),
                                "strict": True,
                            }
                        },
                        max_output_tokens=self._max_output_tokens,
                        store=False,
                    )
                    result = (response, round((time.perf_counter() - started) * 1000))
            if result is None:  # unreachable: AsyncRetrying either sets result or raises
                raise LLMError("LLM request produced no response")
            response, latency_ms = result
            raw: dict[str, Any] = response.to_dict(mode="json")
            usage = response.usage
            span.set_attribute("latency_ms", latency_ms)
            span.set_attribute("llm.attempts", attempts)
            if usage is not None:
                span.set_attribute("llm.input_tokens", usage.input_tokens)
                span.set_attribute("llm.output_tokens", usage.output_tokens)
            data = _parse_output(response, raw)

        return LLMResult(
            data=data,
            raw=raw,
            latency_ms=latency_ms,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            response_id=response.id,
            model=response.model,
            attempts=attempts,
        )

    def _wait(self, state: RetryCallState) -> float:
        delay = float(self._jitter(state))
        error = state.outcome.exception() if state.outcome else None
        if isinstance(error, openai.APIStatusError):
            retry_after = error.response.headers.get("retry-after")
            if retry_after and retry_after.replace(".", "", 1).isdigit():
                delay = max(delay, min(float(retry_after), MAX_RETRY_AFTER_S))
        return delay


def _as_input(value: str | Sequence[Mapping[str, Any]]) -> str | ResponseInputParam:
    """Plain text, or role/content messages (EasyInputMessage) for multi-turn input."""
    if isinstance(value, str):
        return value
    return cast("ResponseInputParam", [dict(message) for message in value])


def _parse_output(response: Any, raw: dict[str, Any]) -> dict[str, Any]:
    if response.status != "completed":
        log.error("LLM response not completed; raw response: %s", json.dumps(raw))
        raise LLMError(
            f"LLM response status {response.status!r}: {raw.get('incomplete_details')}", raw=raw
        )
    text = response.output_text
    if not text:
        refusals = [
            part.get("refusal")
            for item in raw.get("output", [])
            for part in item.get("content", []) or []
            if part.get("type") == "refusal"
        ]
        log.error("LLM returned no output_text; raw response: %s", json.dumps(raw))
        raise LLMError(f"LLM returned no text (refusal: {refusals or 'none'})", raw=raw)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise LLMError(f"LLM output is not JSON: {error}", raw=raw) from error
    if not isinstance(data, dict):
        raise LLMError("LLM output is not a JSON object", raw=raw)
    return data
