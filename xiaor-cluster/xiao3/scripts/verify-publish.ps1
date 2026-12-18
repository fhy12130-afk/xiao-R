param(
    [ValidateSet("preflight","ensure-dirs","hash","publish")]
    [string]$Action,
    [string]$ModelDir = "C:\models\qwen4-35b-a3b-uncensored",
    [string]$StageDir = "C:\llm\stage",
    [string]$FileName = "",
    [string]$ExpectedSha256 = "",
    [int]$MinFreeGB = 45,
    [string[]]$AllowedRemoteAddresses = @("127.0.0.1")
)
$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Test-ValidApiKeyFile([string]$Path) {
    if (-not (Test-Path $Path)) { return $false }
    $lines = Get-Content -Path $Path -ErrorAction Stop
    foreach ($ln in $lines) {
        $s = ($ln -as [string]).Trim()
        if ($s -and (-not $s.StartsWith("#")) -and $s.Length -ge 16) {
            return $true
        }
    }
    return $false
}

if ($Action -eq "preflight") {
    $required = @(
        "C:\llm\scripts\install-llamacpp.ps1",
        "C:\llm\scripts\start-xiao3.ps1",
        "C:\llm\scripts\stop-xiao3.ps1",
        "C:\llm\scripts\status-xiao3.ps1",
        "C:\llm\scripts\verify-publish.ps1",
        "C:\llm\xiao3-api-key.txt"
    )
    foreach ($f in $required) {
        if (-not (Test-Path $f)) { throw "Missing required file: $f" }
    }
    if (-not (Test-ValidApiKeyFile -Path "C:\llm\xiao3-api-key.txt")) {
        throw "Invalid or empty API key file: C:\llm\xiao3-api-key.txt"
    }
    $fw = Get-NetFirewallRule -DisplayName "Xiao3-LlamaServer-Internal-18080" -ErrorAction SilentlyContinue
    if (-not $fw -or $fw.Enabled -ne "True" -or $fw.Direction -ne "Inbound" -or $fw.Action -ne "Allow") {
        throw "Firewall rule Xiao3-LlamaServer-Internal-18080 missing or misconfigured"
    }
    $pf = Get-NetFirewallPortFilter -AssociatedNetFirewallRule $fw
    if ($pf.Protocol -ne "TCP" -or ($pf.LocalPort -notcontains "18080")) {
        throw ("Firewall port filter mismatch: proto={0} port={1}" -f $pf.Protocol, ($pf.LocalPort -join ","))
    }
    $af = Get-NetFirewallAddressFilter -AssociatedNetFirewallRule $fw
    $allowedSet = $AllowedRemoteAddresses
    if (-not $af.RemoteAddress -or $af.RemoteAddress.Count -eq 0) {
        throw "Firewall remote address list is empty"
    }
    foreach ($ra in @($af.RemoteAddress)) {
        if ($allowedSet -notcontains $ra) {
            throw "Unexpected RemoteAddress in firewall rule: $ra"
        }
    }
    $freeGB = [math]::Floor((Get-Volume -DriveLetter C).SizeRemaining / 1GB)
    Write-Output ("host C: free={0} GiB (required >= {1} GiB), api_key=valid, fw=strict({2})" -f $freeGB, $MinFreeGB, ($af.RemoteAddress -join ","))
    if ($freeGB -lt $MinFreeGB) { throw "Insufficient C: SSD free space: $freeGB GiB < $MinFreeGB GiB" }
    exit 0
}

if ($Action -eq "ensure-dirs") {
    New-Item -ItemType Directory -Path $ModelDir, $StageDir -Force | Out-Null
    Write-Output "DIRS_OK"
    exit 0
}

if (-not $FileName -or ($FileName -match '[\\/:*?"<>|]') -or ($FileName -eq "..")) {
    throw "Invalid FileName: $FileName"
}

if ($Action -eq "hash") {
    $p = Join-Path $ModelDir $FileName
    if (Test-Path $p) {
        $h = (Get-FileHash -Path $p -Algorithm SHA256).Hash.ToLower()
        Write-Output $h
    } else {
        Write-Output "MISSING"
    }
    exit 0
}

if ($Action -eq "publish") {
    if (-not $ExpectedSha256) { throw "ExpectedSha256 is required for publish" }
    $part = Join-Path $ModelDir ($FileName + ".part")
    $dst = Join-Path $ModelDir $FileName
    if (-not (Test-Path $part)) { throw "Staging part not found: $part" }
    $h = (Get-FileHash -Path $part -Algorithm SHA256).Hash.ToLower()
    if ($h -ne $ExpectedSha256.ToLower()) {
        Remove-Item -Path $part -Force -ErrorAction SilentlyContinue
        throw ("SHA256 mismatch for {0}: got {1}, want {2}" -f $FileName, $h, $ExpectedSha256)
    }
    if (Test-Path $dst) {
        # PS 5.1 requires NullString::Value (plain $null becomes "" and throws in .NET Framework File.Replace)
        [System.IO.File]::Replace($part, $dst, [System.Management.Automation.Language.NullString]::Value)
    } else {
        [System.IO.File]::Move($part, $dst)
    }
    Write-Output ("PUBLISH_OK " + $h)
    exit 0
}
