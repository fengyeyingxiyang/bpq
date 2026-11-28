param(
    [Parameter(Mandatory=$true)][string]$Package,
    [Parameter(Mandatory=$true)][string]$InstallDir,
    [Parameter(Mandatory=$true)][int]$ParentPid,
    [Parameter(Mandatory=$true)][int]$Port,
    [Parameter(Mandatory=$true)][string]$Version,
    [Parameter(Mandatory=$true)][string]$Sha256
)
$ErrorActionPreference = 'Stop'
$InstallDir = (Resolve-Path -LiteralPath $InstallDir).Path
$Target = Join-Path $InstallDir 'fault-assistant.exe'
$BackupDir = Join-Path $InstallDir '.update-backup'
$Log = Join-Path $InstallDir '.ota-update.log'
$Work = Join-Path ([IO.Path]::GetTempPath()) ('bpq-ota-' + [guid]::NewGuid().ToString('N'))
$Backup = $null
$NewProcess = $null
$Swapped = $false
function Write-Log([string]$Text) { Add-Content -LiteralPath $Log -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text) }
try {
    Write-Log "OTA helper started for version $Version; waiting for process $ParentPid."
    $deadline = (Get-Date).AddSeconds(90)
    while (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) {
        if ((Get-Date) -gt $deadline) { throw '旧程序未能在 90 秒内退出。' }
        Start-Sleep -Milliseconds 300
    }
    if (-not (Test-Path -LiteralPath $Package -PathType Leaf)) { throw 'OTA package is missing.' }
    New-Item -ItemType Directory -Path $Work | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($Package)
    try {
        $names = @($zip.Entries | ForEach-Object { $_.FullName })
        $expected = @('manifest.json', 'fault-assistant.exe', 'ota_apply.ps1')
        if ($names.Count -ne 3 -or (@($names | Where-Object { $expected -notcontains $_ }).Count -gt 0) -or
            (@($expected | Where-Object { $names -notcontains $_ }).Count -gt 0)) { throw 'OTA archive file list is invalid.' }
        $reader = New-Object IO.StreamReader($zip.GetEntry('manifest.json').Open(), [Text.Encoding]::UTF8)
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($manifest.app_id -ne 'bpq' -or $manifest.platform -ne 'windows-x64' -or $manifest.version -ne $Version) { throw 'OTA manifest metadata does not match.' }
        $entry = $zip.GetEntry('fault-assistant.exe')
        $dest = Join-Path $Work 'fault-assistant.exe'
        $inputStream = $entry.Open()
        $outputStream = [IO.File]::Create($dest)
        try { $inputStream.CopyTo($outputStream) } finally { $inputStream.Dispose(); $outputStream.Dispose() }
    } finally { $zip.Dispose() }
    $actualHash = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $Sha256.ToLowerInvariant() -or $actualHash -ne $manifest.files.'fault-assistant.exe'.sha256) { throw 'OTA executable SHA256 mismatch.' }
    if (-not (Test-Path -LiteralPath $Target -PathType Leaf)) { throw 'Installed executable was not found.' }
    New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
    $Backup = Join-Path $BackupDir ("fault-assistant-{0}.exe" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
    Copy-Item -LiteralPath $Target -Destination $Backup
    Copy-Item -LiteralPath $dest -Destination "$Target.new" -Force
    Move-Item -LiteralPath "$Target.new" -Destination $Target -Force
    $Swapped = $true
    $NewProcess = Start-Process -FilePath $Target -WorkingDirectory $InstallDir -PassThru
    Write-Log "Started updated program PID $($NewProcess.Id)."
    $healthy = $false
    $deadline = (Get-Date).AddSeconds(90)
    while ((Get-Date) -lt $deadline) {
        if ($NewProcess.HasExited) { break }
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 3
            if ($health.ok -eq $true -and $health.version -eq $Version) { $healthy = $true; break }
        } catch { }
        Start-Sleep -Seconds 2
    }
    if (-not $healthy) { throw '新程序健康检查失败，正在回滚。' }
    Write-Log "OTA upgrade to $Version succeeded. Backup: $Backup"
} catch {
    Write-Log "OTA upgrade failed: $($_.Exception.Message)"
    if ($Swapped -and $Backup -and (Test-Path -LiteralPath $Backup)) {
        try {
            if ($NewProcess -and -not $NewProcess.HasExited) { Stop-Process -Id $NewProcess.Id -Force -ErrorAction SilentlyContinue }
            Copy-Item -LiteralPath $Backup -Destination $Target -Force
            Start-Process -FilePath $Target -WorkingDirectory $InstallDir | Out-Null
            Write-Log 'Previous executable restored and restarted.'
        } catch { Write-Log "Rollback also failed: $($_.Exception.Message)" }
    } elseif (Test-Path -LiteralPath $Target) {
        try {
            $running = Get-Process -Name 'fault-assistant' -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $Target }
            if (-not $running) {
                Start-Process -FilePath $Target -WorkingDirectory $InstallDir | Out-Null
                Write-Log 'Restarted the existing executable after a pre-swap failure.'
            }
        } catch { Write-Log "Restart after pre-swap failure also failed: $($_.Exception.Message)" }
    }
    exit 1
} finally {
    if (Test-Path -LiteralPath $Work) { Remove-Item -LiteralPath $Work -Recurse -Force -ErrorAction SilentlyContinue }
}
