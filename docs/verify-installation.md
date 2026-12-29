# Verify installation

Find the guidance for this project before asking your assistant to work. Start in the intended project root.

1. Check the location and launcher in PowerShell.

```powershell
Get-Location
Test-Path .rigsmith/project.json
Get-Command rigsmith
rigsmith context
```

Expect `True`, the installed launcher and a context report. If PATH lookup fails, try the default launcher directly.

```powershell
& "$HOME/.rigsmith/bin/rigsmith.cmd" context
```

2. Read the header. This shortened example uses placeholders.

```text
Release: 2.0.0 (full release ID)
Profile: default
Policy: pinned
Release directory: path to the archive
```

The profile chooses components. A pin fixes the archive and profile snapshot. A following project uses the active release. Compare the full ID even when version labels match.

3. Find **Selected components**. Check the skill, agent and workflow names and dependency reports. An empty selection can be intentional. Confirm the profile with the project owner before changing it. If the pin fails to resolve, stop using release guidance and [check the archive](troubleshooting.md#release-errors).

4. Copy the entire Release directory value into the prompt, including any Windows long-path prefix.

```powershell
$release = Read-Host 'Release directory'
Get-Content -LiteralPath "$release/docs/README.md"
```

You should see a task table. If an older archive lacks the guides, open the guides in a newer trusted source checkout and check each example against your installed context and help. [Updating a release](update-and-rollback.md) can bring the guides to following projects. Pinned projects need an explicit release change to see them there.

[Guide index](README.md) · [Troubleshooting](troubleshooting.md)
