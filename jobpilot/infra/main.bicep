// JobPilot on Azure Container Apps.
//
//   azd up
//
// Shape of the deployment, and why:
//   api      one replica always on, because it serves the UI and holds the
//            SSE streams the Start buttons read.
//   worker   scales to zero. Agent runs are bursty and a cold start costs
//            seconds, which is nothing against a run that takes minutes.
//   web      scales to zero behind the same environment.
//   postgres the queue as well as the store, so there is no Service Bus to
//            operate and local development is identical to production.
//
// No secret is written here. The Claude credential goes into Key Vault, and
// the apps read it through a managed identity.

targetScope = 'resourceGroup'

@description('Name prefix for every resource. Keep it short — some names are length-capped.')
@minLength(3)
@maxLength(12)
param name string

@description('Where to deploy. Pick a region that offers Container Apps and Postgres Flexible Server.')
param location string = resourceGroup().location

@description('Tag applied to everything, so azd can find and clean up the environment.')
param environmentName string

@description('Container image tag to deploy, normally the git sha.')
param imageTag string = 'latest'

@description('Postgres administrator login.')
param postgresAdmin string = 'jobpilot'

@secure()
@description('Postgres administrator password. azd prompts for this and stores it in the environment.')
param postgresPassword string

@description('cli runs agents on a Claude Pro subscription; api uses an Anthropic API key.')
@allowed(['cli', 'api'])
param claudeMode string = 'cli'

@description('Model for every agent unless overridden per agent.')
param claudeModel string = 'claude-opus-5-5'

@description('Entra ID application (client) ID for the built-in auth. Leave empty to deploy without sign-in — only do that if the URL stays private.')
param authClientId string = ''

@description('Fill forms and screenshot them, but never click Submit. Leave true until you trust what it fills in.')
param applyDryRunOnly bool = true

@description('Company job boards to search, e.g. greenhouse:stripe,lever:netflix')
param companyBoards string = ''

var tags = {
  'azd-env-name': environmentName
  application: 'jobpilot'
}

var resourceToken = toLower(uniqueString(subscription().id, resourceGroup().id, name))

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    name: '${name}-logs-${resourceToken}'
    location: location
    tags: tags
  }
}

module identity 'modules/identity.bicep' = {
  name: 'identity'
  params: {
    name: '${name}-id-${resourceToken}'
    location: location
    tags: tags
  }
}

module registry 'modules/registry.bicep' = {
  name: 'registry'
  params: {
    // Registry names allow only lowercase alphanumerics.
    name: toLower('${name}acr${resourceToken}')
    location: location
    tags: tags
    principalId: identity.outputs.principalId
  }
}

module storage 'modules/storage.bicep' = {
  name: 'storage'
  params: {
    name: toLower('${name}st${resourceToken}')
    location: location
    tags: tags
    principalId: identity.outputs.principalId
  }
}

module database 'modules/postgres.bicep' = {
  name: 'database'
  params: {
    name: '${name}-pg-${resourceToken}'
    location: location
    tags: tags
    administratorLogin: postgresAdmin
    administratorPassword: postgresPassword
  }
}

module vault 'modules/keyvault.bicep' = {
  name: 'vault'
  params: {
    name: toLower('${name}kv${resourceToken}')
    location: location
    tags: tags
    principalId: identity.outputs.principalId
    databaseUrl: 'postgresql://${postgresAdmin}:${postgresPassword}@${database.outputs.fqdn}:5432/jobpilot?sslmode=require'
  }
}

module apps 'modules/containerapps.bicep' = {
  name: 'apps'
  params: {
    name: name
    location: location
    tags: tags
    resourceToken: resourceToken
    logAnalyticsCustomerId: monitoring.outputs.customerId
    logAnalyticsKey: monitoring.outputs.primarySharedKey
    appInsightsConnectionString: monitoring.outputs.appInsightsConnectionString
    registryLoginServer: registry.outputs.loginServer
    identityId: identity.outputs.id
    identityClientId: identity.outputs.clientId
    vaultUri: vault.outputs.uri
    storageAccountUrl: storage.outputs.blobEndpoint
    imageTag: imageTag
    claudeMode: claudeMode
    claudeModel: claudeModel
    authClientId: authClientId
    applyDryRunOnly: applyDryRunOnly
    companyBoards: companyBoards
  }
}

output AZURE_LOCATION string = location
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = registry.outputs.loginServer
output AZURE_CONTAINER_REGISTRY_NAME string = registry.outputs.name
output AZURE_KEY_VAULT_NAME string = vault.outputs.name
output AZURE_STORAGE_ACCOUNT string = storage.outputs.name
output POSTGRES_FQDN string = database.outputs.fqdn
output SERVICE_API_URI string = apps.outputs.apiUri
output SERVICE_WEB_URI string = apps.outputs.webUri
