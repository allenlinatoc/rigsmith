<#
Development renderer for the read-only recovery preview.
The rendered template currently rejects Apply.
Pass the exact reviewed UTF-8 JSON bytes and their independently reviewed digest.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [byte[]]$EvidenceBytes,
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-fA-F]{64}$')]
    [string]$ExpectedEvidenceSha256,
    [Parameter(Mandatory)]
    [string]$OutputPath,
    [Parameter(Mandatory)]
    [ValidatePattern('^[0-9a-fA-F]{64}$')]
    [string]$ExpectedTemplateSha256
)

$ErrorActionPreference = 'Stop'
$templatePath = Join-Path $PSScriptRoot 'recover-junction.ps1.template'
$bytes = [IO.File]::ReadAllBytes($templatePath)
$hasher = [Security.Cryptography.SHA256]::Create()
try {
    $actualHash = [BitConverter]::ToString($hasher.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
} finally {
    $hasher.Dispose()
}
if ($actualHash -cne $ExpectedTemplateSha256.ToLowerInvariant()) {
    throw 'Template digest does not match the reviewed release.'
}
if ($null -eq $EvidenceBytes -or $EvidenceBytes.Length -eq 0 -or $EvidenceBytes.Length -gt 16777216) {
    throw 'Reviewed evidence is empty or too large.'
}
$frozenEvidence = [byte[]]$EvidenceBytes.Clone()
$hasher = [Security.Cryptography.SHA256]::Create()
try {
    $evidenceSha256 = [BitConverter]::ToString($hasher.ComputeHash($frozenEvidence)).Replace('-', '').ToLowerInvariant()
} finally { $hasher.Dispose() }
if ($evidenceSha256 -cne $ExpectedEvidenceSha256.ToLowerInvariant()) {
    throw 'Evidence digest does not match the reviewed bytes.'
}
try {
    $evidenceText = [Text.UTF8Encoding]::new($false, $true).GetString($frozenEvidence)
} catch { throw 'Evidence is not valid UTF-8 JSON.' }
$template = [Text.UTF8Encoding]::new($false, $true).GetString($bytes)
$assignment = '$payload = ' + "'" + '__EVIDENCE_BASE64__' + "'"
if ([regex]::Matches($template, [regex]::Escape($assignment)).Count -ne 1) {
    throw 'Template payload marker is missing or ambiguous.'
}
$helperMatches = [regex]::Matches($template, "(?s)Add-Type -TypeDefinition @'\r?\n(.*?)\r?\n'@")
if ($helperMatches.Count -ne 1) { throw 'Template native helper is missing or ambiguous.' }
if ('RigsmithJunctionInspection' -as [type]) {
    throw 'The helper type is already loaded. Use a fresh PowerShell process.'
}
Add-Type -TypeDefinition $helperMatches[0].Groups[1].Value
[RigsmithJunctionInspection]::ValidateEvidenceJson($evidenceText)
try { $Evidence = $evidenceText | ConvertFrom-Json }
catch { throw 'Evidence is not valid UTF-8 JSON.' }
$shapeMatches = [regex]::Matches($template, '(?ms)^# evidence-shape-begin\r?\n(.*?)^# evidence-shape-end\r?$')
if ($shapeMatches.Count -ne 1) { throw 'Template evidence validator is missing or ambiguous.' }
# The validator comes from the template whose digest was checked above;
# reviewed evidence is passed as data, never interpolated into the code.
$validateShape = [scriptblock]::Create(
    'param($data)' + "`n" + $shapeMatches[0].Groups[1].Value + "`n" + 'Assert-EvidenceShape $data $true')
& $validateShape $Evidence
if ($Evidence -isnot [pscustomobject]) { throw 'Evidence must be a JSON object.' }

if ($null -eq $Evidence.approved -or $null -eq $Evidence.preview -or
    [string]::IsNullOrWhiteSpace([string]$Evidence.junction_path)) {
    throw 'Reviewed fixture and backup directory evidence is required.'
}
foreach ($field in 'volume', 'file_id', 'target', 'entries') {
    if ($null -eq $Evidence.approved.$field) { throw "Junction evidence is missing $field." }
}
foreach ($field in 'fixture_path', 'target_path', 'backup_path', 'fixture_entries', 'fixture_chain',
                   'junction_parent_chain', 'target_parent_chain', 'backup_parent_chain') {
    if ($null -eq $Evidence.preview.$field) { throw "Preview evidence is missing $field." }
}
foreach ($path in @($Evidence.junction_path, $Evidence.preview.fixture_path,
                    $Evidence.preview.target_path, $Evidence.preview.backup_path, $OutputPath)) {
    if ([string]::IsNullOrWhiteSpace([string]$path) -or [string]$path -match '^\s*<[^<>]+>\s*$') {
        throw 'Evidence contains an unresolved path.'
    }
}
$sourceRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..\..')).TrimEnd('\')
foreach ($candidate in @($OutputPath, [string]$Evidence.preview.backup_path)) {
    $resolvedCandidate = [IO.Path]::GetFullPath($candidate)
    if ([string]::Equals($resolvedCandidate, $sourceRoot, [StringComparison]::OrdinalIgnoreCase) -or
        $resolvedCandidate.StartsWith($sourceRoot + '\', [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The script and backup must be outside the package source tree.'
    }
}
if ([string]::Equals($OutputPath, [string]$Evidence.preview.backup_path, [StringComparison]::OrdinalIgnoreCase) -or
    [string]::Equals($OutputPath, [string]$Evidence.preview.target_path, [StringComparison]::OrdinalIgnoreCase) -or
    [string]::Equals([string]$Evidence.preview.backup_path, [string]$Evidence.preview.target_path,
                     [StringComparison]::OrdinalIgnoreCase)) {
    throw 'The script, backup directory and junction target must have distinct paths.'
}
$fixtureChain = $Evidence.preview.fixture_chain
$backupChain = $Evidence.preview.backup_parent_chain
foreach ($chain in @($fixtureChain, $Evidence.preview.junction_parent_chain,
                     $Evidence.preview.target_parent_chain, $backupChain)) {
    if ($null -eq $chain.paths -or $null -eq $chain.volumes -or $null -eq $chain.ids) {
        throw 'Directory identity evidence is incomplete.'
    }
}
$guards = New-Object 'System.Collections.Generic.List[System.IDisposable]'
try {
    foreach ($chain in @($fixtureChain, $Evidence.preview.junction_parent_chain,
                         $Evidence.preview.target_parent_chain, $backupChain)) {
        $guard = [RigsmithJunctionInspection]::GuardDirectoryChain(
            [string[]]$chain.paths, [uint32[]]$chain.volumes, [uint64[]]$chain.ids)
        $guards.Add($guard)
        [RigsmithJunctionInspection]::GuardedRequireLocalNtfs($guard)
        [RigsmithJunctionInspection]::GuardedRequireTrustedAncestors($guard)
    }
    $observed = [RigsmithJunctionInspection]::GuardedPreview(
        $guards[0], $guards[1], $guards[2], $guards[3],
        [string]$Evidence.preview.fixture_path, [string]$Evidence.junction_path,
        [string]$Evidence.preview.target_path, [string]$Evidence.preview.backup_path)
    if ([string]$observed.Volume -cne [string]$Evidence.approved.volume -or
        [string]$observed.FileId -cne [string]$Evidence.approved.file_id -or
        [string]$observed.SubstituteName -cne [string]$Evidence.approved.target) {
        throw 'Junction identity or target changed.'
    }
    $approvedEntries = @($Evidence.approved.entries)
    if (@($observed.Entries).Count -ne $approvedEntries.Count) { throw 'Junction contents changed.' }
    foreach ($entry in @($observed.Entries)) {
        $matched = @($approvedEntries | Where-Object { $_.name -ceq $entry.Name })
        if ($matched.Count -ne 1 -or [string]$matched[0].file_id -cne [string]$entry.FileId -or
            [string]$matched[0].attributes -cne [string]$entry.Attributes -or
            [string]$matched[0].size -cne [string]$entry.Size) {
            throw 'Junction contents changed.'
        }
    }
    $inventory = @([RigsmithJunctionInspection]::GuardedInventory($guards[0], [string]$Evidence.preview.fixture_path))
    $approvedInventory = @($Evidence.preview.fixture_entries)
    if ($inventory.Count -ne $approvedInventory.Count) { throw 'Fixture inventory changed.' }
    foreach ($entry in $inventory) {
        $matched = @($approvedInventory | Where-Object { $_.relative_path -ceq $entry.RelativePath })
        if ($matched.Count -ne 1 -or [string]$matched[0].volume -cne [string]$entry.Volume -or
            [string]$matched[0].file_id -cne [string]$entry.FileId -or
            [string]$matched[0].attributes -cne [string]$entry.Attributes -or
            [string]$matched[0].size -cne [string]$entry.Size) {
            throw 'Fixture inventory changed.'
        }
    }
    [RigsmithJunctionInspection]::GuardedRequireAbsent($guards[3], $OutputPath)
    $encoded = [Convert]::ToBase64String($frozenEvidence)
    $rendered = $template.Replace($assignment, ('$payload = ' + "'" + $encoded + "'"))
    $record = [RigsmithJunctionInspection]::GuardedWriteCheckpoint($guards[3], $OutputPath, $rendered)
    [pscustomobject]@{
        Status = 'Development preview only. Apply is unavailable.'
        Path = $OutputPath
        Volume = $record.Volume
        FileId = $record.FileId
        Size = $record.Size
        Sha256 = $record.Digest
        EvidenceSha256 = $evidenceSha256
        TemplateSha256 = $actualHash
    }
} finally {
    for ($i = $guards.Count - 1; $i -ge 0; $i--) { $guards[$i].Dispose() }
}
