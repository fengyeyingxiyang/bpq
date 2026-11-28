param(
    [Parameter(Mandatory=$true)][string]$Package,
    [Parameter(Mandatory=$true)][string]$InstallDir,
    [Parameter(Mandatory=$true)][int]$OldProcessId,
    [Parameter(Mandatory=$true)][int]$Port,
    [Parameter(Mandatory=$true)][string]$Version
)
$ErrorActionPreference = 'Stop'
$Log = Join-Path $InstallDir '.ota-update.log'
function Rotate-UpdateLog {
    try {
        if (-not (Test-Path -LiteralPath $Log -PathType Leaf)) { return }
        if ((Get-Item -LiteralPath $Log).Length -lt 1MB) { return }
        $older = "$Log.2"
        $newer = "$Log.1"
        if (Test-Path -LiteralPath $older) { Remove-Item -LiteralPath $older -Force }
        if (Test-Path -LiteralPath $newer) { Move-Item -LiteralPath $newer -Destination $older -Force }
        Move-Item -LiteralPath $Log -Destination $newer -Force
    } catch {}
}
function Write-Log([string]$Text) {
    try {
        Rotate-UpdateLog
        $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Text
        Add-Content -LiteralPath $Log -Encoding UTF8 -Value $line
    } catch {}
}
function Keep-Recent-UpdateBackups {
    $base = Join-Path $InstallDir '.update-backup'
    try {
        if (-not (Test-Path -LiteralPath $base -PathType Container)) { return }
        $dirs = @(Get-ChildItem -LiteralPath $base -Directory | Sort-Object Name -Descending)
        foreach ($dir in ($dirs | Select-Object -Skip 3)) {
            Remove-Item -LiteralPath $dir.FullName -Recurse -Force
        }
    } catch {
        Write-Log "Backup retention warning: $($_.Exception.Message)"
    }
}
function Remove-LegacyReleaseFiles {
    $versionFile = ([char]0x7248).ToString() + ([char]0x672C).ToString() + '.txt'
    $helpFile = ([char]0x4F7F).ToString() + ([char]0x7528).ToString() + ([char]0x8BF4).ToString() + ([char]0x660E).ToString() + '.txt'
    foreach ($name in @($versionFile, $helpFile, 'upgrade.sh', 'ota_apply.sh')) {
        $path = Join-Path $InstallDir $name
        try {
            if (Test-Path -LiteralPath $path -PathType Leaf) {
                Remove-Item -LiteralPath $path -Force
                Write-Log "Removed obsolete release file: $name"
            }
        } catch {
            Write-Log ("Legacy release cleanup warning for " + $name + ": " + $_.Exception.Message)
        }
    }
}
function Get-SafePath([string]$Root, [string]$RelativePath) {
    $parts = $RelativePath.Split('/')
    $child = [string]::Join([string][IO.Path]::DirectorySeparatorChar, $parts)
    return Join-Path $Root $child
}
function Start-BpqApplication([string]$Executable, [string]$WorkingDirectory, [string]$Purpose) {
    $fullExecutable = [IO.Path]::GetFullPath($Executable)
    $fullWorkingDirectory = [IO.Path]::GetFullPath($WorkingDirectory)
    if (-not (Test-Path -LiteralPath $fullExecutable -PathType Leaf)) {
        throw "[$Purpose] Executable not found: $fullExecutable"
    }
    if (-not (Test-Path -LiteralPath $fullWorkingDirectory -PathType Container)) {
        throw "[$Purpose] Working directory not found: $fullWorkingDirectory"
    }
    $fileInfo = Get-Item -LiteralPath $fullExecutable
    Write-Log "[$Purpose] Launch requested. Executable=$fullExecutable; WorkingDirectory=$fullWorkingDirectory; Size=$($fileInfo.Length)"
    $startInfo = New-Object System.Diagnostics.ProcessStartInfo
    $startInfo.FileName = $fullExecutable
    $startInfo.WorkingDirectory = $fullWorkingDirectory
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $true
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [Text.Encoding]::UTF8
    $startInfo.StandardErrorEncoding = [Text.Encoding]::UTF8
    $startInfo.EnvironmentVariables["PYTHONUNBUFFERED"] = "1"
    $startInfo.EnvironmentVariables["PYTHONFAULTHANDLER"] = "1"
    $startInfo.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo = $startInfo
    if (-not ("BpqOtaOutputLogger" -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.IO;
using System.Text;

public static class BpqOtaOutputLogger
{
    private static readonly object Sync = new object();
    private static string LogPath;

    public static void Attach(Process process, string logPath)
    {
        LogPath = logPath;
        process.OutputDataReceived += OnOutput;
        process.ErrorDataReceived += OnError;
    }

    private static void OnOutput(object sender, DataReceivedEventArgs e)
    {
        Write("Application stdout", e.Data);
    }

    private static void OnError(object sender, DataReceivedEventArgs e)
    {
        Write("Application stderr", e.Data);
    }

    private static void RotateIfNeeded()
    {
        const long maxBytes = 1024L * 1024L;
        if (!File.Exists(LogPath) || new FileInfo(LogPath).Length < maxBytes) return;
        string older = LogPath + ".2";
        string newer = LogPath + ".1";
        if (File.Exists(older)) File.Delete(older);
        if (File.Exists(newer)) File.Move(newer, older);
        File.Move(LogPath, newer);
    }

    private static void Write(string stream, string data)
    {
        if (data == null) return;
        try
        {
            lock (Sync)
            {
                RotateIfNeeded();
                string line = "[" + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") +
                    "] [" + stream + "] " + data + Environment.NewLine;
                File.AppendAllText(LogPath, line, new UTF8Encoding(false));
            }
        }
        catch { }
    }
}
'@
    }
    [BpqOtaOutputLogger]::Attach($process, $Log)
    try {
        $started = $process.Start()
        if (-not $started) { throw "[$Purpose] Process.Start() returned false." }
        $process.BeginOutputReadLine()
        $process.BeginErrorReadLine()
        Write-Log "[$Purpose] Process started with stdout/stderr capture. PID=$($process.Id)"
        return $process
    } catch {
        $exception = $_.Exception
        $hresult = '0x' + $exception.HResult.ToString('X8')
        Write-Log "[$Purpose] Process start exception. Type=$($exception.GetType().FullName); HResult=$hresult; Message=$($exception.Message)"
        Write-Log "[$Purpose] Exception details: $($exception.ToString())"
        throw
    }
}
Write-Log "PowerShell updater entered. PID=$PID OldProcessId=$OldProcessId"
Write-Output 'BPQ_OTA_HELPER_READY'
$Work = Join-Path ([IO.Path]::GetTempPath()) ('bpq-ota-' + [guid]::NewGuid().ToString('N'))
$BackupRoot = Join-Path (Join-Path $InstallDir '.update-backup') (Get-Date -Format 'yyyyMMdd-HHmmss-fff')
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
        if ((Get-Date) -gt $deadline) { throw 'Old process did not exit within 120 seconds.' }
        Start-Sleep -Milliseconds 300
    }
    Write-Log 'Old process exited. Validating OTA archive.'
    if (-not (Test-Path -LiteralPath $Package -PathType Leaf)) { throw 'OTA package is missing.' }
    if (-not (Test-Path -LiteralPath $Target -PathType Leaf)) { throw 'Installed executable was not found.' }
    New-Item -ItemType Directory -Force -Path $Work | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($Package)
    try {
        $names = @($zip.Entries | ForEach-Object { $_.FullName })
        if ($names.Count -ne (@($names | Select-Object -Unique)).Count) { throw 'Duplicate archive entry.' }
        $badEntries = @($zip.Entries | Where-Object {
            $_.FullName.EndsWith('/') -or $_.FullName.IndexOf([char]92) -ge 0
        })
        if ($badEntries.Count -gt 0) { throw 'Unsupported archive directory or path.' }
        $manifestEntry = $zip.GetEntry('manifest.json')
        if (-not $manifestEntry) { throw 'manifest.json is missing.' }
        $reader = New-Object IO.StreamReader($manifestEntry.Open(), [Text.Encoding]::UTF8)
        try { $manifest = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
        if ($manifest.format -ne 'bpq-ota-v2' -or $manifest.app_id -ne 'bpq' -or
            $manifest.platform -ne 'windows-x64' -or $manifest.version -ne $Version) {
            throw 'OTA manifest metadata does not match.'
        }
        $helperEntry = $zip.GetEntry('ota_apply.ps1')
        if (-not $helperEntry) { throw 'Updater helper is missing from archive.' }
        $helperCopy = Join-Path $Work 'ota_apply.ps1'
        $hs = $helperEntry.Open()
        $ho = [IO.File]::Create($helperCopy)
        try { $hs.CopyTo($ho) } finally { $hs.Dispose(); $ho.Dispose() }
        $helperHash = (Get-FileHash -LiteralPath $helperCopy -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($helperHash -ne [string]$manifest.helper_sha256) { throw 'Updater helper SHA256 mismatch.' }
        foreach ($property in @($manifest.files.PSObject.Properties)) {
            $rel = [string]$property.Name
            $hasBadSegment = @($rel.Split('/') | Where-Object { $_ -eq '' -or $_ -eq '.' -or $_ -eq '..' }).Count -gt 0
            $hasBackslash = $rel.IndexOf([char]92) -ge 0
            $allowed = ($rel -eq 'fault-assistant.exe') -or $rel.StartsWith('_internal/')
            if ([string]::IsNullOrWhiteSpace($rel) -or $hasBackslash -or $rel.StartsWith('/') -or
                $rel -match '^[A-Za-z]:' -or $hasBadSegment -or -not $allowed) {
                throw "Unsafe update path: $rel"
            }
            $entry = $zip.GetEntry("payload/$rel")
            if (-not $entry) { throw "Missing payload: $rel" }
            $dest = Get-SafePath $Work ("payload/$rel")
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dest) | Out-Null
            $inputStream = $entry.Open()
            $outputStream = [IO.File]::Create($dest)
            try { $inputStream.CopyTo($outputStream) } finally { $inputStream.Dispose(); $outputStream.Dispose() }
            $meta = $property.Value
            $actualHash = (Get-FileHash -LiteralPath $dest -Algorithm SHA256).Hash.ToLowerInvariant()
            if ((Get-Item -LiteralPath $dest).Length -ne [long]$meta.size -or $actualHash -ne [string]$meta.sha256) {
                throw "Payload integrity check failed: $rel"
            }
            $ChangedPaths += $rel
        }
        foreach ($relValue in @($manifest.deletes)) {
            $rel = [string]$relValue
            $hasBadSegment = @($rel.Split('/') | Where-Object { $_ -eq '' -or $_ -eq '.' -or $_ -eq '..' }).Count -gt 0
            $hasBackslash = $rel.IndexOf([char]92) -ge 0
            $allowed = ($rel -eq 'fault-assistant.exe') -or $rel.StartsWith('_internal/')
            if ([string]::IsNullOrWhiteSpace($rel) -or $hasBackslash -or $rel.StartsWith('/') -or
                $rel -match '^[A-Za-z]:' -or $hasBadSegment -or -not $allowed) {
                throw "Unsafe delete path: $rel"
            }
            if ($ChangedPaths -contains $rel) { throw "Path is both updated and deleted: $rel" }
            $DeletePaths += $rel
        }
        $expected = @('manifest.json','files.sha256','delete.list','ota_apply.ps1') + @($ChangedPaths | ForEach-Object { "payload/$_" })
        if ($names.Count -ne $expected.Count -or @($names | Where-Object { $expected -notcontains $_ }).Count -gt 0) {
            throw 'Archive entries do not match the manifest.'
        }
    } finally { $zip.Dispose() }
    if (-not [bool]$manifest.full_update) {
        $buildInfoPath = Join-Path $InstallDir (Join-Path '_internal' (Join-Path 'app' 'build_info.json'))
        if (-not (Test-Path -LiteralPath $buildInfoPath)) {
            throw 'Delta OTA requires a directory-based installation with build_info.json.'
        }
        $base = Get-Content -LiteralPath $buildInfoPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ([string]$base.commit -ne [string]$manifest.base_commit) {
            throw "Installed commit does not match OTA base commit. Installed=$($base.commit) Required=$($manifest.base_commit)"
        }
    }
    New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null
    $allTouched = @($ChangedPaths) + @($DeletePaths)
    foreach ($rel in $allTouched) {
        $source = Get-SafePath $InstallDir $rel
        if (Test-Path -LiteralPath $source -PathType Leaf) {
            $backup = Get-SafePath $BackupRoot $rel
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $backup) | Out-Null
            Copy-Item -LiteralPath $source -Destination $backup
        }
    }
    $Swapped = $true
    foreach ($rel in $ChangedPaths) {
        $source = Get-SafePath $Work ("payload/$rel")
        $destinationPath = Get-SafePath $InstallDir $rel
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destinationPath) | Out-Null
        Copy-Item -LiteralPath $source -Destination "$destinationPath.new" -Force
        Move-Item -LiteralPath "$destinationPath.new" -Destination $destinationPath -Force
    }
    foreach ($rel in $DeletePaths) {
        $destinationPath = Get-SafePath $InstallDir $rel
        if (Test-Path -LiteralPath $destinationPath -PathType Leaf) { Remove-Item -LiteralPath $destinationPath -Force }
    }
    Write-Log "Files applied. Changed=$($ChangedPaths.Count) Deleted=$($DeletePaths.Count). Starting updated application."
    $NewProcess = Start-BpqApplication -Executable $Target -WorkingDirectory $InstallDir -Purpose 'Updated application'
    $NewProcess.Refresh()
    Write-Log "New application PID=$($NewProcess.Id)"
    $healthy = $false
    $healthySince = $null
    $deadline = (Get-Date).AddSeconds(120)
    while ((Get-Date) -lt $deadline) {
        $NewProcess.Refresh()
        if ($NewProcess.HasExited) {
            $NewProcess.WaitForExit()
            Write-Log "New application exited before health confirmation. ExitCode=$($NewProcess.ExitCode)"
            break
        }
        try {
            $listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
            $ownsPort = @($listeners | Where-Object { [int]$_.OwningProcess -eq [int]$NewProcess.Id }).Count -gt 0
            if ($ownsPort) {
                $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 3
                $identityMatches = ($health.ok -eq $true -and
                    $health.version -eq $Version -and
                    [string]$health.commit -eq [string]$manifest.commit)
                if ($identityMatches) {
                    if ($null -eq $healthySince) {
                        $healthySince = Get-Date
                        Write-Log "New application owns port $Port and reports expected build identity; checking stability."
                    } elseif (((Get-Date) - $healthySince).TotalSeconds -ge 10) {
                        $healthy = $true
                        break
                    }
                } else {
                    $healthySince = $null
                    Write-Log "Health endpoint returned unexpected identity. Expected version=$Version commit=$($manifest.commit); actual version=$($health.version) commit=$($health.commit)"
                }
            } else {
                $healthySince = $null
            }
        } catch {
            $healthySince = $null
        }
        Start-Sleep -Seconds 1
    }
    if (-not $healthy) { throw 'New application failed startup or health check. Rolling back.' }
    Write-Log "OTA $Version completed successfully. Backup=$BackupRoot"
    Keep-Recent-UpdateBackups
    Write-Log "Backup retention completed; the newest 3 successful update backups are kept."
    Remove-LegacyReleaseFiles
} catch {
    $failure = $_.Exception
    $failureHresult = '0x' + $failure.HResult.ToString('X8')
    Write-Log "OTA failed: Type=$($failure.GetType().FullName); HResult=$failureHresult; Message=$($failure.Message)"
    Write-Log "OTA failure details: $($failure.ToString())"
    if ($Swapped) {
        try {
            if ($NewProcess -and -not $NewProcess.HasExited) { Stop-Process -Id $NewProcess.Id -Force -ErrorAction SilentlyContinue }
            foreach ($rel in @($ChangedPaths) + @($DeletePaths)) {
                $destinationPath = Get-SafePath $InstallDir $rel
                $backup = Get-SafePath $BackupRoot $rel
                if (Test-Path -LiteralPath $backup -PathType Leaf) {
                    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destinationPath) | Out-Null
                    Copy-Item -LiteralPath $backup -Destination $destinationPath -Force
                } elseif (Test-Path -LiteralPath $destinationPath -PathType Leaf) {
                    Remove-Item -LiteralPath $destinationPath -Force
                }
            }
            $rollbackProcess = Start-BpqApplication -Executable $Target -WorkingDirectory $InstallDir -Purpose 'Rollback application'
            Write-Log "Previous application files restored and application restarted. PID=$($rollbackProcess.Id)"
        } catch { Write-Log "Rollback failed: $($_.Exception.Message)" }
    } elseif (Test-Path -LiteralPath $Target -PathType Leaf) {
        try {
            $rollbackProcess = Start-BpqApplication -Executable $Target -WorkingDirectory $InstallDir -Purpose 'Pre-swap recovery application'
            Write-Log "Update failed before file replacement; previous application restarted. PID=$($rollbackProcess.Id)"
        } catch { Write-Log "Previous application restart failed: $($_.Exception.Message)" }
    }
    exit 1
} finally {
    if (Test-Path -LiteralPath $Work) { Remove-Item -LiteralPath $Work -Recurse -Force -ErrorAction SilentlyContinue }
}
