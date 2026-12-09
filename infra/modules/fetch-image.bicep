targetScope = 'resourceGroup'

// Reads the image an existing container app or job is running, so a re-provision keeps the image
// `azd deploy` pushed. A separate deployment avoids a container app referencing itself.

param exists bool
param name string
@allowed(['app', 'job'])
param kind string = 'app'

resource existingApp 'Microsoft.App/containerApps@2025-01-01' existing = if (exists && kind == 'app') {
  name: name
}

resource existingJob 'Microsoft.App/jobs@2025-01-01' existing = if (exists && kind == 'job') {
  name: name
}

output image string = !exists
  ? ''
  : kind == 'app'
      ? existingApp!.properties.template.containers[0].image
      : existingJob!.properties.template.containers[0].image
