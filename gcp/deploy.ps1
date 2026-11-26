# Deploys Clipper Studio to Google Cloud Run (serverless: sleeps when unused, one clipping job per video).
#
#   First time:          .\gcp\deploy.ps1 -Project <your-project-id> -Password "pick-a-long-password"
#   After a code change: .\gcp\deploy.ps1 -Project <your-project-id> -Update
#
# Creates: a Cloud Storage bucket (videos, clips, settings, schedule), an image built by Cloud Build from this folder
# (no Docker or GitHub needed), the web app (Cloud Run service, 0-1 instance) and the clipping job (Cloud Run job,
# 4 vCPU / 16 GiB, up to 24 h). Needs the gcloud CLI: winget install Google.CloudSDK, then gcloud auth login.
param(
    [Parameter(Mandatory)][string]$Project,
    [string]$Password,
    [string]$Region = "asia-southeast1",  # Singapore, closest to Manila
    [switch]$Update
)
function g { & gcloud @args --quiet; if ($LASTEXITCODE) { throw "Failed: gcloud $($args -join ' ')" } }

$root = Split-Path $PSScriptRoot
$img = "$Region-docker.pkg.dev/$Project/clipper/clipper:latest"
$bucket = "$Project-clipper"
$sa = "clipper@$Project.iam.gserviceaccount.com"
$vol = @("--add-volume", "name=data,type=cloud-storage,bucket=$bucket", "--add-volume-mount", "volume=data,mount-path=/data")
g config set project $Project

if ($Update) {
    g builds submit $root --tag $img --region $Region
    g run jobs update clipper-worker --image $img --region $Region
    g run deploy clipper-studio --image $img --region $Region
    Write-Host "Updated."
    exit
}
if (-not $Password) { throw "Pass -Password: the site is public on the internet and this protects it." }

g services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com storage.googleapis.com iam.googleapis.com
g artifacts repositories create clipper --repository-format docker --location $Region
g storage buckets create "gs://$bucket" --location $Region --uniform-bucket-level-access
# lets the browser upload videos straight into the bucket (each upload still needs a one-off session URL from the app)
$cors = Join-Path $env:TEMP "clipper-cors.json"
Set-Content $cors '[{"origin":["*"],"method":["PUT"],"responseHeader":["Content-Type","Content-Range"],"maxAgeSeconds":3600}]' -Encoding ascii
g storage buckets update "gs://$bucket" --cors-file $cors
Remove-Item $cors

# your OpenCode login, if you have one, so the cloud uses the same models as your PC
$auth = Join-Path $env:USERPROFILE ".local\share\opencode\auth.json"
if (Test-Path $auth) {
    g storage cp $auth "gs://$bucket/opencode/auth.json"
    Write-Host "Copied your OpenCode login to the bucket."
}

# one account for both: reads/writes the bucket, and the web app uses it to start clipping jobs
g iam service-accounts create clipper --display-name "Clipper Studio"
g storage buckets add-iam-policy-binding "gs://$bucket" --member "serviceAccount:$sa" --role roles/storage.objectAdmin
g projects add-iam-policy-binding $Project --member "serviceAccount:$sa" --role roles/run.developer --condition=None
g iam service-accounts add-iam-policy-binding $sa --member "serviceAccount:$sa" --role roles/iam.serviceAccountUser

g builds submit $root --tag $img --region $Region
g run jobs create clipper-worker --image $img --region $Region --service-account $sa `
    --cpu 4 --memory 16Gi --task-timeout 24h --max-retries 0 @vol
$job = "projects/$Project/locations/$Region/jobs/clipper-worker"
# ponytail: the password is a plain env var (visible to project owners only); move it to Secret Manager if others share the project
# ^|^ = use | between variables, so a password with commas still works
g run deploy clipper-studio --image $img --region $Region --service-account $sa --allow-unauthenticated `
    --port 8765 --cpu 1 --memory 2Gi --min-instances 0 --max-instances 1 --no-cpu-throttling --timeout 3600 `
    --execution-environment gen2 --set-env-vars "^|^GCP_JOB=$job|GCS_BUCKET=$bucket|STUDIO_PASSWORD=$Password" @vol
$url = (& gcloud run services describe clipper-studio --region $Region --format "value(status.url)")
Write-Host ""
Write-Host "Done. Open $url  (any username, your password)"
