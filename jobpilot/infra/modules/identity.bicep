// One user-assigned identity shared by all three apps. It pulls images,
// reads Key Vault and writes blobs — so no connection string or key is ever
// put in an environment variable.
param name string
param location string
param tags object

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: name
  location: location
  tags: tags
}

output id string = identity.id
output clientId string = identity.properties.clientId
output principalId string = identity.properties.principalId
