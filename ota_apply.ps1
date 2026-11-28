param(
    [Parameter(Mandatory=$true)][string]$Package,
    [Parameter(Mandatory=$true)][string]$InstallDir,
    [Parameter(Mandatory=$true)][int]$OldProcessId,
    [Parameter(Mandatory=$true)][int]$Port,
    [Parameter(Mandatory=$true)][string]$Version
)
$ErrorActionPreference = 'Stop'
$Log = Join-Path $InstallDir '.ota-update.log'
function Write-Log([string]$Text) {
    try { Add-Content -LiteralPath $Log -Encoding UTF8 -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text) } catch {}
}
Write-Log "PowerShell updater entered. PID=$PID OldProcessId=$OldProcessId Package=$Package InstallDir=$InstallDir"
Write-Output "PowerShell updater entered."
$Work = Join-Path ([IO.Path]::GetTempPath()) ('bpq-ota-' + [guid]::NewGuid().ToString('N'))
$BackupRoot = Join-Path $InstallDir ('.update-backup\' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
$Target = Join-Path $InstallDir 'fault-assistant.exe'
$NewProcess = $null
$ChangedPaths = @()
$DeletePaths = @()
$Swapped = $false
try {
    $InstallDir = (Resolve-Path -LiteralPath $InstallDir).Path
    $Log = Join-Path $InstallDir '.ota-update.log'
    $Target = Join-Path $InstallDir 'fault-assistant.exe'
    $deadline = (Get-Date).AddSeconds(120)
    while (Get-Process -Id $OldProcessId -ErrorAction SilentlyContinue) {
        if ((Get-Date) -gt $deadline) { throw '旧程序在 120 秒内没有退出。' }
        Start-Sleep -Milliseconds 300
    }
    Write-Log '旧程序已退出，开始检查增量包。'
    if (-not (Test-Path -LiteralPath $Package -PathType Leaf)) { throw 'OTA package is missing.' }
    if (-not (Test-Path -LiteralPath $Target -PathType Leaf)) { throw 'Installed executable was not found.' }
    New-Item -ItemType Directory -Force -Path $Work | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($Package)
    try {
        $names = @($zip.Entries | ForEach-Object { $_.FullName })
        if ($names.Count -ne (@($names | Select-Object -Unique)).Count) { throw '升级包包含重复文件名。' }
        if (@($zip.Entries | Where-Object { $_.FullName.EndsWith('/') -or $_.FullName.Contains('\') }).Count -gt 0) { throw '升级包包含不支持的目录项或路径。' }
        $reader = New-Object IO.StreamReader($zip.GetEntry('manifest.json').Open(), [Text.Encoding]::UTF8)
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($manifest.format -ne 'bpq-ota-v2' -or $manifest.app_id -ne 'bpq' -or $manifest.platform -ne 'windows-x64' -or $manifest.version -ne $Version) {
            throw 'OTA manifest metadata does not match.'
        }
        $helperEntry = $zip.GetEntry('ota_apply.ps1')
        if (-not $helperEntry) { throw '升级包缺少 Windows 更新脚本。' }
        $helperCopy = Join-Path $Work 'ota_apply.ps1'
        $hs = $helperEntry.Open(); $ho = [IO.File]::Create($helperCopy)
        try { $hs.CopyTo($ho) } finally { $hs.Dispose(); $ho.Dispose() }
        if ((Get-FileHash -LiteralPath $helperCopy -Algorithm SHA256).Hash.ToLowerInvariant() -ne [string]$manifest.helper_sha256) {
            throw '升级辅助脚本 SHA256 校验失败。'
        }
        foreach ($property in @($manifest.files.PSObject.Properties)) {
            $rel = [string]$property.Name
            if ([string]::IsNullOrWhiteSpace($rel) -or $rel.Contains('\') -or $rel.StartsWith('/') -or $rel -match '^[A-Za-z]:' -or
                @($rel.Split('/') | Where-Object { $_ -in @('', '.', '..') }).Count -gt 0 -or
                -not ($rel -eq 'fault-assistant.exe' -or $rel.StartsWith('_internal/'))) { throw "不安全的升级文件路径：$rel" }
            $entry = $zip.GetEntry("payload/$rel")
            if (-not $entry) { throw "升级包缺少文件：$rel" }
            $dest = Join-Path $Work ("payload\" + $rel.Replace('/', '\'))
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
            $inputStream = $entry.Open(); $outputStream = [IO.File]::Create($dest)
            try { $inputStream.CopyTo($outputStream) } finally { $inputStream.Dispose(); $outputStream.Dispose() }
            $meta = $property.Value
            if ((Get-Item -LiteralPath $dest).Length -ne [long]$meta.size -or
                (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash.ToLowerInvariant() -ne [string]$meta.sha256) {
                throw "文件校验失败：$rel"
            }
            $ChangedPaths += $rel
        }
        foreach ($relValue in @($manifest.deletes)) {
            $rel = [string]$relValue
            if ([string]::IsNullOrWhiteSpace($rel) -or $rel.Contains('\') -or $rel.StartsWith('/') -or $rel -match '^[A-Za-z]:' -or
                @($rel.Split('/') | Where-Object { $_ -in @('', '.', '..') }).Count -gt 0 -or
                -not ($rel -eq 'fault-assistant.exe' -or $rel.StartsWith('_internal/'))) { throw "不安全的删除路径：$rel" }
            if ($ChangedPaths -contains $rel) { throw "同一文件不能同时更新和删除：$rel" }
            $DeletePaths += $rel
        }
        $expected = @('manifest.json','files.sha256','delete.list','ota_apply.ps1') + @($ChangedPaths | ForEach-Object { "payload/$_" })
        if ($names.Count -ne $expected.Count -or @($names | Where-Object { $expected -notcontains $_ }).Count -gt 0) {
            throw '升级包文件清单与 manifest 不一致。'
        }
    } finally { $zip.Dispose() }

    if (-not [bool]$manifest.full_update) {
        $buildInfoPath = Join-Path $InstallDir '_internal\app\build_info.json'
        if (-not (Test-Path -LiteralPath $buildInfoPath)) { throw '此增量包需要目录版基准程序；请先用完整安装包完成一次迁移。' }
        $base = Get-Content -LiteralPath $buildInfoPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([string]$base.commit -ne [string]$manifest.base_commit) {
            throw "当前程序提交 $($base.commit) 与增量包基准 $($manifest.base_commit) 不一致，拒绝升级。"
        }
    }
    New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null
    $allTouched = @($ChangedPaths) + @($DeletePaths)
    foreach ($rel in $allTouched) {
        $source = Join-Path $InstallDir ($rel.Replace('/', '\'))
        if (Test-Path -LiteralPath $source -PathType Leaf) {
            $backup = Join-Path $BackupRoot ($rel.Replace('/', '\'))
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $backup) | Out-Null
            Copy-Item -LiteralPath $source -Destination $backup
        }
    }
    $Swapped = $true
    foreach ($rel in $ChangedPaths) {
        $source = Join-Path $Work ("payload\" + $rel.Replace('/', '\'))
        $target = Join-Path $InstallDir ($rel.Replace('/', '\'))
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
        Copy-Item -LiteralPath $source -Destination "$target.new" -Force
        Move-Item -LiteralPath "$target.new" -Destination $target -Force
    }
    foreach ($rel in $DeletePaths) {
        $target = Join-Path $InstallDir ($rel.Replace('/', '\'))
        if (Test-Path -LiteralPath $target -PathType Leaf) { Remove-Item -LiteralPath $target -Force }
    }
    Write-Log "程序文件已应用。Changed=$($ChangedPaths.Count) Deleted=$($DeletePaths.Count)。尝试启动新版本。"
    $NewProcess = Start-Process -FilePath $Target -WorkingDirectory $InstallDir -PassThru
    Write-Log "新程序 PID=$($NewProcess.Id)"
    $healthy = $false
    $deadline = (Get-Date).AddSeconds(120)
    while ((Get-Date) -lt $deadline) {
        if ($NewProcess.HasExited) { break }
        try {
            $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 3
            if ($health.ok -eq $true -and $health.version -eq $Version) { $healthy = $true; break }
        } catch {}
        Start-Sleep -Seconds 2
    }
    if (-not $healthy) { throw '新程序启动或健康检查失败，正在回滚。' }
    Write-Log "OTA $Version 成功。备份目录：$BackupRoot"
} catch {
    Write-Log "OTA 失败：$($_.Exception.Message)"
    if ($Swapped) {
        try {
            if ($NewProcess -and -not $NewProcess.HasExited) { Stop-Process -Id $NewProcess.Id -Force -ErrorAction SilentlyContinue }
            foreach ($rel in @($ChangedPaths) + @($DeletePaths)) {
                $target = Join-Path $InstallDir ($rel.Replace('/', '\'))
                $backup = Join-Path $BackupRoot ($rel.Replace('/', '\'))
                if (Test-Path -LiteralPath $backup -PathType Leaf) {
                    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
                    Copy-Item -LiteralPath $backup -Destination $target -Force
                } elseif (Test-Path -LiteralPath $target -PathType Leaf) {
                    Remove-Item -LiteralPath $target -Force
                }
            }
            Start-Process -FilePath $Target -WorkingDirectory $InstallDir | Out-Null
            Write-Log '旧版本文件已恢复并重新启动。'
        } catch { Write-Log "回滚失败：$($_.Exception.Message)" }
    } elseif (Test-Path -LiteralPath $Target -PathType Leaf) {
        try { Start-Process -FilePath $Target -WorkingDirectory $InstallDir | Out-Null; Write-Log '升级失败前未替换文件，已重新启动旧程序。' }
        catch { Write-Log "旧程序重新启动失败：$($_.Exception.Message)" }
    }
    exit 1
} finally {
    if (Test-Path -LiteralPath $Work) { Remove-Item -LiteralPath $Work -Recurse -Force -ErrorAction SilentlyContinue }
}
