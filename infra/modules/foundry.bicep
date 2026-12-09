targetScope = 'resourceGroup'

@description('Foundry (AIServices) account name; also used as the custom subdomain.')
param accountName string

param projectName string = 'stormdesk'
param location string = resourceGroup().location
param tags object = {}

@description('Deployment name the app sends as body.model (SPEC §2.7).')
param decisionDeploymentName string = 'decision-11'

@description('GlobalStandard capacity for Microsoft-Decision-1.1.')
@minValue(1)
param decisionCapacity int

@description('Deployment name for GPT-6.2 Sol (SPEC §2.8).')
param llmDeploymentName string = 'gpt-62-sol'

@description('GlobalStandard capacity for gpt-6.2-sol.')
@minValue(1)
param llmCapacity int

@description('gpt-6.2-sol model version (verified via `az cognitiveservices model list`, 2026-12-08).')
param llmModelVersion string = '2026-11-17'

@description('Principals granted Cognitive Services User (data-plane inference).')
param inferencePrincipals array

var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908'

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: accountName
  location: location
  tags: tags
  kind: 'AIServices'
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: accountName
    allowProjectManagement: true
    disableLocalAuth: true // Entra ID only; no API keys
    publicNetworkAccess: 'Enabled'
    networkAcls: { defaultAction: 'Allow' }
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: account
  name: projectName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  // The account accepts one write at a time; parallel project + deployment writes fail with
  // RequestConflict, so create the project after both deployments.
  dependsOn: [llmDeployment]
  properties: {
    displayName: 'StormDesk'
    description: 'Severe-weather impact desk (Decision 1.1 + GPT-6.2 Sol demo).'
  }
}

resource decisionDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: account
  name: decisionDeploymentName
  sku: {
    name: 'GlobalStandard'
    capacity: decisionCapacity
  }
  properties: {
    model: {
      format: 'Microsoft'
      name: 'Microsoft-Decision-1.1'
      version: '1'
    }
  }
}

// Deployments on one account must be created sequentially.
resource llmDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: account
  name: llmDeploymentName
  dependsOn: [decisionDeployment]
  sku: {
    name: 'GlobalStandard'
    capacity: llmCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: 'gpt-6.2-sol'
      version: llmModelVersion
    }
  }
}

resource inferenceRoles 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for p in inferencePrincipals: {
    name: guid(account.id, p.principalId, cognitiveServicesUserRoleId)
    scope: account
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', cognitiveServicesUserRoleId)
      principalId: p.principalId
      principalType: p.principalType
    }
  }
]

output accountName string = account.name
output projectName string = project.name
@description('Decision 1.1 base URL; the client POSTs to {this}/providers/microsoft/v1/systemone.')
output foundryEndpoint string = 'https://${account.properties.customSubDomainName}.services.ai.azure.com'
// OpenAI-compatible v1 endpoint for the Responses API, per Microsoft Learn:
// https://learn.microsoft.com/azure/foundry/openai/api-version-lifecycle#code-changes
output llmBaseUrl string = 'https://${account.properties.customSubDomainName}.openai.azure.com/openai/v1/'
output speechEndpoint string = 'https://${account.properties.customSubDomainName}.cognitiveservices.azure.com'
output decisionDeploymentName string = decisionDeployment.name
output llmDeploymentName string = llmDeployment.name
