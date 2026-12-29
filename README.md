# Rigsmith

Rigsmith is a local manager for reusable AI coding assistant configurations. It lets you maintain a shared set of instructions, skills, agent roles and workflows, then choose which of them to use in each project.

If you work across several repositories or switch between AI coding assistants, Rigsmith gives you one place to manage common engineering guidance. You can update it centrally and pin individual projects to a known version when consistency matters.

Rigsmith provides a command-line interface and a local web dashboard, with instruction integration for Codex, Claude Code, GitHub Copilot CLI and Gemini CLI.

## Contents

- [Features](#features)
- [Getting started](#getting-started)
- [Use Codex agents and skills on Windows](#use-codex-agents-and-skills-on-windows)
- [How Rigsmith works](#how-rigsmith-works)
- [Profiles and skills](#profiles-and-skills)
- [Updates and release management](#updates-and-release-management)
- [Web dashboard](#web-dashboard)
- [Managing existing projects](#managing-existing-projects)
- [Backups, recovery and removal](#backups-recovery-and-removal)
- [CLI reference](#cli-reference)
- [Troubleshooting](#troubleshooting)
- [Development and contributing](#development-and-contributing)

## Features

- Shared AI instructions and reusable skills for requirements analysis, planning, code review, testing and ServiceNow design.
- Per-project profiles that select skills, agent roles, engineering standards and workflows.
- Versioned release archives with integrity verification, project-specific version pinning and rollback.
- Global instruction routers for supported AI assistants, with existing project instructions taking precedence.
- Previewable installation and removal, file conflict review, ownership tracking and backups.
- Project registration management, including reviewed relocation when a project directory moves.
- A local web dashboard for managing projects, releases, profiles, client integrations and recovery.

## Getting started

### Requirements

- Python 3.11 or later.
- Git if you intend to fetch updates from a Git repository.
- Windows or a Unix-like environment. See the [validation results](VALIDATION.md#windows-coverage) for platform and client coverage.
- A supported AI assistant if you want to integrate Rigsmith into your coding sessions.

The CLI and dashboard use the Python standard library, so there are no Python package dependencies to install.

### 1. Activate Rigsmith

Download or clone this repository, open a terminal in its root directory and run the following command with your preferred clients.

```sh
python -m rigsmith activate --client codex --client claude
```

Activation archives the checkout under `~/.rigsmith/releases/`, creates a launcher in `~/.rigsmith/bin/` and registers that directory on your user PATH. It also adds a marked instruction block to each selected client's global instruction file. Existing client instruction files are reviewed and backed up before changes.

Available `--client` values are `codex`, `claude`, `copilot` and `gemini`. Repeat the option to select multiple clients, or run `activate` in an interactive terminal to choose from a prompt.

Open a new terminal and check that the command is available.

```sh
rigsmith --help
rigsmith validate
```

### 2. Install Rigsmith in a project

For Windows Codex projects, [preview agents and skills before installing](#use-codex-agents-and-skills-on-windows). For project guidance alone, run the following commands from the project directory.

```sh
cd /path/to/project
rigsmith plan --profile default
rigsmith install --profile default --apply
rigsmith status
```

Replace `/path/to/project` with the actual directory, such as `"C:\work\my-project"` on Windows.

Rigsmith creates two managed files in your project.

```text
my-project/
└── .rigsmith/
    ├── RIGSMITH.md       # Instructions for resolving project context
    └── project.json      # Selected profile and release policy
```

You can run project commands from the project root or a nested directory. To target a project from elsewhere, supply `--project /path/to/project`.

### 3. Use Rigsmith in an AI coding session

Open the [installed user guides](docs/README.md) to check your setup, request a review or recover from an update.

Start your AI assistant in the installed project and verify that it can load your chosen guidance. You can inspect the same context yourself with the CLI.

```sh
rigsmith context
```

The output contains the resolved release and profile, shared instructions, engineering standards, component names and the release directory where the assistant can read relevant skill and agent instruction files.

For example, ask your assistant to read the project's Rigsmith context and review a proposed change using the available code review skill. The assistant needs access to the project files and permission to run local commands.

### Try Rigsmith in an isolated home

To experiment before activating it for your regular account, run these commands from the checkout.

```sh
python -m rigsmith --home ./demo-home activate --client codex
python -m rigsmith --home ./demo-home validate
python -m rigsmith --home ./demo-home serve
```

The installation and client router files will be placed inside `demo-home/`. Its generated launcher uses that alternate home by default, even from another directory. The real user PATH remains intact.

## How Rigsmith works

Rigsmith calls the shared collection of instructions and related artifacts a **harness**. Each installation maintains an active harness release containing the CLI, dashboard and AI guidance. Each project selects a **profile**, which describes the components of the release it needs.

```text
AI coding assistant
  └── Global client instruction router
      └── <project>/.rigsmith/RIGSMITH.md
          └── rigsmith context
              ├── Project settings and profile
              ├── Optional project notes
              └── Active or pinned release
                  ├── Shared instructions and standards
                  ├── Skills
                  ├── Agent roles
                  └── Workflows
```

The harness itself lives in the release archive. A router-only project installation manages two files under `.rigsmith/`. A reviewed Windows Codex first installation can also publish selected native agents and complete skill packages in the project.

### Use Codex agents and skills on Windows

For a new project, open PowerShell in the project root and run `rigsmith plan --client codex`. The default profile publishes six agents and seven complete skill packages in the same installation. Other profiles publish their selected components.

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

### Follow a workflow

For workflow guidance, run `rigsmith context --workflow feature-development` and review requirements.md and design.md before approving implementation. For `rigsmith context --workflow bug-resolution`, review the reproduction and diagnosis at `approve-scope`. Withhold implementation until a human approves. If a required role is missing, stop and inspect the project profile and verified release.

Add project-specific notes to `.rigsmith/context.md` as needed. Rigsmith appends these notes to the resolved context and preserves the file during uninstall. Keep credentials and confidential local information outside shared harness files.

Project `context` reports the effective follow or pinned policy, verified release ID, profile and release directory. Selected components and their package resources come from that release; the inventory does not select them. Standalone `rigsmith instructions --profile default` describes the requested profile and active release without asserting a project policy. If project context fails, report the error and resolve it before relying on Rigsmith guidance; independent work can continue under applicable project instructions. Explicit checkout tests may use checkout resources within their stated scope.

The checkout contains the generator and candidate baseline. The installed CLI produces context and generates the managed project wrapper; the selected release supplies its shared baseline and components. Existing installations keep their archived files and wrappers until deliberately refreshed. After installing a release through the normal update process, preview a project reinstall with `rigsmith plan` and review conflicts before `rigsmith install --apply`; preserve a modified wrapper when appropriate. A new CLI can clarify source selection even when a pinned older release contains older baseline wording. Deployment and activation remain separate decisions.

### Supported AI clients

| Client | `--client` value | Default global instruction file |
| --- | --- | --- |
| Codex | `codex` | `~/.codex/AGENTS.md` |
| Claude Code | `claude` | `~/.claude/CLAUDE.md` |
| GitHub Copilot CLI | `copilot` | `~/.copilot/copilot-instructions.md` |
| Gemini CLI | `gemini` | `~/.gemini/GEMINI.md` |

Rigsmith also accounts for `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `COPILOT_HOME` and `GEMINI_CLI_HOME` when using the regular user home. If Codex has an existing `AGENTS.override.md`, Rigsmith uses that file.

The public CLI integrates through natural-language instruction routers. Skills, agent roles and workflows are discovered through `rigsmith context` and read from the selected release as needed. Windows Codex users can also review [native skill copies](#windows-managed-copy-lifecycle). Each client manages permissions and execution settings. Rigsmith supplies workflow instructions for a human or assistant to follow.

Client versions, configuration overrides and remote or cloud sessions can affect discovery. Follow the [client compatibility checklist](tests/compatibility/checklist.md) to verify that your client loads the router, reads the project wrapper and resolves the intended release. See [validation results](VALIDATION.md#client-discovery) for recorded prompt-discovery checks and remaining verification gaps.

## Profiles and skills

Profiles are JSON files that select the reusable components relevant to a project. Rigsmith includes the following profiles.

| Profile | Intended use |
| --- | --- |
| [`default`](profiles/default.json) | General engineering, architecture, review, planning and testing. |
| [`fullstack`](profiles/fullstack.json) | Application development, including documentation standards. |
| [`advisory`](profiles/advisory.json) | Architecture, analysis and review guidance without delivery workflows. |
| [`servicenow`](profiles/servicenow.json) | ServiceNow architecture and scoped application development. |
| [`rigsmith-development`](profiles/rigsmith-development.json) | Development of Rigsmith itself. |

The advisory profile describes expected behavior. Any required permission restrictions must be enforced by the AI client or execution environment.

```sh
rigsmith profiles list
rigsmith profiles show default
rigsmith instructions --profile fullstack
```

To change an existing project's profile, run `rigsmith install --profile fullstack --apply` in that project. Reinstalling without a profile or release option preserves its existing selection.

### Create a custom profile

Save the following example as `review.json`. Agent and workflow IDs refer to their directory or file names, while standards refer to paths in the release.

```json
{
  "id": "review",
  "description": "Focused code review guidance",
  "agents": ["code-reviewer"],
  "skills": ["harness-code-review"],
  "standards": ["standards/coding.md"],
  "workflows": []
}
```

```sh
rigsmith profiles save review.json
rigsmith profiles show review
```

Then run `rigsmith install --profile review --apply` in the project where you want to use the profile. You can also create and edit profiles through the dashboard.

Custom profiles are stored in `~/.rigsmith/profiles/`. IDs use lowercase letters, numbers and hyphens. Rigsmith checks component references, required agent skills and workflow dependencies. It prevents deletion of a custom profile while a following project still depends on it. See the [profile schema](schemas/profile.schema.json) for the file format.

To remove an unused custom profile, run `rigsmith profiles delete review`.

### Included skills

| Skill | Purpose |
| --- | --- |
| [`harness-requirements-analysis`](skills/harness-requirements-analysis/SKILL.md) | Clarify requirements and acceptance criteria. |
| [`harness-code-review`](skills/harness-code-review/SKILL.md) | Review changes and produce actionable findings. |
| [`harness-test-planning`](skills/harness-test-planning/SKILL.md) | Plan verification against requirements and regression risks. |
| [`rs-natural-writing`](skills/rs-natural-writing/SKILL.md) | Write plainly for Rigsmith Documentation or on explicit request. |
| [`markdown-documentation`](skills/markdown-documentation/SKILL.md) | Structure Markdown guides and technical references. |
| [`harness-ai-plans`](skills/harness-ai-plans/SKILL.md) | Create, execute and resume AI plans with sub-plans, progress tracking and hand-offs. |
| [`versioning-semantic`](skills/versioning-semantic/SKILL.md) | Assess changes and validate or compare semantic versions. |
| [`harness-servicenow-design`](skills/harness-servicenow-design/SKILL.md) | Evaluate ServiceNow architecture and implementation decisions. |

The harness also contains [agent definitions](agents/), including [Rigsmith Documentation](docs/use-agents-and-skills.md#rigsmith-documentation), solution architect, developer, code reviewer, QA engineer and harness manager, together with [feature development and bug resolution workflows](workflows/).

`rigsmith context` lists the skills selected by your project and the full skill inventory of its release. Outside an installed project, `rigsmith instructions` lists the active release's inventory.

To customize how the AI planning skill names, formats and tracks plans, create a project-owned `.rigsmith/config/ai-plans.json` using the [configuration guide](skills/harness-ai-plans/references/configuration.md). The earlier `.ai-harness/config/ai-plans.json` location is supported for compatibility.

The AI plan management tools introduce `PLAN.md` and a plan-level `plan.json` for new plans, while retaining legacy `README.md` entry points and offering an individually reviewed migration before execution. Reviewed cleanup supports completed plans or an owner-supplied calendar-age threshold. This phase targets Windows with local NTFS storage using Python 3.11+ or standalone Windows PowerShell 5.1 or PowerShell 7+. Guarded status updates, migration and cleanup require filesystem transaction support, and operations fail closed when protection is unavailable. Linux and other POSIX support is deferred. See the [skill](skills/harness-ai-plans/SKILL.md), [management contract](skills/harness-ai-plans/references/plan-management.md) and [cleanup guide](skills/harness-ai-plans/references/cleanup.md) for usage and recovery.

New manifest initialization checks whether the plan volume advertises transaction support. Some pooled volumes report NTFS without this capability. If the check fails, the documents remain available for review. Verify the intended project location with a disposable plan before adopting the manifest procedure.

For manifest-backed plans, the manifest is the plan-level lifecycle record. Verify each transition on disk; if persistence fails or its outcome is uncertain, stop dependent work and inspect the checkpoint and recovery records before retrying. An installed or pinned release may contain an older planning procedure, so check the selected release and its bundled helpers before execution.

## Updates and release management

Projects follow the active release by default. Updating Rigsmith makes the new release available to following projects, while pinned projects continue to use their selected release and saved profile.

### Check for and install updates

```sh
rigsmith check-update
rigsmith update
```

When activating from a Git checkout with an `origin` remote, Rigsmith uses that remote as the upstream unless you specify another one. If you activated from a downloaded copy, configure the upstream using the actual Git repository URL.

```sh
rigsmith update --upstream https://github.com/OWNER/REPOSITORY.git
```

Use `--branch BRANCH` to select a branch. Rigsmith retains a selected branch for subsequent updates to the same upstream. Changing the repository without specifying a branch selects the new repository's default branch.

Updates stage and validate the new release before activation. If a following project's profile becomes incompatible, the update stops with the previous release active. Releases are identified by a deterministic SHA-256 hash of their file paths and contents, with individual file hashes recorded in the release manifest. Archived releases remain available for pinning and rollback.

### Pinning and rollback

From the project directory, run the following command. Replace `RELEASE_HASH` with the full hash displayed by `rigsmith status` or in the dashboard's archived release list.

```sh
rigsmith pin RELEASE_HASH
rigsmith status
```

A pin stores both the release hash and a snapshot of the profile. Later edits or deletion of the original profile leave that snapshot usable. Reinstalling the same pin preserves the snapshot, while explicitly pinning another release takes that release's applicable profile, including any custom profile with the selected ID.

Resume following the active release with `rigsmith unpin`. To change the global active release for all following projects, use `rigsmith rollback RELEASE_HASH`.

### Windows managed-copy lifecycle

Native skill registration is a separate opt-in. Router-only installation continues to work as before. On Windows, Codex managed copies use the user compatibility root `CODEX_HOME/skills` (default `~/.codex/skills`) and the registered project's `.agents/skills` root. The canonical user `.agents/skills` root and additional clients require further discovery verification. Publication copies the complete selected packages, including resources. Link strategies are deferred.

The release archive remains authoritative. Each managed destination has ownership records associating its consumers, source release, skill and installed file hashes. A shared destination can be retained while another registered consumer still needs the same package. Grouped and individual links, junctions, protected mirrors and POSIX publication are deferred. See [the Codex adapter](adapters/codex/README.md) and [validation history](VALIDATION.md) for observed client surfaces and limitations.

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

### Validate a release

```sh
rigsmith validate
```

Validation checks the active release's recorded file hashes and current component rules. Older archived releases remain usable under their compatibility rules when their recorded integrity can be verified. This preserves compatibility for pinned projects as the harness evolves.

## Web dashboard

Start the dashboard using the installed launcher.

```sh
rigsmith serve --port 8765
```

The server listens on `127.0.0.1` and opens the dashboard at <http://127.0.0.1:8765/>. Use `--no-browser` to start it without opening a browser. Press `Ctrl+C` in the terminal to stop the server.

The dashboard provides controls for common management tasks.

- Preview project installation or removal and review file conflicts.
- View a project's status, resolved instructions and pinned profile.
- Edit profiles or save copies with new IDs.
- Check for updates and activate archived releases.
- Manage client integrations, restore backups and recover interrupted operations.
- Reconcile moved projects and inspect missing registrations.

Enter an absolute project path, choose a profile and release, and select **Preview install**. Review the proposed changes before applying them. Checked conflict boxes mean a file will be preserved. Clear a box to allow the proposed change. If you change the project, profile or release, generate a new preview.

When the active release changes, the dashboard pauses management operations until you select **Restart dashboard** to load the new release.

You can also run it directly from a checkout with `python -m rigsmith serve`, or use `webui\serve.bat` on Windows and `sh webui/serve.sh` on Unix-like systems. The CLI and dashboard share the same management engine and local state.

## Managing existing projects

```sh
rigsmith projects list
rigsmith status --project /path/to/project
```

Status reports managed files with their installed and current SHA-256 hashes. The project list identifies missing directories and modified, invalid or missing project settings. Where settings cannot be loaded, Rigsmith retains the last applied registration so it can still be reviewed or uninstalled.

### Move or rename a project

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

## Backups, recovery and removal

### Review file conflicts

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

### Uninstall from a project

```sh
rigsmith uninstall
rigsmith uninstall --apply
```

Uninstall removes managed project files and restores previously existing files where applicable. Files selected for preservation remain in the project and are released from Rigsmith's ownership records. Project-specific context and unrelated files remain in place.

An opted-in native copy registration is reviewed and cleaned up before the project identity is removed. Modified native artifacts require resolution before ordinary uninstall can complete.

### Deactivate Rigsmith

After uninstalling from any projects where Rigsmith is no longer needed, run `rigsmith deactivate`.

Deactivation removes the managed global instruction blocks, unregisters the PATH entry if Rigsmith recorded creating it, and clears the active release selection. Existing archives, profiles, backups and project data remain available if you reactivate later.

For opted-in Windows managed copies, deactivation also removes verified owned publications. Conflicts block ordinary deactivation until reviewed. Recovery can finish a prepared deactivation even after the active pointer is absent.

If you have already deactivated Rigsmith, uninstall an existing project from a trusted checkout.

```sh
python -m rigsmith uninstall --project /path/to/project --apply
```

### Migrate an older installation

The earlier harness installer managed native client files using ownership receipts. If you have an installation created with that version, review its files before removing them.

```sh
rigsmith migrate-legacy
rigsmith migrate-legacy --apply
```

Modified files are presented for review and removed files are backed up. The original installer remains in [`scripts/legacy_installer.py`](scripts/legacy_installer.py) for receipt compatibility. `scripts/harness.py` launches the current Rigsmith CLI.

## CLI reference

Run `rigsmith <command> --help` for command-specific options. From a source checkout, use `python -m rigsmith` in place of the installed launcher.

| Command | Purpose |
| --- | --- |
| `activate --client CLIENT` | Stage a release and configure a client. |
| `plan` | Preview project installation. |
| `install --apply` / `uninstall --apply` | Install or remove project configuration. |
| `status` / `context` | View project settings or resolved guidance. |
| `instructions --profile PROFILE` | View profile guidance independently of a project. |
| `profiles` | List, show, save and delete profiles. |
| `projects` | Manage registrations and folder moves. |
| `native publish` / `native remove` | Review and manage opt-in Codex managed copies. |
| `native status` / `native refresh` / `native repair` | Inspect and reconcile native registrations. |
| `first-install status` / `first-install resume` / `first-install cancel` | Inspect or advance a pending first-install operation, or cancel an unstarted preparation. |
| `native migrate` | Review legacy native skill cleanup before publication. |
| `check-update` / `update` | Check or fetch updates from a Git upstream. |
| `pin RELEASE_HASH` / `unpin` | Select a fixed release or resume following the active one. |
| `rollback RELEASE_HASH` | Activate an archived release. |
| `validate` | Verify the active release. |
| `serve` | Run the local web dashboard. |
| `backups` / `restore BACKUP_ID` | List and restore backups. |
| `recover` | Recover interrupted operations. |
| `migrate-legacy` | Preview or apply legacy installation cleanup. |
| `deactivate` | Remove global activation. |

Use the global `--home DIRECTORY` option before any subcommand to work with a separate installation.

## Troubleshooting

If an older launcher repeats `bin/rigsmith.py` until `RecursionError`, check access to the selected release from the same account and sandbox. New launchers report `Cannot load Rigsmith release` with the release ID and cause. Check that you can list the archive and its `rigsmith` directory and read both `__init__.py` and `__main__.py`. Project pins resolve after startup, so the bootstrap archive also needs to be readable. Activation from a corrected checkout generates the launcher and backs up changed launcher files in the target home.

### `rigsmith` is missing from PATH

Restart your terminal or AI application to pick up the user PATH registered during activation. On Windows, an application may inherit an outdated PATH from its parent process. Use the installed launcher directly in PowerShell if necessary.

```powershell
& "$HOME/.rigsmith/bin/rigsmith.cmd" --help
$env:Path += ";$HOME/.rigsmith/bin"
```

On Unix-like systems, run `~/.rigsmith/bin/rigsmith --help`. Rigsmith updates `~/.profile` and standard startup files for Bash, zsh or fish based on `SHELL`. Other shells and custom startup files may require adding `~/.rigsmith/bin` to PATH yourself.

### My assistant cannot find Rigsmith skills

Run `rigsmith context` from the project and verify the selected profile, skill inventory and release directory. Check that the assistant has loaded the relevant global instruction file and can read `.rigsmith/RIGSMITH.md` and run the command. For older router files, reactivate with your selected clients and reinstall the project to refresh them.

For opted-in native copies, inspect `rigsmith native status` and compare the effective release and destination to the client's actual skill root. Preview `rigsmith native refresh` for stale content or `rigsmith native repair --intent INTENT_ID` for a missing owned package. Review and apply the returned revision, then reload skills or start a fresh session. Resolve duplicate names across user and project scope before relying on a pinned version. A locally modified package or foreign file needs review before replacement or removal. Direct contextual skill loading remains available through `rigsmith context` even when a native picker is unavailable.

### An update failed or a release archive is damaged

Run `rigsmith validate` to check the active release. Use `rigsmith rollback RELEASE_HASH` or activate a healthy archive in the dashboard. If the installed launcher cannot start, run `python -m rigsmith serve` from a trusted checkout to access the recovery controls.

## Development and contributing

See the [agent instructions](AGENTS.md#agent-specific-instructions) for the source-selection procedure when developing this repository.

### Run one reviewed Windows test as Administrator

This owner-operated check is specific to `C:\vscode\rigsmith` on the reviewed Windows machine. A copied checkout, a replaced file or a serviced PowerShell host requires another identity and digest review. The menu contains two console-only scripts. Both print one line, use no imports, need no special privileges themselves and write no files. The junction recovery suite stays separate.

**Candidate for owner review.** Review the [startup text](tools/scripts/ProjectTestStartup.txt), [launcher](tools/scripts/Invoke-ProjectTestAsAdmin.ps1) and [two scripts](tests/admin/) before consenting. Save the reviewed command and both SHA-256 values independently of the writable checkout. Use that trusted copy for each run. The values below describe this candidate. Computing fresh values from the working directory would authorize whatever is there.

In a trusted 64-bit Windows PowerShell 5.1 console opened with `-NoProfile` at the checkout root, paste this whole block once. Use the same command in a console you already opened as Administrator. The first process checks the startup text as data before using it. Each picker process locks and checks the launcher and its ancestors before reading launcher bytes. It verifies the digest and runs those same bytes in memory. Never invoke the launcher with `-File`.

```powershell
& {
    if ($args.Count) { throw 'No arguments accepted' }
    $ErrorActionPreference = 'Stop'
    $root = 'C:\vscode\rigsmith'
    if ($PWD.Path -cne $root) { throw 'Wrong checkout' }
    $reviewedHash = '51CDD17224A2D74C4A04A76C71EE70DB529ED2EE6530DB33F9294224DD39880F'
    $startupHash = '8B3930C6F39EBEB55A530341FA341388CBBF8B474C8153315B5F4C36809BF412'
    $bytes = [IO.File]::ReadAllBytes("$root\tools\scripts\ProjectTestStartup.txt")
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $actual = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '')
        if ($actual -cne $startupHash) { throw 'Startup text changed' }
    } finally { $sha.Dispose() }
    $header = "`$reviewedHash='$reviewedHash';`$startupHash='$startupHash';`$afterConsent=`$false;"
    $code = $header + [Text.Encoding]::UTF8.GetString($bytes)
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($code))
    & 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' -NoProfile -EncodedCommand $encoded
    [Console]::WriteLine("Exit code: $LASTEXITCODE")
}
```

Expect at most one Windows PowerShell consent dialog in an ordinary session and none in an Administrator session. Decline unexpected prompts. After approval, check the displayed folder and enter one number. The initiating console reports the exit code after the child closes.

| Action | Expected result |
| --- | --- |
| 1 | `Reviewed success test`, exit 0 |
| 2 | `Reviewed deliberate failure test`, exit 7 |
| 0, empty line or end of input | Picker cancelled, 120 |
| Invalid selection or failed verification | Refused, 121 |
| Process launch or wait failed | 122 |
| Cleanup failed | 123 with the last confirmed test outcome when available |
| Decline UAC | 124 |

The picker validates one exact output line and its matching exit code. Its process exit code carries a fixed report to the initiating process. For valid output, 31000 and 32007 identify the two choices and 41000 and 42007 preserve those results on cleanup failure. Codes 51xxx and 52xxx identify the choice and a three-digit launcher error before an outcome was available. Missing or inconsistent test evidence gives 121. A failed wait can recover the actual exit. Unconfirmed shutdown gives 123. Verify file identity again even after a byte-identical replacement. The digests cover content and the handle checks enforce location.

Before and after each invocation compare (Get-FileHash .\tests\test_tempfolder_junction_recovery.py).Hash and the process IDs from Get-Process powershell | Select-Object Id,StartTime in the same initiating session. Check any new process against the launch time and command line in Task Manager. Record the displayed name, marker count, test exit and final exit after closure.

For acceptance, use a fresh invocation per case. Run choices 1 and 2 in both session types, decline one ordinary request, and cancel the menu after consent. Return the session type, prompt count, choice, marker count and text, final code, any errors, whether any new worker remains and whether your unchanged comparison file outside the menu kept its digest. Stop on any unexpected behavior.

### Repository structure

| Path | Contents |
| --- | --- |
| [`rigsmith/`](rigsmith/) | Python CLI and shared release, profile and project management engine. |
| [`webui/`](webui/) | Local HTTP server and dashboard assets. |
| [`harness.json`](harness.json) and [`HARNESS.md`](HARNESS.md) | Harness manifest and shared operating guidance. |
| [`agents/`](agents/), [`skills/`](skills/) and [`workflows/`](workflows/) | Reusable AI roles, skill packages and workflow definitions. |
| [`profiles/`](profiles/) and [`schemas/`](schemas/) | Component selections and configuration contracts. |
| [`constitution/`](constitution/), [`guardrails/`](guardrails/), [`instructions/`](instructions/) and [`standards/`](standards/) | Shared engineering and operating guidance. |
| [`playbooks/`](playbooks/), [`prompts/`](prompts/) and [`templates/`](templates/) | Reusable procedural and documentation resources. |
| [`adapters/`](adapters/) and [`examples/`](examples/) | Client integration references and native-format examples, including legacy installer material. |
| [`rules/`](rules/), [`tools/`](tools/), [`hooks/`](hooks/) and [`evals/`](evals/) | Supporting contracts, tool examples and evaluation scenarios. |
| [`scripts/`](scripts/) and [`tests/`](tests/) | CLI entry points, migration utilities and automated tests. |

The [AI Harness Configuration Best Practices guide](AI_Harness_Configuration_Best_Practices.md) provides additional background on designing portable harnesses.

### Run from source and test changes

There is no build step. Use the checkout directly and an alternate home for experiments involving installation, profiles or the dashboard.

```sh
python -m rigsmith --help
python -m unittest discover -s tests -v
node --check webui/static/app.js
node tests/dashboard_preview.js
node tests/dashboard_relocation.js
```

Node.js is required for the JavaScript checks. The Python tests use isolated temporary homes and projects. See [VALIDATION.md](VALIDATION.md#known-gaps) for recorded test coverage and known verification gaps, and the [dashboard smoke test](tests/compatibility/dashboard-smoke.md) for a manual walkthrough.

When modifying a harness component, keep profile references, required skills and workflow dependencies consistent. Update the relevant tests and [changelog](CHANGELOG.md) for significant behavior changes. See [AGENTS.md](AGENTS.md) for the repository's development guidelines.

Release staging includes the distributable files in the checkout, including new components and tests. It excludes Git metadata, local Rigsmith state, common local configuration directories, `.env` files other than `.env.example`, caches, logs and build output. Git-ignored untracked files are excluded when staging from a Git repository with Git available. Keep additional private files outside the distributable source before staging a release.
