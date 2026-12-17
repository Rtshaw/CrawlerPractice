# Supervisor for `scheduled_run.py --loop`: starts the resident worker, restarts it with a growing delay.
# Payment safety stays in scheduled_run.py (slot gate, claims, locks); this script never pays by itself.
param(
    [Parameter(Mandatory = $true)]
    [string]$PythonPath,
    [string]$ProjectPath = "",
    [string]$EnvFile = "",
    [string]$RuntimePath = "",
    [string]$WorkerScript = "",
    [ValidateRange(1, 3600)]
    [int]$RestartDelaySeconds = 30,
    [ValidateRange(1, 3600)]
    [int]$MaxRestartDelaySeconds = 600,
    [ValidateRange(1, 86400)]
    [int]$StableAfterSeconds = 300,
    [int]$MaxRestarts = 0,   # 0 = unlimited; tests use a small number
    [switch]$SkipOldTaskCheck
)

$ErrorActionPreference = "Stop"
# $PSScriptRoot can be empty inside param defaults on Windows PowerShell 5.1, so resolve it here.
if (-not $ProjectPath) { $ProjectPath = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path) }
if ($MaxRestartDelaySeconds -lt $RestartDelaySeconds) {
    throw "MaxRestartDelaySeconds must be >= RestartDelaySeconds."
}

if ($RuntimePath -and -not $WorkerScript) {
    throw "RuntimePath is only allowed together with WorkerScript; the real worker always uses <project>\runtime\state."
}

$project = (Resolve-Path -LiteralPath $ProjectPath).Path
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$worker = if ($WorkerScript) { (Resolve-Path -LiteralPath $WorkerScript).Path } else { Join-Path $project "scheduled_run.py" }
$runtime = if ($RuntimePath) { [IO.Path]::GetFullPath($RuntimePath) } else { Join-Path $project "runtime" }
$statePath = Join-Path $runtime "state"
$logRoot = Join-Path $runtime "logs\loop-supervisor"
if (-not (Test-Path -LiteralPath $worker -PathType Leaf)) { throw "Worker script not found: $worker" }

# Old Task Scheduler triggers would race this loop for the same slots (claims prevent double payment, but not noise).
if (-not $SkipOldTaskCheck) {
    $active = @(
        foreach ($name in "RutenFeeHostWorker", "RutenFeePayment", "RutenFeeDockerWorker") {
            Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue |
                Where-Object { $_.State -ne "Disabled" } | ForEach-Object { $_.TaskName }
        }
    )
    if ($active.Count -gt 0) {
        throw "Old scheduled task(s) still enabled: $($active -join ', '). Disable them first (Disable-ScheduledTask -TaskName <name>)."
    }
}

# One supervisor per user session.
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\RutenFeeLoopSupervisor", [ref]$createdNew)
if (-not $createdNew) { throw "Another fee loop supervisor is already running." }

New-Item -ItemType Directory -Force -Path $statePath, $logRoot | Out-Null
$logPath = Join-Path $logRoot ((Get-Date).ToString("yyyyMMdd-HHmmss") + "-$PID.log")
function Write-Status {
    param([string]$Status)
    $line = "[{0}] {1}" -f ([DateTimeOffset]::Now.ToString("o")), $Status
    Add-Content -LiteralPath $logPath -Value $line -Encoding UTF8
    Write-Host $line
}

try {
    # Fixed interpreter check: catches the Python311-without-tzdata/selenium class of failure before waiting for a slot.
    if (-not $WorkerScript) {
        $check = & $python -c "import zoneinfo; zoneinfo.ZoneInfo('Asia/Taipei'); import selenium, undetected_chromedriver, requests" 2>&1
        if ($LASTEXITCODE -ne 0) { throw "Python environment check failed for ${python}: $($check | Select-Object -Last 1)" }
    }

    # Same allow-list as run_fee_host.ps1: only the two OTP values reach the worker.
    $envFilePath = if ($EnvFile) { (Resolve-Path -LiteralPath $EnvFile).Path } else { Join-Path $project ".env" }
    if (Test-Path -LiteralPath $envFilePath -PathType Leaf) {
        $allowedNames = @("OTP_SERVER_URL", "OTP_CONSUMER_TOKEN")
        foreach ($line in Get-Content -LiteralPath $envFilePath) {
            if ($line -notmatch '^\s*([^#][^=]*)=(.*)$') { continue }
            $name = $Matches[1].Trim()
            if ($allowedNames -notcontains $name) { continue }
            $value = $Matches[2].Trim()
            if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
                $value = $value.Substring(1, $value.Length - 2)
            }
            [Environment]::SetEnvironmentVariable($name, $value, "Process")
        }
    }
    foreach ($name in "OTP_SERVER_URL", "OTP_CONSUMER_TOKEN") {
        if (-not [Environment]::GetEnvironmentVariable($name, "Process")) { throw "Required environment value is missing: $name" }
    }

    $workerArgs = @(if ($WorkerScript) { $worker } else { $worker, "--loop", "--state-dir", $statePath })
    $delay = $RestartDelaySeconds
    $restarts = 0
    while ($true) {
        Write-Status "loop_worker_started restart=$restarts"
        $started = [DateTime]::UtcNow
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            # Stream worker output to the console and the log; the loop's own per-slot logs live under runtime\logs\<date>.
            & $python @workerArgs 2>&1 | ForEach-Object {
                $text = $_.ToString()
                Add-Content -LiteralPath $logPath -Value $text -Encoding UTF8
                Write-Host $text
            }
            $exitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousPreference
        }
        $ranSeconds = ([DateTime]::UtcNow - $started).TotalSeconds
        # A run that stayed up long enough is healthy: reset the backoff, otherwise double it.
        $delay = if ($ranSeconds -ge $StableAfterSeconds) { $RestartDelaySeconds } else { [Math]::Min($delay * 2, $MaxRestartDelaySeconds) }
        Write-Status ("loop_worker_exited exit_code={0} ran={1:N0}s restart_in={2}s" -f $exitCode, $ranSeconds, $delay)
        $restarts++
        if ($MaxRestarts -gt 0 -and $restarts -ge $MaxRestarts) { break }
        Start-Sleep -Seconds $delay
    }
} finally {
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
