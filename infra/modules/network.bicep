targetScope = 'resourceGroup'

// Private networking for Azure SQL. The MCAPSGov policy "SFI-NS2.2.1 Secure PaaS Resources -
// SQL DB servers" forces publicNetworkAccess = Disabled, so SQL is reached through a private
// endpoint from a VNet-integrated Container Apps environment.

param vnetName string
param location string = resourceGroup().location
param tags object = {}

param addressPrefix string = '10.40.0.0/16'
@description('Container Apps workload-profiles environment subnet (min /27, delegated).')
param acaSubnetPrefix string = '10.40.0.0/27'
param privateEndpointSubnetPrefix string = '10.40.1.0/28'

// Workload-profile environments: external ingress arrives on the infrastructure public IP, but
// allow HTTP(S) explicitly so the NSG never blocks it. Default rules cover VNet and outbound.
resource acaNsg 'Microsoft.Network/networkSecurityGroups@2025-05-01' = {
  name: 'nsg-${vnetName}-aca'
  location: location
  tags: tags
  properties: {
    securityRules: [
      {
        name: 'allow-https-inbound'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'Internet'
          sourcePortRange: '*'
          destinationAddressPrefix: acaSubnetPrefix
          destinationPortRanges: ['80', '443']
        }
      }
    ]
  }
}

resource peNsg 'Microsoft.Network/networkSecurityGroups@2025-05-01' = {
  name: 'nsg-${vnetName}-pe'
  location: location
  tags: tags
  properties: { securityRules: [] }
}

resource vnet 'Microsoft.Network/virtualNetworks@2025-05-01' = {
  name: vnetName
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [addressPrefix] }
    subnets: [
      {
        name: 'snet-aca'
        properties: {
          addressPrefix: acaSubnetPrefix
          networkSecurityGroup: { id: acaNsg.id }
          delegations: [
            { name: 'aca', properties: { serviceName: 'Microsoft.App/environments' } }
          ]
        }
      }
      {
        name: 'snet-pe'
        properties: {
          addressPrefix: privateEndpointSubnetPrefix
          networkSecurityGroup: { id: peNsg.id }
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
    ]
  }
}

#disable-next-line no-hardcoded-env-urls
var sqlPrivateDnsZoneName = 'privatelink${environment().suffixes.sqlServerHostname}'

resource sqlDnsZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: sqlPrivateDnsZoneName
  location: 'global'
  tags: tags
}

resource sqlDnsLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: sqlDnsZone
  name: '${vnetName}-link'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnet.id }
  }
}

output vnetId string = vnet.id
output acaSubnetId string = vnet.properties.subnets[0].id
output privateEndpointSubnetId string = vnet.properties.subnets[1].id
output sqlPrivateDnsZoneId string = sqlDnsZone.id
