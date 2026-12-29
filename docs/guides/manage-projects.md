# Manage an existing project

Open PowerShell in the project root. This example changes a following, guidance-only project from default to advisory. Inspection and previews let you review the impact. Steps marked **Apply** write files or change registrations.

1. **Inspect** the registration and save the current profile, policy and full release ID. Check the managed paths and hashes for local changes.

```powershell
rigsmith projects list
rigsmith status
rigsmith context
rigsmith native status
```

Following projects resolve the active release. Pinned projects use an archived release and a saved profile. For a pin, review [release choices](update-and-rollback.md) before changing the profile. A normal reinstall keeps recorded publication choices.

2. **Preview** the change. Back up local work and compare the proposed files with your originals.

```powershell
rigsmith plan --profile advisory
```

Expect an update to `.rigsmith/project.json`. An unchanged router can show KEEP. Check any proposed removal of managed copies. Quit with `Q` at a conflict prompt if ownership or content is unclear. Use an interactive terminal for review. If a native role transition requires a revision, review that exact plan in the [dashboard](dashboard.md#web-dashboard). Stop if the client reports an unsupported transition.

3. **Apply** only after reviewing the complete list. Allow just the intended changes. These commands affect the current project.

```powershell
rigsmith install --profile advisory --apply
rigsmith context
rigsmith status
```

Expect advisory, no developer and an empty workflow list. To reverse the example, preview `rigsmith plan --profile default`, review it and run `rigsmith install --profile default --apply`. Confirm the original selection.

## Enroll an older project

1. For a registered Windows Codex project with an unchanged router and no recorded publication choices, keep the current profile and policy. Preview with `rigsmith plan --client codex --enroll`. Check the project paths under `.codex/agents` and `.agents/skills`. Complete skill copies can appear in several clients. Save the existing registration details. To undo publication, review the [managed copy removal options](windows-codex.md#windows-managed-copy-lifecycle) and check for shared consumers first.
2. **Apply** after backing up conflicting content. Replace REVISION with the fresh discovery revision from that preview. For skills alone include `--no-agents` in both commands.

```powershell
rigsmith install --client codex --enroll --apply --discovery-revision REVISION
rigsmith native status
```

Check for completion and owned paths. If the revision is stale, restart the preview. For pending work use [operation status](troubleshooting.md#interrupted-work).

## Remove project guidance

1. **Preview** with `rigsmith uninstall`. Save your settings and edits. Check which originals will be restored, which files will be preserved and whether another consumer needs a shared copy. To reinstall later, use the saved profile and review publication choices again.
2. **Apply** with `rigsmith uninstall --apply` after review. For owned agents append `--removal-revision REVISION` using the uninstall preview's revision. Check `rigsmith projects list` for removal. Follow [interrupted work](troubleshooting.md#interrupted-work) if removal stays pending. Unrelated files, preserved files and `.rigsmith/context.md` survive removal.

[Uninstall details](backups-and-removal.md#uninstall-from-a-project) · [Documentation index](../README.md) · [Troubleshooting](troubleshooting.md)
