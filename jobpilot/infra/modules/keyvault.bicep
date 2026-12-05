// Holds the database URL and the Claude credential.
//
// The Claude credential is deliberately NOT set here: a subscription OAuth
// token or an API key does not belong in a template, a parameter file or a
// deployment log. Put it in by hand after deploying — docs/DEPLOY.md has the
// one command — and the apps pick it up from this vault.
param name string
param location string
param tags object
param principalId string
@secure()
param databaseUrl string

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    sku: {
      family: 'A'
      name: 'standard'
    }
    tenantId: subscription().tenantId
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    enablePurgeProtection: true
    publicNetworkAccess: 'Enabled'
  }
}

resource databaseSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: vault
  name: 'database-url'
  properties: { value: databaseUrl }
}

// A placeholder so the container app can reference the secret before you set
// it. The API reports Claude as unconfigured until it holds a real value.
resource claudeSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: vault
  name: 'claude-credential'
  properties: {
    value: 'unset'
    contentType: 'Set with: az keyvault secret set --vault-name <vault> --name claude-credential --value <token>'
  }
}

// Key Vault Secrets User
resource secretsRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, principalId, '4633458b-17de-408a-b874-0445c86b69e6')
  scope: vault
  properties: {
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      '4633458b-17de-408a-b874-0445c86b69e6'
    )
    principalId: principalId
    principalType: 'ServicePrincipal'
  }
}

output name string = vault.name
output uri string = vault.properties.vaultUri
