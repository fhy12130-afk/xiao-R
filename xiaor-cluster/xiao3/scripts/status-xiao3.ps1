param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 18080,
    [string]$ModelAlias = "qwen4-35b-a3b-uncensored"
)
$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$exe = "C:\llm\llama-cpp\llama-server.exe"
$exeNorm = $exe.ToLower()
$model = "C:\models\qwen4-35b-a3b-uncensored\Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
$mmproj = "C:\models\qwen4-35b-a3b-uncensored\mmproj-Qwen4-35B-A3B-Uncensored-BF16.gguf"
$mtp = "C:\models\qwen4-35b-a3b-uncensored\mtp-Qwen4-35B-A3B-Uncensored-Q4_K_M.gguf"
$keyFile = "C:\llm\xiao3-api-key.txt"
$runtimeFile = "C:\llm\logs\xiao3-runtime.json"

function Get-ExternalComputeApps([int[]]$IgnorePids) {
    $res = @()
    $out = (& nvidia-smi 2>$null | Out-String)
    if (-not $out -or ($out -notmatch 'Processes:')) { return $res }
    foreach ($ln in ($out -split "`r?`n")) {
        if ($ln -match '^\|\s*\d+\s+\S+\s+\S+\s+(\d+)\s+(C|C\+G)\s+(.+?)\s+(?:\d+MiB|N/A)\s*\|$') {
            $apid = [int]$Matches[1]
            $ptype = $Matches[2]
            $pname = $Matches[3].Trim()
            if ($IgnorePids -contains $apid) { continue }
            if ($ptype -eq 'C' -or ($pname -match '(?i)(python|ls-dyna|dyna|torch|abaqus|clearml)')) {
                $res += ("{0}:{1}" -f $apid, $pname)
            }
        }
    }
    return $res
}

function Get-LlamaVersionInfo([string]$ExePath) {
    $info = [ordered]@{ exit_code = -1; version = "" }
    if (-not (Test-Path $ExePath)) { return $info }
    try {
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $ExePath
        $psi.Arguments = "--version"
        $psi.UseShellExecute = $false
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.CreateNoWindow = $true
        $p = New-Object System.Diagnostics.Process
        $p.StartInfo = $psi
        [void]$p.Start()
        $out = $p.StandardOutput.ReadToEndAsync()
        $err = $p.StandardError.ReadToEndAsync()
        if ($p.WaitForExit(10000)) {
            $p.WaitForExit()
            $info.exit_code = $p.ExitCode
            $txt = ($out.Result + "`n" + $err.Result).Trim()
            $info.version = (($txt -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -First 1) -as [string])
        } else {
            try { $p.Kill() } catch {}
        }
    } catch {}
    return $info
}

$rt = $null
if (Test-Path $runtimeFile) {
    try { $rt = Get-Content $runtimeFile -Raw | ConvertFrom-Json } catch {}
}

# Strictly recognize only the xiao3-runtime.json recorded PID matching CreationDate + exe + exact --port + exact --alias AND listening on $Port
$listenPids = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique)
$aliasRx = '(?:^|\s)--alias(?:\s+|=)["'']?' + [regex]::Escape($ModelAlias) + '["'']?(?:\s|$)'
$portRx = '(?:^|\s)--port(?:\s+|=)' + $Port + '(?:\s|$)'
$ownedPids = @()
if ($rt -and $rt.pid -and $rt.creation_date) {
    $cp = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f [int]$rt.pid) -ErrorAction SilentlyContinue
    if ($cp) {
        $ep = if ($cp.ExecutablePath) { $cp.ExecutablePath.ToLower() } else { "" }
        $cl = if ($cp.CommandLine) { $cp.CommandLine } else { "" }
        if ($ep -eq $exeNorm -and ($cp.CreationDate.ToString("o") -eq [string]$rt.creation_date) -and ($cl -match $portRx) -and ($cl -match $aliasRx)) {
            $ownedPids += [int]$cp.ProcessId
        }
    }
}
$listeningOwned = @($ownedPids | Where-Object { $listenPids -contains $_ })

$health = "offline"
$healthCode = 0
if ($listeningOwned.Count -gt 0) {
    try {
        $resp = Invoke-WebRequest -Uri ("http://{0}:{1}/health" -f $BindHost, $Port) -TimeoutSec 2 -UseBasicParsing
        $healthCode = [int]$resp.StatusCode
        $health = $resp.Content
    } catch {
        if ($_.Exception.Response) {
            $healthCode = [int]$_.Exception.Response.StatusCode.value__
            $health = "http_$healthCode"
        }
    }
}

$gpuFree = -1; $gpuTotal = -1; $gpuUtil = -1; $extComputeApps = @()
try {
    $n = (& nvidia-smi --query-gpu=memory.free,memory.total,utilization.gpu --format=csv,noheader,nounits 2>$null | Select-Object -First 1)
    if ($n) {
        $parts = $n -split ","
        $gpuFree = [int]($parts[0].Trim())
        $gpuTotal = [int]($parts[1].Trim())
        $gpuUtil = [int]($parts[2].Trim())
    }
    $extComputeApps = @(Get-ExternalComputeApps -IgnorePids $ownedPids)
} catch {}

$verInfo = Get-LlamaVersionInfo -ExePath $exe
$cudaDllExists = [bool](Get-ChildItem -Path "C:\llm\llama-cpp" -Filter "cudart64_*.dll" -ErrorAction SilentlyContinue | Select-Object -First 1)
$apiKeyValid = $false
if (Test-Path $keyFile) {
    foreach ($ln in (Get-Content $keyFile -ErrorAction SilentlyContinue)) {
        $s = ($ln -as [string]).Trim()
        if ($s -and (-not $s.StartsWith("#")) -and $s.Length -ge 16) { $apiKeyValid = $true; break }
    }
}

$obj = [ordered]@{
    ok = ($healthCode -eq 200 -and $listeningOwned.Count -gt 0)
    bind_host = $BindHost
    port = $Port
    health_code = $healthCode
    health = $health
    pids = $listeningOwned
    mode = if ($rt -and $listeningOwned.Count -gt 0) { $rt.mode } else { "offline" }
    vision = if ($rt -and $listeningOwned.Count -gt 0) { [bool]$rt.vision } else { $false }
    mtp = if ($rt -and $listeningOwned.Count -gt 0) { [bool]$rt.mtp } else { $false }
    started_at = if ($rt -and $listeningOwned.Count -gt 0) { $rt.started_at } else { "" }
    exe_exists = (Test-Path $exe)
    cuda_dll_exists = $cudaDllExists
    llama_version_exit_code = $verInfo.exit_code
    llama_version = $verInfo.version
    api_key_valid = $apiKeyValid
    model_exists = (Test-Path $model)
    model_bytes = if (Test-Path $model) { (Get-Item $model).Length } else { 0 }
    mmproj_exists = (Test-Path $mmproj)
    mtp_exists = (Test-Path $mtp)
    gpu_free_mib = $gpuFree
    gpu_total_mib = $gpuTotal
    gpu_util_pct = $gpuUtil
    external_gpu_compute_apps = $extComputeApps
}
$obj | ConvertTo-Json -Compress
