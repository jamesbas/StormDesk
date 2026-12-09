---
agent: agent
description: "StormDesk Phase 3 — Decision client"
---

Read docs/SPEC.md §2.7 and §2.12. Implement src/stormdesk/clients/decision.py:
- async DecisionClient(endpoint, deployment, credential) with decide(state, questions, assets=None) -> DecisionResult
- token caching + refresh; tenacity retry on 429/5xx with jitter; 10 s timeout; semaphore concurrency limit
- DecisionResult holds raw JSON, latency_ms, usage, and typed answers per question (ChoiceAnswer, ScoreAnswer, NoulAnswer)
- validate every choice against the criteria sent; raise DecisionAPIError otherwise
- helper image_asset(name, bytes, fmt) -> asset dict
- a __main__ smoke test that sends one choice, one score, one noul question and pretty-prints the RAW response
Write db/seed/policies.sql with site_impact v1, photo_check v1, briefing_grounded v1 exactly as in §2.7.
Write respx-based unit tests. Where a response field name is not confirmed in §2.7, log raw JSON and leave a TODO.
