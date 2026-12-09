# Project: StormDesk (Decision 1.1 demo)
Read docs/SPEC.md before any change. It is the source of truth.

## Stack
Python 3.12, FastAPI, HTMX + Jinja2, Leaflet, httpx (async), pydantic v2, pyodbc (ODBC 18),
Azure SQL Database, Azure Container Apps, azd + Bicep. Tests: pytest + respx. Lint: ruff, mypy --strict on src/.

## Hard rules
- Auth is Microsoft Entra ID via azure-identity DefaultAzureCredential. Never add API keys, connection-string
  passwords, or secrets to code, Bicep outputs, or logs.
- Decision 1.1: POST {FOUNDRY_ENDPOINT}/providers/microsoft/v1/systemone, token scope
  https://cognitiveservices.azure.com/.default, body {model: <deployment name>, state, assets?, questions}.
  Question types are exactly "choice", "score", "noul". Images go in "assets" as base64 and are referenced in text as image:<name>.
  Max 8 images per call. Decision 1.1 returns NO rationale text; never ask it to explain.
- Never trust an option key you did not send; validate every Decision answer against the policy's criteria.
- GPT-6.2 Sol is called ONLY from services/briefings.py and services/care.py, always with a JSON schema response format.
- Every model call records latency_ms and token usage, and is wrapped in an OpenTelemetry span.
- Question definitions live in dbo.decision_policies (versioned). Do not hard-code question text outside db/seed/policies.sql.
- dispatch_crew and cannot_tell decisions must never be AUTO.
- SQL access via pyodbc with an Entra access token (attrs_before={1256: token_struct}); parameterized queries only.
- Prefer small, typed functions; add/adjust tests with every change; run ruff + pytest before declaring done.

## When unsure
If an Azure API field name is uncertain, write code that logs the raw response and fails loudly,
add a TODO with the doc link, and tell me. Do not guess silently.
