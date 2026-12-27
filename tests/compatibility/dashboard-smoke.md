# Dashboard smoke test on Windows

This check uses a new temporary home and project. It does not register Rigsmith
on the real user's PATH or modify a real client profile. Run it from a trusted
checkout with Python 3.11 or newer.

In PowerShell, from the checkout root:

```powershell
$RigsmithDemoRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("rigsmith-demo-" + [guid]::NewGuid().ToString("N"))
$RigsmithDemoHome = Join-Path $RigsmithDemoRoot "home"
$RigsmithDemoProject = Join-Path $RigsmithDemoRoot "project"
New-Item -ItemType Directory -Force -Path $RigsmithDemoHome, $RigsmithDemoProject | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $RigsmithDemoProject ".agents"), (Join-Path $RigsmithDemoProject ".rigsmith") | Out-Null
Set-Content -LiteralPath (Join-Path $RigsmithDemoProject "AGENTS.md") -Value "Project instructions stay unchanged"
Set-Content -LiteralPath (Join-Path $RigsmithDemoProject ".agents/keep.txt") -Value "Project agent file stays unchanged"
Set-Content -LiteralPath (Join-Path $RigsmithDemoProject ".rigsmith/RIGSMITH.md") -Value "Original wrapper"
python -m rigsmith --home $RigsmithDemoHome activate --client codex --overwrite-all
if ($LASTEXITCODE -ne 0) { throw "Demo activation failed" }
Write-Host "Demo root: $RigsmithDemoRoot"
Write-Host "Demo project: $RigsmithDemoProject"
python -m rigsmith --home $RigsmithDemoHome serve --no-browser --port 0
```

The last command stays running and prints a loopback URL with an available port.
Open that URL in your browser and use the printed demo project path.

1. Check the layout at your normal window size and at a narrow width. Confirm
   that labels, buttons, status messages and long paths remain readable and
   keyboard accessible.
2. Enter the demo project path, select the default profile and preview install.
   The existing `.rigsmith/RIGSMITH.md` should be listed for review. Leave it
   checked to preserve it, or clear the checkbox to allow replacement. For the
   rest of this test, clear it and apply. Confirm the project appears in the
   list and **Status** shows the active release and managed file hashes.
   In **Client integrations → Native skill copies**, select project scope and
   the installed demo project. Review publication and confirm that each native
   destination is under the demo project's `.agents/skills` root. Apply and
   check that status shows the effective release and managed-copy strategy.
   Change a native form input after previewing removal and confirm that the
   preview closes. Review removal again, cancel, and verify the copies remain.
   Keep the demo registration for the relocation steps.
3. If testing a pin, choose an archived release in the project form and apply
   its reviewed preview. Record the settings and router hashes and any backup
   ID. Stop the server. In the same PowerShell session, move only the demo
   project and restart the dashboard:

   ```powershell
   $RigsmithDemoMoved = Join-Path $RigsmithDemoRoot "moved project"
   $RigsmithDemoResolved = (Resolve-Path -LiteralPath $RigsmithDemoProject).ProviderPath
   $RigsmithDemoRootResolved = (Resolve-Path -LiteralPath $RigsmithDemoRoot).ProviderPath
   if ([IO.Path]::GetDirectoryName($RigsmithDemoResolved) -ne $RigsmithDemoRootResolved -or
       [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($RigsmithDemoMoved)) -ne $RigsmithDemoRootResolved) {
       throw "Unexpected demo move paths"
   }
   if ((Get-Item -LiteralPath $RigsmithDemoResolved -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
       throw "Demo project is a reparse point"
   }
   Move-Item -LiteralPath $RigsmithDemoResolved -Destination $RigsmithDemoMoved
   python -m rigsmith --home $RigsmithDemoHome serve --no-browser --port 0
   ```

4. Refresh the new dashboard URL. With automatic relocation off, the missing
   registration remains unchanged. Choose **Relocate**, inspect the suggested
   destination and identity, settings, backup and recovery details, then cancel.
   Reopen the review and apply it. Confirm the registration and **Status** use
   the moved path, the pin and recorded hashes are unchanged, and the old folder
   was not recreated. Review the original backup's current destination and
   recorded origin. A changed or already-used preview must be reviewed again.
5. Optionally enable automatic relocation, stop the server, move the demo folder
   to another sibling, restart and refresh. Confirm the verified registration
   updates and the dashboard reports the old and new paths. Disable the toggle
   afterward. To check a stale preview, stop the server, move the current demo
   project to another verified sibling path, restart, and create a relocation
   preview. Perform that same mapping from a second shell using the CLI, then
   confirm the dashboard refuses the old preview and asks for a fresh review.
6. Confirm `AGENTS.md` and `.agents/keep.txt` still contain their original
   text at the current demo project path. Change `.rigsmith/RIGSMITH.md`, then
   preview uninstall. Clear its preserve checkbox and apply; the original
   wrapper should be restored from backup, while `project.json` and the
   unchanged owned native packages are removed. Verify the native preview lists
   the moved project's destinations, and the demo project's unrelated files survive.
   If testing **Restore**, inspect the displayed destination first; retained
   historical destinations require a separate confirmation.
7. Check the Profiles, Updates, Client integrations and Backups sections for
   readable controls and messages. The selected Codex router is inside the
   temporary home, not the real client profile. This test does not update a
   remote repository or verify a model's behavior.

Stop the server with Ctrl+C. The printed demo root contains the demo home,
project, archives and backups. To remove it in the same PowerShell session,
verify its resolved location and use an extended path for long archive names:

```powershell
$RigsmithResolved = (Resolve-Path -LiteralPath $RigsmithDemoRoot -ErrorAction Stop).ProviderPath
$RigsmithTempPrefix = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd('\') + '\'
if (-not $RigsmithResolved.StartsWith($RigsmithTempPrefix, [System.StringComparison]::OrdinalIgnoreCase) -or
    -not [System.IO.Path]::GetFileName($RigsmithResolved).StartsWith('rigsmith-demo-')) {
    throw "Unexpected demo path: $RigsmithResolved"
}
if ((Get-Item -LiteralPath $RigsmithResolved -Force).Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
    throw "Demo root is a reparse point: $RigsmithResolved"
}
$RigsmithLongPath = if ($RigsmithResolved.StartsWith('\\')) { '\\?\UNC\' + $RigsmithResolved.Substring(2) } else { '\\?\' + $RigsmithResolved }
Remove-Item -LiteralPath $RigsmithLongPath -Recurse -Force
```
