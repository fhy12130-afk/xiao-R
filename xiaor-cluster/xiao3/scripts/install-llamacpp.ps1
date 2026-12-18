param(
    [string]$StageDir = "C:\llm\stage",
    [string]$DestDir = "C:\llm\llama-cpp",
    [string]$LlamaZipName = "llama-b13263-bin-win-cuda-12.4-x64.zip",
    [string]$LlamaZipSha256 = "",
    [string]$CudartZipName = "cudart-llama-bin-win-cuda-12.4-x64.zip",
    [string]$CudartZipSha256 = "",
    [string]$ExpectedBuild = "13263"
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Invoke-NativeCapture([string]$ExePath, [string]$Arguments, [int]$TimeoutMs = 30000) {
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
    $stdoutTask = $p.StandardOutput.ReadToEndAsync()
    $stderrTask = $p.StandardError.ReadToEndAsync()
    if (-not $p.WaitForExit($TimeoutMs)) {
        try { $p.Kill() } catch {}
        throw "Process timed out: $ExePath $Arguments"
    }
    $p.WaitForExit()
    return [ordered]@{ exit_code = $p.ExitCode; stdout = $stdoutTask.Result; stderr = $stderrTask.Result }
}

$llamaZip = Join-Path $StageDir $LlamaZipName
$cudartZip = Join-Path $StageDir $CudartZipName
if (-not (Test-Path $llamaZip)) { throw "Missing required zip: $llamaZip" }
if (-not (Test-Path $cudartZip)) { throw "Missing required cudart zip: $cudartZip" }

if ($LlamaZipSha256) {
    $h = (Get-FileHash -Path $llamaZip -Algorithm SHA256).Hash.ToLower()
    if ($h -ne $LlamaZipSha256.ToLower()) { throw "Llama zip SHA256 mismatch: got $h, want $LlamaZipSha256" }
}
if ($CudartZipSha256) {
    $h = (Get-FileHash -Path $cudartZip -Algorithm SHA256).Hash.ToLower()
    if ($h -ne $CudartZipSha256.ToLower()) { throw "Cudart zip SHA256 mismatch: got $h, want $CudartZipSha256" }
}

$tmpDir = Join-Path "C:\llm" ("llama-cpp-new-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
$bakDir = Join-Path "C:\llm" ("llama-cpp-bak-" + (Get-Date -Format "yyyyMMddHHmmss"))
New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null

$mutex = New-Object System.Threading.Mutex($false, "Global\Xiao3LlamaServerLifecycleMutex")
$locked = $false
try {
    Expand-Archive -Path $llamaZip -DestinationPath $tmpDir -Force
    Expand-Archive -Path $cudartZip -DestinationPath $tmpDir -Force

    $exe = Join-Path $tmpDir "llama-server.exe"
    if (-not (Test-Path $exe)) {
        $found = Get-ChildItem -Path $tmpDir -Recurse -Filter "llama-server.exe" | Select-Object -First 1
        if ($found -and $found.DirectoryName -ne $tmpDir) {
            Copy-Item -Path (Join-Path $found.DirectoryName "*") -Destination $tmpDir -Recurse -Force
        }
    }
    if (-not (Test-Path $exe)) { throw "llama-server.exe not found after extraction" }

    $cudaDll = Get-ChildItem -Path $tmpDir -Filter "cudart64_*.dll" | Select-Object -First 1
    if (-not $cudaDll) { throw "cudart64_*.dll missing in extracted directory" }

    $ver = Invoke-NativeCapture -ExePath $exe -Arguments "--version" -TimeoutMs 30000
    $combined = (($ver.stdout + "`n" + $ver.stderr).Trim())
    if ($ver.exit_code -ne 0) {
        throw "llama-server --version exited with $($ver.exit_code): $combined"
    }
    if ($ExpectedBuild -and ($combined -notmatch ("\b" + [regex]::Escape($ExpectedBuild) + "\b"))) {
        throw "Unexpected llama-server build (expected $ExpectedBuild): $combined"
    }

    # Acquire lifecycle mutex before stopping xiao3 and swapping directory
    $locked = $mutex.WaitOne(30000)
    if (-not $locked) { throw "Timed out acquiring Xiao3 lifecycle mutex during install" }

    if (Test-Path "C:\llm\scripts\stop-xiao3.ps1") {
        $stopOut = & "C:\llm\scripts\stop-xiao3.ps1" -NoMutex
        if ($LASTEXITCODE -ne 0) { throw "stop-xiao3.ps1 failed before directory swap: $stopOut" }
    }

    if (Test-Path $DestDir) {
        Move-Item -Path $DestDir -Destination $bakDir -Force
    }
    Move-Item -Path $tmpDir -Destination $DestDir -Force
    if (Test-Path $bakDir) {
        Remove-Item -Path $bakDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    Remove-Item -Path $llamaZip, $cudartZip -Force -ErrorAction SilentlyContinue

    [ordered]@{
        ok = $true
        dest = $DestDir
        version = ($combined -split "`r?`n" | Where-Object { $_.Trim() } | Select-Object -First 3) -join " | "
    } | ConvertTo-Json -Compress
} catch {
    if (Test-Path $tmpDir) { Remove-Item -Path $tmpDir -Recurse -Force -ErrorAction SilentlyContinue }
    if ((-not (Test-Path $DestDir)) -and (Test-Path $bakDir)) {
        Move-Item -Path $bakDir -Destination $DestDir -Force -ErrorAction SilentlyContinue
    }
    throw
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
