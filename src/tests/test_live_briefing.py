"""Live smoke test: real GPT-6.2 Sol + real Decision 1.1 (costs tokens).

Runs only with ``STORMDESK_LIVE_TESTS=1`` and FOUNDRY_ENDPOINT / LLM_BASE_URL configured
(e.g. ``azd env get-values > .env``):

    $env:STORMDESK_LIVE_TESTS = "1"; pytest -m live -s
"""

import asyncio
import json
import os

import pytest
from azure.identity import DefaultAzureCredential
from test_briefings import CONTEXT, UNGROUNDED, FakeStore, grounding_policy

from stormdesk.clients.decision import DecisionClient
from stormdesk.clients.llm import LLMClient
from stormdesk.config import Settings
from stormdesk.services.briefings import BriefingOutcome, BriefingService

pytestmark = pytest.mark.live


@pytest.fixture
def settings() -> Settings:
    if os.environ.get("STORMDESK_LIVE_TESTS") != "1":
        pytest.skip("set STORMDESK_LIVE_TESTS=1 to call the real models")
    settings = Settings()
    if not (settings.foundry_endpoint and settings.llm_base_url):
        pytest.skip("FOUNDRY_ENDPOINT and LLM_BASE_URL must be set")
    return settings


def test_live_briefing_is_generated_verified_and_ungrounded_claims_are_caught(
    settings: Settings,
) -> None:
    assert settings.foundry_endpoint and settings.llm_base_url
    endpoint, base_url = settings.foundry_endpoint, settings.llm_base_url
    credential = DefaultAzureCredential()
    policy = grounding_policy(settings.grounded_threshold)

    async def go() -> tuple[BriefingOutcome, float, float]:
        llm = LLMClient(
            base_url, settings.llm_deployment, credential, scope=settings.llm_token_scope
        )
        try:
            async with DecisionClient(endpoint, settings.decision_deployment, credential) as dec:
                service = BriefingService(FakeStore(), llm, dec, impact_threshold=1.5)
                outcome = await service.brief(CONTEXT.alert_id)

                async def grounded(text: str) -> float:
                    state = {
                        "source_alert": CONTEXT.alert,
                        "site_summary": CONTEXT.sites,
                        "generated_briefing": text,
                    }
                    result = await dec.decide(state, policy.questions, policy="live-test")
                    print("RAW briefing_grounded response:", json.dumps(result.raw, indent=2))
                    return result.noul("grounded").probability

                published = outcome.final["noc_briefing"].content_md
                return (
                    outcome,
                    await grounded(published),
                    await grounded(f"{published} {UNGROUNDED}"),
                )
        finally:
            await llm.aclose()

    outcome, clean_p, broken_p = asyncio.run(go())

    for kind, record in outcome.final.items():
        print(f"[{record.status} grounded={record.grounded_prob}] {kind}: {record.content_md}")
    print(f"grounded: published={clean_p:.3f} with-120-mph-claim={broken_p:.3f}")
    assert set(outcome.final) == {"noc_briefing", "customer_notice", "onair_crawl"}
    assert 1 <= outcome.llm_calls <= 2
    first = outcome.briefings[0]
    assert first.llm_latency_ms and first.input_tokens and first.output_tokens
    assert all(r.grounded_prob is not None for r in outcome.final.values())
    assert clean_p >= policy.auto_threshold  # clean text passes (prompt avoids "not reported")
    assert broken_p < policy.auto_threshold  # the deliberately broken briefing is caught
    assert broken_p < clean_p
