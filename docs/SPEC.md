# Decision 1.1 Demo Pack — Use Cases + GitHub Copilot Build Spec

**Owner:** Jaime Basilico · **Version:** 1.0 · **Date:** December 8, 2026
**Models:** Microsoft-Decision-1.1 (Foundry, GA) · GPT-6.2 Sol (Foundry, GA) · MAI-Transcribe-2 (Azure Speech in Foundry Tools)
**Target platform:** Azure Container Apps · Azure SQL Database · Microsoft Foundry
**Build tool:** VS Code + GitHub Copilot (Agent mode)

---

## 0. How to use this document

1. Create an empty repo, e.g. `stormdesk`, and open it in VS Code.
2. Save this file as `docs/SPEC.md`.
3. Copy the block in **Section 9.1** into `.github/copilot-instructions.md` (Copilot reads it on every request).
4. Copy the prompts in **Section 9.3** into `.github/prompts/` as `.prompt.md` files, or paste them one at a time into Copilot Chat in **Agent** mode.
5. Build phase by phase. Don't move on until the phase's acceptance check passes.

> **Design principle for all three use cases:** *Decision 1.1 decides, GPT-6.2 Sol explains, Decision 1.1 verifies.* The decision model handles every bounded, high-frequency choice (route / gate / score), and the LLM is called only when something actually needs to be written. That split is the cost, latency, and control story you want the customer to see.

### Facts vs. assumptions in this spec

| Type | Item |
|---|---|
| **Verified (Microsoft docs)** | Decision endpoint path `/providers/microsoft/v1/systemone`; request shape `model` / `state` / `assets` / `questions`; question types `choice`, `score`, `noul`; image input via `assets` + `image:<name>` reference; up to 8 images per call; 32K-token input; Entra ID scope `https://cognitiveservices.azure.com/.default`; no generated rationale; GlobalStandard and DataZoneStandard deployment types |
| **Verified** | GPT-6.2 Sol is GA in Foundry (text + image in, text out, Responses API) |
| **Verified** | MAI-Transcribe-2 is called through Azure Speech `transcriptions:transcribe` with `enhancedMode.enabled=true`, `enhancedMode.model="MAI-Transcribe-2"`; supports diarization and word timestamps; WAV/MP3/FLAC |
| **Verified** | NWS API (`api.weather.gov`) is free, needs a `User-Agent` header, returns GeoJSON alerts; `/alerts` covers only the last 7 days; radar *display* images are not in the API (use RIDGE2 / MRMS) |
| **Assumption — confirm while building** | Exact field names for per-option probabilities in the Decision response (docs confirm `answers.<name>.choice` and `answers.<name>.noul`; check the API reference for the `score` field and the probability map). Build a tolerant parser and log raw responses in Phase 3. |
| **Assumption** | Decision 1.1 per-token price. Make cost-per-1M-tokens a config value; don't hard-code it. |
| **Clarification** | "Maia" = **Maia 200**, Microsoft's AI accelerator chip, not a model you call. The callable Microsoft models are the **MAI** family (MAI-Transcribe-2, MAI Image 2.7, etc.). This spec uses MAI-Transcribe-2 where audio is involved. |

---

## 1. The three use cases (summary)

| # | Use case | Industry | Decision 1.1 does | GPT-6.2 Sol does | MAI model | Demo "wow" |
|---|---|---|---|---|---|---|
| **1 ★** | **StormDesk** — severe-weather impact desk for network & broadcast operations | Telco + Media + Weather | For every NWS alert × tower/site pair: picks action, scores impact, gates on confidence. Multimodal: scores field-crew damage photos | Writes the NOC shift briefing, a customer outage notice, and an on-air crawl — only for alerts that pass the gate | MAI-Transcribe-2 (optional): field-crew voice notes → text | Map lights up in real time; dashboard shows "312 decisions, 9 LLM calls" |
| 2 | **Highlight & Standards Desk** — clip triage for live sports/news | Media | Per segment: segment type, highlight score, standards flags (profanity, brand on screen, sponsor conflict) using transcript + up to 8 frames | Writes titles, social captions, and archive metadata for top segments | MAI-Transcribe-2 (word timestamps, diarization) | Upload a clip → ranked highlights with clean S&P flags in seconds |
| 3 | **Care Router** — contact-center triage with outage awareness | Telco | Intent routing, "is this a known outage?" check, picks template vs. LLM vs. human, guards agent credit actions against policy | Drafts the customer reply only when a template won't do | MAI-Transcribe-2: call audio → text | Same harness shows % of contacts never needing the LLM |

**Recommendation:** build **#1 StormDesk** first. It fits your telco/media accounts, uses the multimodal feature that's new in 1.1, runs on free public data, and you'll actually enjoy demoing it. #3 reuses StormDesk's outage data, so the two make a single story ("weather drives outages → outages drive care volume"). #2 is the best stand-alone media demo and uses the same decision-client pattern (built as its own repo; see HighlightDesk_Build_Spec.md).

---

## 2. Use Case 1 — StormDesk (flagship)

### 2.1 Story

A fictional operator, **Contoso Wireless & Broadcasting**, runs ~500 cell sites and ~20 broadcast transmitters. During a severe-weather outbreak, NWS issues hundreds of alerts and updates per hour. The ops team needs to know, for each site: *ignore, monitor, pre-stage a generator, or roll a crew?* An LLM-per-alert approach is slow and expensive and produces unparseable prose. StormDesk uses Decision 1.1 for every alert × site decision (fast, typed, calibrated), sends low-confidence ones to a human review queue, and calls GPT-6.2 Sol only to write the briefings people read.

### 2.2 User-visible features (MVP)

1. **Live map** (Leaflet) of sites, colored by current recommended action; NWS alert polygons overlaid.
2. **Decision feed:** each decision with action, impact score, top probability, and *auto* vs *needs review*.
3. **Review queue:** low-confidence or high-risk decisions; approve / override buttons (overrides go into eval data).
4. **Briefings tab:** GPT-6.2 Sol output — NOC shift briefing, customer notice, on-air crawl — each with a groundedness score from Decision 1.1.
5. **Field photo check:** upload a site photo → Decision 1.1 returns damage / flooding / downed-line probabilities and a severity score.
6. **Economics panel:** counts of decision calls vs. LLM calls, p50/p95 latency for each, estimated cost (from configurable unit prices).
7. **Replay mode:** run a recorded or synthetic outbreak at 10× speed, so the demo works on a clear-sky day.

### 2.3 Architecture

```
                ┌─────────────────────── Azure Container Apps Environment ───────────────────────┐
 NWS API  ───►  │  ingest-job (Container Apps Job, cron */2 min)                                 │
 (alerts)       │   • pull /alerts/active?area=..  • upsert alerts  • match to sites (SQL)       │
 Replay pack ─► │   • enqueue alert×site pairs                                                  │
                │                                                                                │
                │  api (FastAPI, Python 3.12)  ◄──── browser (HTMX + Leaflet, served by api)     │
                │   • decision_service ──► Foundry: Microsoft-Decision-1.1  (/providers/microsoft/v1/systemone)
                │   • briefing_service ──► Foundry: gpt-6.2-sol (Responses API)                  │
                │   • transcribe_service ─► Azure Speech: MAI-Transcribe-2 (optional)            │
                │   • review queue, economics, replay controls                                   │
                └───────────────┬────────────────────────────────────────────────────────────────┘
                                │ Entra ID (user-assigned managed identity) everywhere, no keys
                        Azure SQL Database (serverless GP, geography types)
                        Log Analytics + Application Insights (OpenTelemetry)
                        Azure Container Registry
```

**Decision → generate → verify loop (per alert):**

```
alert arrives
  └─► match sites (SQL: SAME/FIPS code or STIntersects polygon)
        └─► for each site: Decision 1.1 multi-question call  (action, impact, power_loss, info_sufficient)
              ├─ top_prob ≥ auto_threshold AND action not in {dispatch_crew} → status = AUTO
              └─ otherwise → status = REVIEW (human queue)
  └─► if any site impact_score ≥ briefing_threshold → GPT-6.2 Sol writes briefing
        └─► Decision 1.1 noul "is every claim grounded in the supplied alert + site data?"
              ├─ ≥ 0.80 → publish
              └─ < 0.80 → regenerate once with feedback, then flag for review
```

### 2.4 Azure resources

| Resource | SKU / setting | Notes |
|---|---|---|
| Resource group | `rg-stormdesk-demo` | One region that offers **both** models on GlobalStandard. East US 2 lacks gpt-6.2-sol (checked 2026-12-08), so the demo uses **East US** |
| Microsoft Foundry resource + project | AIServices | Deployments: `decision-11` (Microsoft-Decision-1.1, GlobalStandard, capacity 300), `gpt-62-sol` (gpt-6.2-sol, GlobalStandard, capacity 100). Capacity is a rate limit (pay per token); at 100 a full eval burst hit 429s |
| Azure Speech (in same Foundry resource if region supports MAI-Transcribe) | — | Optional; check the "Transcribe with MAI-Transcribe" region column |
| Azure SQL Database | Serverless General Purpose, 1–2 vCore, auto-pause 60 min | **Entra-only auth. Public network access disabled; private endpoint only** (see note). Database `stormdesk` |
| Virtual network | `10.40.0.0/16` | `snet-aca` /27 delegated to `Microsoft.App/environments`; `snet-pe` /28 for the SQL private endpoint; private DNS zone `privatelink.database.windows.net` |
| Azure Container Registry | Basic | |
| Container Apps environment | Workload profiles (Consumption), VNet-injected, external | Apps: `api` (Entra built-in auth); Jobs: `ingest-job` (cron), `db-init` (manual) |
| User-assigned managed identities | `id-stormdesk` (app), `id-stormdesk-sqladmin` (SQL Entra admin, used only by `db-init`) | Roles below |
| Entra app registration | `StormDesk console (<env>)` | Container Apps built-in auth for `api`: ID-token sign-in, no client secret, `/healthz` excluded, only listed users (the deployer by default; `CONSOLE_USER_OBJECT_IDS` adds more) |
| Log Analytics + App Insights | Pay-as-you-go | |

**Role assignments for `id-stormdesk`:**
- `Cognitive Services User` on the Foundry resource (data-plane inference)
- `AcrPull` on ACR
- `Monitoring Metrics Publisher` on App Insights
- Azure SQL: contained database user (see 2.6)

`id-stormdesk-sqladmin` has no Azure RBAC; it is only the SQL server's Microsoft Entra admin. The deploying user gets `Cognitive Services User` and `Monitoring Metrics Publisher` for local smoke tests and the eval.

**Why SQL is private:** MCAPS subscriptions inherit the management-group policy *SFI-NS2.2.1 Secure PaaS Resources – SQL DB servers* (Modify effect), which forces `publicNetworkAccess = Disabled`. A firewall rule for Azure services and a laptop-run migration hook therefore cannot work. The Container Apps environment joins the VNet, and the database bootstrap runs inside it.

**Provisioning:** Azure Developer CLI (`azd`) + Bicep in `infra/` (the console app registration uses the Microsoft Graph Bicep extension). `azd up` provisions everything, deploys both images, then an azd **postdeploy** hook (`infra/hooks/db_init.py`) runs the `db-init` Container Apps Job. The job creates the SQL contained user and applies migrations and seeds (see 2.6).

### 2.5 Repository layout

```
stormdesk/
├─ .github/
│  ├─ copilot-instructions.md
│  └─ prompts/  (phase-1-scaffold.prompt.md … phase-8-deploy.prompt.md)
├─ docs/SPEC.md                      ← this file
├─ infra/                            ← Bicep: main.bicep, modules/*.bicep
├─ azure.yaml                        ← azd services: api, ingest-job
├─ db/
│  ├─ migrations/001_schema.sql
│  ├─ seed/sites_contoso.csv         ← ~500 fictional sites (generated)
│  └─ seed/policies.sql
├─ src/
│  ├─ stormdesk/
│  │  ├─ config.py                   ← pydantic-settings
│  │  ├─ db.py                       ← pyodbc + Entra token
│  │  ├─ clients/decision.py         ← Decision 1.1 client (typed)
│  │  ├─ clients/llm.py              ← GPT-6.2 Sol client (Responses API)
│  │  ├─ clients/speech.py           ← MAI-Transcribe-2 (optional)
│  │  ├─ clients/nws.py              ← NWS alerts
│  │  ├─ services/matching.py        ← alert → sites
│  │  ├─ services/decisions.py       ← question builders + threshold policy
│  │  ├─ services/briefings.py       ← generate + verify loop
│  │  ├─ services/economics.py
│  │  ├─ jobs/ingest.py              ← Container Apps Job entrypoint
│  │  ├─ jobs/replay.py
│  │  └─ web/ (FastAPI app, routes, Jinja templates, static/leaflet)
│  └─ tests/
├─ eval/
│  ├─ cases/stormdesk_labeled.jsonl  ← 60–100 labeled alert×site cases
│  ├─ run_eval.py                    ← accuracy, confusion matrix, calibration, latency
│  └─ reports/
├─ replay/
│  ├─ synthetic_derecho_ohio_valley.json
│  └─ capture_live_alerts.py         ← snapshot real alerts for later replay
├─ Dockerfile
├─ pyproject.toml
└─ README.md
```

### 2.6 Azure SQL schema (`db/migrations/001_schema.sql`)

```sql
CREATE TABLE dbo.sites (
  site_id        INT IDENTITY PRIMARY KEY,
  site_code      VARCHAR(20) NOT NULL UNIQUE,         -- e.g. CW-OH-0412
  site_type      VARCHAR(20) NOT NULL,                -- cell_macro | cell_small | broadcast_tx | data_center
  name           NVARCHAR(100) NOT NULL,
  state_code     CHAR(2) NOT NULL,
  county_fips    CHAR(6) NOT NULL,                    -- matches NWS geocode.SAME (6-digit, leading 0)
  location       GEOGRAPHY NOT NULL,                  -- POINT(lon lat)
  backup_power   VARCHAR(20) NOT NULL,                -- none | battery_4h | generator_fixed | generator_portable
  elevation_ft   INT NULL,
  flood_zone     BIT NOT NULL DEFAULT 0,
  tower_height_ft INT NULL,
  customers_served INT NULL,
  criticality    TINYINT NOT NULL                     -- 1 (low) .. 4 (critical, e.g. 911 / EAS)
);
CREATE SPATIAL INDEX six_sites_location ON dbo.sites(location);

CREATE TABLE dbo.alerts (
  alert_id       VARCHAR(200) PRIMARY KEY,            -- NWS id (URN)
  event          NVARCHAR(100) NOT NULL,              -- e.g. Severe Thunderstorm Warning
  severity       VARCHAR(20), certainty VARCHAR(20), urgency VARCHAR(20),
  headline       NVARCHAR(500), description NVARCHAR(MAX), instruction NVARCHAR(MAX),
  area_desc      NVARCHAR(1000),
  same_codes     NVARCHAR(MAX),                       -- JSON array
  polygon        GEOGRAPHY NULL,                      -- NULL when NWS gives zone-only geometry
  sent_utc DATETIME2, effective_utc DATETIME2, expires_utc DATETIME2,
  source         VARCHAR(10) NOT NULL DEFAULT 'live', -- live | replay
  raw_json       NVARCHAR(MAX) NOT NULL,
  ingested_utc   DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);

CREATE TABLE dbo.decision_policies (                  -- versioned question config, editable without redeploy
  policy_id      INT IDENTITY PRIMARY KEY,
  name           VARCHAR(50) NOT NULL,                -- site_impact | photo_check | briefing_grounded
  version        INT NOT NULL,
  questions_json NVARCHAR(MAX) NOT NULL,              -- the "questions" object sent to Decision 1.1
  auto_threshold DECIMAL(4,3) NOT NULL,               -- e.g. 0.850
  is_active      BIT NOT NULL DEFAULT 1,
  created_utc    DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
  CONSTRAINT uq_policy UNIQUE (name, version)
);

CREATE TABLE dbo.decisions (
  decision_id    BIGINT IDENTITY PRIMARY KEY,
  alert_id       VARCHAR(200) NULL REFERENCES dbo.alerts(alert_id),
  site_id        INT NULL REFERENCES dbo.sites(site_id),
  policy_id      INT NOT NULL REFERENCES dbo.decision_policies(policy_id),
  action         VARCHAR(30) NULL,                    -- no_action | monitor | prestage_generator | dispatch_crew | cannot_tell
  action_prob    DECIMAL(5,4) NULL,                   -- top-option probability
  impact_score   DECIMAL(5,3) NULL,                   -- 0..3 weighted score
  power_loss_prob DECIMAL(5,4) NULL,
  info_sufficient_prob DECIMAL(5,4) NULL,
  status         VARCHAR(10) NOT NULL,                -- AUTO | REVIEW | APPROVED | OVERRIDDEN
  override_action VARCHAR(30) NULL, reviewed_by NVARCHAR(100) NULL, reviewed_utc DATETIME2 NULL,
  latency_ms     INT NOT NULL,
  input_tokens   INT NULL,
  request_json   NVARCHAR(MAX) NOT NULL,
  response_json  NVARCHAR(MAX) NOT NULL,
  created_utc    DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
CREATE INDEX ix_decisions_status ON dbo.decisions(status, created_utc DESC);

CREATE TABLE dbo.briefings (
  briefing_id    BIGINT IDENTITY PRIMARY KEY,
  alert_id       VARCHAR(200) NULL,
  kind           VARCHAR(20) NOT NULL,                -- noc_briefing | customer_notice | onair_crawl
  content_md     NVARCHAR(MAX) NOT NULL,
  grounded_prob  DECIMAL(5,4) NULL,
  attempt        TINYINT NOT NULL DEFAULT 1,
  status         VARCHAR(10) NOT NULL,                -- PUBLISHED | FLAGGED
  llm_latency_ms INT, input_tokens INT, output_tokens INT,
  created_utc    DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);

CREATE TABLE dbo.photo_checks (
  check_id BIGINT IDENTITY PRIMARY KEY, site_id INT NULL,
  blob_name NVARCHAR(300) NULL, response_json NVARCHAR(MAX) NOT NULL,
  damage_prob DECIMAL(5,4), flooding_prob DECIMAL(5,4), downed_line_prob DECIMAL(5,4),
  severity_score DECIMAL(5,3), latency_ms INT, created_utc DATETIME2 DEFAULT SYSUTCDATETIME()
);

-- Economics view
CREATE VIEW dbo.v_economics AS
SELECT 'decision' AS call_type, COUNT(*) AS calls, AVG(CAST(latency_ms AS FLOAT)) AS avg_ms,
       SUM(COALESCE(input_tokens,0)) AS in_tokens, 0 AS out_tokens FROM dbo.decisions
UNION ALL
SELECT 'llm', COUNT(*), AVG(CAST(llm_latency_ms AS FLOAT)), SUM(COALESCE(input_tokens,0)), SUM(COALESCE(output_tokens,0))
FROM dbo.briefings;
```

**Managed identity user (`db-init` job, run inside the VNet as the Entra admin `id-stormdesk-sqladmin`):**

```sql
-- By SID (the identity's client ID), so the server needs no Microsoft Graph read permission.
CREATE USER [id-stormdesk] WITH SID = <client id as varbinary>, TYPE = E;
ALTER ROLE db_datareader ADD MEMBER [id-stormdesk];
ALTER ROLE db_datawriter ADD MEMBER [id-stormdesk];
GRANT EXECUTE TO [id-stormdesk];
```

The same job then applies `db/migrations/*.sql` once each and re-runs `db/seed/*` when they change, tracking both in `dbo.schema_history`.

**Alert → site matching (two paths):**
1. **Polygon present:** `WHERE s.location.STIntersects(@polygon) = 1`. NWS polygons are GeoJSON (lon/lat). When you build the `geography`, if it comes back invalid or "inside-out" (huge area), call `.ReorientObject()` / `.MakeValid()`. Ask Copilot to write a unit test for this.
2. **Polygon NULL (zone-based alerts, very common):** match `sites.county_fips` against `alerts.same_codes` (NWS `properties.geocode.SAME`). Use `OPENJSON(same_codes)`.

### 2.7 Decision 1.1 contracts

**Endpoint:** `POST {FOUNDRY_ENDPOINT}/providers/microsoft/v1/systemone`
**Auth:** `Authorization: Bearer <token>` from `DefaultAzureCredential().get_token("https://cognitiveservices.azure.com/.default")`
**Body `model`:** the *deployment name* (e.g., `decision-11`), not the model name.

#### Policy `site_impact` v1: one call per alert × site, four questions

```json
{
  "model": "decision-11",
  "state": {
    "alert": {
      "event": "Severe Thunderstorm Warning",
      "severity": "Severe", "certainty": "Observed", "urgency": "Immediate",
      "headline": "...", "description": "... 70 MPH wind gusts and quarter size hail ...",
      "instruction": "...", "expires_in_minutes": 38
    },
    "site": {
      "site_type": "cell_macro", "backup_power": "battery_4h", "flood_zone": false,
      "tower_height_ft": 180, "criticality": 3, "customers_served": 14200,
      "inside_warning_polygon": true
    },
    "ops_context": { "crews_available_in_region": 2, "local_time": "17:42", "daylight": true }
  },
  "questions": {
    "action": {
      "type": "choice",
      "instructions": "Which operational action should the network operations center take for this site right now? Prefer the least disruptive action that adequately protects service. Choose cannot_tell if the alert text does not describe a hazard type or the site data is insufficient.",
      "criteria": {
        "no_action": "Hazard is unlikely to affect this site's power or structure",
        "monitor": "Some risk; watch telemetry, no field action yet",
        "prestage_generator": "Commercial power loss is likely and site lacks long-duration backup",
        "dispatch_crew": "Physical damage or extended outage is likely and the site is critical; dispatch after the hazard passes",
        "cannot_tell": "Not enough information to choose responsibly"
      }
    },
    "impact": {
      "type": "score",
      "instructions": "How severe is the expected service impact at this site?",
      "criteria": ["Negligible", "Minor degradation", "Site outage likely", "Extended outage or structural damage likely"]
    },
    "power_loss": {
      "type": "noul",
      "instructions": "Is commercial power loss at this site likely during this alert?",
      "criteria": { "true": "Wind, ice, or flooding sufficient to down distribution lines near the site", "false": "Hazard unlikely to interrupt distribution power" }
    },
    "info_sufficient": {
      "type": "noul",
      "instructions": "Does the supplied alert and site data contain enough information to make this decision without a human?"
    }
  }
}
```

**Threshold policy (`services/decisions.py`):**

| Rule | Result |
|---|---|
| `action == cannot_tell` OR `info_sufficient < 0.6` | REVIEW |
| `action == dispatch_crew` | REVIEW always (human approves crew rolls) |
| top action probability ≥ `auto_threshold` (start 0.85) | AUTO |
| otherwise | REVIEW |

Store `auto_threshold` in `decision_policies`, and add a slider on the admin page so you can show the customer the automation ↔ review trade-off live.

**`inside_warning_polygon`** means the site is inside the warned area. That is the alert polygon, or for zone-only alerts a listed county. Only matched sites are decided, so in production it is `true`. An early build sent `false` for county matches, which told the model a site was outside a warning that covered it.

#### Policy `site_impact` v2 (active; text in `db/seed/policies.sql`)

The first live eval (2026-12-08) showed that v1 cannot automate anything. Decision 1.1 scored v1's criteria-less `info_sufficient` between 0.07 and 0.63, so the `< 0.6` rule sent 76 of 80 cases to REVIEW. v2 keeps the same four questions and action options, and changes two things:
- **`info_sufficient`** gets explicit `true`/`false` criteria. True means a specific hazard is described and the site's backup, criticality and warning location are known. False covers test, administrative, outlook or follow-up messages, missing, truncated or conflicting text, or missing site data.
- **The action criteria become operational.** Criticality runs 1–4, where 4 is critical. Only `generator_fixed` counts as long-duration backup. `prestage_generator` requires a non-critical site, and `dispatch_crew` requires a critical one.

On the audited 80-case eval, v1 → v2 moved accuracy from 76% to 91% and AUTO at 0.85 from 0% to 57.5%, with 0 AUTO errors. A new seeded version becomes active on the next deploy when it is the highest version of that policy. Seeded versions are immutable: add v3 rather than editing v2.

#### Policy `photo_check` v1: multimodal

```json
{
  "model": "decision-11",
  "state": "Field crew photo from site CW-OH-0412 after a severe thunderstorm: image:site.jpg. Site type: cell_macro.",
  "assets": { "site.jpg": { "type": "image", "format": "jpeg", "data_base64": "<...>" } },
  "questions": {
    "damage":      { "type": "noul",  "instructions": "Does the photo show visible structural damage to the tower, antennas, cabinet, or shelter?" },
    "flooding":    { "type": "noul",  "instructions": "Does the photo show standing water at or near the equipment cabinet or shelter?" },
    "downed_line": { "type": "noul",  "instructions": "Does the photo show a downed or sagging power line or a fallen tree on lines?" },
    "severity":    { "type": "score", "instructions": "How severe is the visible damage?",
                     "criteria": ["None visible", "Cosmetic", "Functional impact likely", "Site unsafe / major damage"] },
    "usable":      { "type": "choice", "instructions": "Is this photo usable for assessment?",
                     "criteria": { "usable": "Clear view of site equipment", "unusable": "Blurry, dark, or does not show site equipment", "cannot_tell": "Unclear" } }
  }
}
```

Demo images: use your own photos or royalty-free storm-damage images, or generate synthetic ones with MAI Image 2.7 in Foundry, and label them as synthetic in the UI. Keep to 8 images per call or fewer.

> **Optional, experimental:** add a RIDGE2 radar image of the alert area with a `noul` such as "Does the radar image show a bow-echo or line-segment structure?" This is good for showing off multimodal, but treat it as a novelty and show the probability. Don't present it as a meteorological detection product.

#### Policy `briefing_grounded` v1: verify the LLM

```json
{
  "model": "decision-11",
  "state": { "source_alert": { ... }, "site_summary": [ ... ], "generated_briefing": "<GPT-6.2 Sol output>" },
  "questions": {
    "grounded":   { "type": "noul", "instructions": "Is every factual claim in generated_briefing supported by source_alert or site_summary?",
                    "criteria": { "true": "All claims are supported", "false": "At least one claim is unsupported or contradicts the sources" } },
    "tone_ok":    { "type": "noul", "instructions": "Is the briefing calm, factual, and free of speculation about injuries or blame?" },
    "actionable": { "type": "score", "instructions": "How actionable is this briefing for an on-shift NOC engineer?",
                    "criteria": ["Not actionable", "Somewhat", "Actionable", "Highly actionable"] }
  }
}
```

**Response parsing:** confirmed fields are `answers.<name>.type`, `answers.<name>.choice` (choice) and `answers.<name>.noul` (noul probability). Phase 3 must log one raw response per question type and adapt the Pydantic models to the actual `score` / probability-map field names. The parser must reject unknown option keys (same as the Microsoft Learn sample).

### 2.8 GPT-6.2 Sol contract (`clients/llm.py`)

- Use the OpenAI Python SDK against the Foundry resource's OpenAI-compatible v1 endpoint with an Entra token provider. Confirm the base URL on the deployment's *Quick start* tab.
- API: **Responses API**, `model = "gpt-62-sol"` (deployment name).
- Ask for **structured output** (JSON schema) so the UI can render sections.

**System prompt (store in `src/stormdesk/prompts/briefing_system.md`):**

```
You are the duty writer for Contoso Wireless & Broadcasting's Network Operations Center.
Write only from the supplied ALERT and SITES data. Never invent wind speeds, times, locations,
or damage. If something is unknown, say "not yet reported".
Produce JSON matching the schema with three fields:
- noc_briefing: markdown, <=180 words: situation, affected sites (by code), recommended actions
  (as given in SITES.decided_action), timing (alert expiry, local time), and what to watch.
- customer_notice: <=70 words, plain language, no internal site codes, no promises of restoration time.
- onair_crawl: <=200 characters, suitable for a TV lower-third crawl, no site codes.
```

**Cost guard:** call the LLM only when at least one matched site has `impact_score ≥ 1.5`, or a human clicks "Generate briefing". Count skipped calls and show them on the Economics panel ("LLM calls avoided").

**Grounding lesson (live, 2026-12-08):** an early prompt told the model to write "not yet reported" for unknown facts. The verifier scores that as an unsupported claim, so 2 of 3 clean texts were FLAGGED (grounded 0.56 and 0.21). The shipped prompt (`src/stormdesk/prompts/briefing_system.md`) says to leave missing details out and to copy times verbatim from ALERT. With that prompt, clean texts score 0.95–0.99 at the unchanged 0.80 threshold, and an injected "winds of 120 mph" claim scores about 0.002.

### 2.9 MAI-Transcribe-2 (optional feature)

Field crew records a 30–60 s voice note → `POST https://<resource>.cognitiveservices.azure.com/speechtotext/transcriptions:transcribe?api-version=2025-10-15` (multipart: `audio` + `definition` with `enhancedMode: { enabled: true, model: "MAI-Transcribe-2" }`, `phraseList.phrases` biased with site codes and terms like "generator", "shelter", "RRU"). Feed the transcript into the `site_impact` state as `field_report`, so the decision now combines alert, site data and crew report.

### 2.10 Data: live, replay, synthetic

| Source | Use | Notes |
|---|---|---|
| `https://api.weather.gov/alerts/active?area=OH,IN,KY,...` | Live ingest | Header `User-Agent: (stormdesk-demo, your-email)`. GeoJSON. Rate limits not published, so poll every 2 min max and honor retries |
| `replay/capture_live_alerts.py` | Save interesting live days to JSON | `/alerts` only keeps 7 days, so capture when severe weather happens |
| `replay/synthetic_derecho_ohio_valley.json` | Guaranteed demo | ~60 alerts over 4 simulated hours, mixed polygon and zone-only, plus 3 photo events. Have Copilot generate it in CAP-like GeoJSON matching the NWS shape, flagged `source: replay` |
| `db/seed/sites_contoso.csv` | Fictional sites | ~500 sites across OH/IN/KY/WV/PA with realistic county FIPS; ~20 broadcast transmitters |

**Safety/UX note to show in the UI footer:** "Demo only. Fictional sites. Official warnings come from the National Weather Service."

### 2.11 Evaluation harness (`eval/`) — what makes it credible to a technical buyer

This follows the pattern Microsoft's own teams used when moving from Decision-1 to 1.1: freeze the harness, run every case twice, compare labels.

- `stormdesk_labeled.jsonl`: 60–100 alert×site cases with the expected `action` (you label them; start with Copilot-drafted cases and correct them yourself). Include ~10 deliberately ambiguous cases whose label is `cannot_tell`.
- `run_eval.py` outputs to `eval/reports/<timestamp>.md`:
  - accuracy, macro-F1, confusion matrix for `action`
  - **stability:** same answer on run 1 vs. run 2
  - **calibration:** bucket top-probability into deciles and report observed accuracy per bucket (reliability table)
  - **automation rate vs. error rate** at thresholds 0.70 / 0.80 / 0.85 / 0.90 / 0.95 (this is the slide the customer remembers)
  - p50/p95 latency
  - **Optional baseline:** run the same cases through GPT-6.2 Sol with a JSON-only prompt; compare accuracy, latency, and token cost
- Overrides from the review queue are appended to `eval/cases/from_reviews.jsonl`.

### 2.12 Non-functional requirements

- **No secrets in code.** Entra ID via `DefaultAzureCredential` locally (`az login`) and managed identity in Azure. API keys only as a fallback behind a config flag.
- **Resilience:** retry 429/5xx with exponential backoff + jitter (`tenacity`); timeout 10 s for Decision, 60 s for LLM.
- **Concurrency:** decision calls via `httpx.AsyncClient` with a semaphore (start at 16).
- **Observability:** OpenTelemetry → App Insights; span per decision call with attributes `policy`, `action`, `top_prob`, `status`, `latency_ms`.
- **Idempotency:** alerts upserted by NWS id; decisions keyed by (alert_id, site_id, policy_version).
- **Tests:** pytest; mock HTTP with `respx`; SQL tests against a local container (`mcr.microsoft.com/mssql/server`) or a dev Azure SQL DB.

### 2.13 Five-minute demo script

1. **(0:00)** Problem: hundreds of alerts per hour, an LLM per alert is slow and expensive, and its output can't drive automation reliably.
2. **(0:45)** Start replay at 10×. The map lights up; the decision feed scrolls. Point at latency (~100 ms range) and the AUTO / REVIEW split.
3. **(1:45)** Open a REVIEW item: `dispatch_crew` always needs a human. Show the probabilities and approve it.
4. **(2:30)** Slide the auto threshold from 0.85 to 0.95: automation rate drops and errors drop. "You set the risk appetite, not the model."
5. **(3:15)** Briefings tab: GPT-6.2 Sol wrote three outputs. Show the groundedness score, then show a deliberately broken briefing getting caught and regenerated.
6. **(4:00)** Upload a field photo → damage / flood / downed-line probabilities in one call.
7. **(4:30)** Economics panel: decision calls vs. LLM calls, avoided LLM calls, cost estimate. Close: "Decision model for the hundreds of choices, LLM for the handful of words that matter."

---

## 3. Use Case 2 — Highlight & Standards Desk (media)

**Delta from StormDesk:** separate, self-contained repo. Copy (don't import) `clients/decision.py`, `clients/llm.py`, `db.py` and the eval harness pattern as a starting point; it gets its own infra. Add Blob Storage and ffmpeg.

**Flow:**
1. Upload a clip (≤ 10 min) to Blob → Container Apps Job extracts audio (ffmpeg → 16 kHz mono WAV) and 1 frame every 2 s.
2. **MAI-Transcribe-2** with `diarization.enabled=true`, `modelOptions.timestamps="word"`, `phraseList` = team/player/sponsor names.
3. Segment into 15–30 s windows (on speaker change or silence).
4. **Decision 1.1, one call per segment:** state = transcript slice + speaker labels + up to **8 frames** as `assets`. Decision 1.1 doesn't take audio or video, which is why the pipeline sends a transcript and frames.

| Question | Type | Options |
|---|---|---|
| `segment_type` | choice | goal_or_score, key_defensive_play, celebration, injury_stoppage, commentary_only, ad_or_bumper, cannot_tell |
| `highlight` | score | Filler → Routine → Notable → Must-publish |
| `profanity` | noul | — |
| `brand_on_screen` | noul | visible third-party logo |
| `sponsor_conflict` | noul | state includes the clip's sponsor list + competitor list |
| `ad_suitability` | choice | all_advertisers, restricted, not_suitable |

5. **GPT-6.2 Sol**, only for segments with `highlight ≥ 2` and no S&P flags: title (≤ 60 chars), 3 social captions, archive metadata JSON (people, teams, play type, keywords).
6. **Decision 1.1 verify:** `grounded` noul against the transcript slice.

**SQL additions:** `media_assets`, `segments (asset_id, start_ms, end_ms, transcript, speakers_json)`, `segment_decisions`, `segment_copy`.
**UI:** timeline scrubber with colored segment bands; S&P flags as chips; "Publish package" export.
**Demo note:** use content you have rights to (your own recordings, licensed demo footage, or synthetic). Don't use broadcast footage you don't control.

---

## 4. Use Case 3 — Care Router (telco), shares StormDesk data

**Delta:** add `contacts`, `contact_decisions`, `replies`, and a `outage_events` view built from StormDesk's `decisions` where action ∈ {prestage_generator, dispatch_crew}.

**Flow per contact (chat text, or call audio → MAI-Transcribe-2):**

| Question | Type | Purpose |
|---|---|---|
| `intent` | choice | billing, network_outage, device, plan_change, cancel_request, other, cannot_tell |
| `known_outage` | noul | state includes customer's ZIP/county + active `outage_events`, so the answer comes from your own data |
| `responder` | choice | `template` (known outage / simple billing), `llm` (needs a tailored answer), `human` (cancel, complaint, vulnerable-customer cues) |
| `frustration` | score | Calm → Mild → Frustrated → Escalation risk |

- `template` → fill a stored template (no LLM call).
- `llm` → **GPT-6.2 Sol** drafts the reply grounded in plan/outage data; then Decision 1.1 `grounded` + `promises_unapproved_credit` noul checks.
- **Agent action guardrail:** before any proposed account credit, a `noul` "Is this credit within policy given amount, tenure rule, and outage duration?" Above $X or below 0.9 probability → human approval. Responsible-AI note: Microsoft says Decision 1.1 shouldn't be the sole decision-maker for consequential decisions about people, so keep a human on credits and cancellations, and say so in the demo.

**The story with #1:** derecho → StormDesk flags 40 sites → Care Router sees the contact spike, answers 70%+ with outage templates and no LLM, and sends the rest to GPT-6.2 Sol or humans. Treat the percentages as targets to measure in your eval, not claims.

---

## 5. Configuration (`.env.example`)

```
FOUNDRY_ENDPOINT=https://<resource>.services.ai.azure.com
DECISION_DEPLOYMENT=decision-11
LLM_DEPLOYMENT=gpt-62-sol
LLM_BASE_URL=<from deployment Quick start>
SPEECH_ENDPOINT=https://<resource>.cognitiveservices.azure.com
SPEECH_MODEL=MAI-Transcribe-2
SQL_SERVER=<server>.database.windows.net
SQL_DATABASE=stormdesk
NWS_USER_AGENT=(stormdesk-demo, you@example.com)
NWS_AREAS=OH,IN,KY,WV,PA
AUTO_THRESHOLD=0.85
BRIEFING_IMPACT_THRESHOLD=1.5
GROUNDED_THRESHOLD=0.80
DECISION_PRICE_PER_1M_INPUT=<fill from Azure pricing page>
LLM_PRICE_PER_1M_INPUT=<fill>
LLM_PRICE_PER_1M_OUTPUT=<fill>
REPLAY_SPEED=10
```

## 6. Tech stack (pin in `pyproject.toml`)

Python 3.12 · FastAPI · Uvicorn · Jinja2 + HTMX · Leaflet (CDN) · httpx · pydantic v2 + pydantic-settings · azure-identity · openai · pyodbc (ODBC Driver 18) · tenacity · opentelemetry + azure-monitor-opentelemetry · shapely (polygon fallback) · pytest + respx · ruff + mypy.

**Azure SQL + Entra token with pyodbc** (Copilot often gets this wrong, so tell it explicitly): get a token for `https://database.windows.net/.default`, encode as UTF-16-LE, pack with a 4-byte length prefix, and pass via `attrs_before={1256: token_struct}`. Don't put `Authentication=` in the connection string when using the token.

---

## 7. Acceptance criteria (MVP done = all true)

- [ ] `azd up` provisions everything; the post-provision hook creates the SQL MI user and runs migrations + seed.
- [ ] Ingest job runs every 2 min in Azure and writes live alerts; replay runs locally and in Azure.
- [ ] Every alert×site pair gets a `site_impact` decision stored with request/response JSON, latency, and status.
- [ ] `dispatch_crew` and `cannot_tell` never auto-execute.
- [ ] Briefings are generated only above threshold, verified by Decision 1.1, and regenerated once if not grounded.
- [ ] Photo check returns all five answers in one call.
- [ ] Economics panel shows decision vs. LLM calls, avoided LLM calls, latency p50/p95, and estimated cost.
- [ ] `eval/run_eval.py` produces a report with accuracy, stability, calibration table, and the threshold trade-off table.
- [ ] No keys in repo; managed identity in Azure.

---

## 8. Build phases (est. 3–4 evenings for #1)

| Phase | Outcome | Check |
|---|---|---|
| 1 Scaffold | Repo, pyproject, FastAPI hello, Dockerfile, copilot-instructions | `uvicorn` serves `/healthz` |
| 2 Infra | Bicep + azd: Foundry + 2 deployments, SQL, ACA, ACR, MI, App Insights | `azd provision` succeeds; deployments visible in Foundry |
| 3 Decision client | Typed client + raw-response logging + 3 policies | `python -m stormdesk.clients.decision --smoke` returns choice/score/noul |
| 4 Data | Schema, seed sites, NWS client, matching, replay pack | Replay inserts alerts and matches sites |
| 5 Decision pipeline | Alert×site decisions, threshold policy, review queue | Decisions table fills; REVIEW rules hold |
| 6 LLM loop | GPT-6.2 Sol briefings + grounded verify + regenerate | Broken-briefing test gets caught |
| 7 UI | Map, feed, review, briefings, photo, economics, threshold slider | Demo script runs end to end locally |
| 8 Eval + deploy | Eval harness, `azd deploy`, ingest job cron | Eval report generated; live app URL works |

---

## 9. GitHub Copilot kit

### 9.1 `.github/copilot-instructions.md`

```markdown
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
```

### 9.2 Copilot working tips

- Use **Agent mode** for each phase and **Ask/Plan** first: "Plan Phase 3 against docs/SPEC.md §2.7; list files you'll touch." Approve the plan, then let it build.
- Pick the model in the Copilot model picker per task. MAI Code 2 and GPT-6.x models are both options in GitHub Copilot; a strong model for infra/Bicep and the eval harness, a fast one for UI tweaks.
- Keep the terminal in the loop: let Copilot run `pytest`, `ruff`, `azd provision`, and read the errors itself.
- After Phase 3, paste one real raw Decision response into chat and say "update the Pydantic response models to match this exactly."
- Commit after every green phase, so you can roll back when the agent goes sideways.

### 9.3 Phase prompts (save as `.github/prompts/phase-N-*.prompt.md`)

**Phase 1 — Scaffold**
```
Read docs/SPEC.md §2.5, §6, §9.1. Create the repository layout exactly as §2.5 (empty modules with docstrings are fine),
pyproject.toml with pinned deps from §6, a FastAPI app with GET /healthz, a multi-stage Dockerfile that installs
msodbcsql18, ruff + mypy + pytest config, and a README quickstart. Run ruff and pytest. Stop and summarize.
```

**Phase 2 — Infrastructure**
```
Read docs/SPEC.md §2.3, §2.4, §2.6 (managed identity user), §5. Create azure.yaml and Bicep under infra/ for:
user-assigned managed identity; Log Analytics + App Insights; ACR (Basic); Azure SQL logical server with Entra-only auth
(admin = the deploying user, passed as a parameter) and a serverless GP database 'stormdesk' with auto-pause 60;
a Microsoft Foundry (AIServices) account + project with two model deployments: 'decision-11' (model Microsoft-Decision-1.1,
format Microsoft, version 1, sku GlobalStandard, capacity param) and 'gpt-62-sol' (model gpt-6.2-sol, sku GlobalStandard);
Container Apps environment, app 'api' (ingress external, port 8000) and a Container Apps Job 'ingest-job' with cron '*/2 * * * *';
role assignments: Cognitive Services User on the Foundry account, AcrPull on ACR.
Add an azd postprovision hook (pwsh and bash) that connects with the deploying user's Entra token, creates the contained user
for the managed identity, and runs db/migrations then db/seed. Output only non-secret values. Run `az bicep build` to validate.
```

**Phase 3 — Decision client**
```
Read docs/SPEC.md §2.7 and §2.12. Implement src/stormdesk/clients/decision.py:
- async DecisionClient(endpoint, deployment, credential) with decide(state, questions, assets=None) -> DecisionResult
- token caching + refresh; tenacity retry on 429/5xx with jitter; 10 s timeout; semaphore concurrency limit
- DecisionResult holds raw JSON, latency_ms, usage, and typed answers per question (ChoiceAnswer, ScoreAnswer, NoulAnswer)
- validate every choice against the criteria sent; raise DecisionAPIError otherwise
- helper image_asset(name, bytes, fmt) -> asset dict
- a __main__ smoke test that sends one choice, one score, one noul question and pretty-prints the RAW response
Write db/seed/policies.sql with site_impact v1, photo_check v1, briefing_grounded v1 exactly as in §2.7.
Write respx-based unit tests. Where a response field name is not confirmed in §2.7, log raw JSON and leave a TODO.
```

**Phase 4 — Data, matching, replay**
```
Read docs/SPEC.md §2.6, §2.10. Implement db/migrations/001_schema.sql; a generator script producing
db/seed/sites_contoso.csv (~500 fictional sites across OH, IN, KY, WV, PA with valid 6-digit county SAME codes and
realistic lat/lon inside each county; ~20 broadcast_tx; mix of backup_power values); clients/nws.py (User-Agent from config,
GeoJSON parsing to an Alert model, handles null geometry); services/matching.py (polygon STIntersects with ReorientObject
fallback, else SAME-code match via OPENJSON); replay/synthetic_derecho_ohio_valley.json (~60 alerts over 4 simulated hours
in NWS GeoJSON shape, mix of polygon and zone-only, events: Severe Thunderstorm Warning, Tornado Warning, Flash Flood Warning,
High Wind Warning) and jobs/replay.py honoring REPLAY_SPEED. Tests for matching, including an inside-out polygon case.
```

**Phase 5 — Decision pipeline**
```
Read docs/SPEC.md §2.3 loop and §2.7 threshold table. Implement services/decisions.py and jobs/ingest.py:
for each new/updated alert, match sites, build site_impact state per §2.7, call DecisionClient concurrently, apply the
threshold policy (load auto_threshold from the active policy row), and persist to dbo.decisions with request/response JSON.
Add API routes: GET /api/decisions?status=, POST /api/decisions/{id}/approve, POST /api/decisions/{id}/override
(overrides also append to eval/cases/from_reviews.jsonl). Unit-test every threshold rule.
```

**Phase 6 — LLM generate + verify**
```
Read docs/SPEC.md §2.7 (briefing_grounded) and §2.8. Implement clients/llm.py (OpenAI SDK, Entra token provider, Responses API,
JSON schema output) and services/briefings.py: trigger rules, generate noc_briefing/customer_notice/onair_crawl, verify with
Decision 1.1 briefing_grounded, regenerate once with the failing feedback, else mark FLAGGED. Persist to dbo.briefings with tokens
and latency. Add a test that injects an ungrounded claim ("winds of 120 mph" not in the alert) and asserts it is caught (mock the
Decision response) and a live smoke test behind a pytest marker.
```

**Phase 7 — UI**
```
Read docs/SPEC.md §2.2 and §2.13. Build the HTMX + Jinja UI served by FastAPI: Leaflet map (sites colored by latest action;
alert polygons), decision feed (auto-refresh every 3 s), review queue with approve/override, briefings tab with groundedness
badges, photo upload (calls photo_check), economics panel from dbo.v_economics plus configurable prices, admin page with
auto-threshold slider (writes a new policy version) and replay controls. Clean, dark "ops console" styling, no build step.
Footer disclaimer from §2.10.
```

**Phase 8 — Eval + deploy**
```
Read docs/SPEC.md §2.11 and §7. Create eval/cases/stormdesk_labeled.jsonl with 80 cases (state + expected action;
10 should be cannot_tell) and eval/run_eval.py producing the full report (accuracy, macro-F1, confusion matrix, run-twice
stability, calibration deciles, threshold trade-off table at 0.70/0.80/0.85/0.90/0.95, p50/p95 latency, optional GPT-6.2 Sol
JSON baseline behind --baseline). Then run azd deploy, verify /healthz and the ingest job execution in Azure, and update README
with the demo script.
```

---

## 10. References

- Deploy and use Microsoft-Decision-1.1 (Microsoft Learn): https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision
- Microsoft-Decision-1.1 model card: https://ai.azure.com/catalog/models/Microsoft-Decision-1.1
- Designing Systems with Microsoft Decision 1.1 (Foundry blog): https://techcommunity.microsoft.com/blog/azure-ai-foundry-blog/designing-systems-with-microsoft-decision-1-1-in-microsoft-foundry/4570228
- Same harness, new model: Decision-1 → 1.1 eval write-up: https://techcommunity.microsoft.com/blog/azure-ai-foundry-blog/same-harness-new-model-how-microsoft-decision-1-1-improved-our-agent%E2%80%99s-decisions/4577926
- GPT-6.2 Sol model card: https://ai.azure.com/catalog/models/gpt-6.2-sol
- MAI-Transcribe in Azure Speech: https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-transcribe
- NWS API: https://www.weather.gov/documentation/services-web-api
