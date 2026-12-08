<#
.SYNOPSIS
    Create Windows Desktop / Start Menu PWA-style App window shortcuts for Xiaor Web Workbench.

.DESCRIPTION
    Minimal Windows-side helper ONLY: detects Microsoft Edge or Google Chrome and creates
    .lnk shortcuts that open the Workbench URL in a standalone browser app window (--app=<Url>).
    Runs NO sync, NO daemon, and NO agent processes on native Windows; all runtime services
    stay inside WSL2 (Ubuntu + systemd) or on your remote hub.

.EXAMPLE
    powershell.exe -ExecutionPolicy Bypass -File .\windows-pwa-shortcut.ps1 -Url "http://localhost:8788"

.EXAMPLE
    powershell.exe -ExecutionPolicy Bypass -File .\windows-pwa-shortcut.ps1 -Url "http://my-hub:8788" -Name "Xiaor Workbench" -Browser edge
#>

[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$Url = "http://localhost:8788",

    [Parameter(Mandatory = $false)]
    [string]$Name = "Xiaor Workbench",

    [Parameter(Mandatory = $false)]
    [ValidateSet("auto", "edge", "chrome")]
    [string]$Browser = "auto",

    [Parameter(Mandatory = $false)]
    [switch]$NoDesktop,

    [Parameter(Mandatory = $false)]
    [switch]$NoStartMenu,

    [Parameter(Mandatory = $false)]
    [string]$IconPath = "",

    [Parameter(Mandatory = $false)]
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Resolve-BrowserPath {
    param([string]$Preference)

    $edgeCandidates = @(
        "$env:ProgramFiles (x86)\Microsoft\Edge\Application\msedge.exe",
        "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
        "$env:LocalAppData\Microsoft\Edge\Application\msedge.exe"
    )
    $chromeCandidates = @(
        "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
        "$env:ProgramFiles (x86)\Google\Chrome\Application\chrome.exe",
        "$env:LocalAppData\Google\Chrome\Application\chrome.exe"
    )

    $order = switch ($Preference) {
        "edge"   { $edgeCandidates }
        "chrome" { $chromeCandidates }
        default  { $edgeCandidates + $chromeCandidates }
    }

    foreach ($candidate in $order) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return $candidate
        }
    }

    foreach ($cmdName in @("msedge.exe", "chrome.exe")) {
        if ($Preference -eq "edge" -and $cmdName -ne "msedge.exe") { continue }
        if ($Preference -eq "chrome" -and $cmdName -ne "chrome.exe") { continue }
        $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            return $cmd.Source
        }
    }

    return $null
}

if (-not ($Url -match '^https?://')) {
    throw "Invalid -Url '$Url'. Must start with http:// or https://."
}

$browserExe = Resolve-BrowserPath -Preference $Browser
if (-not $browserExe) {
    throw "Could not find Microsoft Edge or Google Chrome. Install Edge/Chrome or specify -Browser edge|chrome."
}

$safeName = ($Name -replace '[\\/:*?"<>|]', '_').Trim()
if ([string]::IsNullOrWhiteSpace($safeName)) {
    $safeName = "Xiaor Workbench"
}

$targets = @()
if (-not $NoDesktop) {
    $desktopDir = [Environment]::GetFolderPath("Desktop")
    if ($desktopDir) {
        $targets += (Join-Path $desktopDir "$safeName.lnk")
    }
}
if (-not $NoStartMenu) {
    $startMenuDir = Join-Path ([Environment]::GetFolderPath("StartMenu")) "Programs"
    if ($startMenuDir) {
        $targets += (Join-Path $startMenuDir "$safeName.lnk")
    }
}

if ($targets.Count -eq 0) {
    Write-Host "[WARN] Both -NoDesktop and -NoStartMenu were specified; nothing to create."
    exit 0
}

$arguments = "--app=$Url"

Write-Host "[INFO] Browser : $browserExe"
Write-Host "[INFO] App URL : $Url"
Write-Host "[INFO] Args    : $arguments"

if ($DryRun) {
    foreach ($lnkPath in $targets) {
        Write-Host "[DRY-RUN] Would create shortcut: $lnkPath"
    }
    exit 0
}

$wsh = New-Object -ComObject WScript.Shell
foreach ($lnkPath in $targets) {
    $parent = Split-Path -Path $lnkPath -Parent
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $shortcut = $wsh.CreateShortcut($lnkPath)
    $shortcut.TargetPath = $browserExe
    $shortcut.Arguments = $arguments
    $shortcut.WorkingDirectory = Split-Path -Path $browserExe -Parent
    $shortcut.Description = "Xiaor Unified Web Workbench ($Url)"
    if ($IconPath -and (Test-Path -LiteralPath $IconPath)) {
        $shortcut.IconLocation = $IconPath
    } else {
        $shortcut.IconLocation = "$browserExe,0"
    }
    $shortcut.Save()
    Write-Host "[OK] Created shortcut: $lnkPath"
}

Write-Host ""
Write-Host "Done. Launch '$safeName' to open the Workbench in a dedicated app window."
Write-Host "Tip: You can also click the browser address-bar 'Install App' icon for native PWA mode."
