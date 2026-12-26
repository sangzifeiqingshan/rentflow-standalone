$ErrorActionPreference = 'Stop'
Set-Location (Split-Path $PSScriptRoot -Parent)
$python = (Get-Command python).Source
$directory = Join-Path (Get-Location) 'artifacts/p2-testing'
if (!(Test-Path "$directory/local.env")) { throw 'Run prepare_p2_local.py first' }
docker compose -p rentflow-p2-local --env-file artifacts/p2-testing/local.env -f compose.p2-local.yaml up -d --wait postgres redis
if ($LASTEXITCODE -ne 0) { throw 'Local databases did not become ready' }
$record = Join-Path $directory 'processes.json'
if (Test-Path $record) {
    $old = Get-Content $record | ConvertFrom-Json
    foreach ($entry in $old.PSObject.Properties) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($entry.Value)"
        if ($process -and $process.CommandLine -like '*tools.p2_host_runtime*') { throw 'P2 processes already running; stop the recorded processes first' }
    }
}
$started = @{}
foreach ($name in @('api','worker','beat')) {
    $arguments = switch ($name) {
        'api' { @('-m','uvicorn','tools.p2_host_runtime:create_app','--factory','--host','127.0.0.1','--port','18020') }
        'worker' { @('-m','celery','-A','tools.p2_host_runtime:celery','worker','--pool=solo','--concurrency=1','--without-gossip','--without-mingle','--loglevel=INFO') }
        'beat' { @('-m','celery','-A','tools.p2_host_runtime:celery','beat','--schedule',"$directory/host-instance/p2-beat",'--loglevel=INFO') }
    }
    $process = Start-Process $python -ArgumentList $arguments -WorkingDirectory (Get-Location) -WindowStyle Hidden -RedirectStandardOutput "$directory/$name.stdout.log" -RedirectStandardError "$directory/$name.stderr.log" -PassThru
    $started[$name] = $process.Id
}
$started | ConvertTo-Json | Set-Content $record
Write-Output 'P2 local services started at http://127.0.0.1:18020 (Windows solo worker)'
