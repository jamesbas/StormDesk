# StormDesk architecture

This document explains how StormDesk is built and why. The behavior contract lives in [SPEC.md](SPEC.md); this is the map of how the code and the Azure resources fulfil it. All diagrams are Mermaid and render on GitHub.

- [1. Design principles](#1-design-principles)
- [2. System context](#2-system-context)
- [3. Azure deployment](#3-azure-deployment)
- [4. Code structure](#4-code-structure)
- [5. Alert ingest and decision flow](#5-alert-ingest-and-decision-flow)
- [6. The AUTO / REVIEW gate](#6-the-auto--review-gate)
- [7. Briefings: generate, verify, regenerate](#7-briefings-generate-verify-regenerate)
- [8. Photo check](#8-photo-check)
- [9. Human review and the eval feedback loop](#9-human-review-and-the-eval-feedback-loop)
- [10. Policy versioning](#10-policy-versioning)
- [11. Data model](#11-data-model)
- [12. Deployment and database bootstrap](#12-deployment-and-database-bootstrap)
- [13. Identity and access](#13-identity-and-access)
- [14. Evaluation harness](#14-evaluation-harness)
- [15. Design decisions and trade-offs](#15-design-decisions-and-trade-offs)
- [16. Known limitations](#16-known-limitations)

## 1. Design principles

| Principle | How it shows up |
|---|---|
| **Decide, explain, verify** | Microsoft Decision 1.1 makes the many small structured decisions (one per alert × site). GPT-6.2 Sol writes the few texts humans read. Decision 1.1 then checks those texts for grounding. |
| **Automation is gated, not trusted** | Every decision returns per-option probabilities. A deterministic threshold table decides AUTO or REVIEW. `dispatch_crew` and `cannot_tell` are never automatic. |
| **Policies are data** | Question text and thresholds live in `dbo.decision_policies` (seeded from `db/seed/policies.sql`), versioned and immutable. Changing the policy never needs a redeploy of code. |
| **Validate what comes back** | The Decision client rejects any option it did not send, any probability outside [0, 1], and any unexpected answer type. The LLM always answers through a strict JSON schema. |
| **No secrets anywhere** | Microsoft Entra ID for every hop (Foundry, SQL, ACR, the console). No API keys, SQL passwords or client secrets exist in code, config or Bicep outputs. |
| **Measured, not asserted** | Every model call records latency and tokens. An eval harness reports accuracy, stability, calibration and the automation-vs-error trade-off. |

## 2. System context

```mermaid
flowchart LR
    NWS["National Weather Service<br/>api.weather.gov alerts (GeoJSON)"]
    Operator["NOC operator / presenter<br/>(browser)"]
    Entra["Microsoft Entra ID"]

    subgraph StormDesk["StormDesk (Azure)"]
        Ingest["ingest-job<br/>every 2 min"]
        Console["api: FastAPI + HTMX console"]
        DB[("Azure SQL<br/>stormdesk")]
        Foundry["Microsoft Foundry<br/>decision-11 · gpt-62-sol"]
    end

    NWS -- "active alerts OH, IN, KY, WV, PA" --> Ingest
    Ingest -- "site_impact decisions" --> Foundry
    Ingest -- "alerts, decisions, briefings" --> DB
    Console -- "reads, reviews, replay, photo check" --> DB
    Console -- "briefings, photo check, replay decisions" --> Foundry
    Operator -- "HTTPS, signed in" --> Console
    Operator -. "sign-in" .-> Entra
    Console -. "token validation (built-in auth)" .-> Entra
```

Two ways alerts enter: the **live** path (the scheduled `ingest-job` polling NWS) and the **replay** path (the admin page replays `replay/synthetic_derecho_ohio_valley.json` inside the web process, re-timed to "now"). Both go through the same pipeline.

## 3. Azure deployment

```mermaid
flowchart TB
    User(["Operator browser"])
    subgraph RG["Resource group rg-ENV"]
        subgraph VNET["VNet 10.40.0.0/16"]
            subgraph ACASUB["snet-aca /27 (delegated to Microsoft.App/environments)"]
                subgraph CAE["Container Apps environment (workload profiles, external)"]
                    API["api<br/>FastAPI :8000<br/>Entra built-in auth"]
                    INGEST["ingest-job<br/>cron */2 * * * *"]
                    DBINIT["db-init<br/>manual job"]
                end
            end
            subgraph PESUB["snet-pe /28"]
                PE["Private endpoint<br/>sqlServer"]
            end
        end
        DNS["Private DNS zone<br/>privatelink.database.windows.net"]
        SQL[("Azure SQL serverless GP<br/>public access DISABLED<br/>Entra-only auth")]
        AIS["Foundry (AIServices) + project<br/>local auth disabled"]
        D11["deployment decision-11<br/>Microsoft-Decision-1.1 · GlobalStandard 300"]
        G62["deployment gpt-62-sol<br/>gpt-6.2-sol · GlobalStandard 100"]
        ACR["Container Registry (Basic)"]
        LAW["Log Analytics"]
        APPI["Application Insights"]
        MI["id-stormdesk<br/>(app identity)"]
        MIADM["id-stormdesk-sqladmin<br/>(SQL Entra admin)"]
    end
    APPREG["Entra app registration<br/>StormDesk console"]
    NWS["api.weather.gov"]

    User -- HTTPS --> API
    API -. "sign-in" .-> APPREG
    API & INGEST & DBINIT -- "TDS 1433 via private IP" --> PE --> SQL
    DNS -. "resolves sql FQDN to private IP" .- VNET
    API & INGEST -- "Entra token" --> AIS
    AIS --- D11 & G62
    INGEST -- "egress" --> NWS
    ACR -- "AcrPull" --> CAE
    CAE -- "logs" --> LAW
    APPI --- LAW
    MI -. "attached to api, ingest-job, db-init" .- CAE
    MIADM -. "attached to db-init only" .- DBINIT
```

**Why the VNet:** the subscription inherits a management-group policy (*SFI-NS2.2.1 Secure PaaS Resources – SQL DB servers*, Modify effect) that forces SQL public network access off. So SQL is reachable only through a private endpoint. The Container Apps environment is injected into the same VNet, and the database bootstrap runs *inside* Azure as a job, because a laptop can't reach the server. The `api` keeps public ingress, protected by Entra sign-in.

## 4. Code structure

```mermaid
flowchart LR
    subgraph web["stormdesk.web"]
        app["app.py<br/>FastAPI, /healthz"]
        routes["routes.py<br/>console pages, HTMX partials, admin"]
        apiroutes["api.py<br/>/api/decisions, approve, override"]
        services["services.py<br/>AppServices, ReplayController"]
        queries["queries.py<br/>read models for the UI"]
    end
    subgraph jobs["stormdesk.jobs"]
        ingest["ingest.py<br/>Container Apps Job entrypoint"]
        replay["replay.py<br/>REPLAY_SPEED replays"]
    end
    subgraph svc["stormdesk.services"]
        alerts["alerts.py<br/>upsert alerts"]
        matching["matching.py<br/>polygon / SAME-code match"]
        decisions["decisions.py<br/>state builder, gate, pipeline, policy versions"]
        briefings["briefings.py<br/>cost guard, generate, verify"]
        reviews["reviews.py<br/>approve / override → eval case"]
        photos["photos.py<br/>photo_check"]
        economics["economics.py"]
    end
    subgraph clients["stormdesk.clients"]
        decision["decision.py<br/>Decision 1.1 client"]
        llm["llm.py<br/>GPT-6.2 Sol (Responses API)"]
        nws["nws.py<br/>NWS GeoJSON → Alert"]
    end
    db["db.py<br/>pyodbc + Entra token"]
    policies[("db/seed/policies.sql<br/>question text")]

    ingest --> nws & decisions & briefings
    replay --> alerts & decisions & briefings
    routes --> queries & reviews & photos & briefings & services & economics & decisions
    apiroutes --> reviews
    services --> replay
    decisions --> matching & alerts & decision
    briefings --> llm & decision
    photos --> decision
    decisions & briefings & reviews & queries & photos --> db
    policies -. "seeded into dbo.decision_policies" .-> db
```

Hard boundaries:
- **The LLM client is used only by `services/briefings.py`.** The one exception is the opt-in `eval/run_eval.py --baseline`.
- **Question text exists only in `db/seed/policies.sql`.** Code reads it from the active policy row.
- **SQL is always parameterized.** The connection uses an Entra access token (`attrs_before={1256: token}`), never a password.

## 5. Alert ingest and decision flow

```mermaid
sequenceDiagram
    autonumber
    participant Job as ingest-job (every 2 min)
    participant NWS as api.weather.gov
    participant SQL as Azure SQL
    participant Pipe as SiteImpactPipeline
    participant Dec as Decision 1.1 (decision-11)
    participant Brief as BriefingService

    Job->>NWS: GET /alerts/active?area=OH,IN,KY,WV,PA (User-Agent with contact)
    NWS-->>Job: GeoJSON features
    loop each alert
        Job->>Pipe: ingest(alert)
        Pipe->>SQL: upsert dbo.alerts (by NWS id, polygon reoriented if inside-out)
        Pipe->>SQL: match sites (polygon STIntersects, else county SAME codes)
        Pipe->>SQL: active site_impact policy + sites already decided
        par one call per undecided site (semaphore-bounded)
            Pipe->>Dec: POST /providers/microsoft/v1/systemone {model, state, questions}
            Dec-->>Pipe: answers: action (choice), impact (score), power_loss, info_sufficient (noul)
        end
        Pipe->>Pipe: validate options, apply AUTO/REVIEW gate
        Pipe->>SQL: insert dbo.decisions (request + response JSON, latency, tokens)
        Job->>Brief: brief_after_decisions(outcome)
        Brief->>SQL: cost guard: max impact ≥ 1.5? record trigger
    end
    Job-->>Job: exit 1 if any decision failed (job shows Failed)
```

The **state** sent to Decision 1.1 contains attributes only, never site names or codes:
- `alert`: event, severity, certainty, urgency, headline, description, instruction, `expires_in_minutes`.
- `site`: site_type, backup_power, flood_zone, tower_height_ft, criticality, customers_served, `inside_warning_polygon`.
- `ops_context`: crews available, local time in the site's time zone, daylight.

Decisions are idempotent per (alert, site, policy version). Re-running ingest costs nothing for pairs already decided.

## 6. The AUTO / REVIEW gate

```mermaid
flowchart TD
    A["Decision 1.1 answers"] --> B{"action == cannot_tell?"}
    B -- yes --> R1["REVIEW<br/>cannot_tell"]
    B -- no --> C{"info_sufficient below 0.6?"}
    C -- yes --> R2["REVIEW<br/>info_insufficient"]
    C -- no --> D{"action == dispatch_crew?"}
    D -- yes --> R3["REVIEW<br/>a human approves crew rolls"]
    D -- no --> E{"P(selected action) ≥ auto_threshold?<br/>(from the active policy row)"}
    E -- yes --> AUTO["AUTO"]
    E -- no --> R4["REVIEW<br/>below threshold"]
```

`apply_threshold_policy` in `services/decisions.py` is the single implementation of this gate. The pipeline, the admin page's what-if preview and the eval harness's trade-off table all call it.

## 7. Briefings: generate, verify, regenerate

```mermaid
sequenceDiagram
    autonumber
    participant Svc as BriefingService
    participant SQL as Azure SQL
    participant LLM as GPT-6.2 Sol (gpt-62-sol)
    participant Dec as Decision 1.1 (briefing_grounded)

    Svc->>SQL: alert facts + affected sites (decided actions, impact)
    alt max impact < 1.5 and not manual
        Svc->>SQL: briefing_triggers: below_threshold ("LLM call avoided")
    else triggered
        Svc->>LLM: Responses API, strict JSON schema {noc_briefing, customer_notice, onair_crawl}
        LLM-->>Svc: three texts (latency, tokens recorded)
        par verify each text
            Svc->>Dec: state {source_alert, site_summary, generated_briefing}
            Dec-->>Svc: grounded, tone_ok (noul), actionable (score)
        end
        alt any text grounded < 0.80 or fails format checks
            Svc->>LLM: regenerate once with feedback (which check, which probability)
            Svc->>Dec: verify again
            Note over Svc: still failing → FLAGGED for review
        end
        Svc->>SQL: dbo.briefings (PUBLISHED / FLAGGED) + verification rows in dbo.decisions
    end
```

Decision 1.1 returns no rationale. So the regeneration feedback names the failed check and its probability; it never claims to know *why* the check failed. The system prompt is in `src/stormdesk/prompts/briefing_system.md`. It forbids writing "unknown" or "not reported" for missing facts, because the verifier rightly scores those as unsupported claims.

## 8. Photo check

```mermaid
flowchart LR
    U["Operator uploads JPEG/PNG"] --> V["validate type and size<br/>image_asset(name, bytes, fmt)"]
    V --> D["Decision 1.1 photo_check<br/>one call, image in assets,<br/>referenced as image:photo"]
    D --> A["damage · flooding · downed_line (noul)<br/>severity (score) · usable (choice)"]
    A --> S[("dbo.photo_checks<br/>request with image redacted")]
```

At most 8 images per call. The stored request has image bytes redacted.

## 9. Human review and the eval feedback loop

```mermaid
flowchart LR
    Q["Review queue<br/>status = REVIEW"] -->|Approve| AP["APPROVED<br/>reviewed_by = signed-in user"]
    Q -->|Override + note| OV["OVERRIDDEN<br/>override_action"]
    AUTOQ["AUTO decisions"] -->|Override| OV
    OV --> CASE["eval/cases/from_reviews.jsonl<br/>state + expected_action"]
    CASE --> EVAL["run_eval.py --include-reviews"]
    EVAL --> POL["new policy version<br/>(questions or threshold)"]
    POL --> Q
```

The reviewer name comes from the Container Apps auth header `X-MS-CLIENT-PRINCIPAL-NAME`.

## 10. Policy versioning

```mermaid
stateDiagram-v2
    [*] --> Seeded: row in db/seed/policies.sql
    Seeded --> Active: db-init inserts it and it is the highest version
    Seeded --> Inactive: a higher version already exists
    Active --> Inactive: admin slider saves a threshold-only version, or a higher seeded version arrives
    Inactive --> Active: a newer version is deactivated (manual)
    note right of Active
        exactly one active version per policy name
        versions are immutable; edit = new version
    end note
```

- **Threshold-only versions** (admin slider) keep the same questions. Existing decisions are not re-decided; only new ones use the new threshold.
- **Question changes** (e.g. `site_impact` v2) are new seeded versions. Alerts that are still active get re-decided under them.
- **Fail loudly:** if a seeded version's JSON differs from the stored row, the seed fails.

## 11. Data model

```mermaid
erDiagram
    SITES ||--o{ DECISIONS : "decided for"
    ALERTS ||--o{ DECISIONS : "triggers"
    DECISION_POLICIES ||--o{ DECISIONS : "asked with"
    ALERTS ||--o| BRIEFING_TRIGGERS : "cost guard"
    ALERTS ||--o{ BRIEFINGS : "explained by"

    SITES {
        int site_id PK
        string site_code UK
        string site_type
        string county_fips "6-digit SAME"
        geography location
        string backup_power
        bit flood_zone
        int criticality "1 low to 4 critical"
    }
    ALERTS {
        string alert_id PK "NWS URN"
        string event
        string same_codes "JSON array"
        geography polygon "NULL if zone-only"
        datetime expires_utc
        string source "live or replay"
        string raw_json
    }
    DECISION_POLICIES {
        int policy_id PK
        string name "site_impact, photo_check, briefing_grounded"
        int version
        string questions_json
        decimal auto_threshold
        bit is_active
    }
    DECISIONS {
        bigint decision_id PK
        string alert_id FK
        int site_id FK "NULL for briefing verifications"
        int policy_id FK
        string action
        decimal action_prob
        decimal impact_score
        decimal info_sufficient_prob
        string status "AUTO REVIEW APPROVED OVERRIDDEN"
        string override_action
        string reviewed_by
        int latency_ms
        string request_json
        string response_json
    }
    BRIEFINGS {
        bigint briefing_id PK
        string alert_id
        string kind "noc_briefing customer_notice onair_crawl"
        decimal grounded_prob
        int attempt
        string status "PUBLISHED FLAGGED"
        int llm_latency_ms
    }
    BRIEFING_TRIGGERS {
        string alert_id PK
        bit triggered
        string reason
        decimal max_impact_score
    }
    PHOTO_CHECKS {
        bigint check_id PK
        decimal damage_prob
        decimal flooding_prob
        decimal downed_line_prob
        decimal severity_score
        string usable
    }
```

Views: `dbo.v_economics` (Decision vs LLM calls, tokens, LLM calls avoided) and `dbo.v_latency` (p50/p95 per call type). Bootstrap bookkeeping: `dbo.schema_history`.

## 12. Deployment and database bootstrap

```mermaid
sequenceDiagram
    autonumber
    actor Dev as Deployer (azd)
    participant ARM as Azure Resource Manager
    participant Graph as Microsoft Graph
    participant ACR as Container Registry
    participant ACA as Container Apps
    participant Job as db-init job (in VNet)
    participant SQL as Azure SQL (private)

    Dev->>ARM: azd provision (Bicep)
    ARM->>ARM: identities, VNet, private endpoint + DNS, SQL, Foundry + deployments, ACR, monitoring, ACA env, api, ingest-job, db-init
    ARM->>Graph: app registration + service principal (Graph Bicep extension)
    ARM->>ACA: authConfig on api (no secret, /healthz excluded, allowed users)
    Dev->>ACR: azd deploy: remote build of the root Dockerfile
    Dev->>ACA: update api and ingest-job images
    Dev->>ACA: postdeploy hook (db_init.py): set db-init image, start execution
    ACA->>Job: run python infra/hooks/db_bootstrap.py as id-stormdesk-sqladmin
    Job->>SQL: CREATE USER [id-stormdesk] WITH SID, TYPE = E + roles
    Job->>SQL: apply new migrations, re-run changed seeds (policies, sites)
    Job-->>ACA: Succeeded / Failed
    Dev->>ACA: poll execution until terminal (fails azd deploy on failure)
```

The container app reads its current image through a separate `fetch-image.bicep` deployment, so re-provisioning never resets a deployed image to the placeholder. It also avoids the app referencing itself, which ARM rejects as a circular dependency.

## 13. Identity and access

| Principal | Used by | Access | Why |
|---|---|---|---|
| `id-stormdesk` (user-assigned MI) | `api`, `ingest-job` | Cognitive Services User on Foundry; AcrPull on ACR; Monitoring Metrics Publisher on App Insights; SQL `db_datareader`, `db_datawriter`, `EXECUTE` | Everything the app does at runtime, nothing more |
| `id-stormdesk-sqladmin` (user-assigned MI) | `db-init` only | SQL server Microsoft Entra admin; no Azure RBAC | Creates the app's database user and runs migrations |
| Deployer (`AZURE_PRINCIPAL_ID`) | `azd`, local smoke test and eval | Cognitive Services User on Foundry; Monitoring Metrics Publisher; console sign-in | Local verification without keys |
| `StormDesk console` app registration | Container Apps built-in auth | ID-token sign-in only, no secret; `allowedPrincipals` = listed users | Protects the admin page and review actions |

Token scopes:
- **Decision 1.1:** `https://cognitiveservices.azure.com/.default`
- **GPT-6.2 Sol** (OpenAI v1 endpoint): `https://ai.azure.com/.default`
- **SQL:** `https://database.windows.net/.default`

## 14. Evaluation harness

```mermaid
flowchart LR
    B["eval/build_cases.py<br/>rubric → 80 labeled cases"] --> C[("stormdesk_labeled.jsonl")]
    R[("from_reviews.jsonl<br/>console overrides")] -. "--include-reviews" .-> E
    C --> E["eval/run_eval.py"]
    P[("policies.sql<br/>--policy-version")] --> E
    E -->|"2 runs × N cases"| D["Decision 1.1"]
    E -. "--baseline" .-> G["GPT-6.2 Sol<br/>JSON schema"]
    E --> M["metrics: accuracy, macro-F1, confusion,<br/>stability, calibration deciles + ECE,<br/>AUTO vs error at 0.70…0.95 (app gate),<br/>p50/p95, tokens, cost"]
    M --> O[("eval/reports/UTC.md<br/>+ predictions.jsonl")]
```

## 15. Design decisions and trade-offs

| Decision | Alternative | Why |
|---|---|---|
| Decision model for per-site actions; LLM only for prose | One LLM call per alert × site | ~230 ms vs ~1.7 s p50, identical answers on reruns, calibrated per-option probabilities to gate on, ~10× fewer output tokens |
| Deterministic gate on probabilities | Let the model decide when to act | Risk appetite is a business setting (`auto_threshold`), auditable and changeable without code |
| Policies as versioned rows | Questions in code | Change behavior without redeploying code; every decision records the exact policy version |
| SQL Server spatial (`geography`) | Shapely-only matching | Geodesic edges, spatial index, one query per alert; `ReorientObject` fixes inside-out NWS rings |
| HTMX + Jinja, vendored JS | SPA framework | No build step; the console is a demo surface, not a product |
| Replay inside the web process | Separate worker | Simple demo control; requires `api` max replicas = 1 |
| Private SQL + in-VNet bootstrap job | Public SQL + firewall rules | Required by policy; also the more secure default |
| Container Apps built-in auth, no secret | App-level auth or client secret | No code, no secret to rotate; ID token is enough for a console |

## 16. Known limitations

- **No telemetry export yet.** OpenTelemetry spans are created (policy, action, top_prob, status, latency_ms, tokens), but no exporter is configured, so nothing reaches Application Insights. App Insights has local auth disabled, so wiring it needs `azure-monitor-opentelemetry` with an Entra credential.
- **Review-derived eval cases are ephemeral in Azure.** `eval/cases/from_reviews.jsonl` is written to the container's disk, so it is lost on restart. It persists locally.
- **Some optional features are stubs:** the MAI-Transcribe-2 voice-note feature (`clients/speech.py`, SPEC §2.9) and `replay/capture_live_alerts.py`.
- **Use cases 2 and 3 in the SPEC are not built** (Highlight & Standards Desk; Care Router).
- **The eval set is small (80 cases).** `site_impact` v2's criteria and the label rubric express the same operator intent, so grow the set from console overrides before quoting accuracy externally.
