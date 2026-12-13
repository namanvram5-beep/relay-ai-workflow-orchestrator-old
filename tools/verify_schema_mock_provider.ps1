# Scenario 6: AI schema enforcement against the pack's scripts/mock_provider.py,
# which replies with prose (not JSON). Prereqs: API + mock world running, NO worker running.
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
$out = Join-Path $root "docs\verification_logs\06_schema_mock_provider.txt"
$env:PYTHONUNBUFFERED = "1"; $env:PYTHONIOENCODING = "utf-8"
$prov = Start-Process -FilePath $py -ArgumentList "scripts\mock_provider.py", "--port", "9001", "--name", "alpha" -PassThru -WindowStyle Hidden
$env:MOCK_WORLD_URL = "http://127.0.0.1:9210"
$env:RELAY_AI_PROVIDER = "openai"; $env:RELAY_AI_BASE_URL = "http://127.0.0.1:9001/v1"
$env:RELAY_AI_MODEL = "alpha-small"; $env:RELAY_AI_API_KEY = "test"
$w = Start-Process -FilePath $py -ArgumentList "-m", "app.worker" -PassThru -WindowStyle Hidden
Start-Sleep 3
& $py tools\demo_scenarios.py --only 6 2>&1 | Out-File -Encoding utf8 $out
"exit=$LASTEXITCODE" | Out-File -Encoding utf8 -Append $out
taskkill /F /T /PID $w.Id | Out-Null
taskkill /F /T /PID $prov.Id | Out-Null
