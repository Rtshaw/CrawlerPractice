$ErrorActionPreference = "Stop"
$hostOps = Join-Path (Split-Path -Parent $PSScriptRoot) "host_ops"
$pythonPath = (Get-Command python -ErrorAction Stop).Source
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ("hostops-" + [guid]::NewGuid())

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw "Assertion failed: $Message" }
}

try {
    foreach ($name in "install_disk_monitor.ps1", "setup_telegram_secret.ps1") {
        $errors = $null
        [System.Management.Automation.Language.Parser]::ParseFile((Join-Path $hostOps $name), [ref]$null, [ref]$errors) | Out-Null
        Assert-True ($errors.Count -eq 0) "$name parses"
    }

    $installDir = Join-Path $scratch "ops"
    $out = & (Join-Path $hostOps "install_disk_monitor.ps1") -PythonPath $pythonPath -InstallDir $installDir -TaskName "HostDiskMonitor-WhatIfTest" -WhatIf 6>&1 | Out-String
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    Assert-True ($out.Contains("user $identity")) "installer principal uses the current Windows identity"
    Assert-True ($out -match "every 10 min") "installer preview shows 10 minute interval"
    Assert-True (-not (Test-Path $installDir)) "WhatIf copies nothing"
    Assert-True (-not (Get-ScheduledTask -TaskName "HostDiskMonitor-WhatIfTest" -ErrorAction SilentlyContinue)) "WhatIf registers nothing"

    $secretDir = Join-Path $scratch "secrets"
    & (Join-Path $hostOps "setup_telegram_secret.ps1") -SecretDir $secretDir -WhatIf | Out-Null
    Assert-True (-not (Test-Path $secretDir)) "secret WhatIf creates nothing"

    New-Item -ItemType Directory -Force -Path $secretDir | Out-Null
    $existing = Join-Path $secretDir "telegram.env"
    [System.IO.File]::WriteAllText($existing, "KEEP")
    & (Join-Path $hostOps "setup_telegram_secret.ps1") -SecretDir $secretDir | Out-Null
    Assert-True ([System.IO.File]::ReadAllText($existing) -eq "KEEP") "existing telegram.env is not overwritten"
    Write-Host "OK"
} finally {
    if (Test-Path $scratch) { Remove-Item -Recurse -Force $scratch }
}
