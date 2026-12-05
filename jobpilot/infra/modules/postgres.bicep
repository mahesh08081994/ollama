// Postgres Flexible Server. It is both the store and the work queue
// (FOR UPDATE SKIP LOCKED), which is why there is no Service Bus here.
param name string
param location string
param tags object
param administratorLogin string
@secure()
param administratorPassword string

@description('Burstable is right for one person. Move to GeneralPurpose if runs get heavy.')
param skuName string = 'Standard_B1ms'
param skuTier string = 'Burstable'
param storageSizeGB int = 32
param postgresVersion string = '16'

resource server 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: skuName
    tier: skuTier
  }
  properties: {
    version: postgresVersion
    administratorLogin: administratorLogin
    administratorLoginPassword: administratorPassword
    storage: {
      storageSizeGB: storageSizeGB
      autoGrow: 'Enabled'
    }
    backup: {
      backupRetentionDays: 7
      geoRedundantBackup: 'Disabled'
    }
    highAvailability: { mode: 'Disabled' }
    authConfig: {
      passwordAuthEnabled: true
      activeDirectoryAuthEnabled: false
    }
  }
}

resource database 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: server
  name: 'jobpilot'
  properties: {
    charset: 'UTF8'
    collation: 'en_US.utf8'
  }
}

// Container Apps egress IPs are not fixed, so the server is reachable from
// Azure services rather than from a pinned address. Everything in front of
// it needs the password, which lives in Key Vault.
//
// To lock this down properly, put the server and the Container Apps
// environment on the same VNet and delete this rule — see docs/DEPLOY.md.
resource allowAzure 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2024-08-01' = {
  parent: server
  name: 'AllowAllAzureServices'
  properties: {
    startIpAddress: '0.0.0.0'
    endIpAddress: '0.0.0.0'
  }
}

// gen_random_uuid() comes from pgcrypto on older servers; on 16 it is built
// in, but the extension is allowed so the schema's CREATE EXTENSION works.
resource extensions 'Microsoft.DBforPostgreSQL/flexibleServers/configurations@2024-08-01' = {
  parent: server
  name: 'azure.extensions'
  properties: {
    value: 'PGCRYPTO'
    source: 'user-override'
  }
  dependsOn: [database]
}

output fqdn string = server.properties.fullyQualifiedDomainName
output name string = server.name
