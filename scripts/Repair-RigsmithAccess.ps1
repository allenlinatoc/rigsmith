[CmdletBinding()]
param([switch]$Apply)

$ErrorActionPreference = 'Stop'
$sid = 'S-1-5-21-3519149105-1855699736-3469678151-1001'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if ($identity.User.Value -ne $sid) { throw 'Run as DESKTOP-MSI\linat.' }
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($Apply -and !$principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Apply requires an Administrator PowerShell window.'
}
$roots = @('C:\vscode\rigsmith', 'C:\Users\linat\.rigsmith')
$pending = [Collections.Generic.Stack[string]]::new()
foreach ($root in $roots) {
    for ($ancestor = [IO.DirectoryInfo]::new($root); $ancestor; $ancestor = $ancestor.Parent) {
        if ([IO.File]::GetAttributes($ancestor.FullName) -band [IO.FileAttributes]::ReparsePoint) {
            throw "Reparse point in root path: $ancestor"
        }
    }
    $pending.Push($root)
}
$checked = $failed = $skipped = $changes = 0
while ($pending.Count) {
    $path = $pending.Pop()
    try {
        $item = Get-Item -Force -LiteralPath $path
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            $skipped++
            Write-Warning "Skipped link: $path"
            continue
        }
        $checked++
        try {
            $acl = Get-Acl -LiteralPath $path -ErrorAction Stop
        } catch {
            if (!$Apply -or $_.CategoryInfo.Category -notin 'PermissionDenied','SecurityError') { throw }
            & "$env:SystemRoot\System32\icacls.exe" $path /setowner "*$sid" /L /Q | Out-Null
            if ($LASTEXITCODE) { throw 'Could not assign owner to inspect permissions' }
            $changes++
            $acl = Get-Acl -LiteralPath $path
        }
        $actions = @()
        if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $sid) {
            $actions += '/setowner'
        }
        $grant = if ($item.PSIsContainer) { '(OI)(CI)F' } else { 'F' }
        $full = $acl.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) |
            Where-Object {
                $_.IdentityReference.Value -eq $sid -and $_.AccessControlType -eq 'Allow' -and
                $_.FileSystemRights -eq 'FullControl' -and $_.PropagationFlags -eq 'None' -and
                (!$item.PSIsContainer -or [int]$_.InheritanceFlags -eq 3)
            }
        if (!$full) { $actions += '/grant' }
        foreach ($action in $actions) {
            $changes++
            Write-Verbose "$action $path"
            if ($Apply) {
                $target = if ($action -eq '/grant') { "*${sid}:$grant" } else { "*$sid" }
                & "$env:SystemRoot\System32\icacls.exe" $path $action $target /L /Q | Out-Null
                if ($LASTEXITCODE) { throw "$action failed with exit code $LASTEXITCODE" }
            }
        }
        if ($item.PSIsContainer) {
            foreach ($child in [IO.Directory]::GetFileSystemEntries($path)) {
                $pending.Push($child)
            }
        }
    } catch {
        $failed++
        Write-Warning "$path - $($_.Exception.Message)"
    }
}
[pscustomobject]@{ Apply = [bool]$Apply; Checked = $checked; Actions = $changes; SkippedLinks = $skipped; Failures = $failed }
if ($failed) { throw 'Incomplete scan. Review warnings for affected paths and subtrees.' }
