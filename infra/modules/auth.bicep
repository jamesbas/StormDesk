targetScope = 'resourceGroup'

extension microsoftGraphV1

// Container Apps built-in authentication (Easy Auth) for the operator console. The admin page and
// review actions have no auth of their own, so the whole app requires a Microsoft Entra sign-in.
// No client secret: without one, Easy Auth uses the OpenID Connect implicit flow (ID token only),
// which is all the console needs. Only the listed users (object IDs) may use the app.

@description('Name of the existing container app to protect.')
param containerAppName string

@description('Public FQDN of the container app (for the redirect URI).')
param appFqdn string

@description('Immutable client-provided key for the app registration (idempotent upserts).')
param appUniqueName string

param appDisplayName string

@description('Entra object IDs allowed to sign in to the console.')
param allowedUserObjectIds array

@description('Paths reachable without signing in.')
param excludedPaths array = ['/healthz']

resource registration 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: appUniqueName
  displayName: appDisplayName
  signInAudience: 'AzureADMyOrg'
  web: {
    redirectUris: ['https://${appFqdn}/.auth/login/aad/callback']
    implicitGrantSettings: { enableIdTokenIssuance: true }
  }
}

resource servicePrincipal 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: registration.appId
}

// Declared by full name rather than with an `existing` parent: in this languageVersion 2.0
// template (Graph extension) ARM reported a circular dependency on the parent app node.
resource authConfig 'Microsoft.App/containerApps/authConfigs@2025-01-01' = {
  name: '${containerAppName}/current'
  dependsOn: [servicePrincipal]
  properties: {
    platform: { enabled: true }
    globalValidation: {
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
      excludedPaths: excludedPaths
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: registration.appId
          openIdIssuer: '${environment().authentication.loginEndpoint}${tenant().tenantId}/v2.0'
        }
        validation: {
          defaultAuthorizationPolicy: {
            allowedPrincipals: { identities: allowedUserObjectIds }
          }
        }
      }
    }
    login: {
      preserveUrlFragmentsForLogins: false
    }
  }
}

output clientId string = registration.appId
