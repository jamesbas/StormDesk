---
agent: agent
description: "StormDesk Phase 1 — Scaffold"
---

Read docs/SPEC.md §2.5, §6, §9.1. Create the repository layout exactly as §2.5 (empty modules with docstrings are fine),
pyproject.toml with pinned deps from §6, a FastAPI app with GET /healthz, a multi-stage Dockerfile that installs
msodbcsql18, ruff + mypy + pytest config, and a README quickstart. Run ruff and pytest. Stop and summarize.
