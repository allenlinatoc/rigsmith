# CLI reference

Run `rigsmith <command> --help` for command-specific options. From a source checkout, use `python -m rigsmith` in place of the installed launcher.

| Command | Purpose |
| --- | --- |
| `activate --client CLIENT` | Stage a release and configure a client. |
| `plan` | Preview project installation. |
| `install --apply` / `uninstall --apply` | Install or remove project configuration. |
| `status` / `context` | View project settings or resolved guidance. |
| `instructions --profile PROFILE` | View profile guidance independently of a project. |
| `skills trust ID` / `skills untrust ID` | [Approve or revoke routine use of a bundled skill](#bundled-skill-approvals). |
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

## Bundled skill approvals

Use these commands after following the [owner review procedure](../guides/profiles-and-skills.md#approve-a-bundled-skill). Both accept an exact skill ID and default to the current project. Use `--project PATH` to target another project.

| Command | Release used for confirmation | Effect |
| --- | --- | --- |
| `rigsmith skills trust ID` | Project’s selected release | Add the ID and preserve other approvals for that release. |
| `rigsmith skills untrust ID` | Release stored in the approval file, even after a project change | Remove the ID. Removing the last ID deletes the file. |

For an operation the owner has already approved, `--release FULL_ID` replaces the prompt. Supply the full 64-character release hash. A mismatch stops the operation. Repeating an existing approval reports `Already trusted`.

The [CLI](../../rigsmith/cli.py) passes the owner’s decision to the [project manager](../../rigsmith/core.py). The manager writes one release ID and a list of skill IDs to `.rigsmith/trusted-skills.json`. It leaves the external `skills-lock.json` alone. A scan or context lookup never adds an approval.

Fresh context checks the entire approval list against the selected profile and release. If even one approved skill is no longer selected, eligibility is disabled for the list. Revoke obsolete IDs and check context again. The [scanner](../../skills/harness-skill-scanner/scripts/scan.py) independently checks the exact release path, selection, approval and full scanner and skill inventories. The assistant repeats both checks immediately before use. Missing evidence requires full review. Stop if context fails or the package cannot be inspected safely.

If a write is interrupted, inspect the approval file and any retained files Rigsmith reports under `.rigsmith/temp/` before retrying. A missing file means full review is required. See the [approval and inventory tests](../../tests/test_skill_scanner.py) and [validation results](../../VALIDATION.md#bundled-skill-review-candidate).

[Documentation index](../README.md)
