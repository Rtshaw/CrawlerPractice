$ErrorActionPreference = "Stop"
$hostOps = Join-Path (Split-Path -Parent $PSScriptRoot) "host_ops"
$pythonPath = (Get-Command python -ErrorAction Stop).Source
$scratch = Join-Path ([System.IO.Path]::GetTempPath()) ("hostops-" + [guid]::NewGuid())

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw "Assertion failed: $Message" }
}

function Assert-RestrictedAcl {
    param([string]$Path, [string]$UserSid)
    $acl = Get-Acl -LiteralPath $Path
    Assert-True $acl.AreAccessRulesProtected "$Path blocks inheritance"
    $actual = @($acl.GetAccessRules($true, $true, [System.Security.Principal.SecurityIdentifier]) | ForEach-Object {
        "$($_.IdentityReference.Value)|$($_.AccessControlType)|$([int]$_.FileSystemRights)"
    } | Sort-Object)
    $read = [int][System.Security.AccessControl.FileSystemRights]"Read, Synchronize"
    $full = [int][System.Security.AccessControl.FileSystemRights]::FullControl
    $expected = @("$UserSid|Allow|$read", "S-1-5-18|Allow|$full", "S-1-5-32-544|Allow|$full" | Sort-Object)
    Assert-True (($actual -join ";") -eq ($expected -join ";")) "$Path ACL is '$($actual -join ';')', expected '$($expected -join ';')'"
}

try {
    foreach ($name in "install_disk_monitor.ps1", "setup_telegram_secret.ps1", "import_telegram_credentials.ps1") {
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
    & (Join-Path $hostOps "setup_telegram_secret.ps1") -SecretDir $secretDir -ServiceAccount ([Environment]::UserName) -WhatIf | Out-Null
    Assert-True (-not (Test-Path $secretDir)) "secret WhatIf creates nothing"

    New-Item -ItemType Directory -Force -Path $secretDir | Out-Null
    $existing = Join-Path $secretDir "telegram.env"
    [System.IO.File]::WriteAllText($existing, "KEEP")
    & (Join-Path $hostOps "setup_telegram_secret.ps1") -SecretDir $secretDir | Out-Null
    Assert-True ([System.IO.File]::ReadAllText($existing) -eq "KEEP") "existing telegram.env is not overwritten"
    $import = Join-Path $hostOps "import_telegram_credentials.ps1"
    $identity = [Environment]::UserName
    $fakeValues = "FAKE-TOKEN-123", "FAKE-CHAT-456", "FAKE-THREAD-789", "FAKE-OTHER-000"
    function Invoke-Import {
        param([string]$Source, [string]$Dir, [switch]$WhatIfMode)
        $failure = ""
        $extra = @{}
        if ($WhatIfMode) { $extra["WhatIf"] = $true }
        try {
            $text = & $import -SourceEnvFile $Source -SecretDir $Dir -ServiceAccount $identity @extra *>&1 | Out-String
        } catch {
            $failure = $_.Exception.Message
            $text = ""
        }
        return @{ Output = $text; Failure = $failure }
    }
    function Assert-NoFakeValues {
        param($Result, [string]$Label)
        foreach ($fake in $fakeValues) {
            Assert-True (-not ($Result.Output + $Result.Failure).Contains($fake)) "$Label leaks $fake"
        }
    }

    $source = Join-Path $scratch "deploy.env"
    New-Item -ItemType Directory -Force -Path $scratch | Out-Null
    $sourceText = ([string][char]0xFEFF) + "# comment`nOTHER_KEY=FAKE-OTHER-000`nTG_BOT_TOKEN = `"FAKE-TOKEN-123`"`n#TG_CHAT_ID=nope`n  TG_CHAT_ID='FAKE-CHAT-456'  `nTG_THREAD_ID=FAKE-THREAD-789`n"
    [System.IO.File]::WriteAllText($source, $sourceText, (New-Object System.Text.UTF8Encoding($true)))
    $sourceHash = (Get-FileHash $source).Hash

    $dirOne = Join-Path $scratch "import1"
    $whatIfResult = Invoke-Import $source $dirOne -WhatIfMode
    Assert-True (-not (Test-Path $dirOne)) "import WhatIf writes nothing"
    Assert-True ($whatIfResult.Output -match "TG_BOT_TOKEN: present") "WhatIf reports presence"
    Assert-NoFakeValues $whatIfResult "WhatIf"

    $ok = Invoke-Import $source $dirOne
    Assert-True ($ok.Failure -eq "") "import succeeds: $($ok.Failure)"
    $copied = Get-Content (Join-Path $dirOne "telegram.env")
    Assert-True (($copied -join "|") -eq "TG_BOT_TOKEN=FAKE-TOKEN-123|TG_CHAT_ID=FAKE-CHAT-456|TG_THREAD_ID=FAKE-THREAD-789") "only the three keys copied with clean values"
    Assert-True ($ok.Output -match "TG_THREAD_ID: present") "status lines printed"
    Assert-NoFakeValues $ok "import output"
    Assert-True ((Get-FileHash $source).Hash -eq $sourceHash) "source file untouched"
    $userSid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    Assert-RestrictedAcl (Join-Path $dirOne "telegram.env") $userSid
    $setupDir = Join-Path $scratch "setup-real"
    & (Join-Path $hostOps "setup_telegram_secret.ps1") -SecretDir $setupDir -ServiceAccount $identity 6>&1 | Out-Null
    Assert-RestrictedAcl $setupDir $userSid
    Assert-RestrictedAcl (Join-Path $setupDir "telegram.env") $userSid

    $again = Invoke-Import $source $dirOne
    Assert-True ($again.Failure -match "already exists") "refuses when destination exists"
    Assert-NoFakeValues $again "existing-destination refusal"

    $noToken = Join-Path $scratch "no-token.env"
    [System.IO.File]::WriteAllText($noToken, "TG_CHAT_ID=FAKE-CHAT-456`nTG_BOT_TOKEN=`n")
    $dirTwo = Join-Path $scratch "import2"
    $refused = Invoke-Import $noToken $dirTwo
    Assert-True ($refused.Failure -match "must both be present") "refuses when token missing"
    Assert-True (-not (Test-Path (Join-Path $dirTwo "telegram.env"))) "nothing created when token missing"
    Assert-NoFakeValues $refused "missing-token refusal"

    $missing = Invoke-Import (Join-Path $scratch "absent.env") $dirTwo
    Assert-True ($missing.Failure -match "does not exist") "refuses when source missing"

    $noThread = Join-Path $scratch "no-thread.env"
    [System.IO.File]::WriteAllText($noThread, "TG_BOT_TOKEN=FAKE-TOKEN-123`nTG_CHAT_ID=FAKE-CHAT-456`n")
    $dirThree = Join-Path $scratch "import3"
    $optional = Invoke-Import $noThread $dirThree
    Assert-True ($optional.Failure -eq "" -and $optional.Output -match "TG_THREAD_ID: absent") "thread id optional"
    Assert-True ((Get-Content (Join-Path $dirThree "telegram.env")).Count -eq 2) "no thread line written"

    & {
        $calls = New-Object System.Collections.ArrayList
        $mock = @{ Sid = "S-1-5-21-1-2-3-1001"; Race = "" }
        function Get-LocalUser {
            [CmdletBinding()]
            param([string]$Name)
            if ($mock.Race) {
                New-Item -ItemType Directory -Force -Path (Split-Path -Parent $mock.Race) | Out-Null
                [System.IO.File]::WriteAllText($mock.Race, "OTHER-PROCESS")
            }
            if (-not $mock.Sid) { throw "User $Name was not found." }
            [pscustomobject]@{ Name = $Name; SID = [pscustomobject]@{ Value = $mock.Sid } }
        }
        function icacls.exe {
            [void]$calls.Add($args -join " ")
            $global:LASTEXITCODE = 0
        }
        $setup = Join-Path $hostOps "setup_telegram_secret.ps1"
        $runners = @{
            import = { param($dir) & $import -SourceEnvFile $source -SecretDir $dir -ServiceAccount "casey" *>&1 | Out-Null }
            setup = { param($dir) & $setup -SecretDir $dir -ServiceAccount "casey" *>&1 | Out-Null }
        }
        foreach ($kind in "import", "setup") {
            $calls.Clear()
            $mock.Sid = "S-1-5-21-1-2-3-1001"
            & $runners[$kind] (Join-Path $scratch "sid-$kind")
            if ($kind -eq "import") {
                Assert-True ($calls.Count -eq 0) "import applies the DACL at creation, not afterwards"
                Assert-RestrictedAcl (Join-Path $scratch "sid-import\telegram.env") $mock.Sid
            } else {
                Assert-True ($calls.Count -gt 0) "setup calls icacls"
            }
            foreach ($call in $calls) {
                Assert-True ($call.Contains("*S-1-5-21-1-2-3-1001:")) "$kind grants the resolved user SID: $call"
                Assert-True ($call.Contains("*S-1-5-18:")) "$kind grants SYSTEM by SID: $call"
                Assert-True ($call.Contains("*S-1-5-32-544:")) "$kind grants Administrators by SID: $call"
                Assert-True ($call -notmatch "(^|\s)(casey|SYSTEM|Administrators):") "$kind uses no bare account name: $call"
                Assert-True ($call -notmatch "S-1-5-21-1-2-3:") "$kind never grants the machine SID: $call"
            }
            $calls.Clear()
            $mock.Race = Join-Path $scratch "race-$kind\telegram.env"
            try { & $runners[$kind] (Join-Path $scratch "race-$kind") } catch {}
            Assert-True ((Test-Path $mock.Race) -and [System.IO.File]::ReadAllText($mock.Race) -eq "OTHER-PROCESS") "$kind preserves a telegram.env created after the precheck"
            Assert-True ($calls.Count -eq 0) "$kind runs no icacls against another process's file"
            $mock.Race = ""
            foreach ($bad in "", "S-1-5-21-1-2-3", "S-1-5-32-544") {
                $calls.Clear()
                $mock.Sid = $bad
                $dir = Join-Path $scratch "bad-$kind"
                $failure = ""
                try { & $runners[$kind] $dir } catch { $failure = $_.Exception.Message }
                Assert-True ($failure -match "local user SID") "$kind refuses SID '$bad': $failure"
                Assert-True (-not (Test-Path $dir)) "$kind creates nothing for SID '$bad'"
                Assert-True ($calls.Count -eq 0) "$kind runs no icacls for SID '$bad'"
            }
        }
    }
    Write-Host "OK"
} finally {
    if (Test-Path $scratch) {
        $realSetupDir = Join-Path $scratch "setup-real"
        if (Test-Path $realSetupDir) { & icacls.exe $realSetupDir /grant:r "*$([System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value):(OI)(CI)F" | Out-Null }
        Get-ChildItem $scratch -Recurse -Filter telegram.env -ErrorAction SilentlyContinue | ForEach-Object {
            & icacls.exe $_.FullName /grant:r "$([System.Security.Principal.WindowsIdentity]::GetCurrent().Name):F" | Out-Null
        }
        Remove-Item -Recurse -Force $scratch
    }
}
