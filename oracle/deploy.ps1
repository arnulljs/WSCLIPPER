# Puts Clipper Studio on your Oracle Cloud Always Free server (runs 24/7, your PC can be off).
#
#   First time:          .\oracle\deploy.ps1 -Ip 1.2.3.4 -Key C:\Users\you\Downloads\ssh-key.key -Password "pick-a-long-password"
#   After a code change: .\oracle\deploy.ps1 -Ip 1.2.3.4 -Key C:\Users\you\Downloads\ssh-key.key
#
# The first time it also copies your PC's Studio settings (Zernio key, accounts, autopilot, hashtags) and OpenCode login.
param(
    [Parameter(Mandatory)][string]$Ip,
    [Parameter(Mandatory)][string]$Key,
    [string]$Password,
    [string]$User = "ubuntu"
)
function Invoke-Native { & $args[0] $args[1..($args.Count - 1)]; if ($LASTEXITCODE) { throw "Failed: $($args -join ' ')" } }

$root = Split-Path $PSScriptRoot
$dst = "$User@$Ip"
$opt = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new")
# Windows OpenSSH refuses a key file other users can read: keep it to you only
icacls $Key /inheritance:r /grant:r "$($env:USERNAME):R" | Out-Null

$files = "clipper.py", "studio.py", "studio.html", "requirements.txt", "oracle\setup.sh" | ForEach-Object { Join-Path $root $_ }
$tmp = New-Item -ItemType Directory -Path (Join-Path $env:TEMP ("clipper-" + (Get-Random)))
try {
    if ($Password) {
        Set-Content -Path "$tmp\password" -Value $Password -NoNewline -Encoding ascii
        $files += "$tmp\password"
        if (Test-Path "$root\studio\settings.json") { $files += "$root\studio\settings.json" }
        $auth = Join-Path $env:USERPROFILE ".local\share\opencode\auth.json"
        if (Test-Path $auth) { $files += $auth }
    }
    Invoke-Native ssh @opt $dst "mkdir -p ~/clipper-src"
    Invoke-Native scp @opt @files "${dst}:clipper-src/"
} finally {
    Remove-Item -Recurse -Force $tmp  # held the password
}
# -t: the first run shows a Tailscale login link you need to open
Invoke-Native ssh @opt -t $dst "sed -i 's/\r$//' ~/clipper-src/setup.sh && bash ~/clipper-src/setup.sh"
