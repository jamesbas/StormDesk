-- Photo checks as first-class Decision calls + latency percentiles (docs/SPEC.md §2.2 items 5, 6).
--
-- * dbo.photo_checks gains the fifth answer (usable), token usage, and the request (image redacted).
-- * dbo.v_economics counts photo checks as Decision calls.
-- * dbo.v_latency gives p50/p95 per call type for the economics panel.

ALTER TABLE dbo.photo_checks ADD
  usable       VARCHAR(20) NULL,                     -- usable | unusable | cannot_tell
  input_tokens INT NULL,
  request_json NVARCHAR(MAX) NULL;
GO

CREATE OR ALTER VIEW dbo.v_economics AS
SELECT 'decision' AS call_type, COUNT(*) AS calls, AVG(CAST(latency_ms AS FLOAT)) AS avg_ms,
       COALESCE(SUM(input_tokens), 0) AS in_tokens, 0 AS out_tokens
FROM (
  SELECT latency_ms, input_tokens FROM dbo.decisions
  UNION ALL
  SELECT latency_ms, input_tokens FROM dbo.photo_checks
) AS decision_calls
UNION ALL
SELECT 'llm', COUNT(llm_latency_ms), AVG(CAST(llm_latency_ms AS FLOAT)),
       COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0)
FROM dbo.briefings
UNION ALL
SELECT 'llm_avoided', COUNT(*), NULL, 0, 0 FROM dbo.briefing_triggers WHERE triggered = 0;
GO

CREATE OR ALTER VIEW dbo.v_latency AS
SELECT DISTINCT 'decision' AS call_type,
       PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY latency_ms) OVER () AS p50_ms,
       PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms) OVER () AS p95_ms
FROM (
  SELECT latency_ms FROM dbo.decisions
  UNION ALL
  SELECT latency_ms FROM dbo.photo_checks WHERE latency_ms IS NOT NULL
) AS decision_calls
UNION ALL
SELECT DISTINCT 'llm',
       PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY llm_latency_ms) OVER (),
       PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY llm_latency_ms) OVER ()
FROM dbo.briefings WHERE llm_latency_ms IS NOT NULL;
GO
