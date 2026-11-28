param(
    [Parameter(Position = 0)][string]$PackagePath,
    [string]$InstallDir = $PSScriptRoot
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $InstallDir -PathType Container)) { throw 'InstallDir must be an existing installation folder.' }
$InstallDir = (Resolve-Path -LiteralPath $InstallDir).Path
$TempRoot = Join-Path ([IO.Path]::GetTempPath()) ('bpq-update-' + [guid]::NewGuid().ToString('N'))
$TargetExe = Join-Path $InstallDir 'fault-assistant.exe'
$TargetInternal = Join-Path $InstallDir '_internal'
$BackupRoot = Join-Path $InstallDir ('.update-backup\' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
$Log = Join-Path $InstallDir '.ota-update.log'
function Rotate-UpdateLog {
    try {
        if (-not (Test-Path -LiteralPath $Log -PathType Leaf)) { return }
        if ((Get-Item -LiteralPath $Log).Length -lt 1MB) { return }
        $older = "$Log.2"; $newer = "$Log.1"
        if (Test-Path -LiteralPath $older) { Remove-Item -LiteralPath $older -Force }
        if (Test-Path -LiteralPath $newer) { Move-Item -LiteralPath $newer -Destination $older -Force }
        Move-Item -LiteralPath $Log -Destination $newer -Force
    } catch {}
}
function Log([string]$Text) {
    Rotate-UpdateLog
    Add-Content -LiteralPath $Log -Encoding UTF8 -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text)
}
function Keep-Recent-UpdateBackups {
    $base = Join-Path $InstallDir '.update-backup'
    try {
        if (-not (Test-Path -LiteralPath $base -PathType Container)) { return }
        $dirs = @(Get-ChildItem -LiteralPath $base -Directory | Sort-Object Name -Descending)
        foreach ($dir in ($dirs | Select-Object -Skip 3)) {
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force
        }
    } catch { Log "Backup retention warning: $($_.Exception.Message)" }
}
function Remove-LegacyReleaseFiles {
    $versionFile = ([char]0x7248).ToString() + ([char]0x672C).ToString() + '.txt'
    $helpFile = ([char]0x4F7F).ToString() + ([char]0x7528).ToString() + ([char]0x8BF4).ToString() + ([char]0x660E).ToString() + '.txt'
    foreach ($name in @($versionFile, $helpFile, 'upgrade.sh', 'ota_apply.sh')) {
        $path = Join-Path $InstallDir $name
        try {
            if (Test-Path -LiteralPath $path -PathType Leaf) {
                Remove-Item -LiteralPath $path -Force
                Log "Removed obsolete release file: $name"
            }
        } catch { Log ("Legacy release cleanup warning for " + $name + ": " + $_.Exception.Message) }
    }
}
New-Item -ItemType Directory -Path $TempRoot | Out-Null
try {
    if (-not $PackagePath) {
        if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
            throw '请从 GitHub Releases 下载 fault-assistant-windows-x64.zip，然后把压缩包路径作为第一个参数传入。'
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
    $NewExe = Get-ChildItem -LiteralPath $ExtractDir -Filter 'fault-assistant.exe' -File -Recurse | Where-Object { Test-Path (Join-Path $_.Directory.FullName '_internal') -PathType Container } | Select-Object -First 1
    if (-not $NewExe) { throw '压缩包不是新版 onedir 安装包（缺少 _internal 目录）。' }
    $NewInternal = Join-Path $NewExe.Directory.FullName '_internal'
    if (-not (Test-Path -LiteralPath $TargetExe -PathType Leaf)) { throw 'fault-assistant.exe was not found in InstallDir.' }

    New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null
    Copy-Item -LiteralPath $TargetExe -Destination (Join-Path $BackupRoot 'fault-assistant.exe')
    if (Test-Path -LiteralPath $TargetInternal -PathType Container) {
        Copy-Item -LiteralPath $TargetInternal -Destination (Join-Path $BackupRoot '_internal') -Recurse
    }
    Log "Full package update started. Package=$Archive InstallDir=$InstallDir"
    Get-Process -Name 'fault-assistant' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $TargetExe } |
        Stop-Process -Force
    Start-Sleep -Milliseconds 1200

    Copy-Item -LiteralPath $NewExe.FullName -Destination "$TargetExe.new" -Force
    Move-Item -LiteralPath "$TargetExe.new" -Destination $TargetExe -Force
    $StagedInternal = Join-Path $InstallDir '_internal.new'
    if (Test-Path -LiteralPath $StagedInternal) { Remove-Item -LiteralPath $StagedInternal -Recurse -Force }
    Copy-Item -LiteralPath $NewInternal -Destination $StagedInternal -Recurse
    if (Test-Path -LiteralPath $TargetInternal) { Remove-Item -LiteralPath $TargetInternal -Recurse -Force }
    Move-Item -LiteralPath $StagedInternal -Destination $TargetInternal
    $NewRoot = $NewExe.Directory.FullName
    foreach ($helperName in @('upgrade.ps1', 'upgrade.sh', 'ota_apply.ps1', 'ota_apply.sh')) {
        $sourceHelper = Join-Path $NewRoot $helperName
        $targetHelper = Join-Path $InstallDir $helperName
        if ((Test-Path -LiteralPath $sourceHelper -PathType Leaf) -and
            ([IO.Path]::GetFullPath($sourceHelper) -ne [IO.Path]::GetFullPath($targetHelper))) {
            Copy-Item -LiteralPath $sourceHelper -Destination $targetHelper -Force
        }
    }
    $started = Start-Process -FilePath $TargetExe -WorkingDirectory $InstallDir -PassThru
    Log "Full package update started new process PID=$($started.Id). Backup=$BackupRoot"
    Keep-Recent-UpdateBackups
    Log "Backup retention completed; the newest 3 successful update backups are kept."
    Remove-LegacyReleaseFiles
    Write-Host "迁移完成。已启动新版程序（PID=$($started.Id)）。.env、data、local、manuals 保持不变。"
    Write-Host "旧程序备份：$BackupRoot"
} catch {
    Log "Full package update failed: $($_.Exception.Message)"
    try {
        if (Test-Path -LiteralPath (Join-Path $BackupRoot 'fault-assistant.exe')) {
            Copy-Item -LiteralPath (Join-Path $BackupRoot 'fault-assistant.exe') -Destination $TargetExe -Force
            if (Test-Path -LiteralPath (Join-Path $BackupRoot '_internal')) {
                if (Test-Path -LiteralPath $TargetInternal) { Remove-Item -LiteralPath $TargetInternal -Recurse -Force }
                Copy-Item -LiteralPath (Join-Path $BackupRoot '_internal') -Destination $TargetInternal -Recurse
            }
            Start-Process -FilePath $TargetExe -WorkingDirectory $InstallDir | Out-Null
            Log 'Previous runtime restored and restarted.'
        }
    } catch { Log "Restore failed: $($_.Exception.Message)" }
    throw
} finally {
    if (Test-Path -LiteralPath $TempRoot) { Remove-Item -LiteralPath $TempRoot -Recurse -Force }
}
