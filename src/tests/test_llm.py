"""LLM client tests. The OpenAI SDK uses httpx2, so requests are mocked with httpx2.MockTransport
(respx only patches httpx); the real SDK still builds and parses every request/response."""

import asyncio
import json
import time
from collections.abc import Coroutine
from typing import Any

import httpx2
import pytest
from azure.core.credentials import AccessToken

from stormdesk.clients.llm import LLMClient, LLMError, LLMResult

BASE_URL = "https://ais-test.openai.azure.com/openai/v1/"
SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


class Credential:
    def __init__(self) -> None:
        self.scopes: list[str] = []

    def get_token(self, *scopes: str, **_: Any) -> AccessToken:
        self.scopes.extend(scopes)
        return AccessToken(f"entra-{len(self.scopes)}", int(time.time()) + 3600)


class FakeOpenAI:
    """Serves queued responses for POST /openai/v1/responses and records requests."""

    def __init__(self, *responses: httpx2.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        assert request.method == "POST"
        assert str(request.url) == f"{BASE_URL}responses"
        self.requests.append(request)
        return self.responses[min(len(self.requests), len(self.responses)) - 1]


def response_body(text: str, status: str = "completed", **extra: Any) -> dict[str, Any]:
    return {
        "id": "resp_123",
        "object": "response",
        "created_at": 1781000000,
        "status": status,
        "model": "gpt-6.2-sol",
        "output": [
            {
                "type": "message",
                "id": "msg_1",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": 1200,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 310,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 1510,
        },
        **extra,
    }


def ok(text: str = '{"answer": "ok"}') -> httpx2.Response:
    return httpx2.Response(200, json=response_body(text))


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


async def generate(server: FakeOpenAI, credential: Credential, times: int = 1) -> LLMResult:
    client = LLMClient(
        BASE_URL,
        "gpt-62-sol",
        credential,
        backoff_base_s=0,
        backoff_max_s=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(server)),
    )
    try:
        for _ in range(times):
            result = await client.generate_json(
                instructions="Be brief.",
                input=[{"role": "user", "content": "ALERT: {}"}],
                schema_name="answer",
                schema=SCHEMA,
            )
        return result
    finally:
        await client.aclose()


def test_generate_json_uses_responses_api_with_strict_schema_and_entra_token() -> None:
    server, credential = FakeOpenAI(ok()), Credential()

    result = run(generate(server, credential, times=2))

    request = server.requests[-1]
    body = json.loads(request.content)
    assert request.headers["Authorization"] == "Bearer entra-1"
    assert credential.scopes == ["https://ai.azure.com/.default"]  # cached across calls
    assert body["model"] == "gpt-62-sol"
    assert body["instructions"] == "Be brief."
    assert body["input"] == [{"role": "user", "content": "ALERT: {}"}]
    assert body["text"] == {
        "format": {"type": "json_schema", "name": "answer", "schema": SCHEMA, "strict": True}
    }
    assert body["store"] is False
    assert result.data == {"answer": "ok"}
    assert (result.input_tokens, result.output_tokens) == (1200, 310)
    assert result.latency_ms >= 0
    assert result.raw["id"] == "resp_123"


def test_rate_limits_are_retried() -> None:
    server = FakeOpenAI(httpx2.Response(429, json={"error": {"message": "slow down"}}), ok())

    result = run(generate(server, Credential()))

    assert len(server.requests) == 2
    assert result.attempts == 2


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            response_body("", "incomplete", incomplete_details={"reason": "max_output_tokens"}),
            "status 'incomplete'",
        ),
        (response_body("not json"), "not JSON"),
        (response_body(""), "no text"),
    ],
)
def test_unusable_output_fails_loudly_with_raw_response(body: dict[str, Any], message: str) -> None:
    server = FakeOpenAI(httpx2.Response(200, json=body))

    with pytest.raises(LLMError, match=message) as excinfo:
        run(generate(server, Credential()))

    assert isinstance(excinfo.value.raw, dict)
    assert excinfo.value.raw["id"] == "resp_123"
