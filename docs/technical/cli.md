# CLI reference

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

[Documentation index](../README.md)
