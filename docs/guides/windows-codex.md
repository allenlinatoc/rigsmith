# Use Codex agents and skills on Windows

For a new project, open PowerShell in the project root and run `rigsmith plan --client codex`. The default profile publishes six agents and eight complete skill packages in the same installation. Other profiles publish their selected components.

| Project path | What you get | How to check |
| --- | --- | --- |
| `.codex/agents/<id>.toml` | One role file per selected agent | Look for the canonical ID and ask Codex Desktop to delegate by name. |
| `.agents/skills/<id>/` | A complete package with `SKILL.md` and its supporting files | Reload skills and check the package path. Other clients can also see this shared directory. |

Review the destinations and conflicts. Replace `REVISION` with the discovery revision from the preview, then run:

```powershell
rigsmith install --client codex --apply --discovery-revision REVISION
rigsmith context
```

To publish only skills, add `--no-agents` to both the plan and install commands. Use `--no-skills` for agents alone or `--router-only` for project guidance alone. The dashboard offers the same choices. If the revision changes, preview again before applying.

**Existing projects.** A normal reinstall keeps recorded choices. For a registered project with no recorded choices, keep its current profile and release policy and select **Enroll** and **Codex** in the dashboard, or run:

```powershell
rigsmith plan --client codex --enroll
rigsmith install --client codex --enroll --apply --discovery-revision REVISION
```

Enrollment verifies the existing router against its installation records and leaves it in place. Review conflicts before applying. You can use either independent opt-out during enrollment.

**Try named delegation.** Start a fresh Codex Desktop chat after installation or rollback. If the project selects the architect, ask:

> Delegate the design review to harness-solution-architect. Have the child report its role ID, selected release and instructions.

Check for a separate child thread with that ID. In the Windows trial, named delegation worked for the five roles tested in that release. Selecting the architect from the picker produced no child. If the request stays in the parent chat, try the explicit wording above. If `rigsmith context` omits the role, check the profile and release first.

**Check skill visibility.** A client may still list a shared package after it leaves the profile. Check the effective selection with `rigsmith context` and ownership with `rigsmith native status`. Look for other consumers before cleanup. In nested workspaces, check whether a listed path belongs to a parent project.

**Resume or remove.** Look for `"complete": true` in the installation result. For a pending operation, run `rigsmith first-install status` and then `rigsmith first-install resume OPERATION_ID` with the matching ID. To remove the installation, preview `rigsmith uninstall`, review preserved files, then run `rigsmith uninstall --apply --removal-revision REVISION`. Exit 2 at preparation means removal still needs attention. Use `rigsmith project-removal status` and `rigsmith project-removal resume OPERATION_ID` to follow the reviewed stages.

## Windows managed-copy lifecycle

Native skill registration is a separate opt-in. Router-only installation continues to work as before. On Windows, Codex managed copies use the user compatibility root `CODEX_HOME/skills` (default `~/.codex/skills`) and the registered project's `.agents/skills` root. The canonical user `.agents/skills` root and additional clients require further discovery verification. Publication copies the complete selected packages, including resources. Link strategies are deferred.

The release archive remains authoritative. Each managed destination has ownership records associating its consumers, source release, skill and installed file hashes. A shared destination can be retained while another registered consumer still needs the same package. Grouped and individual links, junctions, protected mirrors and POSIX publication are deferred. See [the Codex adapter](../../adapters/codex/README.md) and [validation history](../../VALIDATION.md) for observed client surfaces and limitations.

A whole-inventory user registration follows additions to the verified release inventory, and a whole-profile project registration follows its effective profile. Explicit user subsets retain their requested selection. Pinned projects retain their archived release and profile snapshot. Review the destination paths, duplicate discovery warnings and conflicts before applying. Codex can expose both copies of a same-name skill across scopes. Different effective releases with overlapping names block synchronization. To resolve this, preview and apply removal of the global registration or publish a disjoint user subset, then review the project registration again.

If you change `CODEX_HOME` while a user registration owns copies at the former location, restore the previous setting and review removal before publishing to the new root. A disposable `--home` uses its own compatibility root, independently of the live `CODEX_HOME`.

```powershell
rigsmith native publish --client codex --scope user
rigsmith native publish --client codex --scope user --apply --revision PREVIEW_REVISION
rigsmith native publish --scope user --skill harness-ai-plans
rigsmith native publish --scope project --project 'C:\work\project'
rigsmith native status
rigsmith native refresh
rigsmith native repair --intent INTENT_ID
rigsmith native remove --scope project --project 'C:\work\project'
```

Publication, refresh, repair, migration and removal are previews by default. Repeat the identical command with `--apply --revision PREVIEW_REVISION`, substituting the returned revision. A stale revision requires a new review. Repair can republish reviewed missing owned packages. `native migrate` reviews legacy user receipts and preserves conflicts. After applying migration, preview publication separately. Inspect status for synchronized, stale, conflicted or unavailable registrations.

Activation, update, rollback, profile changes and refresh reconcile these registrations using verified package contents and ownership receipts. Existing unchanged copies are kept, changed owned copies are backed up and updated, and obsolete owned copies are removed when cleanup has been authorized. Locally edited or foreign packages require review. Retained stale packages and approved incomplete synchronization are reported. An archive that predates native lifecycle support requires reviewed removal of native registrations before rollback. Add `--preview-native` to `activate`, `update`, `rollback` or `deactivate` to review release reconciliation, then repeat with `--native-revision REVISION`. Explicit `--accept-incomplete-native` requires a reviewed reconciliation revision.

For projects with enabled native roles, the release preview also lists role changes. Apply a reviewed preview; role conflicts and skill conflicts block role reconciliation even when incomplete skill synchronization is requested. A target archive must support role journal recovery. Verified project relocation retargets owned role receipts while preserving the moved role files. Agent-enabled first-install completion, role-aware profile or pin changes, and project role removal remain under development; uninstall preserves role ownership and reports that it cannot yet complete.

In the dashboard, open **Client integrations → Native skill copies**, select a scope and optional user subset, and preview publication, removal, refresh or legacy migration. Status shows the effective release, strategy, destinations and conflicts. Repair is available per registration. Apply the reviewed changes or cancel the preview. Release actions also request a native reconciliation review when registrations exist. Restart the dashboard when prompted after a release change. Reload skills or start a fresh client session to check discovery after publication.

If native reconciliation is interrupted, run `rigsmith recover`. The active pointer changes after approved copy operations and receipt updates are verified. The installed launcher selects the recorded native-capable recovery release while a transition is pending. If deactivation has already removed the PATH entry or active pointer, invoke the retained launcher directly, for example `& "$HOME/.rigsmith/bin/rigsmith.cmd" recover` in PowerShell. A trusted native-capable checkout can also run `python -m rigsmith --home HOME_DIRECTORY recover`. Keep the required archived releases and backups available until recovery completes.

[Documentation index](../README.md)
