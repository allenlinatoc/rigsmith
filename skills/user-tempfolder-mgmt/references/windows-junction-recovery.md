# Windows junction recovery

This guidance applies when removal of a recorded junction in a task-owned local NTFS fixture fails with Windows error 145. Error 145 does not establish that the junction contains hidden data. Check ordinary causes first, including active writers and pending deletes. A runtime rejection is a separate condition. Follow the automatic review rejection rule in the parent skill.

## Diagnose

Stop writers and record the operation and native error. Verify the recorded fixture, its ancestors, the junction, their filesystem identities and the junction's reparse tag and expected destination. Check destination absence through a successful parent listing. Preserve the tree if any identity, ownership or path is uncertain.

A normal listing of a junction may show its destination or fail when the destination is missing. To inspect the junction itself, a Windows directory handle must be opened with both `FILE_FLAG_OPEN_REPARSE_POINT` and `FILE_FLAG_BACKUP_SEMANTICS`. Enumerate through that handle without following the destination. Report entry names, types and sizes without reading their contents. An access error or unsupported enumeration is inconclusive.

If the inventory differs from what the user approved, show the exact paths, counts and sizes and request fresh authorization for preservation and removal. Preserve unexpected or ambiguous content in place. This procedure covers ordinary single-link files only when their streams and metadata can be preserved and verified. Stop for subdirectories, links, unsupported data, uncertain identities or concurrent replacement.

## Manual recovery handoff

The development template supports read-only preview and recovery status. Public `-Apply` is disabled. Integrated elevated recovery and interruption testing are pending. Use the following commands for reviewed disposable validation only.

The [renderer](../assets/render-recovery.ps1) takes reviewed UTF-8 JSON bytes, their SHA-256 digest and the template digest from the verified package. Place its output in a private directory outside the fixture and the package tree. Keep the reviewed script digest and evidence digest separately. A digest identifies the reviewed bytes. Record approval separately.

In a fresh Windows PowerShell session, compare the script hash against the renderer report and run the preview. Replace the placeholders with the actual reviewed values. Escape single quotes in paths by doubling them.

```powershell
$scriptPath = '<private script path>'
$reviewedScript = '<reviewed SHA-256>'
if ((Get-FileHash -LiteralPath $scriptPath -Algorithm SHA256).Hash -ine $reviewedScript) {
    throw 'Script digest changed.'
}
$reviewedEvidence = '<reviewed evidence SHA-256>'
$report = & $scriptPath -WhatIf
if ($report.EvidenceSha256 -ine $reviewedEvidence -or $report.ScriptSha256 -ine $reviewedScript) {
    throw 'Preview and reviewed evidence or script differ.'
}
$report | Format-List Status, Script, ScriptVolume, ScriptFileId, ScriptSha256, EvidenceSha256, Fixture, Junction, Target,
    BackupDirectory, FileCount, TotalBytes, Limitations
$report.Entries | Format-List Name, FileId, Attributes, Size
foreach ($file in $report.FileManifest) {
    [pscustomobject]@{
        Source = $file.Source
        Volume = $file.Volume
        FileId = $file.FileId
        Bytes = $file.Size
        Copy = Join-Path $report.BackupDirectory $file.BackupName
        Security = Join-Path $report.BackupDirectory $file.SecurityRecordName
    } | Format-List
}
$report.DirectoryManifest | Format-List Path, RelativePath, Volume, FileId
```

Compare the evidence digest, fixture, junction, absent destination, backup path, file identities, sizes and bottom-up directory order with the review. Default invocation of a fully rendered script also previews. A junction can conceal files that require inspection after detachment. Existing guarded ancestors may allow creation of new children. Stop writers and check for additions before each operation.

For an existing private journal, repeat the script hash check in a fresh Windows PowerShell process, then run `& $scriptPath -RecoveryStatus`. Check the phase, sequence, number of retained pairs and remaining inventory. An exposed directory with a prepared checkpoint can indicate an interruption after detachment. Preserve the script, approved evidence, record directory and all copies for review. A completed run also needs a matching final directory record and confirmed root absence.

Report the failing operation, native error code when available, last verified checkpoint and backup location. `LastVerified=unverified` means verification stopped before the journal could establish a reliable boundary. A sequence gap, changed file, unexpected entry or incomplete backup requires review. Keep paths and security records private and omit file contents from the report.

### What to tell the owner

Replace the fields below with the reviewed values. Give the owner the private script path, both hashes and the exact file and directory lists. Keep the report local when paths are sensitive.

> Removing the recorded junction at `<junction>` returned Windows error 145. The junction handle showed `<count>` entries beneath it. I stopped cleanup of `<fixture>`. The proposed recovery would detach that junction, verify copies of the approved originals and their security records in `<backup directory>`, and remove verified originals and empty folders in the listed order. Please review `<script path>` and its SHA-256 `<script digest>` against evidence SHA-256 `<evidence digest>`. Run the preview above and report any differences. Keep the fixture and backups available for review.

If the inspection failed, report its error and preserve the fixture. If the handle showed zero entries, report that result and continue diagnosis. Never infer a hidden file from error 145 alone. Record the original task outcome and unresolved cleanup separately. Wait for the owner's decision before resuming dependent work.

Once the validation gates pass, the owner reviews the effects and runs the verified script with `-Apply` in a separate Administrator PowerShell session. Respect a denied action and the parent skill's stop rule. Keep user control of elevation, execution policy and permissions throughout.

### Disposable Windows validation for the checkout owner

Use a dedicated checkout snapshot with a private test home, trusted local NTFS ancestors and a separate PowerShell process for each invocation. Follow the project's temporary-work rules. Review the staged template, renderer and test module before running as Administrator. The focused matrix creates disposable fixtures and may detach junctions, copy file contents and security descriptors, and remove fixture originals and empty directories. Test cleanup removes disposable backups after the assertions. No live recovery path is required. Leave the optional volume selector unset unless a separate disposable volume was explicitly reviewed.

In a fresh Administrator PowerShell window at the reviewed snapshot root, record the two source hashes. The switches below select the full-security component cases and the two-file process restart test. The latter opens the internal dispatcher only for the reviewed disposable fixture. The rendered script keeps its public Apply gate.

```powershell
$ErrorActionPreference = 'Stop'
Get-FileHash -Algorithm SHA256 -LiteralPath @(
    'skills/user-tempfolder-mgmt/assets/recover-junction.ps1.template',
    'tests/test_tempfolder_junction_recovery.py'
) | Format-List Path, Hash
$env:RS_JUNCTION_FULL_SECURITY_USER_TEST = '1'
$env:RS_JUNCTION_INTEGRATED_USER_TEST = '1'
python -m unittest discover -s tests -p test_tempfolder_junction_recovery.py -v
```

Close the test session after the run. Report the platform, test summary, hashes, first failure and any skips. For a successful run, include the full-security, final-copy collision, source drift and integrated recovery markers. The candidate digest identifies the exact rendered bytes and changes with each random fixture. Compare source hashes across runs. An integrated success covers the disposable ordinary files and empty junction. A file beneath a dangling junction requires separate fixture evidence.

The recovery must bind every affected path to recorded volume and file identities, confirm the original destination remains absent and revalidate the approved inventory immediately before each mutation. Detach only the verified junction through the validated handle. Confirm the same directory identity and cleared reparse tag. Save approved files outside the tree to unique non-overwriting private backups and verify their size and digest before removing originals. Remove only verified empty directories bottom-up. Never traverse the junction target or recursively sweep a parent.

Report the last completed step and backup location after interruption. A detached junction must not be recreated automatically. Resume only after rechecking identity, inventory and any existing backup. Confirm root absence through both direct lookup and a successful parent listing. Distinguish user-reported results from independently verified results.
