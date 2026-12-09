-- Briefing cost guard and LLM-call accounting (docs/SPEC.md §2.8, §2.2 economics panel).
--
-- * dbo.briefing_triggers: one row per alert recording whether GPT-6.2 Sol was called and why.
--   Rows with triggered = 0 are the "LLM calls avoided".
-- * dbo.v_economics: dbo.briefings stores one row per briefing kind (three per LLM call), and only
--   the first row of each LLM call carries llm_latency_ms/tokens, so count LLM calls with
--   COUNT(llm_latency_ms) instead of COUNT(*). Token sums are 0 (not NULL) before any calls.

CREATE TABLE dbo.briefing_triggers (
  alert_id         VARCHAR(200) NOT NULL PRIMARY KEY REFERENCES dbo.alerts(alert_id),
  triggered        BIT NOT NULL,
  reason           VARCHAR(20) NOT NULL,              -- manual | impact_threshold | below_threshold | no_decisions
  max_impact_score DECIMAL(5,3) NULL,
  created_utc      DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
  updated_utc      DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
);
GO

CREATE OR ALTER VIEW dbo.v_economics AS
SELECT 'decision' AS call_type, COUNT(*) AS calls, AVG(CAST(latency_ms AS FLOAT)) AS avg_ms,
       COALESCE(SUM(input_tokens), 0) AS in_tokens, 0 AS out_tokens FROM dbo.decisions
UNION ALL
SELECT 'llm', COUNT(llm_latency_ms), AVG(CAST(llm_latency_ms AS FLOAT)),
       COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
FROM dbo.briefings
UNION ALL
SELECT 'llm_avoided', COUNT(*), NULL, 0, 0 FROM dbo.briefing_triggers WHERE triggered = 0;
GO
