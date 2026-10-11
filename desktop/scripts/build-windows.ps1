$ErrorActionPreference = "Stop"
$desktop = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Push-Location $desktop
& (Join-Path $desktop "scripts\build-sidecar.ps1")
npm run build:frontend
cargo tauri build --bundles msi,nsis
Pop-Location
