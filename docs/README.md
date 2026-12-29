# Using Rigsmith after installation

Open PowerShell in your project root. For a first session, verify the installation, ask for a read-only review, then practice stopping a workflow for approval. If a command fails, go straight to [Troubleshooting](troubleshooting.md).

| I want to | Guide |
| --- | --- |
| Check what my assistant can use | [Verify installation](verify-installation.md) |
| Ask about Rigsmith or update a guide | [Rigsmith Documentation](use-agents-and-skills.md#rigsmith-documentation) |
| Request a review or delegate a task | [Use agents and skills](use-agents-and-skills.md) |
| Decide when work can proceed | [Follow workflows](follow-workflows.md) |
| Change the profile or remove guidance | [Manage projects](manage-projects.md) |
| Change releases or undo an update | [Update and roll back](update-and-rollback.md) |
| Recover from an error | [Troubleshooting](troubleshooting.md) |

## Find the right folder

1. The **project root** is the folder you work in, for example `C:\work\shop`. Its `.rigsmith\project.json` records the project selection.
2. **Rigsmith home** holds the launcher, backups and archived releases for multiple projects. On a default Windows installation it is `$HOME\.rigsmith`.
3. Run `rigsmith context` in the project. **Release directory** points to the exact archive supplying its guidance, for example a folder under `$HOME\.rigsmith\releases` named with the release ID. A pinned shop project can use a different archive from another project on the same computer.

The examples use PowerShell. On Unix-like systems use the same Rigsmith commands and the extensionless launcher. Windows Codex examples depend on the client and its permissions.
