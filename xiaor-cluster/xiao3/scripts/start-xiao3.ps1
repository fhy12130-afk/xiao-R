param(
    [ValidateSet("auto","gpu","cpu")]
    [string]$Mode = "auto",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 18080,
    [int]$CtxSize = 32768,
    [string]$ModelAlias = "qwen4-35b-a3b-uncensored",
    [switch]$Ensure,
    [switch]$ForceGpu,
    [switch]$NoVision,
    [switch]$NoMtp,
    [int]$TotalTimeoutSeconds = 220
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

# Absolute deadline starts at script entry (covers mutex wait, stop, help probe, and all attempts)
$globalDeadline = (Get-Date).AddSeconds($TotalTimeoutSeconds)

function Invoke-NativeCapture([string]$ExePath, [string]$Arguments, [int]$TimeoutMs = 20000) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $ExePath
    $psi.Arguments = $Arguments
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true
    $p = New-Object System.Diagnostics.Process
    $p.StartInfo = $psi
    [void]$p.Start()
    $out = $p.StandardOutput.ReadToEndAsync()
    $err = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($TimeoutMs)) {
        try { $p.Kill() } catch {}
        return [ordered]@{ exit_code = 124; stdout = ""; stderr = "timeout" }
    }
    $p.WaitForExit()
    return [ordered]@{ exit_code = $p.ExitCode; stdout = $out.Result; stderr = $err.Result }
}

function Test-ValidApiKeyFile([string]$Path) {
    if (-not (Test-Path $Path)) { return $false }
    foreach ($ln in (Get-Content -Path $Path -ErrorAction Stop)) {
        $s = ($ln -as [string]).Trim()
        if ($s -and (-not $s.StartsWith("#")) -and $s.Length -ge 16) { return $true }
    }
    return $false
}

function Get-GpuSafetyState([int[]]$IgnorePids) {
    $res = [ordered]@{ ok = $false; free_mib = -1; total_mib = -1; util_pct = -1; external_apps = @() }
    try {
        $q = Invoke-NativeCapture -ExePath "nvidia-smi" -Arguments "--query-gpu=memory.free,memory.total,utilization.gpu --format=csv,noheader,nounits" -TimeoutMs 10000
        if ($q.exit_code -ne 0 -or (-not $q.stdout.Trim())) { return $res }
        $first = ($q.stdout.Trim() -split "`r?`n")[0]
        $parts = $first -split ","
        $res.free_mib = [int]($parts[0].Trim())
        $res.total_mib = [int]($parts[1].Trim())
        $res.util_pct = [int]($parts[2].Trim())

        $qa = Invoke-NativeCapture -ExePath "nvidia-smi" -Arguments "" -TimeoutMs 10000
        if ($qa.exit_code -ne 0 -or ($qa.stdout -notmatch 'Processes:')) { return $res }
        foreach ($ln in ($qa.stdout -split "`r?`n")) {
            if ($ln -match '^\|\s*\d+\s+\S+\s+\S+\s+(\d+)\s+(C|C\+G)\s+(.+?)\s+(?:\d+MiB|N/A)\s*\|$') {
                $apid = [int]$Matches[1]
                $ptype = $Matches[2]
                $pname = $Matches[3].Trim()
                if ($IgnorePids -contains $apid) { continue }
                if ($ptype -eq 'C' -or ($pname -match '(?i)(python|ls-dyna|dyna|torch|abaqus|clearml)')) {
                    $res.external_apps += ("{0}:{1}" -f $apid, $pname)
                }
            }
        }
        $res.ok = $true
    } catch {}
    return $res
}

function Is-GpuSafe($g) {
    return ($g.ok -and $g.external_apps.Count -eq 0 -and $g.free_mib -ge 12000 -and $g.util_pct -lt 25)
}

$exe = "C:\llm\llama-cpp\llama-server.exe"
$exeNorm = $exe.ToLower()
$modelDir = "C:\models\qwen4-35b-a3b-uncensored"
$model = Join-Path $modelDir "Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
$mmproj = Join-Path $modelDir "mmproj-Qwen4-35B-A3B-Uncensored-BF16.gguf"
$mtp = Join-Path $modelDir "mtp-Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
$keyFile = "C:\llm\xiao3-api-key.txt"
$logDir = "C:\llm\logs"
$outLog = Join-Path $logDir "xiao3-server.out.log"
$errLog = Join-Path $logDir "xiao3-server.err.log"
$runtimeFile = Join-Path $logDir "xiao3-runtime.json"

New-Item -ItemType Directory -Path $logDir -Force | Out-Null
if (-not (Test-Path $exe)) { throw "llama-server.exe not found at $exe" }
if (-not (Test-Path $model)) { throw "Model file not found at $model" }
if (-not (Test-ValidApiKeyFile -Path $keyFile)) { throw "Invalid or empty API key file at $keyFile" }

$mutex = New-Object System.Threading.Mutex($false, "Global\Xiao3LlamaServerLifecycleMutex")
$locked = $false
try {
    $locked = $mutex.WaitOne(30000)
    if (-not $locked) { throw "Timed out acquiring Xiao3 lifecycle mutex" }

    $stRaw = & "C:\llm\scripts\status-xiao3.ps1" -BindHost $BindHost -Port $Port -ModelAlias $ModelAlias
    $stObj = $stRaw | ConvertFrom-Json
    $wasRunningCpu = ($stObj.ok -and $stObj.mode -eq "cpu-safe")
    if ($Ensure -and $stObj.ok) {
        $modeMatch = ($Mode -eq "auto") -or ($Mode -eq "cpu" -and $stObj.mode -eq "cpu-safe") -or ($Mode -eq "gpu" -and $stObj.mode -eq "gpu-hybrid")
        if ($modeMatch) {
            Write-Output $stRaw
            exit 0
        }
    }

    # Check GPU safety BEFORE stopping an existing running cpu-safe instance!
    $gInit = Get-GpuSafetyState -IgnorePids @($stObj.pids)
    $gpuSafe = Is-GpuSafe -g $gInit
    if ($Mode -eq "gpu" -and (-not $gpuSafe) -and (-not $ForceGpu)) {
        throw ("Refused GPU start to protect active 4080 workload (free_mib={0}, util={1}%, external_apps={2}). Existing service left untouched." -f $gInit.free_mib, $gInit.util_pct, ($gInit.external_apps -join ", "))
    }

    # Inspect supported flags safely; REQUIRE --api-key-file (never leak secret into .cmd)
    $helpCap = Invoke-NativeCapture -ExePath $exe -Arguments "--help" -TimeoutMs 20000
    if ($helpCap.exit_code -ne 0) {
        throw "llama-server --help failed with exit $($helpCap.exit_code): $($helpCap.stderr)"
    }
    $helpTxt = $helpCap.stdout + "`n" + $helpCap.stderr
    $hasCpuMoe = ($helpTxt -match "--cpu-moe")
    $hasFlashAttn = ($helpTxt -match "--flash-attn")
    $hasDevice = ($helpTxt -match "--device")
    $hasReasoning = ($helpTxt -match "--reasoning-format")
    $hasSpecType = ($helpTxt -match "--spec-type")
    $hasApiKeyFile = ($helpTxt -match "--api-key-file")
    if (-not $hasApiKeyFile) {
        throw "llama-server does not support --api-key-file; refusing to launch without file-based API key auth"
    }

    # Stop only xiao3-owned instance on this port (pass -NoMutex since we already hold it)
    $stopOut = & "C:\llm\scripts\stop-xiao3.ps1" -Port $Port -ModelAlias $ModelAlias -NoMutex
    if ($LASTEXITCODE -ne 0) { throw "Failed to stop previous xiao3 instance: $stopOut" }

    # Refuse if some OTHER service is holding $Port
    $portHolder = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($portHolder) {
        throw "Port $Port is already occupied by non-xiao3 PID $($portHolder.OwningProcess)"
    }

    function Build-Args([string]$runMode, [bool]$wantVision, [bool]$wantMtp) {
        $actualVision = ($wantVision -and (Test-Path $mmproj))
        $actualMtp = $false
        $a = @(
            "--model", "`"$model`"",
            "--alias", $ModelAlias,
            "--host", $BindHost,
            "--port", "$Port",
            "--ctx-size", "$CtxSize",
            "--parallel", "1",
            "--jinja",
            "--api-key-file", "`"$keyFile`""
        )
        if ($hasReasoning) {
            $a += @("--reasoning-format", "deepseek")
        }
        if ($actualVision) {
            $a += @("--mmproj", "`"$mmproj`"")
        }
        if ($runMode -eq "gpu-hybrid") {
            $a += @("--n-gpu-layers", "99", "--threads", "16", "--threads-batch", "24")
            if ($hasCpuMoe) {
                $a += @("--cpu-moe")
            } else {
                $a += @("-ot", "`"\.ffn_.*_exps\.=CPU`"")
            }
            $a += @("-ot", "`"ple=CPU`"")
            if ($hasFlashAttn) {
                $a += @("--flash-attn", "on")
            }
            if ($wantMtp -and $hasSpecType -and (Test-Path $mtp)) {
                $a += @("--model-draft", "`"$mtp`"", "--spec-type", "draft-mtp", "--spec-draft-n-max", "3")
                $actualMtp = $true
            }
        } else {
            if ($hasDevice) {
                $a += @("--device", "none")
            }
            $a += @("--n-gpu-layers", "0", "--threads", "28", "--threads-batch", "32")
        }
        return [ordered]@{ args = $a; vision = $actualVision; mtp = $actualMtp }
    }

    function Cleanup-AttemptProcess([int]$CmdPid, [int]$LlamaPid, [string]$RunnerFile) {
        $toKill = New-Object System.Collections.Generic.HashSet[int]
        if ($LlamaPid -gt 0) { [void]$toKill.Add($LlamaPid) }
        if ($CmdPid -gt 0) {
            Get-CimInstance Win32_Process -Filter ("ParentProcessId={0}" -f $CmdPid) -ErrorAction SilentlyContinue | ForEach-Object {
                [void]$toKill.Add([int]$_.ProcessId)
            }
            [void]$toKill.Add($CmdPid)
        }
        foreach ($kp in $toKill) {
            Stop-Process -Id $kp -Force -ErrorAction SilentlyContinue
        }
        # Wait briefly to confirm release
        $wEnd = (Get-Date).AddSeconds(6)
        while ((Get-Date) -lt $wEnd) {
            $anyAlive = $false
            foreach ($kp in $toKill) {
                if (Get-Process -Id $kp -ErrorAction SilentlyContinue) { $anyAlive = $true; break }
            }
            if (-not $anyAlive) { break }
            Start-Sleep -Milliseconds 300
        }
        if ($RunnerFile -and (Test-Path $RunnerFile)) {
            Remove-Item -Path $RunnerFile -Force -ErrorAction SilentlyContinue
        }
    }

    function Launch-And-Wait([string]$runMode, [bool]$wantVision, [bool]$wantMtp, [int]$attemptBudgetSec) {
        if (((Get-Date).AddSeconds(15)) -gt $globalDeadline) { return $null }

        $built = Build-Args -runMode $runMode -wantVision $wantVision -wantMtp $wantMtp
        $argStr = $built.args -join " "
        $runnerCmd = Join-Path $logDir ("run-xiao3-" + [Guid]::NewGuid().ToString("N").Substring(0, 8) + ".cmd")
        $cmdContent = "@echo off`r`ncd /d C:\llm\llama-cpp`r`n`"$exe`" $argStr 1>>`"$outLog`" 2>>`"$errLog`"`r`n"
        Set-Content -Path $runnerCmd -Value $cmdContent -Encoding ASCII

        foreach ($lf in @($outLog, $errLog)) {
            if ((Test-Path $lf) -and ((Get-Item $lf).Length -gt 20MB)) {
                Move-Item -Path $lf -Destination "$lf.old" -Force
            }
        }

        # FINAL GPU safety gate immediately before Create (using fresh $gNow)
        $gNow = Get-GpuSafetyState -IgnorePids @()
        if ($runMode -eq "gpu-hybrid" -and (-not (Is-GpuSafe -g $gNow)) -and (-not $ForceGpu)) {
            Add-Content -Path $outLog -Value ("=== ABORT gpu-hybrid right before launch: free={0}MiB util={1}% ext={2} ===" -f $gNow.free_mib, $gNow.util_pct, ($gNow.external_apps -join ";"))
            Remove-Item -Path $runnerCmd -Force -ErrorAction SilentlyContinue
            return $null
        }

        Add-Content -Path $outLog -Value ("`n=== START {0} mode={1} vision={2} mtp={3} bind={4}:{5} vram_free={6}MiB ext_apps={7} ===" -f (Get-Date -Format o), $runMode, $built.vision, $built.mtp, $BindHost, $Port, $gNow.free_mib, ($gNow.external_apps -join ";"))

        $res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
            CommandLine = "cmd.exe /c `"$runnerCmd`""
            CurrentDirectory = "C:\llm\llama-cpp"
        }
        if ($res.ReturnValue -ne 0) {
            Remove-Item -Path $runnerCmd -Force -ErrorAction SilentlyContinue
            throw "Win32_Process Create failed with $($res.ReturnValue)"
        }
        $cmdPid = [int]$res.ProcessId

        $capDeadline = (Get-Date).AddSeconds($attemptBudgetSec)
        $deadline = if ($capDeadline -lt $globalDeadline) { $capDeadline } else { $globalDeadline }
        $llamaPid = 0
        $llamaCreation = ""

        while ((Get-Date) -lt $deadline) {
            Start-Sleep -Seconds 2
            if ($llamaPid -eq 0) {
                $child = Get-CimInstance Win32_Process -Filter ("ParentProcessId={0} AND Name='llama-server.exe'" -f $cmdPid) -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($child -and $child.ExecutablePath -and ($child.ExecutablePath.ToLower() -eq $exeNorm)) {
                    $llamaPid = [int]$child.ProcessId
                    $llamaCreation = $child.CreationDate.ToString("o")
                }
            }
            if ($llamaPid -gt 0) {
                $alive = Get-Process -Id $llamaPid -ErrorAction SilentlyContinue
                if (-not $alive) {
                    Cleanup-AttemptProcess -CmdPid $cmdPid -LlamaPid $llamaPid -RunnerFile $runnerCmd
                    return $null
                }
                $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -OwningProcess $llamaPid -ErrorAction SilentlyContinue | Select-Object -First 1
                if ($conn) {
                    try {
                        $resp = Invoke-WebRequest -Uri ("http://{0}:{1}/health" -f $BindHost, $Port) -TimeoutSec 3 -UseBasicParsing
                        if ($resp.StatusCode -eq 200) {
                            $meta = [ordered]@{
                                ok = $true
                                pid = $llamaPid
                                creation_date = $llamaCreation
                                exe_path = $exe
                                alias = $ModelAlias
                                mode = $runMode
                                vision = $built.vision
                                mtp = $built.mtp
                                bind_host = $BindHost
                                port = $Port
                                ctx_size = $CtxSize
                                parallel = 1
                                gpu_free_mib_at_start = $gNow.free_mib
                                model = $model
                                started_at = (Get-Date -Format o)
                            }
                            $meta | ConvertTo-Json | Set-Content -Path $runtimeFile -Encoding UTF8
                            return $meta
                        }
                    } catch {}
                }
            } else {
                $cmdAlive = Get-Process -Id $cmdPid -ErrorAction SilentlyContinue
                if (-not $cmdAlive) {
                    Cleanup-AttemptProcess -CmdPid $cmdPid -LlamaPid 0 -RunnerFile $runnerCmd
                    return $null
                }
            }
        }
        Cleanup-AttemptProcess -CmdPid $cmdPid -LlamaPid $llamaPid -RunnerFile $runnerCmd
        return $null
    }

    $rawAttempts = @()
    $wantV = (-not $NoVision) -and (Test-Path $mmproj)
    $wantM = (-not $NoMtp) -and (Test-Path $mtp) -and $hasSpecType

    if ($Mode -eq "cpu") {
        $rawAttempts += @{ mode="cpu-safe"; vision=$wantV; mtp=$false }
        if ($wantV) { $rawAttempts += @{ mode="cpu-safe"; vision=$false; mtp=$false } }
    } elseif ($Mode -eq "gpu") {
        if ($wantM) { $rawAttempts += @{ mode="gpu-hybrid"; vision=$wantV; mtp=$true } }
        $rawAttempts += @{ mode="gpu-hybrid"; vision=$wantV; mtp=$false }
        if ($wantV) { $rawAttempts += @{ mode="gpu-hybrid"; vision=$false; mtp=$false } }
    } else {
        if ($gpuSafe) {
            if ($wantM) { $rawAttempts += @{ mode="gpu-hybrid"; vision=$wantV; mtp=$true } }
            $rawAttempts += @{ mode="gpu-hybrid"; vision=$wantV; mtp=$false }
            if ($wantV) { $rawAttempts += @{ mode="gpu-hybrid"; vision=$false; mtp=$false } }
        }
        $rawAttempts += @{ mode="cpu-safe"; vision=$wantV; mtp=$false }
        if ($wantV) { $rawAttempts += @{ mode="cpu-safe"; vision=$false; mtp=$false } }
    }

    $seen = @{}
    $attempts = @()
    foreach ($att in $rawAttempts) {
        $k = "{0}|{1}|{2}" -f $att.mode, $att.vision, $att.mtp
        if (-not $seen.ContainsKey($k)) {
            $seen[$k] = $true
            $attempts += $att
        }
    }

    $attemptErr = ""
    try {
        foreach ($att in $attempts) {
            $rem = [int](($globalDeadline - (Get-Date)).TotalSeconds)
            if ($rem -lt 15) { break }
            $needCpuReserve = (($Mode -eq "auto" -or ($Mode -eq "gpu" -and $wasRunningCpu)) -and $att.mode -eq "gpu-hybrid")
            if ($needCpuReserve) {
                if ($rem -le 80) { continue }
                $budget = [math]::Min($rem - 70, 55)
            } else {
                $budget = [math]::Min($rem, 110)
            }
            $res = Launch-And-Wait -runMode $att.mode -wantVision $att.vision -wantMtp $att.mtp -attemptBudgetSec $budget
            if ($res) {
                $res | ConvertTo-Json -Compress
                exit 0
            }
        }
    } catch {
        $attemptErr = $_.Exception.Message
    }

    if ($Mode -eq "gpu" -and $wasRunningCpu) {
        # Best-effort restore previous cpu-safe service strictly within remaining $globalDeadline
        $remRestore = [int](($globalDeadline - (Get-Date)).TotalSeconds)
        if ($remRestore -ge 20) {
            try { [void](Launch-And-Wait -runMode "cpu-safe" -wantVision $wantV -wantMtp $false -attemptBudgetSec $remRestore) } catch {}
        }
    }
    $tailErr = if (Test-Path $errLog) { (Get-Content $errLog -Tail 25) -join "`n" } else { "" }
    throw ("Failed to start llama-server within {0}s. {1} Last stderr:`n{2}" -f $TotalTimeoutSeconds, $attemptErr, $tailErr)
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
