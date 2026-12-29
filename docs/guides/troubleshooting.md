# Troubleshooting

Start in the affected project root in PowerShell. Find your symptom and run the read-only checks first. Before applying a change, save local edits, record the current release ID and check which projects and files the change affects.

| Symptom | First check |
| --- | --- |
| Command missing | [Locate the launcher](#launcher) |
| Unexpected profile or project | [Check the folder](#folder) |
| Unavailable pin or failed update | [Check release IDs](#release-errors) |
| Stale skill suggestions | [Check selection](#suggestions) |
| No child thread | [Check delegation](#delegation) |
| Windows access denied or file in use | [Check the lock](#locked-files) |
| Managed file changed | [Review ownership](#conflicts) |
| Operation interrupted | [Find the pending stage](#interrupted-work) |

See [launcher and client errors](launcher-and-client-errors.md) for startup failures, PATH configuration and missing skill packages.

## Launcher

1. Run `Get-Command rigsmith`. Expect the intended installation.
2. Try [the direct launcher](verify-installation.md). If it works, reopen the terminal with the installed bin directory on PATH. If it is missing, stop and confirm which home owns the installation. [PATH instructions](launcher-and-client-errors.md#rigsmith-is-missing-from-path)

## Folder

1. Run `Get-Location` and `Test-Path .rigsmith/project.json`. Expect the intended root and True.
2. Compare with `rigsmith projects list`. Open that root and rerun `rigsmith context`. Stop if identity is unclear after a move. [Relocation instructions](project-registration.md#move-or-rename-a-project)

## Release errors

1. **Inspect** with `rigsmith projects list`. Find the matching path and policy. If `rigsmith status` also fails with “Release is unavailable”, use the full ID in the error. Look for that exact archive in the [dashboard](dashboard.md#web-dashboard).
2. **For a missing pin**, stop work that depends on the release. Ask the maintainer to restore the trusted archive with that ID. A global rollback affects followers and leaves the pin in place. Resume only when `rigsmith context` reports the saved ID and profile.
3. **For a failed update**, run `rigsmith validate` to check the active archive. In a following project, compare the ID from context with the one saved before updating. If the old ID is still active and valid, resolve the reported source or profile issue before retrying. If the new release is active and causes failures, [preview rollback](update-and-rollback.md). If the launcher fails or validation cannot read the archive, stop and use [archive recovery](launcher-and-client-errors.md#an-update-failed-or-a-release-archive-is-damaged).

## Suggestions

1. Compare `rigsmith context` and `rigsmith native status`. Expect the selected name and, for managed publication, a synchronized destination. Check parent folders and other consumers for duplicates.
2. Reload the client or start a new session. If an owned copy is stale, preview `rigsmith native refresh`. Review backups, destinations and changes across registrations. Stop on conflicting owners or unexpected paths.
3. **Apply** the reviewed refresh with `rigsmith native refresh --apply --revision REVISION` using the revision from that preview. Verify synchronization and reload the client. If a copy is wrong, preserve it and review the previous selection and backups before another refresh. [Managed copies](windows-codex.md#windows-managed-copy-lifecycle)

## Delegation

1. Check the agent ID in context and look for a matching child thread.
2. Retry the [named prompt](use-agents-and-skills.md) in a fresh session. If only the parent replies, use a parent review or stop if independent review is required.

## Locked files

1. Record the exact path and [check for a pending operation](#interrupted-work). Close your own editor or dashboard after saving work.
2. Retry the read-only check in a fresh terminal. Expect the file to open. If access still fails or the owner is unknown, stop and contact the owner. Preserve permissions and recovery records.

## Conflicts

1. Compare `rigsmith status` hashes with the preview and inspect `rigsmith backups` for the original path. Expect local edits to be identified for review.
2. Quit with `Q` when uncertain. Save a separate copy and review the differences with the owner. Preserve modified files and repeat the preview. Stop if a required file still conflicts. [Backup and restore options](backups-and-removal.md#review-file-conflicts)

## Interrupted work

1. Inspect the recorded operation before retrying.

```powershell
rigsmith first-install status
rigsmith project-removal status
rigsmith native status
```

2. **Review** the project, stage and next action. An empty list or `null` means there is no matching pending operation. If preparation has not started, you can still cancel it. Once work starts, keep the backups and journals for recovery.
3. **Resume** only the approved stage. Copy OPERATION_ID from the matching status record. Use `rigsmith first-install resume OPERATION_ID` for installation or `rigsmith project-removal resume OPERATION_ID` for removal. Recheck after each stage. Expect the next stage or completion. Stop on inspection requests or if the same stage persists.

   In this release, agent-enabled installation can pause at `roles_published`, and removal can remain pending after skill cleanup. At either point, preserve the recorded state and ask the maintainer for help.

4. **Recover** an interrupted release transition with `rigsmith recover` after checking the recorded transition and resolving pending project operations. This can change files and the active release. Verify context and native status before retrying. Stop on unresolved conflicts. [Recovery details](backups-and-removal.md#backups-recovery-and-removal)

## Ask for help

Include the OS and client version, command and exit code, expected and observed results, profile, policy, shortened release IDs, pending stage and checks tried. Redact personal paths, project names, credentials, private content and operation tokens. Share only the relevant error lines.

[Documentation index](../README.md) · [Verify installation](verify-installation.md)
