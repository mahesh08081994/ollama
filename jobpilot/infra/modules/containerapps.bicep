// The three apps and the environment they share.
param name string
param location string
param tags object
param resourceToken string
param logAnalyticsCustomerId string
@secure()
param logAnalyticsKey string
param appInsightsConnectionString string
param registryLoginServer string
param identityId string
param identityClientId string
param vaultUri string
param storageAccountUrl string
param imageTag string
param claudeMode string
param claudeModel string
param authClientId string
param applyDryRunOnly bool
param companyBoards string

var environmentName = '${name}-env-${resourceToken}'
var apiName = '${name}-api'
var workerName = '${name}-worker'
var webName = '${name}-web'

// Secrets are referenced from Key Vault by URI and resolved with the managed
// identity, so no value is stored on the app.
var sharedSecrets = [
  {
    name: 'database-url'
    keyVaultUrl: '${vaultUri}secrets/database-url'
    identity: identityId
  }
  {
    name: 'claude-credential'
    keyVaultUrl: '${vaultUri}secrets/claude-credential'
    identity: identityId
  }
]

var claudeCredentialEnv = claudeMode == 'cli'
  ? [
      {
        name: 'CLAUDE_CODE_OAUTH_TOKEN'
        secretRef: 'claude-credential'
      }
    ]
  : [
      {
        name: 'ANTHROPIC_API_KEY'
        secretRef: 'claude-credential'
      }
    ]

var commonEnv = concat(
  [
    {
      name: 'DATABASE_URL'
      secretRef: 'database-url'
    }
    {
      name: 'CLAUDE_GATEWAY_MODE'
      value: claudeMode
    }
    {
      name: 'CLAUDE_MODEL'
      value: claudeModel
    }
    {
      name: 'STORAGE_BACKEND'
      value: 'blob'
    }
    {
      name: 'STORAGE_ACCOUNT_URL'
      value: storageAccountUrl
    }
    {
      name: 'STORAGE_CONTAINER'
      value: 'jobpilot'
    }
    {
      name: 'AZURE_CLIENT_ID'
      value: identityClientId
    }
    {
      name: 'APP_ENV'
      value: 'azure'
    }
    {
      name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
      value: appInsightsConnectionString
    }
    {
      name: 'APPLY_DRY_RUN_ONLY'
      value: string(applyDryRunOnly)
    }
    {
      name: 'COMPANY_BOARDS'
      value: companyBoards
    }
    {
      // With built-in auth on, the principal headers are trusted because
      // Container Apps strips any client-supplied copy. With no auth
      // configured, requiring it would lock everyone out — so it follows
      // whether an Entra app was given.
      name: 'REQUIRE_AUTH'
      value: string(!empty(authClientId))
    }
  ],
  claudeCredentialEnv
)

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: environmentName
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logAnalyticsCustomerId
        sharedKey: logAnalyticsKey
      }
    }
  }
}

resource api 'Microsoft.App/containerApps@2024-03-01' = {
  name: apiName
  location: location
  tags: union(tags, { 'azd-service-name': 'api' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        // SSE streams must not be buffered or load-balanced mid-stream.
        allowInsecure: false
        corsPolicy: {
          allowedOrigins: ['*']
          allowedMethods: ['GET', 'POST', 'PUT', 'DELETE', 'OPTIONS']
          allowedHeaders: ['*']
          allowCredentials: false
        }
      }
      registries: [
        {
          server: registryLoginServer
          identity: identityId
        }
      ]
      secrets: sharedSecrets
    }
    template: {
      containers: [
        {
          name: 'api'
          image: '${registryLoginServer}/jobpilot-api:${imageTag}'
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: commonEnv
          probes: [
            {
              type: 'Liveness'
              httpGet: {
                path: '/api/healthz'
                port: 8000
              }
              initialDelaySeconds: 10
              periodSeconds: 30
            }
            {
              // Readiness checks the database. A blip takes the replica out
              // of rotation without restarting a healthy process.
              type: 'Readiness'
              httpGet: {
                path: '/api/readyz'
                port: 8000
              }
              initialDelaySeconds: 5
              periodSeconds: 15
              failureThreshold: 3
            }
          ]
        }
      ]
      scale: {
        // Never zero: it holds the SSE streams the Start buttons read, and a
        // cold start mid-run would drop them.
        minReplicas: 1
        maxReplicas: 3
        rules: [
          {
            name: 'http'
            http: { metadata: { concurrentRequests: '40' } }
          }
        ]
      }
    }
  }
}

resource worker 'Microsoft.App/containerApps@2024-03-01' = {
  name: workerName
  location: location
  tags: union(tags, { 'azd-service-name': 'worker' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      activeRevisionsMode: 'Single'
      // No ingress: the worker only reads the queue.
      registries: [
        {
          server: registryLoginServer
          identity: identityId
        }
      ]
      secrets: sharedSecrets
    }
    template: {
      containers: [
        {
          name: 'worker'
          image: '${registryLoginServer}/jobpilot-worker:${imageTag}'
          resources: {
            // Chromium renders PDFs and fills forms here, so this is the
            // container that actually needs memory.
            cpu: json('1.0')
            memory: '2Gi'
          }
          env: concat(commonEnv, [
            {
              name: 'WORKER_CONCURRENCY'
              value: '2'
            }
            {
              name: 'CLAUDE_CLI_WORKDIR'
              value: '/tmp/jobpilot'
            }
          ])
        }
      ]
      scale: {
        // Zero between runs. Agent work is bursty and a cold start costs
        // seconds against a run that takes minutes.
        minReplicas: 0
        maxReplicas: 2
        rules: [
          {
            // Wake on queue depth. The queue is a Postgres table, so KEDA
            // polls it rather than listening to a broker. The connection
            // string comes from the same Key Vault secret the app uses, via
            // the trigger parameter — it is never put in scaler metadata.
            name: 'pending-tasks'
            custom: {
              type: 'postgresql'
              metadata: {
                query: 'SELECT count(*) FROM tasks WHERE status = \'pending\''
                targetQueryValue: '1'
              }
              auth: [
                {
                  secretRef: 'database-url'
                  triggerParameter: 'connection'
                }
              ]
            }
          }
        ]
      }
    }
  }
}

resource web 'Microsoft.App/containerApps@2024-03-01' = {
  name: webName
  location: location
  tags: union(tags, { 'azd-service-name': 'web' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    managedEnvironmentId: environment.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 3000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        {
          server: registryLoginServer
          identity: identityId
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'web'
          image: '${registryLoginServer}/jobpilot-web:${imageTag}'
          resources: {
            cpu: json('0.25')
            memory: '0.5Gi'
          }
          env: [
            {
              name: 'NEXT_PUBLIC_API_BASE'
              value: 'https://${api.properties.configuration.ingress.fqdn}/api'
            }
          ]
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 2
        rules: [
          {
            name: 'http'
            http: { metadata: { concurrentRequests: '50' } }
          }
        ]
      }
    }
  }
}

// Entra ID sign-in, when an app registration was supplied. Container Apps
// validates the token and passes the principal in a header, so the API never
// handles a token itself.
resource apiAuth 'Microsoft.App/containerApps/authConfigs@2024-03-01' = if (!empty(authClientId)) {
  parent: api
  name: 'current'
  properties: {
    platform: { enabled: true }
    globalValidation: {
      unauthenticatedClientAction: 'Return401'
      redirectToProvider: 'azureactivedirectory'
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: authClientId
          openIdIssuer: '${az.environment().authentication.loginEndpoint}${subscription().tenantId}/v2.0'
        }
        validation: {
          allowedAudiences: ['api://${authClientId}']
        }
      }
    }
  }
}

resource webAuth 'Microsoft.App/containerApps/authConfigs@2024-03-01' = if (!empty(authClientId)) {
  parent: web
  name: 'current'
  properties: {
    platform: { enabled: true }
    globalValidation: {
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: authClientId
          openIdIssuer: '${az.environment().authentication.loginEndpoint}${subscription().tenantId}/v2.0'
        }
      }
    }
    login: { tokenStore: { enabled: true } }
  }
}

output apiUri string = 'https://${api.properties.configuration.ingress.fqdn}'
output webUri string = 'https://${web.properties.configuration.ingress.fqdn}'
output environmentId string = environment.id
