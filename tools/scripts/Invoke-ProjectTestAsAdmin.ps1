# This file runs only as a verified in-memory script block.
if ($args.Count -or $PSCommandPath -or !$reviewedHash) { exit 121 }

$menuIdentity = 'CAC343DE-0005000000000005/CAC343DE-00ED00000000D015/CAC343DE-011A000000010A0B/CAC343DE-018E000000180C13/CAC343DE-00840000001A977C/'
$catalog = @(
    [pscustomobject]@{
        FileId = 'CAC343DE-00750000001A9824/'
        Name = '01-Success.ps1'
        Description = 'Print a success marker and exit 0'
        Hash = '82D90F78DAAF119862421DFDB38E686B7632E81457B4640A889451954DA2EF7D'
    }
    [pscustomobject]@{
        FileId = 'CAC343DE-00E000000000D19A/'
        Name = '02-Failure.ps1'
        Description = 'Print a deliberate failure marker and exit 7'
        Hash = 'E5E1F91F9875268E5CF84368395D02207D524987658280AA1654C80473FC865E'
    }
)
function ConvertTo-Command([string]$Text) {
    return [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($Text))
}

function Get-Bootstrap([bool]$Elevated) {
    return ConvertTo-Command (Get-StartupText $Elevated)
}

function Assert-Startup {
    $bodyHash = Get-Digest ([Text.Encoding]::UTF8.GetBytes($startupBody))
    if (!$launcher -or (Get-Digest $launcher.Bytes) -cne $reviewedHash -or
        $bodyHash -cne '8A16BAD0147971F9AAC1378040DDC30AAA7DBBB4545DE298AA2A7521643B3DC0' -or
        [Environment]::GetCommandLineArgs()[3] -cne (Get-Bootstrap $afterConsent)) {
        throw 'Unexpected startup'
    }
}

function Get-VerifiedMenu {
    foreach ($item in $catalog) {
        if ($item.Name -cnotmatch '\A[0-9]{2}-[A-Za-z]+\.ps1\z') { throw 'Invalid catalog' }
        $file = Get-VerifiedFile "$folder\$($item.Name)" $item.Hash ($menuIdentity + $item.FileId)
        [pscustomobject]@{
            Name = $item.Name
            Description = $item.Description
            Identity = $file.Identity
            Bytes = $file.Bytes
        }
    }
}

function Start-OwnedProcess($StartInfo) {
    return [Diagnostics.Process]::Start($StartInfo)
}

function Invoke-Child([string]$Command, [bool]$Elevate) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = $systemHost
    $start.WorkingDirectory = $root
    $start.UseShellExecute = $Elevate
    if ($Elevate) { $start.Verb = 'runas' }
    $start.RedirectStandardOutput = !$Elevate
    $start.Arguments = "-NoProfile -EncodedCommand $Command"
    $child = Start-OwnedProcess $start
    if (!$child) { throw 'No process returned' }
    try {
        try { $child.WaitForExit() }
        catch {
            # The picker may own a running test. Let it finish its own cleanup.
            if (!$child.HasExited -and !$Elevate) {
                try { $child.Kill() } catch { if (!$child.HasExited) { throw } }
            }
            if (!$child.HasExited -and !$child.WaitForExit(5000)) {
                if (!$Elevate) { throw 'Test shutdown unconfirmed' }
                $child.WaitForExit()
            }
        }
        if (!$child.HasExited) { throw 'Worker still active' }
        $exitCode = $child.ExitCode
        if (!$Elevate) {
            $script:testExit = $exitCode
            # Both pinned fixtures emit a single short line.
            $buffer = [char[]]::new(128)
            $length = $child.StandardOutput.ReadBlock($buffer, 0, $buffer.Length)
            $output = [string]::new($buffer, 0, $length)
            $script:count = [regex]::Matches($output, 'Reviewed ').Count
            if ($output -cne "$script:marker`r`n" -or $exitCode -ne $script:expected) {
                return 121
            }
        }
        return $exitCode
    } finally {
        try {
            if (!$child.HasExited) {
                if (!$Elevate) { $child.Kill() }
                $child.WaitForExit()
            }
            if (!$child.HasExited) { throw 'Exit unconfirmed' }
            if ($null -eq $child.ExitCode) { throw 'Missing exit status' }
            $child.Dispose()
        } catch {
            $script:cleanupFailed = $true
            [Console]::Error.WriteLine('Worker cleanup failed')
        }
    }
}

function Set-Selection([int]$Number) {
    $script:selection = $Number
    if ($Number -eq 1) {
        $script:marker = 'Reviewed success test'
        $script:expected = 0
    } else {
        $script:marker = 'Reviewed deliberate failure test'
        $script:expected = 7
    }
}

function Read-Report([int]$Packet) {
    $stages = @{
        60101 = 'host, arguments or administrator token'
        60102 = 'working directory'
        60103 = 'startup command verification'
        60104 = 'Windows host verification'
        60105 = 'launcher identity or digest'
        60106 = 'launcher initialization'
        60107 = 'launcher startup check'
        60108 = 'initial catalog verification'
        60109 = 'menu input or selection'
        60110 = 'catalog verification after selection'
    }
    if ($stages.ContainsKey($Packet)) {
        [Console]::WriteLine("Refused at $Packet - $($stages[$Packet])")
        return 121
    }
    if ($Packet -in 120,121,122,123,124) { return $Packet }
    # Accept only complete reviewed observations from this process handle.
    if ($Packet -in 51121,52121,51122,52122,51123,52123) {
        Set-Selection ([int][Math]::Floor(($Packet - 50000) / 1000))
        return $Packet % 1000
    }
    switch ($Packet) {
        31000 { Set-Selection 1 }
        32007 { Set-Selection 2 }
        41000 { Set-Selection 1 }
        42007 { Set-Selection 2 }
        default { return 121 }
    }
    $script:count = 1
    $script:testExit = $script:expected
    if ($Packet -ge 40000) { return 123 }
    return $script:testExit
}

function Invoke-Elevation {
    try { return Invoke-Child (Get-Bootstrap $true) $true }
    catch {
        if ($_.Exception.GetBaseException().NativeErrorCode -eq 1223) { return 124 }
        throw
    }
}

function Invoke-SelectedTest($Entry) {
    # This catalog contains only standalone ASCII scripts without imports.
    $code = [Text.Encoding]::ASCII.GetString($Entry.Bytes)
    return Invoke-Child (ConvertTo-Command $code) $false
}

function Read-Choice { return [Console]::ReadLine() }

function Close-Resources {
    $failed = $false
    foreach ($pin in $pins) {
        try { Close-PinnedFile $pin } catch { $failed = $true }
    }
    $pins.Clear()
    if ($failed) { throw 'Handle cleanup failed' }
}

function Invoke-Picker {
    [int]$failure = 121
    try {
        $script:refusal = 60107
        Assert-Startup
        $script:refusal = 60108
        $menu = @(Get-VerifiedMenu)
        if (!$menu.Count) { return 121 }
        if (!(Test-Administrator)) {
            $failure = 122
            $status = Invoke-Elevation
            return Read-Report $status
        }
        $script:refusal = 60109
        [Console]::WriteLine("Reviewed tests in $folder")
        for ($i = 0; $i -lt $menu.Count; $i++) {
            [Console]::WriteLine("$($i+1). $($menu[$i].Name) - $($menu[$i].Description)")
        }
        [Console]::Write('0. Cancel. Choose once: ')
        $answer = Read-Choice
        if ([string]::IsNullOrEmpty($answer) -or $answer -ceq '0') { return 120 }
        if ($answer -cnotmatch '\A[1-9][0-9]*\z' -or [int]$answer -gt $menu.Count) { return 121 }
        $script:refusal = 60110
        $again = @(Get-VerifiedMenu)
        if ($again.Count -ne $menu.Count) { return 121 }
        for ($i = 0; $i -lt $menu.Count; $i++) {
            if ($menu[$i].Name -cne $again[$i].Name -or
                $menu[$i].Identity -cne $again[$i].Identity -or
                (Get-Digest $menu[$i].Bytes) -cne (Get-Digest $again[$i].Bytes)) { return 121 }
        }
        $failure = 122
        Set-Selection ([int]$answer)
        $status = Invoke-SelectedTest $menu[([int]$answer - 1)]
        return $status
    } catch {
        [Console]::Error.WriteLine($_.Exception.Message)
        return $failure
    }
}

function Invoke-ProjectTest {
    if ($args.Count) { return 121 }
    $script:cleanupFailed = $false
    $script:selection = $script:count = 0
    $script:testExit = $null
    try { $result = Invoke-Picker }
    finally {
        try { Close-Resources }
        catch { [Console]::Error.WriteLine("Cleanup failed after result $result"); $result = 123 }
    }
    if ($script:cleanupFailed) { $result = 123 }
    if ($afterConsent -and $result -eq 121 -and !$script:selection -and $script:refusal) { return $script:refusal }
    if ($script:selection) {
        $name = $catalog[$script:selection - 1].Name
        if ($afterConsent -and $null -eq $script:testExit -and $result -in 121,122,123) {
            return [int](50000 + 1000 * $script:selection + $result)
        }
        [Console]::WriteLine("$name markers=$script:count test exit=$script:testExit")
        if ($script:count -eq 1 -and $script:testExit -eq $script:expected -and
            $result -in $script:expected,123) {
            if ($afterConsent) {
                $packet = 30000 + 1000 * $script:selection + $script:testExit
                if ($result -eq 123) { $packet += 10000 }
                return $packet
            }
            [Console]::WriteLine($script:marker)
        }
    }
    [Console]::WriteLine("Project test result: $result")
    return $result
}

exit (Invoke-ProjectTest)
