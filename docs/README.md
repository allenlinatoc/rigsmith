# Rigsmith documentation

[Rigsmith quick start](../README.md#quick-start)

## Guides

Open PowerShell in your project root. For a first session, verify the installation, ask for a read-only review, then practice stopping a workflow for approval. If a command fails, go straight to [Troubleshooting](guides/troubleshooting.md).

| I want to | Guide |
| --- | --- |
| Install Rigsmith or try an isolated home | [Installation](guides/installation.md) |
| Publish native agents or manage skill copies | [Codex on Windows](guides/windows-codex.md) |
| Check what my assistant can use | [Verify installation](guides/verify-installation.md) |
| Ask about Rigsmith or update a guide | [Rigsmith Documentation](guides/use-agents-and-skills.md#rigsmith-documentation) |
| Request a review or delegate a task | [Use agents and skills](guides/use-agents-and-skills.md) |
| Decide when work can proceed | [Follow workflows](guides/follow-workflows.md) |
| Ask for an independent review or rescan | [Review or rescan a skill](guides/follow-workflows.md#review-or-rescan-a-skill) |
| Choose a profile, review a skill or configure AI plans | [Profiles and skills](guides/profiles-and-skills.md) |
| Avoid repeating a full review for the same release | [Approve a bundled skill](guides/profiles-and-skills.md#approve-a-bundled-skill) |
| Manage Rigsmith in a browser | [Web dashboard](guides/dashboard.md) |
| Register a moved or renamed folder | [Project registration](guides/project-registration.md) |
| Change the profile or remove guidance | [Manage projects](guides/manage-projects.md) |
| Keep one project on a fixed release or resume following | [Pin and unpin a project](guides/pinning.md) |
| Configure the update source or validate an archive | [Release management](guides/release-management.md) |
| Change releases or undo an update | [Update and roll back](guides/update-and-rollback.md) |
| Restore files, uninstall or deactivate Rigsmith | [Backups and removal](guides/backups-and-removal.md) |
| Fix PATH or client discovery problems | [Launcher and client errors](guides/launcher-and-client-errors.md) |
| Recover from an error | [Troubleshooting](guides/troubleshooting.md) |

## Contributing

Use [Development and testing](technical/development.md) to run the project suite.

## Technical references

| Question | Reference |
| --- | --- |
| How does an assistant load project instructions? | [How Rigsmith works and supported clients](technical/how-rigsmith-works.md) |
| Which archive and profile supply this project’s guidance? | [Release and profile resolution](technical/release-resolution.md) |
| What does each field in `.rigsmith/project.json` do? | [Project manifest](technical/release-resolution.md#project-manifest) |
| Why can a selected role be missing from the client? | [Agent selection and discovery](technical/agent-selection.md) |
| Which commands manage projects and releases? | [CLI reference](technical/cli.md#cli-reference) |
| How does the Windows launcher handle consent and exit codes? | [Elevated test picker](technical/windows-test-picker.md) |

## Find the right folder

1. The **project root** is the folder you work in, for example `C:\work\shop`. Its `.rigsmith\project.json` records the project selection.
2. **Rigsmith home** holds the launcher, backups and archived releases for multiple projects. On a default Windows installation it is `$HOME\.rigsmith`.
3. Run `rigsmith context` in the project. **Release directory** points to the exact archive supplying its guidance, for example a folder under `$HOME\.rigsmith\releases` named with the release ID. A pinned shop project can use a different archive from another project on the same computer.

The examples use PowerShell. On Unix-like systems use the same Rigsmith commands and the extensionless launcher. Windows Codex examples depend on the client and its permissions.
