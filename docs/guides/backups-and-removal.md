# Backups, recovery and removal

## Review file conflicts

Installation and uninstallation preview changes by default. Use `--apply` to make changes. When a conflicting file requires review, the CLI prompts you to choose which files to preserve.

| Choice | Result |
| --- | --- |
| `A` | Allow all listed changes. |
| Numbers such as `1,3` | Preserve the specified files. |
| `N` | Preserve all conflicting files. |
| `Q` | Cancel the operation. |

When conflicts are possible in a non-interactive run, choose `--overwrite-all` or `--preserve-conflicts`. These options are also available for pinning and unpinning. Preserving required conflicting files during installation can leave the installation incomplete.

Rigsmith backs up files it overwrites or removes under `~/.rigsmith/backups/`. List backups and restore a selected file by ID.

```sh
rigsmith backups
rigsmith restore BACKUP_ID
```

For an active release pointer backup, `rigsmith restore BACKUP_ID --preview-native` shows the exact saved pointer and native reconciliation. Repeat with `--native-revision REVISION` from that preview; a changed backup, selection or native state requires a new preview. The dashboard opens the same review for active pointer backups. When native copies need reconciliation, the target release must support recovery of the reviewed backup journal; the preview rejects older releases that cannot. Role conflicts and skill conflicts block reconciliation when roles are selected.

After an interrupted operation, run `rigsmith recover` before retrying it, or use the dashboard's recovery action.

If status reports a pending project removal, `rigsmith project-removal status` shows its recorded review. Use `rigsmith project-removal resume OPERATION_ID` to advance the reviewed role and skill cleanup stages, or `rigsmith project-removal cancel OPERATION_ID` only while it is unstarted. Project-file removal is not yet integrated, so an operation remains pending after skill cleanup; preserve its recorded state.

If a first-install operation is pending, `rigsmith first-install status` lists its project, stage and next action. `rigsmith first-install resume OPERATION_ID` advances or recovers one verified stage; `cancel OPERATION_ID` cancels only an unstarted preparation. The dashboard also shows pending stages under native status. Generic recovery is postponed while a first-install operation remains pending. A stage requiring inspection preserves its files. An installation with agents disabled can be finalized; an agent-enabled `roles_published` operation remains pending until lifecycle integration is verified.

## Uninstall from a project

```sh
rigsmith uninstall
rigsmith uninstall --apply
```

Uninstall removes managed project files and restores previously existing files where applicable. Files selected for preservation remain in the project and are released from Rigsmith's ownership records. Project-specific context and unrelated files remain in place.

An opted-in native copy registration is reviewed and cleaned up before the project identity is removed. Modified native artifacts require resolution before ordinary uninstall can complete.

## Deactivate Rigsmith

After uninstalling from any projects where Rigsmith is no longer needed, run `rigsmith deactivate`.

Deactivation removes the managed global instruction blocks, unregisters the PATH entry if Rigsmith recorded creating it, and clears the active release selection. Existing archives, profiles, backups and project data remain available if you reactivate later.

For opted-in Windows managed copies, deactivation also removes verified owned publications. Conflicts block ordinary deactivation until reviewed. Recovery can finish a prepared deactivation even after the active pointer is absent.

If you have already deactivated Rigsmith, uninstall an existing project from a trusted checkout.

```sh
python -m rigsmith uninstall --project /path/to/project --apply
```

## Migrate an older installation

The earlier harness installer managed native client files using ownership receipts. If you have an installation created with that version, review its files before removing them.

```sh
rigsmith migrate-legacy
rigsmith migrate-legacy --apply
```

Modified files are presented for review and removed files are backed up. The original installer remains in [`scripts/legacy_installer.py`](../../scripts/legacy_installer.py) for receipt compatibility. `scripts/harness.py` launches the current Rigsmith CLI.

[Documentation index](../README.md)
