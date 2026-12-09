-- StormDesk schema v1 (docs/SPEC.md §2.6). Applied once by infra/hooks/db_bootstrap.py; never
-- edit after it has been applied (add 002_*.sql instead).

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
-- SAME-code matching path (zone-only alerts).
CREATE INDEX ix_sites_county_fips ON dbo.sites(county_fips);
GO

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
GO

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
GO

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
-- Idempotency (SPEC §2.12): one decision per (alert, site, policy version).
CREATE UNIQUE INDEX uq_decisions_alert_site_policy ON dbo.decisions(alert_id, site_id, policy_id)
  WHERE alert_id IS NOT NULL AND site_id IS NOT NULL;
GO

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
GO

CREATE TABLE dbo.photo_checks (
  check_id BIGINT IDENTITY PRIMARY KEY, site_id INT NULL,
  blob_name NVARCHAR(300) NULL, response_json NVARCHAR(MAX) NOT NULL,
  damage_prob DECIMAL(5,4), flooding_prob DECIMAL(5,4), downed_line_prob DECIMAL(5,4),
  severity_score DECIMAL(5,3), latency_ms INT, created_utc DATETIME2 DEFAULT SYSUTCDATETIME()
);
GO

-- Economics view
CREATE VIEW dbo.v_economics AS
SELECT 'decision' AS call_type, COUNT(*) AS calls, AVG(CAST(latency_ms AS FLOAT)) AS avg_ms,
       SUM(COALESCE(input_tokens,0)) AS in_tokens, 0 AS out_tokens FROM dbo.decisions
UNION ALL
SELECT 'llm', COUNT(*), AVG(CAST(llm_latency_ms AS FLOAT)), SUM(COALESCE(input_tokens,0)), SUM(COALESCE(output_tokens,0))
FROM dbo.briefings;
GO
