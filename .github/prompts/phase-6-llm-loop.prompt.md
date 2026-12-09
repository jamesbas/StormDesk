---
agent: agent
description: "StormDesk Phase 6 — LLM generate + verify"
---

Read docs/SPEC.md §2.7 (briefing_grounded) and §2.8. Implement clients/llm.py (OpenAI SDK, Entra token provider, Responses API,
JSON schema output) and services/briefings.py: trigger rules, generate noc_briefing/customer_notice/onair_crawl, verify with
Decision 1.1 briefing_grounded, regenerate once with the failing feedback, else mark FLAGGED. Persist to dbo.briefings with tokens
and latency. Add a test that injects an ungrounded claim ("winds of 120 mph" not in the alert) and asserts it is caught (mock the
Decision response) and a live smoke test behind a pytest marker.
