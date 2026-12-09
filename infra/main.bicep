// StormDesk infrastructure (docs/SPEC.md §2.3, §2.4). Provisioned with `azd provision` / `azd up`.
targetScope = 'subscription'

@minLength(1)
@maxLength(64)
@description('azd environment name; the resource group is rg-<environmentName> (e.g. stormdesk-demo -> rg-stormdesk-demo).')
param environmentName string

@description('Region for all resources. Limited to regions where both Microsoft-Decision-1.1 and gpt-6.2-sol are on GlobalStandard (verified 2026-12-08; eastus2 lacks gpt-6.2-sol).')
@allowed([
  'australiaeast'
  'canadaeast'
  'centralus'
  'eastus'
  'francecentral'
  'germanywestcentral'
  'japaneast'
  'northcentralus'
  'southcentralus'
  'swedencentral'
  'uksouth'
  'westus'
  'westus3'
])
@metadata({ azd: { type: 'location' } })
param location string

@description('Object ID of the deploying principal (azd sets AZURE_PRINCIPAL_ID); gets data-plane roles for local dev.')
param principalId string

@allowed(['User', 'Group', 'Application'])
param principalType string = 'User'

@description('Grant the deploying principal Cognitive Services User + Monitoring Metrics Publisher for local dev.')
param grantDeployerDataAccess bool = true

@description('Require Microsoft Entra sign-in (Container Apps built-in auth) for the console.')
param enableConsoleAuth bool = true

@description('Extra Entra user object IDs allowed into the console, comma-separated (the deployer is always allowed).')
param consoleUserObjectIds string = ''

@minValue(1)
param decisionCapacity int = 100

@minValue(1)
param llmCapacity int = 50

param llmModelVersion string = '2026-11-17'

@description('NWS requires a contact User-Agent (SPEC §2.10).')
param nwsUserAgent string = ''

param nwsAreas string = 'OH,IN,KY,WV,PA'

param apiExists bool = false
param ingestJobExists bool = false

var resourceToken = toLower(uniqueString(subscription().id, environmentName, location))
var tags = {
  'azd-env-name': environmentName
  project: 'stormdesk'
}

var roleAssignmentPrincipalType = principalType == 'Application' ? 'ServicePrincipal' : principalType
var deployerPrincipals = grantDeployerDataAccess && !empty(principalId)
  ? [{ principalId: principalId, principalType: roleAssignmentPrincipalType }]
  : []

resource rg 'Microsoft.Resources/resourceGroups@2025-04-01' = {
  name: 'rg-${environmentName}'
  location: location
  tags: tags
}

module identity 'modules/identity.bicep' = {
  name: 'identity'
  scope: rg
  params: {
    name: 'id-stormdesk'
    location: location
    tags: tags
  }
}

var miPrincipals = [{ principalId: identity.outputs.principalId, principalType: 'ServicePrincipal' }]

// SQL Entra admin. Only the db-init job uses it (SQL is private, so the deployer's laptop cannot
// reach it); the app identity gets reader/writer/EXECUTE from that job.
module sqlAdminIdentity 'modules/identity.bicep' = {
  name: 'sql-admin-identity'
  scope: rg
  params: {
    name: 'id-stormdesk-sqladmin'
    location: location
    tags: tags
  }
}

module network 'modules/network.bicep' = {
  name: 'network'
  scope: rg
  params: {
    vnetName: 'vnet-${resourceToken}'
    location: location
    tags: tags
  }
}

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  scope: rg
  params: {
    logAnalyticsName: 'log-${resourceToken}'
    appInsightsName: 'appi-${resourceToken}'
    location: location
    tags: tags
    telemetryPublisherPrincipals: concat(miPrincipals, deployerPrincipals)
  }
}

module registry 'modules/registry.bicep' = {
  name: 'registry'
  scope: rg
  params: {
    name: 'cr${resourceToken}'
    location: location
    tags: tags
    pullPrincipalId: identity.outputs.principalId
  }
}

module sql 'modules/sql.bicep' = {
  name: 'sql'
  scope: rg
  params: {
    serverName: 'sql-${resourceToken}'
    databaseName: 'stormdesk'
    location: location
    tags: tags
    adminSid: sqlAdminIdentity.outputs.clientId
    adminLogin: sqlAdminIdentity.outputs.name
    adminPrincipalType: 'Application'
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    privateDnsZoneId: network.outputs.sqlPrivateDnsZoneId
  }
}

module foundry 'modules/foundry.bicep' = {
  name: 'foundry'
  scope: rg
  params: {
    accountName: 'ais-stormdesk-${resourceToken}'
    projectName: 'stormdesk'
    location: location
    tags: tags
    decisionCapacity: decisionCapacity
    llmCapacity: llmCapacity
    llmModelVersion: llmModelVersion
    inferencePrincipals: concat(miPrincipals, deployerPrincipals)
  }
}

var appSettings = {
  FOUNDRY_ENDPOINT: foundry.outputs.foundryEndpoint
  DECISION_DEPLOYMENT: foundry.outputs.decisionDeploymentName
  LLM_DEPLOYMENT: foundry.outputs.llmDeploymentName
  LLM_BASE_URL: foundry.outputs.llmBaseUrl
  SPEECH_ENDPOINT: foundry.outputs.speechEndpoint
  SPEECH_MODEL: 'MAI-Transcribe-2'
  SQL_SERVER: sql.outputs.serverFqdn
  SQL_DATABASE: sql.outputs.databaseName
  NWS_USER_AGENT: empty(nwsUserAgent) ? '(stormdesk-demo, ops@contoso.example)' : nwsUserAgent
  NWS_AREAS: nwsAreas
  APPLICATIONINSIGHTS_CONNECTION_STRING: monitoring.outputs.appInsightsConnectionString
}

module containerApps 'modules/containerapps.bicep' = {
  name: 'containerapps'
  scope: rg
  params: {
    environmentName: 'cae-${resourceToken}'
    location: location
    tags: tags
    logAnalyticsWorkspaceId: monitoring.outputs.logAnalyticsId
    registryLoginServer: registry.outputs.loginServer
    identityId: identity.outputs.id
    identityClientId: identity.outputs.clientId
    infrastructureSubnetId: network.outputs.acaSubnetId
    sqlAdminIdentityId: sqlAdminIdentity.outputs.id
    sqlAdminIdentityClientId: sqlAdminIdentity.outputs.clientId
    appIdentityName: identity.outputs.name
    appSettings: appSettings
    apiExists: apiExists
    ingestJobExists: ingestJobExists
  }
}

var consoleUsers = union(
  empty(principalId) ? [] : [principalId],
  filter(map(split(consoleUserObjectIds, ','), id => trim(id)), id => !empty(id))
)

module consoleAuth 'modules/auth.bicep' = if (enableConsoleAuth) {
  name: 'console-auth'
  scope: rg
  params: {
    containerAppName: containerApps.outputs.apiName
    appFqdn: containerApps.outputs.apiFqdn
    appUniqueName: 'stormdesk-console-${environmentName}-${resourceToken}'
    appDisplayName: 'StormDesk console (${environmentName})'
    allowedUserObjectIds: consoleUsers
  }
}

// Outputs become azd env values (`azd env get-values`). Names, endpoints and IDs only — no secrets.
// The App Insights connection string is not a credential: local auth is disabled on the component.
output AZURE_TENANT_ID string = tenant().tenantId
output AZURE_RESOURCE_GROUP string = rg.name
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = registry.outputs.loginServer
output AZURE_CONTAINER_REGISTRY_NAME string = registry.outputs.name
output AZURE_CONTAINER_APPS_ENVIRONMENT_NAME string = containerApps.outputs.environmentName
output AZURE_MANAGED_IDENTITY_NAME string = identity.outputs.name
output AZURE_MANAGED_IDENTITY_CLIENT_ID string = identity.outputs.clientId
output AZURE_FOUNDRY_ACCOUNT_NAME string = foundry.outputs.accountName
output AZURE_FOUNDRY_PROJECT_NAME string = foundry.outputs.projectName
output AZURE_SQL_SERVER_NAME string = sql.outputs.serverName
output AZURE_SQL_ADMIN_IDENTITY_NAME string = sqlAdminIdentity.outputs.name
output DB_INIT_JOB_NAME string = containerApps.outputs.dbInitJobName
output CONSOLE_AUTH_CLIENT_ID string = enableConsoleAuth ? consoleAuth!.outputs.clientId : ''
output FOUNDRY_ENDPOINT string = appSettings.FOUNDRY_ENDPOINT
output DECISION_DEPLOYMENT string = appSettings.DECISION_DEPLOYMENT
output LLM_DEPLOYMENT string = appSettings.LLM_DEPLOYMENT
output LLM_BASE_URL string = appSettings.LLM_BASE_URL
output SPEECH_ENDPOINT string = appSettings.SPEECH_ENDPOINT
output SPEECH_MODEL string = appSettings.SPEECH_MODEL
output SQL_SERVER string = appSettings.SQL_SERVER
output SQL_DATABASE string = appSettings.SQL_DATABASE
output NWS_USER_AGENT string = appSettings.NWS_USER_AGENT
output NWS_AREAS string = appSettings.NWS_AREAS
output APPLICATIONINSIGHTS_CONNECTION_STRING string = appSettings.APPLICATIONINSIGHTS_CONNECTION_STRING
output API_URL string = containerApps.outputs.apiUrl
output INGEST_JOB_NAME string = containerApps.outputs.ingestJobName
