---
name: user-tempfolder-mgmt
description: Automatically clean up task-owned temporary directories after use and group leftover folders needing confirmation in one list. Handle approval failures, Windows sharing violations, long paths and nonempty directories. Verify cleanup and resume dependent work. Excludes general Temp cleanup.
---

# Manage disposable directories

## Before creating anything

1. Identify the task, expected contents, writers and retention needs. Choose a trusted writable parent where cleanup is already authorized. Keep fixtures outside release inputs, client discovery roots and synced or tracked content. If no safe location exists, use an in-memory check or report the constraint.
2. Budget for the deepest generated child, including hashes and staging suffixes. On Windows, check the tools that create, enumerate **and remove** it. Prefer a short parent and prefix. If extended paths are required, verify support end to end before staging. Do not change machine settings.
3. Create a fresh private directory atomically with a temporary-directory API. Record the absolute parent, exact path and filesystem identity outside the disposable tree. A familiar prefix, age or marker alone cannot prove ownership. Never reuse an earlier run's leftovers.
4. Arrange cleanup immediately in a context manager or finally block. Keep logs needed after cleanup outside the tree and redact sensitive data. Scope temporary environment overrides to the task's children.

## Decide which folders need confirmation

Clean up disposable directories created for this task automatically once their last consumer finishes, including on failure, when ownership is verified and authorization covers cleanup. Honor retention requests. Do not prompt again for a previously confirmed, unchanged target. Never infer consent for other folders from approval of one.

For leftovers or cases requiring review, use the task records to identify candidates. Do not scan Temp for deletion candidates.

1. Check the exact path from the task record against its trusted parent. If the parent listing confirms absence, record success and continue. If present, inspect without following links. Capture the current filesystem ID, contents inventory, file count and size. For legacy fixtures without an original ID, disclose that gap and check the layout against the task history. Preserve anything unrelated or ambiguous.
2. Collect all folders requiring confirmation into one numbered list. Give each absolute path, purpose, file count, total size and reason for confirmation, including prior rejection or missing original identity. Ask once which listed directories and their contents to permanently remove, allowing all, selected numbers or none. Wait for an explicit answer. Leave unselected paths untouched.
3. For each authorized directory, perform the removal yourself under normal runtime review. Recheck the absolute path, identity, inventory and link boundaries immediately before deletion. A changed target invalidates confirmation. Apply the cleanup checks below. Use the same shell for validation and removal. On Windows, ensure both can address the longest child, using a verified extended absolute literal path where supported.
4. Confirm absence through a successful parent listing and direct lookup. Report the result, update any checkpoint and resume authorized dependent work when the blocker clears. Do not require a separate resume message unless the user or governing workflow requires one.

## Release resources before removal

- Stop new writes. Shut down owned servers and workers, wait for their exit and check owned descendants. Close pipes, files, database connections and watchers. Move working directories outside the tree. Never kill processes by name.
- Unlink only recorded links after checking their identity and target, using a link-only operation. Detach owned mounts and verify detachment before removing backing files. Never recurse through a junction, symlink or mount.
- Recheck the original parent and directory identity without following links. Require a strict descendant and expected contents. If anything changed unexpectedly or a concurrent replacement cannot be excluded, preserve the tree. Use a trusted, race-resistant cleanup primitive when available.
- Remove only this verified fixture in the owning runtime. Never sweep Temp, use a wildcard or pass deletion paths across shells. Verify absence from the parent. An access error or an unreadable long path is inconclusive.

## If cleanup fails

Capture the first failing operation, relative path, native error and remaining entry types without reading file contents. Preserve the original test result separately.

| Observation | Next check |
|---|---|
| Windows 32 or sharing violation | Check open resources and owned child processes. Waiting for a launcher may leave workers running. |
| Windows 145 or directory not empty | Enumerate one level at a time including hidden entries. Look for pending deletes, new writes or skipped children. If the failing entry is a recorded Windows junction, consult [junction recovery](references/windows-junction-recovery.md). |
| Listed child reports missing | Compare path lengths and read-only metadata using a supported long-path API. A missing child lookup alone does not prove deletion. |
| Access denied, changed identity or unknown entries | Preserve the directory and investigate permissions or unexpected contents before proceeding. |
| Automatic review rejected the request | Check the stated reason. If fresh user authorization can resolve it and the runtime permits resubmission, follow the confirmation procedure above and submit one newly authorized request for normal review. If prohibited or rejected again, report the exact restriction and stop deletion. Never switch tools, disguise the operation or escalate privileges to bypass review. |

For a transient handle delay, allow one short bounded retry after release and renewed ownership checks if policy permits. Respect any stricter retry limit. Avoid creating another fixture to repeat an unchanged failure.

Report what ran, what passed, what remains and whether it affects later work. Follow applicable suspension rules. Keep independent work moving when permitted. On resume, verify the recorded path before marking cleanup resolved.
