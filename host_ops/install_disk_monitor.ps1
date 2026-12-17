[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [Parameter(Mandatory = $true)][string]$PythonPath,
    [string]$TaskName = "HostDiskMonitor",
    [string]$InstallDir = "C:\ProgramData\yurishop\ops\host_ops",
    [int]$IntervalMinutes = 10,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$preview = $DryRun -or $WhatIfPreference
$sourceDir = $PSScriptRoot
$pythonDir = Split-Path -Parent $PythonPath
$windowless = Join-Path $pythonDir "pythonw.exe"
$executable = if (Test-Path -LiteralPath $windowless) { $windowless } else { $PythonPath }
$scriptPath = Join-Path $InstallDir "disk_monitor.py"
$arguments = '"{0}"' -f $scriptPath
$account = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

if (-not $preview -and -not (Test-Path -LiteralPath $PythonPath)) {
    throw "PythonPath does not exist: $PythonPath"
}

Write-Host "Copy host_ops\*.py -> $InstallDir"
Write-Host "Task $TaskName every $IntervalMinutes min: $executable $arguments (user $account, IgnoreNew)"
if ($preview) { return }

New-Item -ItemType Directory -Force -Path $InstallDir -ErrorAction Stop | Out-Null
Copy-Item -Path (Join-Path $sourceDir "*.py") -Destination $InstallDir -Force -ErrorAction Stop

$action = New-ScheduledTaskAction -Execute $executable -Argument $arguments
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force -ErrorAction Stop | Out-Null
$registered = Get-ScheduledTask -TaskName $TaskName -ErrorAction Stop
Write-Host "Registered $TaskName state=$($registered.State)"
