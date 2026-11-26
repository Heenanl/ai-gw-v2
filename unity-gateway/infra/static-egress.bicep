// Optional: give an existing APIM v2 service one static outbound IP, so the Databricks
// workspace IP access list (or a firewall) can allow exactly that address.
//
//   VNet + subnet delegated to Microsoft.Web/serverFarms (APIM v2 VNet integration)
//   NAT gateway with a static public IP on that subnet
//   APIM moved to a SKU that supports VNet integration (StandardV2 or PremiumV2)
//
// For a production bank set-up prefer Private Link to the workspace front end; this is
// the public-internet equivalent with a deterministic source address.
// `pattern1.py static-egress` fills the parameters from config/pattern1.json.

targetScope = 'resourceGroup'

param apimName string
param location string
param publisherEmail string
param publisherName string

@allowed(['StandardV2', 'PremiumV2'])
param apimSku string = 'StandardV2'
param apimCapacity int = 1

@description('Existing user-assigned identities on the APIM service (resource IDs), kept as they are.')
param userAssignedIdentityIds array = []

param vnetName string = 'vnet-${apimName}'
param vnetAddressPrefix string = '10.42.0.0/24'
param subnetPrefix string = '10.42.0.0/27'
param tags object = {}

resource pip 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: 'pip-nat-${apimName}'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    publicIPAllocationMethod: 'Static'
    publicIPAddressVersion: 'IPv4'
  }
}

resource nat 'Microsoft.Network/natGateways@2024-05-01' = {
  name: 'nat-${apimName}'
  location: location
  tags: tags
  sku: { name: 'Standard' }
  properties: {
    idleTimeoutInMinutes: 10
    publicIpAddresses: [{ id: pip.id }]
  }
}

resource nsg 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-${apimName}'
  location: location
  tags: tags
  properties: { securityRules: [] }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: vnetName
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [vnetAddressPrefix] }
    subnets: [
      {
        name: 'apim-integration'
        properties: {
          addressPrefix: subnetPrefix
          natGateway: { id: nat.id }
          networkSecurityGroup: { id: nsg.id }
          delegations: [
            {
              name: 'apim-v2'
              properties: { serviceName: 'Microsoft.Web/serverFarms' }
            }
          ]
        }
      }
    ]
  }
}

resource apim 'Microsoft.ApiManagement/service@2024-05-01' = {
  name: apimName
  location: location
  tags: tags
  sku: {
    name: apimSku
    capacity: apimCapacity
  }
  identity: empty(userAssignedIdentityIds)
    ? null
    : {
        type: 'UserAssigned'
        userAssignedIdentities: toObject(userAssignedIdentityIds, id => id, id => {})
      }
  properties: {
    publisherEmail: publisherEmail
    publisherName: publisherName
    virtualNetworkType: 'External'
    virtualNetworkConfiguration: {
      subnetResourceId: vnet.properties.subnets[0].id
    }
  }
}

output staticEgressIp string = pip.properties.ipAddress
output subnetId string = vnet.properties.subnets[0].id
