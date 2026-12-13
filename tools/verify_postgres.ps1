# Full verification against a real PostgreSQL 16 (local, via the dev-only pgserver
# package; no Docker or admin rights needed). Prereqs: mock world on 127.0.0.1:9210,
# NO API or worker running (this script starts its own API on :8080).
#   pip install pgserver==0.1.4
#   powershell -ExecutionPolicy Bypass -File tools\verify_postgres.ps1
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
$py = Join-Path $root ".venv\Scripts\python.exe"
$out = Join-Path $root "docs\verification_logs\postgres"
New-Item -ItemType Directory -Force -Path $out | Out-Null
$env:PYTHONIOENCODING = "utf-8"; $env:PYTHONUNBUFFERED = "1"
$env:MOCK_WORLD_URL = "http://127.0.0.1:9210"

$url = (& $py tools\pg_local.py | Select-Object -Last 1)
$env:DATABASE_URL = $url
$ver = & $py -c "import os, sqlalchemy as sa; from app.db import Base; import app.models; e = sa.create_engine(os.environ['DATABASE_URL']); Base.metadata.drop_all(e); print(e.connect().execute(sa.text('select version()')).scalar())" 2>&1

$api = Start-Process -FilePath $py -ArgumentList "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8080" -PassThru -WindowStyle Hidden
Start-Sleep 6
$health = & $py -c "import httpx; print(httpx.get('http://127.0.0.1:8080/health').text)" 2>&1

# verify_all.ps1 clears the log directory first, so write our own files afterwards
& powershell -NoProfile -ExecutionPolicy Bypass -File tools\verify_all.ps1 -LogDir docs\verification_logs\postgres -SkipPytest
@("server: $ver", "api /health on postgres: $health") | Out-File -Encoding utf8 (Join-Path $out "06_postgres_version.txt")
taskkill /F /T /PID $api.Id | Out-Null
Start-Sleep 2

$env:RELAY_TEST_DATABASE_URL = $url
& $py -m pytest -p no:cacheprovider 2>&1 | Out-File -Encoding utf8 (Join-Path $out "05_pytest_postgres.txt")
"pytest(postgres) exit=$LASTEXITCODE" | Out-File -Encoding utf8 -Append (Join-Path $out "00_summary.txt")
