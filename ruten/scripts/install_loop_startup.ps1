# Create (or remove) a Startup-folder shortcut that launches the fee loop supervisor at login.
# The shortcut runs under the normal interactive session (not Task Scheduler), where Chrome starts reliably.
param(
    [Parameter(Mandatory = $true)]
    [string]$PythonPath,
    [string]$ProjectPath = "",
    [string]$ShortcutName = "RutenFeeLoop",
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
# $PSScriptRoot can be empty inside param defaults on Windows PowerShell 5.1, so resolve it here.
if (-not $ProjectPath) { $ProjectPath = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path) }
$link = Join-Path ([Environment]::GetFolderPath("Startup")) "$ShortcutName.lnk"
if ($Remove) {
    Remove-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
    Write-Host "Removed: $link"
    return
}

$project = (Resolve-Path -LiteralPath $ProjectPath).Path
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$supervisor = Join-Path $project "scripts\run_fee_loop.ps1"
if (-not (Test-Path -LiteralPath $supervisor -PathType Leaf)) { throw "Missing: $supervisor" }

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$supervisor`" -ProjectPath `"$project`" -PythonPath `"$python`""
$shortcut.WorkingDirectory = $project
$shortcut.WindowStyle = 7  # minimized
$shortcut.Save()
Write-Host "Installed startup shortcut: $link"
Write-Host "Disable old tasks first: Disable-ScheduledTask -TaskName RutenFeeHostWorker"
