---
agent: agent
description: "StormDesk Phase 8 — Eval + deploy"
---

Read docs/SPEC.md §2.11 and §7. Create eval/cases/stormdesk_labeled.jsonl with 80 cases (state + expected action;
10 should be cannot_tell) and eval/run_eval.py producing the full report (accuracy, macro-F1, confusion matrix, run-twice
stability, calibration deciles, threshold trade-off table at 0.70/0.80/0.85/0.90/0.95, p50/p95 latency, optional GPT-6.2 Sol
JSON baseline behind --baseline). Then run azd deploy, verify /healthz and the ingest job execution in Azure, and update README
with the demo script.
