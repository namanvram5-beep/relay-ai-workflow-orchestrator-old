# Full local verification run (Windows PowerShell). Prerequisites: the API is running on
# 127.0.0.1:8080 and the mock world on 127.0.0.1:9210. NO worker may be running:
# the drills spawn and hard-kill their own.
# Writes UTF-8 logs to docs/verification_logs/.
# The API and the drill/smoke workers must point at the same DATABASE_URL (inherited
# from this shell; default SQLite relay.db).
#   -LogDir docs\verification_logs\postgres   -SkipPytest
param([string]$LogDir = "docs\verification_logs", [switch]$SkipPytest)
$ErrorActionPreference = "Continue"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
$out = Join-Path $root $LogDir
New-Item -ItemType Directory -Force -Path $out | Out-Null
$env:MOCK_WORLD_URL = "http://127.0.0.1:9210"
$env:PYTHONUNBUFFERED = "1"
$env:PYTHONIOENCODING = "utf-8"

function Workers { Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'app\.worker' } }
function Log($name, $text) { $text | Out-File -Encoding utf8 -Append (Join-Path $out $name) }

Remove-Item (Join-Path $out "*.txt") -ErrorAction SilentlyContinue
"started $(Get-Date -Format o)" | Out-File -Encoding utf8 (Join-Path $out "00_summary.txt")
$backend = if ($env:DATABASE_URL) { ($env:DATABASE_URL -replace '//[^@]*@', '//***@') } else { "sqlite (relay.db)" }
Log "00_summary.txt" "database: $backend"

# 1. official pack validation
& $py scripts\validate_pack.py 2>&1 | Out-File -Encoding utf8 (Join-Path $out "01_validate_pack.txt")
Log "00_summary.txt" "validate_pack exit=$LASTEXITCODE"

# 2. kill-and-resume drills (each spawns + hard-kills its own worker)
foreach ($point in @("delay", "inflight")) {
    $pre = @(Workers)
    Log "00_summary.txt" "drill $point : worker processes before start = $($pre.Count)"
    & $py tools\kill_resume_drill.py --point $point 2>&1 | Out-File -Encoding utf8 (Join-Path $out "02_drill_$point.txt")
    Log "00_summary.txt" "drill $point exit=$LASTEXITCODE (0 = run succeeded AND duplication_check PASS)"
    $post = @(Workers)
    Log "00_summary.txt" "drill $point : worker processes after = $($post.Count)"
}

# 3. official smoke test with one worker
$w = Start-Process -FilePath $py -ArgumentList "-m", "app.worker" -PassThru -WindowStyle Hidden
Start-Sleep 3
& $py scripts\smoke_test.py --url http://127.0.0.1:8080 --token relay-demo-token --world http://127.0.0.1:9210 2>&1 |
    Out-File -Encoding utf8 (Join-Path $out "03_smoke_test.txt")
Log "00_summary.txt" "smoke_test exit=$LASTEXITCODE"

# 4. guardrail / failure scenarios (same worker, heuristic provider)
& $py tools\demo_scenarios.py --only 1,2,3,4,5 2>&1 | Out-File -Encoding utf8 (Join-Path $out "04_scenarios.txt")
Log "00_summary.txt" "demo_scenarios exit=$LASTEXITCODE"
Stop-Process -Id $w.Id -Force
Start-Sleep 1
Workers | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# 5. unit + engine tests
if (-not $SkipPytest) {
    & $py -m pytest -p no:cacheprovider -v 2>&1 | Out-File -Encoding utf8 (Join-Path $out "05_pytest.txt")
    Log "00_summary.txt" "pytest exit=$LASTEXITCODE"
}
Log "00_summary.txt" "finished $(Get-Date -Format o)"
