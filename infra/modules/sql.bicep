targetScope = 'resourceGroup'

@description('Globally unique logical server name.')
param serverName string

param databaseName string = 'stormdesk'
param location string = resourceGroup().location
param tags object = {}

@description('Entra admin: the db-init bootstrap identity. Object ID for User/Group, client ID for Application (managed identity).')
param adminSid string

@description('Display/login name recorded for the Entra admin.')
param adminLogin string

@allowed(['User', 'Group', 'Application'])
param adminPrincipalType string = 'Application'

@description('Subnet for the SQL private endpoint.')
param privateEndpointSubnetId string

@description('privatelink.database.windows.net zone linked to the VNet.')
param privateDnsZoneId string

@description('Serverless max vCores (SPEC §2.4: 1–2 vCore).')
@allowed([1, 2])
param maxVCores int = 2

@description('Auto-pause delay in minutes (SPEC §2.4: 60).')
param autoPauseDelayMinutes int = 60

var administrator = {
  administratorType: 'ActiveDirectory'
  login: adminLogin
  sid: adminSid
  principalType: adminPrincipalType
  tenantId: tenant().tenantId
}

// Entra-only authentication; no SQL logins or passwords exist on this server. Public network
// access is Disabled (MCAPSGov SFI-NS2.2.1 enforces it); apps connect via the private endpoint.
resource sqlServer 'Microsoft.Sql/servers@2023-08-01' = {
  name: serverName
  location: location
  tags: tags
  properties: {
    minimalTlsVersion: '1.2'
    publicNetworkAccess: 'Disabled'
    administrators: union(administrator, { azureADOnlyAuthentication: true })
  }
}

// The server property above applies only at creation; this child resource also updates the admin
// on an existing server.
resource entraAdmin 'Microsoft.Sql/servers/administrators@2023-08-01' = {
  parent: sqlServer
  name: 'ActiveDirectory'
  properties: {
    administratorType: administrator.administratorType
    login: administrator.login
    sid: administrator.sid
    tenantId: administrator.tenantId
  }
}

resource entraOnly 'Microsoft.Sql/servers/azureADOnlyAuthentications@2023-08-01' = {
  parent: sqlServer
  name: 'Default'
  dependsOn: [entraAdmin]
  properties: { azureADOnlyAuthentication: true }
}

resource database 'Microsoft.Sql/servers/databases@2023-08-01' = {
  parent: sqlServer
  name: databaseName
  location: location
  tags: tags
  sku: {
    name: 'GP_S_Gen5'
    tier: 'GeneralPurpose'
    family: 'Gen5'
    capacity: maxVCores
  }
  properties: {
    autoPauseDelay: autoPauseDelayMinutes
    minCapacity: json('0.5')
    maxSizeBytes: 34359738368 // 32 GB
    zoneRedundant: false
    requestedBackupStorageRedundancy: 'Local'
  }
}

resource privateEndpoint 'Microsoft.Network/privateEndpoints@2025-05-01' = {
  name: 'pe-${serverName}'
  location: location
  tags: tags
  properties: {
    subnet: { id: privateEndpointSubnetId }
    privateLinkServiceConnections: [
      {
        name: 'sql'
        properties: {
          privateLinkServiceId: sqlServer.id
          groupIds: ['sqlServer']
        }
      }
    ]
  }
}

resource privateDnsGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2025-05-01' = {
  parent: privateEndpoint
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [
      { name: 'sql', properties: { privateDnsZoneId: privateDnsZoneId } }
    ]
  }
}

output serverName string = sqlServer.name
output serverFqdn string = sqlServer.properties.fullyQualifiedDomainName
output databaseName string = database.name
