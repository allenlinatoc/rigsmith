# Reviewed plan cleanup

Cleanup preview is read-only and scans one explicitly resolved project plans root. `completed` selects validated whole-plan completion with a current fingerprint, or unambiguous recognized legacy completion. `age` selects recognized plans at least the requested nonnegative integer number of local calendar days old, regardless of status; zero includes today. For command-line input, use ASCII digits with an optional leading `+`; decimal points and digit separators are invalid. Ask for the threshold when missing. Age uses original creation, not modification time. Display unfinished or stale completion warnings. Exclude the active cleanup plan, caller-protected IDs and locked or unsafe plans.

Present the exact candidate IDs, status, source, creation age, reason and entire contents before asking the owner to approve an exact subset. Removal is permanent and includes the whole directory. Save the versioned preview outside target directories. Apply requires that preview and explicit approved IDs; a new match requires a separate review. Before any removal validate all selected IDs, roots, settings, date, eligibility, tree identity and fingerprint, then revalidate each immediately before removal. Reject stale previews and path escapes. A missing plans root or empty candidate set is a successful no-op. Report successes, skips, failures and partial removals accurately; a retry requires fresh review. Recovery depends on the owner's backup or history.

Refuse symbolic links, junctions, reparse points, mounts, special files and unsafe or inaccessible roots or descendants. Verify strict component containment and avoid following links for each filesystem operation. Block mutation if the host cannot establish safety. Respect per-plan locks and retain master and manifest until other contents are removed where feasible. Preserve the project, plans root and unrelated files.

This phase supports cleanup on Windows with local NTFS and available transaction protection. Linux and other POSIX support is deferred. Existing Linux read-only discovery uses the calling process's mount table and refuses unreadable or invalid mount information.

Examples, substituting the absolute installed skill path and authorized project root:

```text
python <skill>/scripts/manage-plans.py --project-root <project> --operation inspect
python <skill>/scripts/manage-plans.py --project-root <project> --operation migrate --plan-id <id>
python <skill>/scripts/manage-plans.py --project-root <project> --operation migrate --apply --preview-file <reviewed-json> --plan-id <approved-id>
python <skill>/scripts/manage-plans.py --project-root <project> --operation cleanup --mode age --days 30 --exclude-plan-id <active-id>
python <skill>/scripts/manage-plans.py --project-root <project> --operation cleanup --apply --preview-file <reviewed-json> --plan-id <approved-id>
powershell -File <skill>/scripts/manage-plans.ps1 -ProjectRoot <project> -Operation cleanup -Mode completed
powershell -File <skill>/scripts/manage-plans.ps1 -ProjectRoot <project> -Operation cleanup -Mode age -Days 30 -ExcludePlanId <active-id>
powershell -File <skill>/scripts/manage-plans.ps1 -ProjectRoot <project> -Operation cleanup -Apply -PreviewFile <reviewed-json> -PlanId <approved-id>
powershell -File <skill>/scripts/manage-plans.ps1 -ProjectRoot <project> -Operation migrate -PlanId <id>
powershell -File <skill>/scripts/manage-plans.ps1 -ProjectRoot <project> -Operation migrate -Apply -PreviewFile <reviewed-json> -PlanId <approved-id>
```

For multiple migration plans, repeat `--plan-id` in Python. From a PowerShell session, invoke the script with `-PlanId @('first-id', 'second-id')`; `-File` argument parsing does not provide a portable way to pass an array. Apply with the exact approved subset after reviewing every proposed plan.

Preview records include version, operation, absolute resolved roots, settings fingerprint, root identity, evaluation date, exclusions, candidate and skipped records and totals. Candidate records use plan-relative paths, include source, status, master, creation date, age, reason, warnings, content paths/types, identity and a full-tree fingerprint. A tree fingerprint covers sorted paths, entry types, file hashes and identity/metadata using the tool's documented canonical version; unlike the completion fingerprint it covers all plan contents. Apply validates compatible evidence or requires a fresh preview. Migration previews also show target master, proposed manifest, forwarder, exact path actions, changed links and conflicts. Results distinguish applied, skipped, failed and partial entries and include recovery information when needed.

The Python `stat-v1` tree serialization sorts relative UTF-8 path bytes and emits one ASCII line per entry: base64(path), type (`file` or `directory`), device, inode, size, modification time in nanoseconds and file SHA-256 (or `-` for a directory), separated by single spaces and terminated by LF. SHA-256 of the lines is the tree fingerprint. The identity is `stat-v1:<device>:<inode>`. Apply requires matching review evidence, guarded traversal and guarded mutations.

The Windows PowerShell `win-v1` identity is `win-v1:<volume>:<index-high>:<index-low>`, obtained from a non-following file handle. Its tree serialization uses the same UTF-8 path ordering and line conventions, with base64(path), type, identity, size (zero for directories), UTC last-write ticks and content hash (or `-` for directories). Review and apply must use a compatible identity format. Generate a fresh preview when switching runtimes. PowerShell preview requires Windows handle identity.
