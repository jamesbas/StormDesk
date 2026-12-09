targetScope = 'resourceGroup'

param logAnalyticsName string
param appInsightsName string
param location string = resourceGroup().location
param tags object = {}

@description('Principal IDs granted Monitoring Metrics Publisher so they can send telemetry with Entra auth.')
param telemetryPublisherPrincipals array = []

var monitoringMetricsPublisherRoleId = '3913510d-42f4-4e42-8a64-420c390055eb'

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2025-07-01' = {
  name: logAnalyticsName
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

// Local (instrumentation-key) auth is disabled: telemetry must be sent with an Entra token,
// so the connection string is an address, not a credential.
resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: appInsightsName
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
    DisableLocalAuth: true
  }
}

resource publisherRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for p in telemetryPublisherPrincipals: {
    name: guid(appInsights.id, p.principalId, monitoringMetricsPublisherRoleId)
    scope: appInsights
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringMetricsPublisherRoleId)
      principalId: p.principalId
      principalType: p.principalType
    }
  }
]

output logAnalyticsId string = logAnalytics.id
output logAnalyticsName string = logAnalytics.name
output appInsightsName string = appInsights.name
output appInsightsConnectionString string = appInsights.properties.ConnectionString
