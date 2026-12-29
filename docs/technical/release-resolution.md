# How Rigsmith resolves a project's release and profile

Two projects can report the same profile name and version yet load different guidance. Compare the full release IDs and selected components in `rigsmith context` from each project root.

## Inputs to context

The project router directs the assistant to run `rigsmith context`. The CLI reads the project settings in `.rigsmith/project.json`. The policy determines which archive and profile to use.

| Policy | Release ID | Profile contents |
| --- | --- | --- |
| `follow` | Active release in Rigsmith home | Named profile from the active archive, with a matching home profile taking precedence |
| `pinned` | Project's saved `release` | Saved `profile_snapshot` from the pin |

For example, Shop follows release A and Reports pins A. After an update activates B, Shop reads B's guidance. Reports still reads A and its saved selection. Editing a home profile can change Shop's selection even when the active release ID stays the same.

## Resolution order

1. The [CLI](../../rigsmith/cli.py) passes the project path to the manager. In [core.py](../../rigsmith/core.py), `_resolved_project` reads settings, selects the release ID, verifies the archive and checks the registered project identity.
2. `context` passes the profile name, verified release ID and any snapshot to `instructions`. The manager loads the selected guidance and reports component IDs and dependencies. It adds the policy and release directory, then appends local `.rigsmith/context.md` notes when present.
3. `rigsmith context --workflow feature-development` calls `workflow_details` for the selected workflow. Its output identifies the approval stage. See [Follow workflows](../guides/follow-workflows.md) for an example.

## Failures and test coverage

If a pin is unavailable, retain the full ID from the error and [check the archive](../guides/troubleshooting.md#release-errors). If a project moved, compare the registration with its current root before [updating the path](../guides/project-registration.md#move-or-rename-a-project).

The [project tests](../../tests/test_rigsmith.py) cover a missing archive in `test_context_surfaces_unavailable_pinned_release` and changes to a saved profile in `test_pinned_profile_snapshot_survives_profile_edit_and_update`.

[Pin and unpin a project](../guides/pinning.md) · [Verify installation](../guides/verify-installation.md) · [Update and roll back](../guides/update-and-rollback.md) · [Documentation index](../README.md)
