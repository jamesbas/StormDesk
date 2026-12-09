-- Decision 1.1 policies (docs/SPEC.md §2.7). The questions_json values are the exact
-- "questions" objects sent to Decision 1.1; this file is the only place question text lives.
--
-- Idempotent, applied by infra/hooks/db_bootstrap.py after db/migrations:
--   * a (name, version) row is inserted once and never rewritten (policy versions are immutable);
--   * if this file's JSON differs from an existing row, the script fails: add a new version instead;
--   * a newly inserted version becomes the active one when it is the highest version of that
--     policy (so adding site_impact v2 here rolls it out on the next deploy); otherwise the
--     currently active version (possibly an admin-slider version) stays active.
-- auto_threshold: site_impact = AUTO_THRESHOLD (0.85); briefing_grounded = GROUNDED_THRESHOLD (0.80);
-- photo_check has no threshold in the SPEC (its results are never auto-executed), 0.85 by convention.
--
-- site_impact v2 (2026-12-08, after the first live eval): v1's info_sufficient had no criteria and
-- Decision 1.1 scored it 0.07-0.63 for every case, so the §2.7 "info_sufficient < 0.6 -> REVIEW"
-- gate sent 76/80 eval cases to review. v2 gives info_sufficient explicit true/false criteria and
-- makes the action criteria operational (criticality scale, which backup counts as long-duration).

SET NOCOUNT ON;
IF OBJECT_ID(N'dbo.decision_policies', N'U') IS NULL
    THROW 50001, N'dbo.decision_policies does not exist; apply db/migrations/001_schema.sql (Phase 4) first.', 1;
GO

SET NOCOUNT ON;
DECLARE @seed TABLE (
    name           VARCHAR(50)   NOT NULL,
    version        INT           NOT NULL,
    auto_threshold DECIMAL(4,3)  NOT NULL,
    questions_json NVARCHAR(MAX) NOT NULL
);

INSERT INTO @seed (name, version, auto_threshold, questions_json) VALUES
('site_impact', 1, 0.850, N'{
  "action": {
    "type": "choice",
    "instructions": "Which operational action should the network operations center take for this site right now? Prefer the least disruptive action that adequately protects service. Choose cannot_tell if the alert text does not describe a hazard type or the site data is insufficient.",
    "criteria": {
      "no_action": "Hazard is unlikely to affect this site''s power or structure",
      "monitor": "Some risk; watch telemetry, no field action yet",
      "prestage_generator": "Commercial power loss is likely and site lacks long-duration backup",
      "dispatch_crew": "Physical damage or extended outage is likely and the site is critical; dispatch after the hazard passes",
      "cannot_tell": "Not enough information to choose responsibly"
    }
  },
  "impact": {
    "type": "score",
    "instructions": "How severe is the expected service impact at this site?",
    "criteria": [
      "Negligible",
      "Minor degradation",
      "Site outage likely",
      "Extended outage or structural damage likely"
    ]
  },
  "power_loss": {
    "type": "noul",
    "instructions": "Is commercial power loss at this site likely during this alert?",
    "criteria": {
      "true": "Wind, ice, or flooding sufficient to down distribution lines near the site",
      "false": "Hazard unlikely to interrupt distribution power"
    }
  },
  "info_sufficient": {
    "type": "noul",
    "instructions": "Does the supplied alert and site data contain enough information to make this decision without a human?"
  }
}'),
('site_impact', 2, 0.850, N'{
  "action": {
    "type": "choice",
    "instructions": "Which operational action should the network operations center take for this site right now? Apply the criteria to the alert and site data. Site criticality runs from 1 (low) to 4 (critical). backup_power generator_fixed is long-duration backup; battery_4h and none are not. If two actions fit equally, choose the less disruptive one. Choose cannot_tell if the alert describes no weather hazard, its reports conflict, or the site''s backup_power, criticality or location relative to the warning is missing.",
    "criteria": {
      "no_action": "The hazard cannot interrupt this site''s power or damage its structure, for example fog, heat, frost or air quality",
      "monitor": "Power or structure could be affected, but commercial power loss is not likely or the site has generator_fixed backup, and damage at a critical site is not likely; watch telemetry",
      "prestage_generator": "Commercial power loss is likely (the alert expects outages, destructive winds or significant icing), the site''s backup_power is none or battery_4h, and the site is not critical",
      "dispatch_crew": "The site is critical (criticality 4) and physical damage or an extended outage is likely, for example a confirmed tornado, observed destructive winds or flooding at a flood-zone site; dispatch after the hazard passes",
      "cannot_tell": "Not enough information to choose responsibly"
    }
  },
  "impact": {
    "type": "score",
    "instructions": "How severe is the expected service impact at this site?",
    "criteria": [
      "Negligible",
      "Minor degradation",
      "Site outage likely",
      "Extended outage or structural damage likely"
    ]
  },
  "power_loss": {
    "type": "noul",
    "instructions": "Is commercial power loss at this site likely during this alert?",
    "criteria": {
      "true": "Wind, ice, or flooding sufficient to down distribution lines near the site",
      "false": "Hazard unlikely to interrupt distribution power"
    }
  },
  "info_sufficient": {
    "type": "noul",
    "instructions": "Does the supplied alert and site data contain enough information to make this decision without a human?",
    "criteria": {
      "true": "The alert describes a specific weather hazard or condition, and the site''s backup_power, criticality and location relative to the warning are all known",
      "false": "The alert is a test, administrative, outlook or follow-up message, its text is missing, truncated or contradictory, or the site''s backup_power, criticality or location relative to the warning is missing"
    }
  }
}'),
('photo_check', 1, 0.850, N'{
  "damage": {
    "type": "noul",
    "instructions": "Does the photo show visible structural damage to the tower, antennas, cabinet, or shelter?"
  },
  "flooding": {
    "type": "noul",
    "instructions": "Does the photo show standing water at or near the equipment cabinet or shelter?"
  },
  "downed_line": {
    "type": "noul",
    "instructions": "Does the photo show a downed or sagging power line or a fallen tree on lines?"
  },
  "severity": {
    "type": "score",
    "instructions": "How severe is the visible damage?",
    "criteria": [
      "None visible",
      "Cosmetic",
      "Functional impact likely",
      "Site unsafe / major damage"
    ]
  },
  "usable": {
    "type": "choice",
    "instructions": "Is this photo usable for assessment?",
    "criteria": {
      "usable": "Clear view of site equipment",
      "unusable": "Blurry, dark, or does not show site equipment",
      "cannot_tell": "Unclear"
    }
  }
}'),
('briefing_grounded', 1, 0.800, N'{
  "grounded": {
    "type": "noul",
    "instructions": "Is every factual claim in generated_briefing supported by source_alert or site_summary?",
    "criteria": {
      "true": "All claims are supported",
      "false": "At least one claim is unsupported or contradicts the sources"
    }
  },
  "tone_ok": {
    "type": "noul",
    "instructions": "Is the briefing calm, factual, and free of speculation about injuries or blame?"
  },
  "actionable": {
    "type": "score",
    "instructions": "How actionable is this briefing for an on-shift NOC engineer?",
    "criteria": [
      "Not actionable",
      "Somewhat",
      "Actionable",
      "Highly actionable"
    ]
  }
}');

-- Normalize line endings so the immutability check is independent of git autocrlf.
UPDATE @seed SET questions_json = REPLACE(questions_json, NCHAR(13), N'');

IF EXISTS (SELECT 1 FROM @seed WHERE ISJSON(questions_json) = 0)
    THROW 50002, N'policies.sql contains invalid questions_json.', 1;

IF EXISTS (
    SELECT 1
    FROM @seed AS s
    JOIN dbo.decision_policies AS p ON p.name = s.name AND p.version = s.version
    WHERE p.questions_json <> s.questions_json
)
    THROW 50003, N'A seeded policy version differs from the existing row with that version number (a seeded version was edited, or the admin slider already used the number). Seed the next free version number instead.', 1;

DECLARE @inserted TABLE (name VARCHAR(50) NOT NULL, version INT NOT NULL);

INSERT INTO dbo.decision_policies (name, version, questions_json, auto_threshold, is_active)
OUTPUT INSERTED.name, INSERTED.version INTO @inserted
SELECT s.name, s.version, s.questions_json, s.auto_threshold, 0
FROM @seed AS s
WHERE NOT EXISTS (
    SELECT 1 FROM dbo.decision_policies AS p WHERE p.name = s.name AND p.version = s.version
);

-- Activate the newest inserted version when it is the policy's highest version, or when the
-- policy has no active version at all (first seed).
UPDATE p
SET is_active = CASE WHEN p.version = n.version THEN 1 ELSE 0 END
FROM dbo.decision_policies AS p
JOIN (SELECT name, MAX(version) AS version FROM @inserted GROUP BY name) AS n ON n.name = p.name
WHERE n.version = (SELECT MAX(x.version) FROM dbo.decision_policies AS x WHERE x.name = n.name)
   OR NOT EXISTS (SELECT 1 FROM dbo.decision_policies AS a WHERE a.name = n.name AND a.is_active = 1);
