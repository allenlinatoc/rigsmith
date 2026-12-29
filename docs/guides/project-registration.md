# Managing existing projects

```sh
rigsmith projects list
rigsmith status --project /path/to/project
```

Status reports managed files with their installed and current SHA-256 hashes. The project list identifies missing directories and modified, invalid or missing project settings. Where settings cannot be loaded, Rigsmith retains the last applied registration so it can still be reviewed or uninstalled.

## Move or rename a project

Move the project directory using your normal filesystem tools, then reconcile its registration before performing further project management operations. Relocation updates Rigsmith's registry, ownership receipts and associated backup destinations while preserving project files and selected settings.

```sh
rigsmith projects reconcile --project /work/new-project
rigsmith projects relocate --from /work/old-project --to /work/new-project
rigsmith projects relocate --from /work/old-project --to /work/new-project --apply --revision PREVIEW_REVISION
```

The first two commands are previews. Replace `PREVIEW_REVISION` with the `revision` from the relocation preview to ensure the reviewed state is still current. Use quoted absolute paths on Windows, such as `"C:\work\old-project"` and `"C:\work\new-project"`.

For automatic discovery, `reconcile --apply` applies unique verified matches. Use `--search-root` to inspect the immediate children of a selected directory. The dashboard provides the same review under **Relocate**.

Automatic reconciliation during regular use is optional and disabled by default. Enable it with `rigsmith projects auto-relocate --enable` or turn it off with `--disable`. Enabling records identity evidence for intact registered projects and permits verified registration updates during context calls and dashboard refreshes.

Automatic matching requires matching directory identities on an accessible fixed local Windows NTFS volume and intact ownership evidence. Cross-volume moves, copies, other filesystems and legacy registrations without sufficient evidence require an explicit reviewed mapping.

<details>
<summary>Advanced relocation and backup considerations</summary>

Discovery scans one directory level, limited to 1,000 entries, two seconds and 32 selected roots. Links, junctions, unavailable parents, collisions and incomplete searches block automatic matching.

The relocation preview identifies associated backups and interrupted operations. For an ambiguous backup, pass `--retarget-backup BACKUP_ID` or `--retain-backup BACKUP_ID` when applying, according to your reviewed destination. Damaged backups and backups belonging to another project cannot be retargeted. A retained historical destination requires `rigsmith restore BACKUP_ID --confirm-historical` after reviewing that destination.

Use `--review-pending` only after reviewing the listed safe interrupted operations. Resolve unsafe operation journals before proceeding. To reverse a relocation, move the directory back and review the reverse mapping.

Older archives maintain compatibility with the earlier database layout but lack relocation detection and historical-backup warnings. Use the newer release for relocation and ambiguous restores, and disable automatic relocation when relying on an older archive. Keep consistent SQLite backups alongside release archives and backup files when upgrading or rolling back private state.

</details>

If a project has been permanently deleted, remove its registration using `rigsmith projects forget --project /path/to/missing-project`. Existing backups are retained. For projects whose directories still exist, use uninstall.

[Documentation index](../README.md)
