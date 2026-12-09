---
agent: agent
description: "StormDesk Phase 2 — Infrastructure"
---

Read docs/SPEC.md §2.3, §2.4, §2.6 (managed identity user), §5. Create azure.yaml and Bicep under infra/ for:
user-assigned managed identity; Log Analytics + App Insights; ACR (Basic); Azure SQL logical server with Entra-only auth
(admin = the deploying user, passed as a parameter) and a serverless GP database 'stormdesk' with auto-pause 60;
a Microsoft Foundry (AIServices) account + project with two model deployments: 'decision-11' (model Microsoft-Decision-1.1,
format Microsoft, version 1, sku GlobalStandard, capacity param) and 'gpt-62-sol' (model gpt-6.2-sol, sku GlobalStandard);
Container Apps environment, app 'api' (ingress external, port 8000) and a Container Apps Job 'ingest-job' with cron '*/2 * * * *';
role assignments: Cognitive Services User on the Foundry account, AcrPull on ACR.
Add an azd postprovision hook (pwsh and bash) that connects with the deploying user's Entra token, creates the contained user
for the managed identity, and runs db/migrations then db/seed. Output only non-secret values. Run `az bicep build` to validate.
