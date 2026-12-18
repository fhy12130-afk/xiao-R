param(
    [int]$Port = 18080,
    [string]$ModelAlias = "qwen4-35b-a3b-uncensored",
    [int]$WaitSeconds = 15,
    [switch]$NoMutex
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$mutex = $null
$locked = $false
if (-not $NoMutex) {
    $mutex = New-Object System.Threading.Mutex($false, "Global\Xiao3LlamaServerLifecycleMutex")
}
try {
    if ($mutex) {
        $locked = $mutex.WaitOne(30000)
        if (-not $locked) { throw "Timed out acquiring Xiao3 lifecycle mutex" }
    }

    $exeNorm = "C:\llm\llama-cpp\llama-server.exe".ToLower()
    $runtimeFile = "C:\llm\logs\xiao3-runtime.json"
    $aliasRx = '(?:^|\s)--alias(?:\s+|=)["'']?' + [regex]::Escape($ModelAlias) + '["'']?(?:\s|$)'
    $portRx = '(?:^|\s)--port(?:\s+|=)' + $Port + '(?:\s|$)'

    $stopped = @()
    $failed = @()
    $canClearRuntime = $true

    if (Test-Path $runtimeFile) {
        $rt = $null
        try { $rt = Get-Content $runtimeFile -Raw | ConvertFrom-Json } catch { $canClearRuntime = $false; throw "Corrupt runtime file: $runtimeFile" }
        if ($rt -and $rt.pid -and $rt.creation_date) {
            $tpid = [int]$rt.pid
            $procObj = Get-Process -Id $tpid -ErrorAction SilentlyContinue
            if ($procObj) {
                $cp = $null
                try {
                    $cp = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $tpid) -ErrorAction Stop
                } catch {
                    $canClearRuntime = $false
                    @{ ok = $false; error = "CIM query failed for PID $tpid; runtime preserved"; stopped_pids = $stopped; failed_pids = @($tpid) } | ConvertTo-Json -Compress
                    exit 1
                }
                if (-not $cp) {
                    # Process exited between Get-Process and CIM
                    if (Get-Process -Id $tpid -ErrorAction SilentlyContinue) {
                        $canClearRuntime = $false
                        @{ ok = $false; error = "Unable to verify PID $tpid identity; runtime preserved"; stopped_pids = $stopped; failed_pids = @($tpid) } | ConvertTo-Json -Compress
                        exit 1
                    }
                } else {
                    $ep = if ($cp.ExecutablePath) { $cp.ExecutablePath.ToLower() } else { "" }
                    $cl = if ($cp.CommandLine) { $cp.CommandLine } else { "" }
                    $sameCreation = ($cp.CreationDate.ToString("o") -eq [string]$rt.creation_date)
                    if (-not $sameCreation) {
                        # Original PID exited and OS reused the PID for a different process -> safe to clear stale runtime
                        $canClearRuntime = $true
                    } elseif ($ep -eq $exeNorm -and ($cl -match $portRx) -and ($cl -match $aliasRx)) {
                        try {
                            Stop-Process -Id $tpid -Force -ErrorAction Stop
                            $deadline = (Get-Date).AddSeconds($WaitSeconds)
                            while ((Get-Date) -lt $deadline) {
                                if (-not (Get-Process -Id $tpid -ErrorAction SilentlyContinue)) { break }
                                Start-Sleep -Milliseconds 300
                            }
                            if (Get-Process -Id $tpid -ErrorAction SilentlyContinue) {
                                $failed += $tpid
                                $canClearRuntime = $false
                            } else {
                                $stopped += $tpid
                            }
                        } catch {
                            if (-not (Get-Process -Id $tpid -ErrorAction SilentlyContinue)) {
                                $stopped += $tpid
                            } else {
                                $failed += $tpid
                                $canClearRuntime = $false
                            }
                        }
                    } else {
                        $canClearRuntime = $false
                        @{ ok = $false; error = "PID $tpid creation matched but exe/port/alias mismatch; runtime preserved"; stopped_pids = $stopped; failed_pids = @($tpid) } | ConvertTo-Json -Compress
                        exit 1
                    }
                }
            }
        }
        if ($canClearRuntime -and $failed.Count -eq 0) {
            Remove-Item -Path $runtimeFile -Force -ErrorAction SilentlyContinue
        }
    }

    if ($failed.Count -gt 0) {
        @{ ok = $false; stopped_pids = $stopped; failed_pids = $failed } | ConvertTo-Json -Compress
        exit 1
    }

    @{ ok = $true; stopped_pids = $stopped; failed_pids = @() } | ConvertTo-Json -Compress
    exit 0
} finally {
    if ($locked -and $mutex) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
