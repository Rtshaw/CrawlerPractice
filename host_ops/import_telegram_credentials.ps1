[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$SourceEnvFile = "C:\services\ruten-japan-listing-local\deploy.env",
    [string]$SecretDir = "C:\ProgramData\yurishop\secrets",
    [string]$ServiceAccount = "casey"
)

$ErrorActionPreference = "Stop"
$destination = Join-Path $SecretDir "telegram.env"
$keys = "TG_BOT_TOKEN", "TG_CHAT_ID", "TG_THREAD_ID"

if (-not (Test-Path -LiteralPath $SourceEnvFile -PathType Leaf)) { throw "Source env file does not exist." }
if (Test-Path -LiteralPath $destination) { throw "Destination telegram.env already exists; refusing to overwrite." }

$sid = $null
try { $sid = [string](Get-LocalUser -Name $ServiceAccount -ErrorAction Stop).SID.Value } catch {}
if ($sid -notmatch '^S-1-5-21-\d+-\d+-\d+-\d+$') { throw "Cannot resolve ServiceAccount '$ServiceAccount' to a local user SID." }

$found = @{}
foreach ($line in [System.IO.File]::ReadLines($SourceEnvFile)) {
    $line = $line.TrimStart([char]0xFEFF).Trim()
    if ($line.StartsWith("#")) { continue }
    if ($line -match '^(TG_BOT_TOKEN|TG_CHAT_ID|TG_THREAD_ID)\s*=\s*(.*)$') {
        $value = $Matches[2].Trim()
        if ($value.Length -ge 2 -and ($value[0] -eq '"' -or $value[0] -eq "'") -and $value[-1] -eq $value[0]) {
            $value = $value.Substring(1, $value.Length - 2).Trim()
        }
        if ($value) { $found[$Matches[1]] = $value }
    }
}
$line = $null; $value = $null

foreach ($key in $keys) {
    $state = if ($found.ContainsKey($key)) { "present" } else { "absent" }
    Write-Host "${key}: $state"
}
if (-not $found.ContainsKey("TG_BOT_TOKEN") -or -not $found.ContainsKey("TG_CHAT_ID")) {
    throw "TG_BOT_TOKEN and TG_CHAT_ID must both be present in the source file."
}
Write-Host "Destination: $destination"

if (-not $PSCmdlet.ShouldProcess($destination, "Create restricted telegram.env from source credentials")) { return }

New-Item -ItemType Directory -Force -Path $SecretDir | Out-Null
$stream = $null
$created = $false
try {
    $security = New-Object System.Security.AccessControl.FileSecurity
    $security.SetSecurityDescriptorSddlForm("D:P(A;;FR;;;$sid)(A;;FA;;;SY)(A;;FA;;;BA)", [System.Security.AccessControl.AccessControlSections]::Access)
    $mode = [System.IO.FileMode]::CreateNew
    $rights = [System.Security.AccessControl.FileSystemRights]::Write
    $share = [System.IO.FileShare]::None
    $options = [System.IO.FileOptions]::None
    $stream = if ($PSVersionTable.PSEdition -eq "Core") {
        [System.IO.FileSystemAclExtensions]::Create((New-Object System.IO.FileInfo $destination), $mode, $rights, $share, 4096, $options, $security)
    } else {
        New-Object System.IO.FileStream($destination, $mode, $rights, $share, 4096, $options, $security)
    }
    $created = $true
    $content = ($keys | Where-Object { $found.ContainsKey($_) } | ForEach-Object { "$_=$($found[$_])" }) -join "`n"
    $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($content + "`n")
    $stream.Write($bytes, 0, $bytes.Length)
    $stream.Dispose()
    $stream = $null
} catch {
    if ($stream) { $stream.Dispose() }
    if (-not $created) { throw "Import failed; telegram.env was not created by this run and was left untouched." }
    Remove-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue
    throw "Import failed; partial telegram.env removed."
}
Write-Host "Imported credentials to $destination"
