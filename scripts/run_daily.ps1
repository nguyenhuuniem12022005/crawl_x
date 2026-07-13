# run_daily.ps1 — Chay crawl hang ngay, khong can mo UI
# Su dung: .\scripts\run_daily.ps1
# Hoac lich chay tu dong bang Windows Task Scheduler.

$ErrorActionPreference = "Stop"

$ROOT = Split-Path -Parent $PSScriptRoot
$PYTHON = Join-Path $ROOT ".venv-win\Scripts\python.exe"

# Fallback: dung python trong PATH neu khong co venv
if (-not (Test-Path $PYTHON)) {
    $PYTHON = "python"
}

Write-Host "[run_daily] Bat dau chay: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"

# Chay pipeline headless qua x_runner
& $PYTHON -m src.x_runner `
    --config-from-env `
    --log data/runner.log

$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Warning "[run_daily] Pipeline ket thuc voi ma loi $code"
    exit $code
}

Write-Host "[run_daily] Hoan thanh: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
