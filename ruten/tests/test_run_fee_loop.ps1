$ErrorActionPreference = "Stop"

$projectPath = Split-Path -Parent $PSScriptRoot
$supervisorPath = Join-Path $projectPath "scripts\run_fee_loop.ps1"
$pythonPath = (Get-Command python -ErrorAction Stop).Source
$testRoot = Join-Path ([IO.Path]::GetTempPath()) ("ruten-loop-supervisor-" + [guid]::NewGuid().ToString("N"))

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw "Assertion failed: $Message" }
}

function Invoke-Loop {
    param([string[]]$Arguments)
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $supervisorPath `
            -ProjectPath $projectPath -PythonPath $pythonPath -RuntimePath $testRoot @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousPreference
    }
    return [pscustomobject]@{ ExitCode = $exitCode; Output = ($output | Out-String) }
}

try {
    New-Item -ItemType Directory -Force -Path $testRoot | Out-Null
    $envFile = Join-Path $testRoot "ok.env"
    Set-Content -LiteralPath $envFile -Encoding UTF8 -Value "OTP_SERVER_URL=https://example.invalid`nOTP_CONSUMER_TOKEN=test-only-token`nOTHER=ignored"
    $emptyEnv = Join-Path $testRoot "empty.env"
    Set-Content -LiteralPath $emptyEnv -Encoding UTF8 -Value "OTHER=x"
    $stub = Join-Path $testRoot "stub_worker.py"
    Set-Content -LiteralPath $stub -Encoding UTF8 -Value "import os, sys`nprint('STUB_RAN token_present=' + str(bool(os.environ.get('OTP_CONSUMER_TOKEN'))) + ' other=' + str(os.environ.get('OTHER')))`nsys.exit(3)"
    $common = @("-SkipOldTaskCheck", "-WorkerScript", $stub, "-RestartDelaySeconds", "1", "-MaxRestartDelaySeconds", "2")

    # 1. A crashing worker is restarted with a delay, capped at MaxRestarts, and its exit is logged.
    $r = Invoke-Loop ($common + @("-EnvFile", $envFile, "-MaxRestarts", "2"))
    Assert-True ($r.ExitCode -eq 0) "supervisor exits cleanly after MaxRestarts"
    Assert-True (([regex]::Matches($r.Output, "loop_worker_started")).Count -eq 2) "worker started exactly twice"
    Assert-True ($r.Output -match "loop_worker_exited exit_code=3") "worker exit code is recorded"
    Assert-True ($r.Output -match "restart_in=2s") "fast exit doubles the delay (1s -> 2s, capped)"
    Assert-True ($r.Output -match "token_present=True") "allow-listed OTP value reaches the worker"
    Assert-True ($r.Output -match "other=None") "non-allow-listed env values do not reach the worker"
    Assert-True ($r.Output -notmatch "test-only-token") "token never reaches output or log"
    $log = Get-ChildItem -LiteralPath (Join-Path $testRoot "logs\loop-supervisor") -Filter "*.log" | Select-Object -First 1
    Assert-True ($null -ne $log) "supervisor writes a log file"

    # 2. Missing OTP settings fail fast instead of looping.
    $r = Invoke-Loop ($common + @("-EnvFile", $emptyEnv, "-MaxRestarts", "1"))
    Assert-True ($r.ExitCode -ne 0) "missing OTP env is rejected"

    # 3. A second supervisor in the same session is refused.
    $createdNew = $false
    $mutex = New-Object System.Threading.Mutex($true, "Local\RutenFeeLoopSupervisor", [ref]$createdNew)
    try {
        $r = Invoke-Loop ($common + @("-EnvFile", $envFile, "-MaxRestarts", "1"))
        Assert-True ($r.ExitCode -ne 0) "second supervisor is refused while one holds the mutex"
        Assert-True ($r.Output -match "already running") "refusal explains why"
    } finally {
        $mutex.ReleaseMutex(); $mutex.Dispose()
    }

    # 4. Old Task Scheduler jobs must be disabled before the loop may start (only assertable if one is still enabled here).
    $stillEnabled = @(Get-ScheduledTask -TaskName "RutenFeeHostWorker", "RutenFeePayment", "RutenFeeDockerWorker" -ErrorAction SilentlyContinue |
        Where-Object { $_.State -ne "Disabled" })
    $oldCheckArgs = $common | Where-Object { $_ -ne "-SkipOldTaskCheck" }
    $r = Invoke-Loop ($oldCheckArgs + @("-EnvFile", $envFile, "-MaxRestarts", "1"))
    if ($stillEnabled.Count -gt 0) {
        Assert-True ($r.ExitCode -ne 0) "enabled old task blocks the loop"
        Assert-True ($r.Output -match "Old scheduled task") "block message names the old task"
    } else {
        Assert-True ($r.ExitCode -eq 0) "no enabled old task: loop is allowed"
    }

    # 5. A custom RuntimePath may never redirect the real worker (claims and payment.lock live in runtime\state).
    $r = Invoke-Loop @("-SkipOldTaskCheck", "-EnvFile", $envFile, "-MaxRestarts", "1")
    Assert-True ($r.ExitCode -ne 0) "RuntimePath without WorkerScript is rejected"
    Assert-True ($r.Output -match "only allowed together with WorkerScript") "rejection explains why"

    Write-Host "LOOP_SUPERVISOR_TESTS_OK"
} finally {
    if (Test-Path -LiteralPath $testRoot) { Remove-Item -LiteralPath $testRoot -Recurse -Force }
}
