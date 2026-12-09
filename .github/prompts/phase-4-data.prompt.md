---
agent: agent
description: "StormDesk Phase 4 — Data, matching, replay"
---

Read docs/SPEC.md §2.6, §2.10. Implement db/migrations/001_schema.sql; a generator script producing
db/seed/sites_contoso.csv (~500 fictional sites across OH, IN, KY, WV, PA with valid 6-digit county SAME codes and
realistic lat/lon inside each county; ~20 broadcast_tx; mix of backup_power values); clients/nws.py (User-Agent from config,
GeoJSON parsing to an Alert model, handles null geometry); services/matching.py (polygon STIntersects with ReorientObject
fallback, else SAME-code match via OPENJSON); replay/synthetic_derecho_ohio_valley.json (~60 alerts over 4 simulated hours
in NWS GeoJSON shape, mix of polygon and zone-only, events: Severe Thunderstorm Warning, Tornado Warning, Flash Flood Warning,
High Wind Warning) and jobs/replay.py honoring REPLAY_SPEED. Tests for matching, including an inside-out polygon case.
