param(
    [Parameter(Position = 0)]
    [string]$PackagePath,
    [string]$InstallDir = $PSScriptRoot
)

$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $InstallDir -PathType Container)) { throw 'InstallDir must be an existing installation folder.' }
$InstallDir = (Resolve-Path -LiteralPath $InstallDir).Path

if ((Test-Path (Join-Path $InstallDir 'docker-compose.yml')) -or (Test-Path (Join-Path $InstallDir 'compose.yml'))) {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker CLI was not found.' }
    Push-Location $InstallDir
    try {
        docker compose pull
        if ($LASTEXITCODE -ne 0) { throw 'Failed to pull the image.' }
        docker compose up -d
        if ($LASTEXITCODE -ne 0) { throw 'Failed to recreate the container. Existing settings and volumes are unchanged.' }
        Write-Host 'Update complete. Existing compose settings and volumes were preserved.'
    } finally { Pop-Location }
    exit 0
}

$TempRoot = Join-Path ([IO.Path]::GetTempPath()) ('bpq-update-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $TempRoot | Out-Null
try {
    if (-not $PackagePath) {
        if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
            throw 'Download fault-assistant-windows-x64.zip from GitHub Releases, then run: .\upgrade.ps1 <zip-path>. For a private repository, sign in to GitHub in your browser.'
        }
        $tag = gh release view --repo fengyeyingxiyang/bpq --json tagName --jq .tagName
        if ($LASTEXITCODE -ne 0 -or -not $tag) { throw 'Could not read the latest release. Check gh authentication and repository access.' }
        gh release download $tag --repo fengyeyingxiyang/bpq --pattern 'fault-assistant-windows-x64.zip' --dir $TempRoot
        if ($LASTEXITCODE -ne 0) { throw 'Failed to download the update package.' }
        $PackagePath = Join-Path $TempRoot 'fault-assistant-windows-x64.zip'
    }

    $Archive = (Resolve-Path -LiteralPath $PackagePath).Path
    $ExtractDir = Join-Path $TempRoot 'unpacked'
    Expand-Archive -LiteralPath $Archive -DestinationPath $ExtractDir -Force
    $NewExe = Get-ChildItem -LiteralPath $ExtractDir -Filter 'fault-assistant.exe' -File -Recurse | Select-Object -First 1
    if (-not $NewExe) { throw 'The archive does not contain fault-assistant.exe; use the Windows package.' }

    $TargetExe = Join-Path $InstallDir 'fault-assistant.exe'
    if (-not (Test-Path -LiteralPath $TargetExe)) { throw 'fault-assistant.exe was not found here. Run this script from the existing install folder.' }
    $version = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backupDir = Join-Path $InstallDir '.update-backup'
    New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
    Copy-Item -LiteralPath $TargetExe -Destination (Join-Path $backupDir "fault-assistant-$version.exe")

    Get-Process -Name 'fault-assistant' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $TargetExe } |
        Stop-Process -Force
    Start-Sleep -Milliseconds 800
    Copy-Item -LiteralPath $NewExe.FullName -Destination $TargetExe -Force
    Start-Process -FilePath $TargetExe -WorkingDirectory $InstallDir
    Write-Host 'Update complete. .env, data, local, and manuals were preserved. The previous executable is in .update-backup.'
} finally {
    if (Test-Path -LiteralPath $TempRoot) { Remove-Item -LiteralPath $TempRoot -Recurse -Force }
}

