# Deploys Clipper Studio to Azure Container Apps (serverless, scales to zero).
#
#   First time:          .\azure\deploy.ps1 -Password "pick-a-long-password"
#   After a code change: .\azure\deploy.ps1 -Update
# Without -Image, Azure Container Registry builds the image from this folder (no GitHub or Docker needed).
# With -Image ghcr.io/<you>/clipper:latest it uses that public image instead.
#
# Creates in resource group "clipper": a storage account (file share for videos/clips/settings + a queue),
# a Container Apps environment, the web app (0.5-1 vCPU, sleeps when unused) and the clipping job (4 vCPU / 8 GiB,
# wakes once per video). Needs the Azure CLI: winget install Microsoft.AzureCLI, then az login.
param(
    [string]$Image,
    [string]$Password,
    [string]$Group = "clipper",
    [string]$Location = "southeastasia",
    [switch]$Update
)
function az2 { & az @args; if ($LASTEXITCODE) { throw "Failed: az $($args -join ' ')" } }

$reg = ""; $regSecret = ""
if (-not $Image) {
    # ponytail: Basic registry ~US$5/month; Docker Hub is free but needs Docker Desktop to push
    az2 group create -n $Group -l $Location -o none
    $acr = az acr list -g $Group --query "[0].name" -o tsv
    if (-not $acr) {
        $acr = "clipacr" + (Get-Random -Minimum 10000000 -Maximum 99999999)
        az2 acr create -n $acr -g $Group -l $Location --sku Basic --admin-enabled true -o none
    }
    az2 acr build -r $acr -t clipper:latest (Split-Path $PSScriptRoot)
    $Image = "$acr.azurecr.io/clipper:latest"
    $acrPass = az acr credential show -n $acr --query "passwords[0].value" -o tsv
    $regSecret = @"
    - name: acr-pass
      value: '$acrPass'
"@
    $reg = @"
    registries:
    - server: $acr.azurecr.io
      username: $acr
      passwordSecretRef: acr-pass
"@
}

if ($Update) {
    # a new revision suffix forces the web app to pull the fresh :latest image
    az2 containerapp update -n clipper-studio -g $Group --image $Image --revision-suffix ("v" + (Get-Date -Format "yyMMddHHmm")) -o none
    az2 containerapp job update -n clipper-worker -g $Group --image $Image -o none
    Write-Host "Updated."
    exit
}
if (-not $Password) { throw "Pass -Password: the site is public on the internet and this protects it." }

az2 extension add -n containerapp --upgrade --only-show-errors
az2 provider register -n Microsoft.App --wait
az2 group create -n $Group -l $Location -o none

$storage = "clip" + (Get-Random -Minimum 10000000 -Maximum 99999999)
Write-Host "Storage account: $storage"
az2 storage account create -n $storage -g $Group -l $Location --sku Standard_LRS --kind StorageV2 --min-tls-version TLS1_2 -o none
$key = az storage account keys list -n $storage -g $Group --query "[0].value" -o tsv
$conn = az storage account show-connection-string -n $storage -g $Group -o tsv
az2 storage share-rm create --storage-account $storage -g $Group -n clipdata --quota 200 -o none
az2 storage queue create -n clips --account-name $storage --account-key $key -o none
# lets the browser upload videos straight into the share (every upload still needs a 12-hour signed link from the app)
az2 storage cors add --services f --methods PUT OPTIONS --origins "*" --allowed-headers "*" --exposed-headers "*" --max-age 3600 --account-name $storage --account-key $key

# your OpenCode login, if you have one, so the cloud uses the same models as your PC
$auth = Join-Path $env:USERPROFILE ".local\share\opencode\auth.json"
if (Test-Path $auth) {
    az2 storage directory create -n opencode -s clipdata --account-name $storage --account-key $key -o none
    az2 storage file upload -s clipdata --source $auth --path opencode/auth.json --account-name $storage --account-key $key -o none
    Write-Host "Copied your OpenCode login to the cloud share."
}

# no Log Analytics workspace (it bills per GB); job logs are written to the share and shown in the page
az2 containerapp env create -n clipper-env -g $Group -l $Location --logs-destination none -o none
az2 containerapp env storage set -n clipper-env -g $Group --storage-name clipdata --azure-file-account-name $storage `
    --azure-file-account-key $key --azure-file-share-name clipdata --access-mode ReadWrite -o none
$envId = az containerapp env show -n clipper-env -g $Group --query id -o tsv

$pw = $Password.Replace("'", "''")
$volumes = @"
    volumes:
    - name: data
      storageType: AzureFile
      storageName: clipdata
"@
$app = @"
location: $Location
properties:
  managedEnvironmentId: $envId
  configuration:
    ingress:
      external: true
      targetPort: 8765
    secrets:
    - name: az-conn
      value: '$conn'
    - name: studio-pass
      value: '$pw'
$regSecret
$reg
  template:
    containers:
    - name: studio
      image: $Image
      resources:
        cpu: 0.5
        memory: 1Gi
      env:
      - name: AZURE_STORAGE_CONNECTION_STRING
        secretRef: az-conn
      - name: STUDIO_PASSWORD
        secretRef: studio-pass
      volumeMounts:
      - volumeName: data
        mountPath: /data
    scale:
      minReplicas: 0
      maxReplicas: 1
$volumes
"@
$job = @"
location: $Location
properties:
  environmentId: $envId
  configuration:
    triggerType: Event
    replicaTimeout: 28800
    replicaRetryLimit: 0
    secrets:
    - name: az-conn
      value: '$conn'
$regSecret
$reg
    eventTriggerConfig:
      parallelism: 1
      replicaCompletionCount: 1
      scale:
        minExecutions: 0
        maxExecutions: 1
        pollingInterval: 30
        rules:
        - name: clip-queue
          type: azure-queue
          metadata:
            accountName: $storage
            queueName: clips
            queueLength: '1'
          auth:
          - secretRef: az-conn
            triggerParameter: connection
  template:
    containers:
    - name: worker
      image: $Image
      args: ["--worker-once"]
      resources:
        cpu: 4.0
        memory: 8Gi
      env:
      - name: AZURE_STORAGE_CONNECTION_STRING
        secretRef: az-conn
      volumeMounts:
      - volumeName: data
        mountPath: /data
$volumes
"@
$tmp = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ("clipper-" + (Get-Random)))
try {
    Set-Content -Path "$tmp\app.yaml" -Value $app -Encoding ascii
    Set-Content -Path "$tmp\job.yaml" -Value $job -Encoding ascii
    az2 containerapp create -n clipper-studio -g $Group --yaml "$tmp\app.yaml" -o none
    az2 containerapp job create -n clipper-worker -g $Group --yaml "$tmp\job.yaml" -o none
} finally {
    Remove-Item -Recurse -Force $tmp  # the YAML holds secrets
}
$fqdn = az containerapp show -n clipper-studio -g $Group --query properties.configuration.ingress.fqdn -o tsv
Write-Host ""
Write-Host "Done. Open https://$fqdn  (any username, your password)"
