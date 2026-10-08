$ErrorActionPreference = "Stop"
$desktop = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Push-Location (Join-Path $desktop "..\web")
npm ci
npm run build
Pop-Location
Push-Location $desktop
cargo tauri build --bundles msi,nsis
Pop-Location
