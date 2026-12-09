targetScope = 'resourceGroup'

param environmentName string
param location string = resourceGroup().location
param tags object = {}

param logAnalyticsWorkspaceId string
param registryLoginServer string
param identityId string
param identityClientId string

@description('Delegated /27+ subnet; the environment needs VNet access to the SQL private endpoint.')
param infrastructureSubnetId string

@description('SQL Entra admin identity, attached only to the db-init job.')
param sqlAdminIdentityId string
param sqlAdminIdentityClientId string

@description('App identity name + client id that db-init grants database access to.')
param appIdentityName string

@description('Non-secret app settings shared by the api and ingest-job containers.')
param appSettings object

@description('Set by azd (SERVICE_API_RESOURCE_EXISTS); keeps the deployed image on re-provision.')
param apiExists bool = false

@description('Set by azd (SERVICE_INGEST_JOB_RESOURCE_EXISTS); keeps the deployed image on re-provision.')
param ingestJobExists bool = false

@minValue(0)
param apiMinReplicas int = 1

@minValue(1)
@description('Keep 1: the admin page runs replays in-process, so status lives in one replica.')
param apiMaxReplicas int = 1

param ingestCron string = '*/2 * * * *'

// Placeholders until the first `azd deploy` pushes the real image (azd deploy only swaps the image).
var apiPlaceholderImage = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
var jobPlaceholderImage = 'mcr.microsoft.com/k8se/quickstart-jobs:latest'

var sharedEnv = concat(
  [
    { name: 'AZURE_CLIENT_ID', value: identityClientId }
  ],
  map(items(appSettings), s => { name: s.key, value: string(s.value) })
)

resource env 'Microsoft.App/managedEnvironments@2025-01-01' = {
  name: environmentName
  location: location
  tags: tags
  properties: {
    // Logs flow through diagnostic settings below, so no workspace shared key is needed.
    appLogsConfiguration: { destination: 'azure-monitor' }
    // External environment in our VNet: public ingress for the api, private route to SQL.
    vnetConfiguration: {
      infrastructureSubnetId: infrastructureSubnetId
      internal: false
    }
    workloadProfiles: [
      { name: 'Consumption', workloadProfileType: 'Consumption' }
    ]
  }
}

// categoryGroup ('allLogs') needs this preview version; the latest stable version (2016-09-01) predates it.
#disable-next-line use-recent-api-versions
resource envDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: env
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [{ categoryGroup: 'allLogs', enabled: true }]
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

module apiImage 'fetch-image.bicep' = {
  name: 'fetch-api-image'
  params: { exists: apiExists, name: 'api', kind: 'app' }
}

module ingestJobImage 'fetch-image.bicep' = {
  name: 'fetch-ingest-job-image'
  params: { exists: ingestJobExists, name: 'ingest-job', kind: 'job' }
}

var apiImageName = apiExists ? apiImage.outputs.image : apiPlaceholderImage
var ingestImageName = ingestJobExists ? ingestJobImage.outputs.image : jobPlaceholderImage

// HTTP probes only once the real image is deployed; the placeholder has no /healthz on :8000.
var apiProbes = [
  {
    type: 'Startup'
    httpGet: { path: '/healthz', port: 8000 }
    periodSeconds: 5
    failureThreshold: 24
  }
  {
    type: 'Liveness'
    httpGet: { path: '/healthz', port: 8000 }
    periodSeconds: 30
  }
]

resource api 'Microsoft.App/containerApps@2025-01-01' = {
  name: 'api'
  location: location
  tags: union(tags, { 'azd-service-name': 'api' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        { server: registryLoginServer, identity: identityId }
      ]
    }
    template: {
      containers: [
        {
          name: 'api'
          image: apiImageName
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat(sharedEnv, [{ name: 'OTEL_SERVICE_NAME', value: 'stormdesk-api' }])
          probes: apiExists ? apiProbes : []
        }
      ]
      scale: {
        minReplicas: apiMinReplicas
        maxReplicas: apiMaxReplicas
      }
    }
  }
}

resource ingestJob 'Microsoft.App/jobs@2025-01-01' = {
  name: 'ingest-job'
  location: location
  tags: union(tags, { 'azd-service-name': 'ingest-job' })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      scheduleTriggerConfig: {
        cronExpression: ingestCron
        parallelism: 1
        replicaCompletionCount: 1
      }
      replicaTimeout: 600
      replicaRetryLimit: 1
      registries: [
        { server: registryLoginServer, identity: identityId }
      ]
    }
    template: {
      containers: [
        {
          name: 'ingest'
          image: ingestImageName
          // Same image as api; the command selects the job entrypoint. Runs against the placeholder
          // image fail harmlessly until the first `azd deploy`.
          command: ['python', '-m', 'stormdesk.jobs.ingest']
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat(sharedEnv, [{ name: 'OTEL_SERVICE_NAME', value: 'stormdesk-ingest' }])
        }
      ]
    }
  }
}

// One-shot DB bootstrap inside the VNet (SQL is private): contained user for the app identity,
// db/migrations, db/seed. Started by the azd postdeploy hook (infra/hooks/db_init.py) with the
// freshly deployed api image; runs as the SQL Entra admin identity.
resource dbInitJob 'Microsoft.App/jobs@2025-01-01' = {
  name: 'db-init'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
      '${sqlAdminIdentityId}': {}
    }
  }
  properties: {
    environmentId: env.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      // Serverless SQL may need ~1 minute to resume from auto-pause.
      replicaTimeout: 900
      replicaRetryLimit: 0
      registries: [
        { server: registryLoginServer, identity: identityId }
      ]
    }
    template: {
      containers: [
        {
          name: 'db-init'
          image: apiExists ? apiImageName : jobPlaceholderImage
          command: ['python', 'infra/hooks/db_bootstrap.py']
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: [
            { name: 'AZURE_CLIENT_ID', value: sqlAdminIdentityClientId }
            { name: 'SQL_SERVER', value: string(appSettings.SQL_SERVER) }
            { name: 'SQL_DATABASE', value: string(appSettings.SQL_DATABASE) }
            { name: 'AZURE_MANAGED_IDENTITY_NAME', value: appIdentityName }
            { name: 'AZURE_MANAGED_IDENTITY_CLIENT_ID', value: identityClientId }
          ]
        }
      ]
    }
  }
}

output environmentName string = env.name
output apiName string = api.name
output apiUrl string = 'https://${api.properties.configuration.ingress.fqdn}'
output apiFqdn string = api.properties.configuration.ingress.fqdn
output ingestJobName string = ingestJob.name
output dbInitJobName string = dbInitJob.name
