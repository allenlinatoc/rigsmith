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

2. Read the header. Compare the policy and release directory with [how Rigsmith resolves a release](../technical/release-resolution.md). This shortened example uses placeholders.

```text
Release: 2.0.0 (full release ID)
Profile: default
Policy: pinned
Release directory: path to the archive
```

The profile chooses components. A pin fixes the archive and profile snapshot. A following project uses the active release. Compare the full ID even when version labels match.

3. Find **Selected components**. Use **Selected agent details** to check each role’s required skills. Check the skill, agent and workflow names and dependency reports. An empty selection can be intentional. Confirm the profile with the project owner before changing it. If the pin fails to resolve, stop using release guidance and [check the archive](troubleshooting.md#release-errors).

4. Copy the entire Release directory value into the prompt, including any Windows long-path prefix.

```powershell
$release = Read-Host 'Release directory'
Get-Content -LiteralPath "$release/docs/README.md"
```

You should see a task table. If an older archive lacks the guides, open the guides in a newer trusted source checkout and check each example against your installed context and help. [Updating a release](update-and-rollback.md) can bring the guides to following projects. Pinned projects need an explicit release change to see them there.

## Check PowerShell elevation guidance

After [installation](installation.md), run `rigsmith context` in the project root. Check the release ID and find **Elevated PowerShell** once under safety. Open `guardrails/elevated-powershell.md` under the reported release directory. Ask the client to identify the rule and its source before relying on it. The project router directs clients to context. A client that skips context can miss the rule. Workflow JSON includes the shared safety text in the top-level `safety` field on releases with this change.

The rule works without an optional skill. It gives assistants instructions. The runner, operating system and organizational controls enforce access. Installation grants no privileges. Ordinary work and non-Windows sessions keep their existing permissions.

Before approving a Windows operation, review the exact checkout, host, startup instructions, runner, dependencies, menu entry, allowed inputs, writes, expected output, exit status and cleanup. Retain the approved startup instructions, file identities and fingerprints independently of the project. Review changes again before use. If evidence is incomplete or the operation is unlisted, stop for review. See the [decision procedure](../../guardrails/elevated-powershell.md).

Only the owner starts the reviewed procedure, consents and selects the entry. Return the reviewed report before dependent work resumes. Preserve the initial outcome if cleanup fails. Cancellation or an incomplete report stops the operation.

For an [upgrade or rollback](update-and-rollback.md), record the original release ID and verify context again after switching. Followers take the active release. [Pinned projects](pinning.md) require an explicit pin change. To undo a pin change, restore the recorded ID and check the rule and reference against that archive. A rollback to older guidance can remove the rule. Recheck owner approval independently after either change.

[Documentation index](../README.md) · [Troubleshooting](troubleshooting.md)
