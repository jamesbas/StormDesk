---
agent: agent
description: "StormDesk Phase 5 — Decision pipeline"
---

Read docs/SPEC.md §2.3 loop and §2.7 threshold table. Implement services/decisions.py and jobs/ingest.py:
for each new/updated alert, match sites, build site_impact state per §2.7, call DecisionClient concurrently, apply the
threshold policy (load auto_threshold from the active policy row), and persist to dbo.decisions with request/response JSON.
Add API routes: GET /api/decisions?status=, POST /api/decisions/{id}/approve, POST /api/decisions/{id}/override
(overrides also append to eval/cases/from_reviews.jsonl). Unit-test every threshold rule.
