[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$ServiceAccount = "casey",
    [string]$SecretDir = "C:\ProgramData\yurishop\secrets"
)

$ErrorActionPreference = "Stop"
$envFile = Join-Path $SecretDir "telegram.env"

if (Test-Path -LiteralPath $envFile) {
    Write-Host "telegram.env already exists; left untouched."
    return
}

$sid = $null
try { $sid = [string](Get-LocalUser -Name $ServiceAccount -ErrorAction Stop).SID.Value } catch {}
if ($sid -notmatch '^S-1-5-21-\d+-\d+-\d+-\d+$') { throw "Cannot resolve ServiceAccount '$ServiceAccount' to a local user SID." }

if ($PSCmdlet.ShouldProcess($envFile, "Create template with restricted ACL")) {
    New-Item -ItemType Directory -Force -Path $SecretDir | Out-Null
    $template = "TG_BOT_TOKEN=", "TG_CHAT_ID=", "# TG_THREAD_ID="
    [System.IO.File]::WriteAllLines($envFile, $template)
    foreach ($target in @($SecretDir, $envFile)) {
        & icacls.exe $target /inheritance:r /grant:r "*${sid}:(OI)(CI)R" "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "icacls failed for $target" }
    }
    Write-Host "Created template $envFile; fill in the values manually."
}
