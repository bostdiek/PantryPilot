targetScope = 'resourceGroup'

@description('Environment name (dev or prod)')
@allowed(['dev', 'prod'])
param environmentName string

@description('Location for all resources')
param location string = resourceGroup().location

@description('Existing API domain bindings. Dev requires a live snapshot; null leaves other environments unchanged.')
param backendCustomDomains array?

@description('Enable dev custom URLs only after independent DNS and TLS bootstrap.')
param isDevCustomHostingEnabled bool = false

@description('Unique suffix for resource naming')
param uniqueSuffix string = substring(uniqueString(resourceGroup().id), 0, 6)

@description('Database name suffix (e.g., empty string for dev, "v2-" for prod after storage migration)')
param dbNameSuffix string = ''

@description('Database admin username')
param dbAdminUsername string = 'pantrypilot_admin'

@description('Database admin password')
@secure()
param dbAdminPassword string

@description('Application secret key for JWT signing')
@secure()
param secretKey string

@description('Upstash Redis REST URL for rate limiting (optional)')
param upstashRedisRestUrl string = ''

@description('Upstash Redis REST Token for rate limiting (optional)')
@secure()
param upstashRedisRestToken string = ''

@description('Use Microsoft quickstart placeholder image for initial deployment (before CI/CD pushes real image)')
param useQuickstartImage bool = false

@description('Brave Search API key for web search integration (optional)')
@secure()
param braveSearchApiKey string = ''

@description('Gemini API key for AI model access (optional - leave empty to disable)')
@secure()
param geminiApiKey string = ''

@description('Enable direct OpenAI for chat only.')
param isDirectOpenAIChatEnabled bool = false

@description('Direct OpenAI API key for chat.')
@secure()
param openAIApiKey string?

@description('Direct OpenAI chat model.')
param openAIChatModel string = 'gpt-6-luna'

@description('Reasoning effort for direct OpenAI chat.')
param openAIChatReasoningEffort 'none' | 'low' | 'medium' | 'high' | 'xhigh' = 'low'

@description('Deploy Azure OpenAI resources (can deploy without using for LLM)')
param deployAzureOpenAI bool = false

@description('Use Azure OpenAI as LLM provider (instead of Gemini) - can be false even when deployAzureOpenAI is true')
param useAzureOpenAIForLLM bool = false

@description('Azure OpenAI location (model availability varies by region - East US 2 has best coverage)')
param azureOpenAILocation string = 'eastus2'

@description('Azure OpenAI API key (from deployed resource or Key Vault)')
@secure()
param azureOpenAIApiKey string = ''

@description('Azure OpenAI endpoint URL (use this to point to an existing/shared Azure OpenAI resource when deployAzureOpenAI=false)')
param azureOpenAIEndpoint string = ''

@description('Azure OpenAI chat model deployment name (must match a deployment in the target Azure OpenAI resource)')
param azureChatModel string = 'gpt-4.1'

@description('Azure OpenAI multimodal model deployment name (must match a deployment in the target Azure OpenAI resource)')
param azureMultimodalModel string = 'gpt-5-mini'

@description('Azure OpenAI fast text model deployment name (must match a deployment in the target Azure OpenAI resource)')
param azureTextModel string = 'gpt-5-nano'

@description('Azure OpenAI embedding model deployment name (must match a deployment in the target Azure OpenAI resource)')
param azureEmbeddingModel string = 'text-embedding-3-small'

@description('Azure OpenAI model deployments to create')
param azureOpenAIDeployments array = [
  {
    name: 'gpt-4o-mini'
    model: 'gpt-4o-mini'
    version: '2024-07-18'
    capacity: 10
  }
]

// Environment-specific settings
var environmentSettings = {
  dev: {
    // Cost-optimized settings for development
    acrSku: 'Basic'
    dbSku: 'Standard_B1ms'
    dbStorageSize: 32
    containerMinReplicas: 0
    containerMaxReplicas: 5
    containerCpu: '0.25'
    containerMemory: '0.5Gi'
    staticWebAppSku: 'Free'
    keyVaultSku: 'standard'
  }
  prod: {
    // Production-optimized settings (cost-optimized for low-traffic personal app)
    acrSku: 'Basic'
    dbSku: 'Standard_B1ms'
    dbStorageSize: 32
    containerMinReplicas: 1
    containerMaxReplicas: 3
    containerCpu: '0.25'
    containerMemory: '0.5Gi'
    staticWebAppSku: 'Free'
    keyVaultSku: 'standard'
  }
}

var currentSettings = environmentSettings[environmentName]

// Resource naming convention
// Key Vault: 3-24 alphanumeric chars, no consecutive hyphens
// ACR: 5-50 alphanumeric chars only (no hyphens)
var resourceNames = {
  acr: 'pantrypilotacr${environmentName}${uniqueSuffix}'
  keyVault: 'ppkv${environmentName}${uniqueSuffix}'
  postgreSQL: 'pantrypilot-db-${environmentName}-${dbNameSuffix}${uniqueSuffix}'
  containerAppsEnv: 'pantrypilot-env-${environmentName}-${uniqueSuffix}'
  containerAppBackend: 'pantrypilot-backend-${environmentName}'
  staticWebApp: 'pantrypilot-frontend-${environmentName}-${uniqueSuffix}'
  emailService: 'pantrypilot-email-${environmentName}-${uniqueSuffix}'
  communicationService: 'pantrypilot-acs-${environmentName}-${uniqueSuffix}'
  azureOpenAI: 'ppoai${environmentName}${uniqueSuffix}'
}

// Tags for resource organization
var commonTags = {
  Environment: environmentName
  Project: 'PantryPilot'
  ManagedBy: 'Bicep'
  CostCenter: 'Development'
}

// Azure Container Registry module
module acr 'modules/acr.bicep' = {
  params: {
    name: resourceNames.acr
    location: location
    sku: currentSettings.acrSku
    tags: commonTags
  }
}

// Key Vault module for secrets management
module keyVault 'modules/keyvault.bicep' = {
  params: {
    name: resourceNames.keyVault
    location: location
    sku: currentSettings.keyVaultSku
    tags: commonTags
    secrets: {
      dbAdminPassword: dbAdminPassword
      secretKey: secretKey
      dbConnectionString: 'postgresql://${dbAdminUsername}:${dbAdminPassword}@${postgresql.outputs.fqdn}:5432/pantrypilot?sslmode=require'
      upstashRedisRestUrl: upstashRedisRestUrl
      upstashRedisRestToken: upstashRedisRestToken
      braveSearchApiKey: braveSearchApiKey
      geminiApiKey: geminiApiKey
      // Stored whenever provided so disabling chat never removes a secret in use.
      openAIApiKey: openAIApiKey ?? ''
      // Use API key from created Azure OpenAI resource if deployed, otherwise use provided key
      azureOpenAIApiKey: resolvedAzureOpenAIApiKey
    }
  }
  dependsOn: deployAzureOpenAI ? [azureOpenAI] : []
}

// PostgreSQL Flexible Server module
module postgresql 'modules/postgresql.bicep' = {
  params: {
    name: resourceNames.postgreSQL
    location: location
    administratorLogin: dbAdminUsername
    administratorPassword: dbAdminPassword
    skuName: currentSettings.dbSku
    storageSizeGB: currentSettings.dbStorageSize
    tags: commonTags
  }
}

// Azure OpenAI module for chat agent (optional - replaces Gemini)
// Note: Azure OpenAI uses its own location parameter since model availability varies by region
module azureOpenAI 'modules/openai.bicep' = if (deployAzureOpenAI) {
  params: {
    name: resourceNames.azureOpenAI
    location: azureOpenAILocation
    tags: commonTags
    deployments: azureOpenAIDeployments
  }
}

// Reference the Azure OpenAI account so we can read keys without exposing them as module outputs
// Note: Use resourceNames.azureOpenAI directly instead of module output to avoid ARM reference() in existing resource name
resource azureOpenAIAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = if (deployAzureOpenAI) {
  name: resourceNames.azureOpenAI
  dependsOn: [azureOpenAI]
}

var resolvedAzureOpenAIApiKey = deployAzureOpenAI ? azureOpenAIAccount!.listKeys().key1 : azureOpenAIApiKey

// Determine whether to use Azure OpenAI as the LLM provider
// Can deploy Azure OpenAI (deployAzureOpenAI=true) but still use Gemini (useAzureOpenAIForLLM=false)
// Or point to existing resource via azureOpenAIEndpoint/ApiKey when not deploying
var useAzureOpenAI = useAzureOpenAIForLLM || (!empty(azureOpenAIEndpoint) && !empty(azureOpenAIApiKey))
var resolvedAzureOpenAIEndpoint = deployAzureOpenAI ? azureOpenAI!.outputs.endpoint : azureOpenAIEndpoint

// Container Apps Environment and Backend App
// Use quickstart placeholder for initial deployment, or the environment-specific ACR tag after CI/CD builds
var backendImageTag = environmentName
var containerImage = useQuickstartImage
  ? 'mcr.microsoft.com/k8se/quickstart:latest'
  : '${acr.outputs.loginServer}/pantrypilot-backend:${backendImageTag}'

// Reference existing ACR to get admin credentials (only needed when using ACR image)
resource acrResource 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = {
  name: resourceNames.acr
}

// Azure Communication Services for transactional email
// Custom domain for prod is pre-verified in Azure Portal (mail.smartmealplanner.app)
var useCustomDomain = true

// Frontend custom domains for production CORS
// Custom domains must be configured in Azure Static Web Apps before enabling
var useFrontendCustomDomains = true
var frontendCustomDomains = [
  'https://smartmealplanner.app'
  'https://www.smartmealplanner.app'
]

module communication 'modules/communication.bicep' = {
  params: {
    emailServiceName: resourceNames.emailService
    communicationServiceName: resourceNames.communicationService
    location: 'global'
    dataLocation: 'United States'
    domainManagement: (environmentName == 'prod' && useCustomDomain) ? 'CustomerManaged' : 'AzureManaged'
    customDomainName: (environmentName == 'prod' && useCustomDomain) ? 'mail.smartmealplanner.app' : ''
    tags: commonTags
  }
}

// Reference the existing Communication Service to get connection string for Key Vault
resource communicationServiceResource 'Microsoft.Communication/communicationServices@2023-04-01' existing = {
  name: resourceNames.communicationService
  dependsOn: [communication]
}

// Store ACS connection string in Key Vault (after both Key Vault and ACS are created)
// The secret is stored as 'acsConnectionString' for backend email integration
resource acsConnectionStringSecret 'Microsoft.KeyVault/vaults/secrets@2026-02-01' = {
  parent: keyVaultResource
  name: 'acsConnectionString'
  properties: {
    value: communicationServiceResource.listKeys().primaryConnectionString
    attributes: {
      enabled: true
    }
  }
  dependsOn: [keyVault, communication]
}

// Deploy Static Web App FIRST to get its actual hostname for CORS
module staticWebApp 'modules/staticwebapp.bicep' = {
  params: {
    name: resourceNames.staticWebApp
    location: 'West US 2' // Static Web Apps have limited region availability
    sku: currentSettings.staticWebAppSku
    repositoryUrl: 'https://github.com/bostdiek/PantryPilot'
    branch: environmentName == 'prod' ? 'production' : 'main'
    appLocation: '/apps/frontend'
    buildLocation: '/dist'
    // backendApiUrl will be set after Container Apps deploys
    tags: commonTags
  }
}

resource devFrontendDomain 'Microsoft.Web/staticSites/customDomains@2023-12-01' = if (environmentName == 'dev' && isDevCustomHostingEnabled) {
  parent: staticWebAppResource
  name: 'dev.smartmealplanner.app'
  properties: {
    validationMethod: 'cname-delegation'
  }
  dependsOn: [staticWebApp]
}

// CORS origins for the backend API
// Use the ACTUAL Static Web App hostname (not the resource name pattern)
var corsOrigins = environmentName == 'dev' && isDevCustomHostingEnabled ? [
  'https://dev.smartmealplanner.app'
] : concat(
  [
    'https://${staticWebApp.outputs.defaultHostname}'
  ],
  // Environment-specific additional origins
  environmentName == 'prod'
    ? (useFrontendCustomDomains ? frontendCustomDomains : [])
    : [
        // Development localhost origins (excluded from production)
        'http://localhost:5173'
        'http://127.0.0.1:5173'
      ]
)

// Frontend URL for email links (verification, password reset)
// Use custom domain for production, Static Web App default hostname otherwise
var frontendUrl = environmentName == 'dev' && isDevCustomHostingEnabled
  ? 'https://dev.smartmealplanner.app'
  : environmentName == 'prod' && useFrontendCustomDomains
  ? 'https://smartmealplanner.app'
  : 'https://${staticWebApp.outputs.defaultHostname}'

// Email sender address for Azure Communication Services
// Uses the fromSenderDomain from the communication module to construct the full address
var emailSenderAddress = communication.outputs.?fromSenderDomain != null
  ? 'DoNotReply@${communication.outputs.?fromSenderDomain}'
  : ''

module containerApps 'modules/containerapps.bicep' = {
  params: {
    environmentName: resourceNames.containerAppsEnv
    backendAppName: resourceNames.containerAppBackend
    customDomains: backendCustomDomains
    isSecureDevHosting: environmentName == 'dev' && isDevCustomHostingEnabled
    location: location
    containerImage: containerImage
    minReplicas: currentSettings.containerMinReplicas
    maxReplicas: currentSettings.containerMaxReplicas
    containerCpu: currentSettings.containerCpu
    containerMemory: currentSettings.containerMemory
    keyVaultUri: keyVault.outputs.vaultUri
    upstashRedisRestUrl: upstashRedisRestUrl
    upstashRedisRestToken: upstashRedisRestToken
    registryServer: useQuickstartImage ? '' : acr.outputs.loginServer
    registryUsername: useQuickstartImage ? '' : acrResource.listCredentials().username
    registryPassword: useQuickstartImage ? '' : acrResource.listCredentials().passwords[0].value
    corsOrigins: corsOrigins
    emailSenderAddress: emailSenderAddress
    frontendUrl: frontendUrl
    braveSearchApiKey: braveSearchApiKey
    geminiApiKey: geminiApiKey
    isDirectOpenAIChatEnabled: isDirectOpenAIChatEnabled
    hasDirectOpenAIApiKey: !empty(openAIApiKey ?? '')
    openAIChatModel: openAIChatModel
    openAIChatReasoningEffort: openAIChatReasoningEffort
    // Azure OpenAI configuration (when deployed)
    azureOpenAIEndpoint: useAzureOpenAI ? resolvedAzureOpenAIEndpoint : ''
    azureOpenAIApiKey: useAzureOpenAI ? resolvedAzureOpenAIApiKey : ''
    llmProvider: useAzureOpenAI ? 'azure_openai' : 'gemini'
    // Model names - for Azure OpenAI, these must match deployment names on the target resource.
    chatModel: useAzureOpenAI ? azureChatModel : 'gemini-3-flash-preview'
    multimodalModel: useAzureOpenAI ? azureMultimodalModel : 'gemini-3.1-flash-lite'
    textModel: useAzureOpenAI ? azureTextModel : 'gemini-3.1-flash-lite'
    embeddingModel: useAzureOpenAI ? azureEmbeddingModel : 'gemini-embedding-001'
    enableObservability: true
    tags: commonTags
  }
  dependsOn: [acsConnectionStringSecret] // Ensure ACS secret is in Key Vault before Container App tries to reference it
}

// Reference the Key Vault resource for scoping role assignment
resource keyVaultResource 'Microsoft.KeyVault/vaults@2026-02-01' existing = {
  name: resourceNames.keyVault
}

// Role assignment to give Container Apps access to Key Vault secrets
// Scoped to the Key Vault resource, not the resource group
resource containerAppsKeyVaultRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(keyVaultResource.id, resourceNames.containerAppBackend, 'Key Vault Secrets User')
  scope: keyVaultResource
  properties: {
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      '4633458b-17de-408a-b874-0445c86b69e6'
    ) // Key Vault Secrets User
    principalId: containerApps.outputs.backendPrincipalId
    principalType: 'ServicePrincipal'
  }
}

// Reference the Static Web App for child resource configuration
resource staticWebAppResource 'Microsoft.Web/staticSites@2023-12-01' existing = {
  name: resourceNames.staticWebApp
}

// Update Static Web App settings with backend URL (after Container Apps is created)
resource staticWebAppSettings 'Microsoft.Web/staticSites/config@2023-12-01' = {
  parent: staticWebAppResource
  name: 'appsettings'
  properties: {
    VITE_API_URL: environmentName == 'dev' && isDevCustomHostingEnabled
      ? 'https://api-dev.smartmealplanner.app'
      : containerApps.outputs.backendUrl
    NODE_ENV: environmentName == 'prod' ? 'production' : 'development'
    VITE_APP_NAME: 'PantryPilot'
    VITE_APP_VERSION: '1.0.0'
    VITE_API_TIMEOUT: '30000'
  }
}

// Outputs for use in other deployments or scripts
output acrLoginServer string = acr.outputs.loginServer
output keyVaultName string = keyVault.outputs.name
output databaseFqdn string = postgresql.outputs.fqdn
output backendUrl string = containerApps.outputs.backendUrl
output staticWebAppUrl string = staticWebApp.outputs.defaultHostname
output staticWebAppName string = staticWebApp.outputs.name

// The ACS connection string is stored in Key Vault as 'acsConnectionString' for backend email consumption
@description('The name of the Communication Service for backend email integration.')
output communicationServiceName string = communication.outputs.communicationServiceName
@description('The name of the Email Service (for Azure portal reference).')
output emailServiceName string = communication.outputs.emailServiceName
output emailFromDomain string? = communication.outputs.?fromSenderDomain

// Azure OpenAI outputs (only available when deployAzureOpenAI is true)
@description('Azure OpenAI endpoint URL for chat agent')
output azureOpenAIEndpoint string = azureOpenAI.?outputs.?endpoint ?? ''
@description('Azure OpenAI resource name')
output azureOpenAIName string = azureOpenAI.?outputs.?name ?? ''
@description('Deployed Azure OpenAI model names')
output azureOpenAIDeploymentNames array = azureOpenAI.?outputs.?deploymentNames ?? []
