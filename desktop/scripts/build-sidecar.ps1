$ErrorActionPreference = "Stop"
$desktop = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$repo = Split-Path -Parent $desktop
$python = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } else { Join-Path $repo ".venv\Scripts\python.exe" }
if (-not (Test-Path $python)) {
  $systemPython = Get-Command python -ErrorAction SilentlyContinue
  if ($systemPython) { $python = $systemPython.Source }
}
if (-not (Test-Path $python)) { throw "找不到 Python：$python；请设置 PYTHON_BIN 或先运行 bootstrap" }
& $python -c "import sys; sys.exit('Python 3.10+ required') if sys.version_info < (3, 10) else None"
if ($LASTEXITCODE -ne 0) { throw "需要 Python 3.10+" }

$target = $env:TAURI_ENV_TARGET_TRIPLE
if (-not $target) { $target = $env:TARGET }
if (-not $target) {
  $target = (& rustc -vV | Select-String '^host:').ToString().Split(':', 2)[1].Trim()
}
if (-not $target) { throw "找不到 Rust target triple；请设置 TAURI_ENV_TARGET_TRIPLE" }

$name = "abs-core-$target"
$output = Join-Path $desktop "src-tauri\binaries"
$build = Join-Path $repo ".build\pyinstaller\$target"
New-Item -ItemType Directory -Force -Path $output, (Join-Path $build "work"), (Join-Path $build "spec") | Out-Null
& $python -m PyInstaller --version | Out-Null
if ($LASTEXITCODE -ne 0) { throw "当前 Python 环境没有 PyInstaller；请安装 PyInstaller 6.x 后重试" }

Remove-Item (Join-Path $output "$name.exe"), (Join-Path $output $name) -Force -ErrorAction SilentlyContinue
& $python -m PyInstaller --noconfirm --clean --onefile `
  --name $name `
  --paths (Join-Path $repo "src") `
  --add-data "$(Join-Path $repo 'src\abs_lab\web');abs_lab\web" `
  --add-data "$(Join-Path $repo 'src\abs_lab\personas');abs_lab\personas" `
  --workpath (Join-Path $build "work") `
  --distpath $output `
  --specpath (Join-Path $build "spec") `
  (Join-Path $repo "run.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 构建失败" }
Write-Host "built Tauri Core sidecar: $(Join-Path $output "$name.exe")"
