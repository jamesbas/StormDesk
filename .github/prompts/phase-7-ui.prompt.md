---
agent: agent
description: "StormDesk Phase 7 — UI"
---

Read docs/SPEC.md §2.2 and §2.13. Build the HTMX + Jinja UI served by FastAPI: Leaflet map (sites colored by latest action;
alert polygons), decision feed (auto-refresh every 3 s), review queue with approve/override, briefings tab with groundedness
badges, photo upload (calls photo_check), economics panel from dbo.v_economics plus configurable prices, admin page with
auto-threshold slider (writes a new policy version) and replay controls. Clean, dark "ops console" styling, no build step.
Footer disclaimer from §2.10.
