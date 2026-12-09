# StormDesk

**A severe-weather impact desk for telecom and broadcast network operations.** It is built on **Microsoft Decision 1.1** and **GPT-6.2 Sol** in Microsoft Foundry, and runs on Azure Container Apps and Azure SQL.

> *Decision 1.1 decides, GPT-6.2 Sol explains, Decision 1.1 verifies.*

> **Demo only.** All sites and the company (Contoso Wireless & Broadcasting) are fictional. Official warnings come from the National Weather Service.

![StormDesk operator console with severe weather warning polygons and color-coded sites on the left, and a decision feed showing automated recommendations and cases needing review on the right.](docs/stormdesk-console.png)

*The StormDesk console shows which sites a warning affects and which recommendations need human review.*

## What is StormDesk?

During a severe-weather outbreak, a network operations center (NOC) for a wireless carrier or broadcaster gets **hundreds of National Weather Service alerts per hour**. Each one may touch dozens of its cell towers, TV transmitters and data centers. For every alert × site pair someone has to decide what to do:
- **no_action:** the hazard can't hurt the site.
- **monitor:** watch telemetry.
- **prestage_generator:** move a generator there before power drops.
- **dispatch_crew:** send a field crew once the hazard passes.
- **cannot_tell:** a human needs to look.

The NOC also has to tell people what is happening, in a NOC briefing, a customer notice and a TV on-air crawl.

StormDesk automates that desk end to end:

1. **Ingest** live NWS alerts every 2 minutes (or replay a synthetic derecho), and match each alert to the sites inside its warning polygon or warned counties.
2. **Decide** every alert × site pair with one **Decision 1.1** call. It answers four structured questions (action, impact, power loss, information sufficiency), each with calibrated probabilities.
3. **Gate** each decision through a deterministic threshold policy. Confident, low-risk actions run **AUTO**. Crew dispatches, unclear cases and low-confidence answers go to a human **REVIEW** queue.
4. **Explain** only the alerts that matter: **GPT-6.2 Sol** writes the three human-facing texts, in strict JSON.
5. **Verify** each text with Decision 1.1, checking that every claim is grounded in the alert and site data. Failures are regenerated once with feedback, then FLAGGED if they still fail.
6. **Show** it all in an operator console: map, live decision feed, review queue, briefings, field-photo damage check, an economics panel, and an admin slider for the automation threshold.

## Why it exists

StormDesk is a reference demo for one architectural argument: **use a decision model for the hundreds of choices, and an LLM for the handful of words that matter.**

| Problem with "an LLM per alert × site" | What StormDesk does instead |
|---|---|
| Slow (seconds per call) and expensive at outbreak volume | Decision 1.1 answers in ~230 ms p50 with ~4 output tokens; GPT-6.2 Sol runs only when impact is high ("LLM calls avoided" is tracked) |
| Free text can't safely drive automation | Typed answers (`choice` / `score` / `noul`) with per-option probabilities, validated against the options sent |
| No reliable confidence to gate on | A threshold table on calibrated probabilities; the business sets the risk appetite (`auto_threshold`), not the model |
| Non-deterministic: different answer each run | 100% identical answers across repeated eval runs |
| Generated text can hallucinate | Every generated text is verified for grounding by Decision 1.1 before it is published |
| Hard to prove to a technical buyer | A frozen eval harness reports accuracy, stability, calibration and the automation-vs-error trade-off |

It is meant for **solution engineers, architects and technical buyers** evaluating decision models in an operations workflow. It also serves as a **reusable pattern** for any high-volume "decide, explain, verify" desk. The SPEC describes two sibling use cases, a media standards desk and a telco care router.

## How it works

```mermaid
flowchart LR
    NWS["NWS alerts<br/>(live or replay)"] --> M["Match sites<br/>polygon / county"]
    M --> D["Decision 1.1<br/>site_impact<br/>1 call per alert × site"]
    D --> G{"Threshold gate"}
    G -- confident --> AUTO["AUTO"]
    G -- dispatch / unsure --> REV["REVIEW queue<br/>(human)"]
    D -- "high impact only" --> L["GPT-6.2 Sol<br/>3 texts, JSON schema"]
    L --> V["Decision 1.1<br/>briefing_grounded"]
    V -- grounded --> PUB["PUBLISHED"]
    V -- "not grounded<br/>(after 1 retry)" --> FLAG["FLAGGED"]
    REV -- overrides --> EV["eval cases"]
```

The full architecture is in **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**: Azure topology, component map, sequence diagrams for ingest, briefings and deployment, the data model, identities, and design trade-offs. The behavior contract is **[docs/SPEC.md](docs/SPEC.md)**, which is the source of truth.

## Contents

- [Results at a glance](#results-at-a-glance)
- [Prerequisites](#prerequisites)
- [Quickstart (local)](#quickstart-local)
- [Configuration](#configuration)
- [Quality gates](#quality-gates)
- [Demo data and replay](#demo-data-and-replay)
- [Decisions and review queue](#decisions-and-review-queue)
- [Briefings: generate, then verify](#briefings-generate-then-verify)
- [Operator console](#operator-console)
- [Provision and deploy (Azure)](#provision-and-deploy-azure)
- [Evaluation](#evaluation-spec-211)
- [Demo script](#demo-script-five-minutes-spec-213)
- [Security](#security)
- [Repository layout](#repository-layout)
- [Project status and limitations](#project-status-and-limitations)

## Results at a glance

These come from the live eval on 2026-12-08: 80 labeled alert × site cases, each run twice. [Details](#eval-results-2026-12-08-audited-labels-same-80-cases).

| | Decision 1.1, `site_impact` v2 | GPT-6.2 Sol, JSON-only baseline |
|---|---|---|
| Accuracy | 91.2% | 98.8% |
| Same answer on rerun | 100% | not measured (single run) |
| Decisions run automatically at threshold 0.85 | 57.5%, with **0 errors** | n/a (no calibrated probabilities to gate on) |
| Latency p50 / p95 | 233 / 797 ms | 1,653 / 4,135 ms |
| Output tokens per call | ~4 | ~42 |
| Clean briefings passing the grounding check | 0.95–0.99 grounded | n/a |
| Injected "winds of 120 mph" claim | caught, grounded ≈ 0.002 | n/a |

## Prerequisites

- Python 3.12
- [Microsoft ODBC Driver 18 for SQL Server](https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server)
- Azure CLI (`az login`). Auth is Microsoft Entra ID via `DefaultAzureCredential`, with no keys.
- Azure Developer CLI (`azd`) for deployment. Images build in ACR, so local Docker is optional.
- Optional for SQL tests: SQL Server LocalDB (Windows) or any SQL Server reachable via `STORMDESK_TEST_SQL`.

## Quickstart (local)

```powershell
# 1. Create a virtual environment and install the app + dev tools (versions are pinned in pyproject.toml)
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1          # bash: source .venv/bin/activate
python -m pip install -e ".[dev]"

# 2. Configure (fill in values; never put secrets in this file — none are needed)
Copy-Item .env.example .env           # bash: cp .env.example .env
az login

# 3. Run the API
uvicorn stormdesk.web.app:app --reload --port 8000

# 4. Check it
curl http://localhost:8000/healthz    # {"status":"ok","version":"0.1.0"}
```

To call the real models locally, deploy once (see [Provision and deploy](#provision-and-deploy-azure)) and run `azd env get-values > .env`. Azure SQL is private, so local database work uses LocalDB or another SQL Server.

## Configuration

Settings come from environment variables or `.env` (see [config.py](src/stormdesk/config.py) and [.env.example](.env.example)). In Azure, Bicep sets them on the containers. None of them is a secret.

| Variable | Default | Purpose |
|---|---|---|
| `FOUNDRY_ENDPOINT` | — | `https://<resource>.services.ai.azure.com`; Decision 1.1 calls `{this}/providers/microsoft/v1/systemone` |
| `DECISION_DEPLOYMENT` | `decision-11` | Decision 1.1 deployment name (sent as `model`) |
| `LLM_BASE_URL` | — | OpenAI-compatible v1 endpoint `https://<resource>.openai.azure.com/openai/v1/`; briefings are off when unset |
| `LLM_DEPLOYMENT` | `gpt-62-sol` | GPT-6.2 Sol deployment name |
| `LLM_TOKEN_SCOPE` | `https://ai.azure.com/.default` | Entra scope for the LLM endpoint |
| `SQL_SERVER` / `SQL_DATABASE` | — / `stormdesk` | Azure SQL FQDN and database (Entra token auth) |
| `NWS_USER_AGENT` | — | Required by NWS: `(app-name, contact-email)` |
| `NWS_AREAS` | `OH,IN,KY,WV,PA` | States polled by the ingest job |
| `BRIEFING_IMPACT_THRESHOLD` | `1.5` | Cost guard: GPT-6.2 Sol runs only when some site's impact score reaches this |
| `AUTO_THRESHOLD` / `GROUNDED_THRESHOLD` | `0.85` / `0.80` | Reference values for the eval report and tests. **At runtime the active policy row's `auto_threshold` governs** (seeded at these values, changed with the admin slider) |
| `CREWS_AVAILABLE_IN_REGION` | `2` | Fictional ops context sent in the `site_impact` state |
| `REPLAY_SPEED`, `REPLAY_FILE` | `10`, `replay/synthetic_derecho_ohio_valley.json` | Replay pacing and file |
| `DECISION_PRICE_PER_1M_INPUT`, `LLM_PRICE_PER_1M_INPUT`, `LLM_PRICE_PER_1M_OUTPUT` | unset | Prices for the economics panel and eval cost estimates |
| `EVAL_REVIEWS_FILE` | `eval/cases/from_reviews.jsonl` | Where console overrides are appended as eval cases |
| `STORMDESK_TEST_SQL`, `STORMDESK_LIVE_TESTS` | LocalDB, unset | Test settings: SQL server for `sql` tests; `1` enables `live` tests |

## Quality gates

```powershell
ruff check .
ruff format --check .
mypy                                  # strict: src/, infra/hooks/, scripts/, eval/
pytest                                # SQL tests use LocalDB if present, else skip
$env:STORMDESK_LIVE_TESTS = "1"; pytest -m live -s   # opt-in: real models, costs tokens
```

Tests marked `sql` build a throwaway database through the real bootstrap path (migrations, `policies.sql`, sites CSV) and exercise SQL Server spatial matching, including inside-out NWS polygons and policy-version rollout. They use `(localdb)\MSSQLLocalDB` by default. To use another server, set `STORMDESK_TEST_SQL` to an ODBC connection string without `Database=`. If no server is reachable, they skip.

## Demo data and replay

```powershell
python scripts/generate_demo_data.py           # regenerate sites CSV + synthetic derecho (deterministic)
python -m stormdesk.jobs.replay --dry-run      # replay at REPLAY_SPEED, matching against the CSV (no SQL)
python -m stormdesk.jobs.replay                # SQL: upsert, match, decide every alert x site pair
python -m stormdesk.jobs.replay --no-decisions # SQL: upsert + match only
python -m stormdesk.jobs.ingest                # one live NWS ingest run (what the */2 min job runs)
```

- **Sites:** [db/seed/sites_contoso.csv](db/seed/sites_contoso.csv) holds 500 fictional sites across OH, IN, KY, WV and PA, including 20 TV transmitters and 6 data centres. Each point lies inside its county (Census boundaries), and `county_fips` is the 6-digit NWS SAME code.
- **Synthetic outbreak:** [replay/synthetic_derecho_ohio_valley.json](replay/synthetic_derecho_ohio_valley.json) has 60 synthetic alerts in NWS GeoJSON shape over 4 hours: 34 severe thunderstorm, 8 tornado, 8 flash flood and 10 zone-only high wind warnings.
- **Replay timing:** replay re-bases each alert to the time it is published. Durations keep their real length, and alert ids get a per-run suffix (use `--keep-ids` for idempotent re-runs).

## Decisions and review queue

Each alert × site pair gets one `site_impact` Decision 1.1 call. The [threshold table](docs/ARCHITECTURE.md#6-the-auto--review-gate) sets it to AUTO or REVIEW using the **active policy row's** `auto_threshold`. `dispatch_crew` and `cannot_tell` are never AUTO, and neither is any answer whose `info_sufficient` probability is below 0.6.
- **Storage:** each decision is stored in `dbo.decisions` with its request and response JSON, latency and tokens.
- **Re-runs are cheap:** pairs that already have a decision are skipped.
- **Threshold-only changes:** a policy version that only changes the threshold applies to new decisions without re-calling the model.

| Route | Effect |
|---|---|
| `GET /api/decisions?status=REVIEW&limit=100` | Newest decisions, joined with site and alert |
| `POST /api/decisions/{id}/approve` | REVIEW → APPROVED |
| `POST /api/decisions/{id}/override` `{"action": "...", "note": "..."}` | AUTO/REVIEW → OVERRIDDEN; appends an eval case to `eval/cases/from_reviews.jsonl` |

The active `site_impact` policy is **v2** ([policies.sql](db/seed/policies.sql)). It has the same four questions as v1, with explicit `info_sufficient` criteria and operational action criteria. Without those, v1 automated nothing; see [SPEC §2.7](docs/SPEC.md).

## Briefings: generate, then verify

When an alert gets new decisions and at least one site has `impact_score ≥ BRIEFING_IMPACT_THRESHOLD` (1.5), GPT-6.2 Sol writes `noc_briefing`, `customer_notice` and `onair_crawl` in a single call. That call uses the Responses API with strict JSON-schema output, and the system prompt is in [briefing_system.md](src/stormdesk/prompts/briefing_system.md). Each text is then checked:

- **Decision 1.1 check:** the `briefing_grounded` policy must score `grounded ≥ 0.80`.
- **Format check:** the prompt's word and character limits, and no site codes in public text.

Failed texts are regenerated once, with feedback naming the failed check and its probability. Anything still failing is FLAGGED for review. Alerts below the threshold are recorded as "LLM calls avoided" in `dbo.briefing_triggers`, and `dbo.v_economics` counts each LLM call once.

The prompt tells the model to *leave out* missing details rather than write "not yet reported". The verifier correctly treats statements like that as unsupported claims.

## Operator console

`uvicorn stormdesk.web.app:app` serves the console. It is HTMX + Jinja with no build step; Leaflet 1.9.4 and htmx 2.0.11 are vendored under `src/stormdesk/web/static/`.

| Where | What (SPEC §2.2 / §2.13) |
|---|---|
| `/` map | Sites colored by their latest action on unexpired alerts; warning polygons drawn on top. Basemap: OpenStreetMap tiles, darkened in CSS. |
| Decision feed | Every decision with action, impact, top probability and AUTO/NEEDS REVIEW; refreshes every 3 s |
| Review queue | Approve, or override with a note; overrides become eval cases |
| Briefings | NOC / customer / on-air texts with grounding badges. Rejected first attempts can be expanded; "Generate briefing" runs on request, and "Test: inject an ungrounded claim" shows the check catching it. |
| Photo check | Upload a JPEG/PNG; one multimodal call returns damage, flooding, downed-line, severity and usable |
| Economics | Decision vs LLM calls, LLM calls avoided, p50/p95, tokens, and estimated cost from the configured prices |
| `/admin` | `auto_threshold` slider with a live preview of the automation rate (saving writes a new `site_impact` version) and replay start/stop |

In Azure, the console sits behind Entra sign-in (see below), which also fills in the reviewer name. Replays run inside the web process, so the `api` app is limited to one replica.

## Provision and deploy (Azure)

`azd up` does four things in order:
1. provisions [infra/](infra/);
2. builds the image in ACR (no local Docker needed);
3. deploys `api` and `ingest-job`;
4. runs the postdeploy database bootstrap.

```powershell
azd auth login
azd env new stormdesk-demo                       # resource group: rg-stormdesk-demo
azd env set AZURE_LOCATION eastus                # must offer both Decision-1.1 and gpt-6.2-sol (eastus2 does not)
azd env set NWS_USER_AGENT "(stormdesk-demo, you@example.com)"
azd up                                           # or: azd provision, then azd deploy
```

What gets created is diagrammed in [ARCHITECTURE.md §3](docs/ARCHITECTURE.md#3-azure-deployment):
- **Compute:** a Container Apps environment (VNet-injected) running `api`, `ingest-job` (cron every 2 minutes) and `db-init` (manual).
- **Data:** Azure SQL serverless (private endpoint only, Entra-only auth).
- **Models:** a Foundry account with `decision-11` and `gpt-62-sol`.
- **Supporting:** ACR, Log Analytics + App Insights, and two user-assigned identities.
- **Sign-in:** an Entra app registration for the console.

- **Private SQL:** the MCAPSGov policy *SFI-NS2.2.1 Secure PaaS Resources – SQL DB servers* forces SQL `publicNetworkAccess` to Disabled. The Bicep therefore adds:
  - a VNet;
  - a SQL private endpoint with the `privatelink.database.windows.net` DNS zone;
  - a Container Apps environment (workload profiles, Consumption) on a delegated /27 subnet.

  The `api` keeps public ingress, and outbound traffic to NWS and Foundry uses the environment's managed egress IP. Your laptop cannot reach SQL; local development uses LocalDB.
- **Auth:** Microsoft Entra ID only. SQL has no logins or passwords, and the Foundry account has local (key) auth disabled.
  - `id-stormdesk` (the app) gets Cognitive Services User on Foundry, AcrPull on ACR and Monitoring Metrics Publisher on App Insights.
  - `id-stormdesk-sqladmin` is the SQL Entra admin and has no Azure RBAC.
  - You (the deployer) get Cognitive Services User for the smoke test and eval.
- **Console sign-in** ([auth.bicep](infra/modules/auth.bicep)): Container Apps built-in auth protects every page and API of `api` except `/healthz`.
  - The Microsoft Graph Bicep extension creates the app registration `StormDesk console (<env>)`. Sign-in uses an ID token only, so no client secret exists.
  - Only listed Entra users get in. You are listed by default; add others with `azd env set CONSOLE_USER_OBJECT_IDS "<oid>,<oid>"` then `azd provision`.
  - The signed-in name fills `reviewed_by` on approvals and overrides.
  - Set `enableConsoleAuth=false` in [main.bicep](infra/main.bicep) only for a throwaway environment.
- **Database bootstrap** ([infra/hooks/](infra/hooks/)): the `postdeploy` hook ([db_init.py](infra/hooks/db_init.py)) points the manual `db-init` Container Apps Job at the freshly deployed image, starts it, and waits for the result. If the job fails, `azd deploy` fails with log pointers.
  - The job runs [db_bootstrap.py](infra/hooks/db_bootstrap.py) inside the VNet as `id-stormdesk-sqladmin`. It creates the `id-stormdesk` contained user (`db_datareader`, `db_datawriter`, `EXECUTE`), then applies `db/migrations/*.sql` and `db/seed/*` in name order, recording each file in `dbo.schema_history`.
  - Applied migrations are immutable: add a new file instead of editing one. Seeds must be idempotent and re-run when they change.
- **Capacity:** `DECISION_CAPACITY` and `LLM_CAPACITY` set the GlobalStandard capacity (defaults 100 and 50; the reference environment runs **300 and 100**). This is a rate limit, not a fixed cost, because GlobalStandard bills per token. At 100, a full eval (160 Decision calls in two bursts) hit 429s; at 300 it runs at concurrency 8 with none. The clients still retry 429s with backoff and honor `Retry-After`.
- **Policy rollout:** a new `site_impact` version seeded in [policies.sql](db/seed/policies.sql) becomes active on the next `azd deploy`, through `db-init`, when it is the highest version of that policy. Admin-slider versions survive re-seeding.
- **Local dev against Azure:** `azd env get-values > .env` gives the app every endpoint it needs except SQL. Outputs contain names, endpoints and IDs only, never secrets.

**Smoke test.** After deploying, run the Decision smoke test. It sends one `choice`, one `score` and one `noul` question and prints the raw response:

```powershell
azd env get-values > .env; Get-Content .env | ForEach-Object { if ($_ -match '^(\w+)="?(.*?)"?$') { Set-Item "env:$($Matches[1])" $Matches[2] } }
python -m stormdesk.clients.decision --smoke
```

The response field names were confirmed live on 2026-12-08:
- choice: `probabilities` per option, plus `confidence`;
- score: `score`, `probabilities` keyed by level index, plus `legend` and `confidence`;
- usage: `usage.input_tokens` / `output_tokens`.

The parser accepts only those names and fails loudly if they change.

**Teardown.** `azd down --purge` removes the resource group. The console's Entra app registration lives in the tenant, not the resource group, so delete `StormDesk console (<env>)` separately.

## Evaluation (SPEC §2.11)

```powershell
azd env get-values > .env                        # FOUNDRY_ENDPOINT, LLM_BASE_URL, ...
python eval/run_eval.py --concurrency 8          # newest seeded site_impact version, 80 cases x 2 runs
python eval/run_eval.py --policy-version 1       # compare an older policy version on the same cases
python eval/run_eval.py --baseline               # + GPT-6.2 Sol JSON-schema baseline (80 LLM calls)
python eval/run_eval.py --include-reviews        # + console overrides in eval/cases/from_reviews.jsonl
```

- **Cases:** [stormdesk_labeled.jsonl](eval/cases/stormdesk_labeled.jsonl) holds 80 alert × site cases in the exact §2.7 `site_impact` state shape, built by [build_cases.py](eval/build_cases.py) (deterministic). The split is no_action 16, monitor 18, prestage_generator 18, dispatch_crew 18 and cannot_tell 10. Each case has a one-line `rationale`.
- **Labeling rubric:** the builder's docstring holds a rubric derived from the policy criteria. Critical means criticality 4, and only `generator_fixed` counts as long-duration backup. Labels apply the rubric to the state alone. The 2026-12-08 audit fixed states production never sends (sites outside the warning they were matched to) and labels that overlapped two criteria. A model disagreeing with a label is never, on its own, a reason to change it.
- **Report contents:**
  - accuracy, macro-F1, per-class scores and the confusion matrix;
  - run-1 vs run-2 stability;
  - a calibration table by top-probability decile, with ECE;
  - the automation-vs-error table at 0.70/0.80/0.85/0.90/0.95, gated by the app's own `apply_threshold_policy`;
  - p50/p95 latency, tokens, and cost when `DECISION_PRICE_PER_1M_INPUT` / `LLM_PRICE_PER_1M_*` are set;
  - misclassified cases with their label notes, and failed calls grouped by error.
- **Raw output:** every call's raw response goes to `<UTC>.predictions.jsonl` (kept local, not committed).
- **Baseline rule exception:** the `--baseline` mode is the one GPT call outside `services/briefings.py`. §2.11 requires it, it is opt-in offline tooling, and it still uses a strict JSON schema.

### Eval results (2026-12-08, audited labels, same 80 cases)

| | `site_impact` v1 | `site_impact` v2 (active) | GPT-6.2 Sol baseline (v2 questions) |
|---|---|---|---|
| Accuracy / macro-F1 | 76.2% / 0.734 | **91.2% / 0.904** | 98.8% / 0.989 |
| Stability (run 1 = run 2) | 100% | 100% | single run |
| AUTO at 0.85 / AUTO errors | 0% / 0 | **57.5% / 0** | n/a (self-reported probabilities) |
| ECE (calibration) | 0.110 | 0.067 | n/a |
| Latency p50 / p95 | 234 / 880 ms | 233 / 797 ms | 1,653 / 4,135 ms |
| Tokens per call (in / out) | ~540 / 4 | ~770 / 4 | ~740 / 42 |

Reports: [v1](eval/reports/20261209T001558Z.md) and [v2 + baseline](eval/reports/20261209T001632Z.md).
- **Why v1 automated nothing:** `info_sufficient` had no criteria, so it scored at most 0.63 and failed the `≥ 0.6` gate. v2 gives it criteria; see SPEC §2.7.
- **v2's 7 misses:** 3 of the 10 `cannot_tell` cases were called no_action or monitor, but the `info_sufficient` gate kept all of them in REVIEW. The other misses are 2 monitor → prestage, 1 heat advisory → monitor, and 1 flood emergency → monitor.
- **About the GPT baseline:** it is more accurate on this small set. Decision 1.1 brings 7× lower latency, identical answers on reruns, real per-option probabilities for the AUTO gate, and about 10× fewer output tokens.
- **Caveat on v2:** its criteria and the label rubric come from the same operator intent. That is the intended loop: the policy states the business rule and the eval checks the model applies it. Still, 80 cases can be overfit. Grow the set from console overrides (`--include-reviews`) before quoting numbers externally.

## Demo script (five minutes, SPEC §2.13)

Before the demo:
- Deploy (or use your existing environment) and sign in to the console once.
- Open `/admin` and check the replay controls.
- Have a field photo ready (JPEG/PNG).
- Optionally run `python eval/run_eval.py --concurrency 8` to bring fresh numbers.

| Time | Do | Say |
|---|---|---|
| 0:00 | Open `/` (map, empty feed) | Hundreds of alerts per hour; an LLM per alert is slow and expensive, and its output can't drive automation reliably. |
| 0:45 | `/admin` → start replay at 10× (synthetic derecho), back to `/` | The map lights up and the feed scrolls every 3 s. Point at per-decision latency (~230 ms p50 vs ~1.7 s for GPT in the eval) and the AUTO / NEEDS REVIEW split (about 57% AUTO at 0.85 in the eval). |
| 1:45 | Review queue → open a `dispatch_crew` item | A crew roll always needs a human. Show the per-option probabilities, then **Approve**: your signed-in name is recorded. Override another one with a note: it becomes an eval case. |
| 2:30 | `/admin` → slide `auto_threshold` 0.85 → 0.95, watch the live preview, save | Fewer decisions run automatically: 57.5% → 53.8% in the eval, where automated decisions had zero errors at every threshold. "You set the risk appetite, not the model." Saving writes a new policy version. |
| 3:15 | Briefings tab → open a briefing; then **Test: inject an ungrounded claim** | GPT-6.2 Sol wrote three texts in one call; Decision 1.1 scored each for grounding (clean texts ≈ 0.95–0.99). The injected "winds of 120 mph" scores ≈ 0.002 and is caught, then regenerated or FLAGGED. |
| 4:00 | Photo check → upload the photo | Damage / flooding / downed-line / severity / usable: five answers, one call. |
| 4:30 | Economics panel | Decision calls vs LLM calls, LLM calls avoided, p50/p95, tokens and cost. Close: "Decision model for the hundreds of choices, LLM for the handful of words that matter." |

Evidence to have on a second tab: the latest `eval/reports/*.md` (stability, calibration and the threshold table are the slides technical buyers remember).

## Security

- **No secrets exist to leak.** Every Azure call uses Microsoft Entra ID through `DefaultAzureCredential`, with a managed identity in Azure and `az login` locally:
  - Foundry has local (key) auth disabled.
  - SQL is Entra-only, with no logins or passwords.
  - The console's app registration has no client secret.
  - ACR is pulled with a managed identity.
- **Never committed:** `.env` and `.azure/` (azd state, subscription details) are git-ignored. `.env.example` holds placeholders only. Bicep outputs are names, endpoints and IDs, never secrets; a linter rule enforces this.
- **Least privilege:** the app identity has only data-plane roles. The SQL admin identity is attached only to the bootstrap job. The console only admits listed users.
- **Network:** SQL has no public endpoint. The console is public over HTTPS but requires Entra sign-in; `/healthz` is the only anonymous path.
- **Untrusted model output:** Decision answers are validated against the options that were sent, LLM output is schema-constrained, and generated text is verified before it is published.
- **Untrusted input:** SQL is parameterized only. Uploaded photos are type- and size-checked, and their bytes are redacted from stored requests.

If you find a security issue, please open a private security advisory on this repository rather than a public issue.

## Repository layout

| Path | Purpose |
|---|---|
| `src/stormdesk/` | App package: `clients/` (Decision, LLM, NWS, Speech stub), `services/`, `jobs/`, `web/`, `prompts/` |
| `src/tests/` | pytest + respx unit tests, `sql` integration tests (LocalDB), opt-in `live` tests |
| `db/` | SQL migrations and seed data (sites CSV, versioned decision policies) |
| `infra/`, `azure.yaml` | Bicep + azd: identities, network, monitoring, ACR, SQL, Foundry, Container Apps, console auth; `infra/hooks/` DB bootstrap |
| `eval/` | Labeled cases, case builder, evaluation harness; reports in `eval/reports/` |
| `replay/` | Synthetic derecho for replay mode (live capture is a stub) |
| `scripts/` | Deterministic demo-data generator (sites + synthetic alerts) |
| `docs/` | [SPEC.md](docs/SPEC.md) (source of truth) and [ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| `.github/` | Copilot instructions and the phase-by-phase build prompts used to create this repo |

## Project status and limitations

Built in eight phases from [docs/SPEC.md §8](docs/SPEC.md), using the prompts in [.github/prompts/](.github/prompts/). **All eight phases are complete:**
- the scaffold, infrastructure and Decision client;
- data, matching and replay;
- the decision pipeline and LLM briefings;
- the operator console;
- the eval harness and deployment.

Post-eval fixes are also in: `site_impact` v2, the label audit, the grounding prompt, capacity and console sign-in. A reference environment runs in East US. `ingest-job` polls live NWS alerts every 2 minutes, and `db-init` bootstraps the private database on every deploy.

Known limitations, also listed in [ARCHITECTURE.md §16](docs/ARCHITECTURE.md#16-known-limitations):
- **No telemetry export yet:** OpenTelemetry spans are created for every model call, but no exporter is configured, so nothing reaches Application Insights yet.
- **Ephemeral review cases in Azure:** overrides go to `eval/cases/from_reviews.jsonl` on the container's disk.
- **Stubs:** MAI-Transcribe-2 voice notes (`clients/speech.py`) and `replay/capture_live_alerts.py` are not implemented.
- **Not built:** the SPEC's use cases 2 and 3.
- **Small eval set:** 80 cases; treat its numbers as indicative.
