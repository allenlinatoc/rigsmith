# How Rigsmith resolves a project's release and profile

Two projects can report the same profile name and version yet load different guidance. Compare the full release IDs and selected components in `rigsmith context` from each project root.

## Inputs to context

The project router directs the assistant to run `rigsmith context`. The CLI reads the project settings in `.rigsmith/project.json`. The policy determines which archive and profile to use.

| Policy | Release ID | Profile contents |
| --- | --- | --- |
| `follow` | Active release in Rigsmith home | Named profile from the active archive, with a matching home profile taking precedence |
| `pinned` | Project's saved `release` | Saved `profile_snapshot` from the pin |

For example, Shop follows release A and Reports pins A. After an update activates B, Shop reads B's guidance. Reports still reads A and its saved selection. Editing a home profile can change Shop's selection even when the active release ID stays the same.

## Project manifest

Rigsmith writes five fields to `.rigsmith/project.json` when it installs a project. The companion file `.rigsmith/RIGSMITH.md` tells assistants how to load these settings. Use the [pin and unpin commands](../guides/pinning.md) to change policy. Rigsmith tracks the installed file's hash and can flag manual edits during an update.

| Field | JSON type | Meaning |
| --- | --- | --- |
| `schema_version` | Number | Use `1` for this file format. The release version can change independently. |
| `profile` | String | Names the profile to look up when following a release. For a pin, this name must match the snapshot's `id`. |
| `policy` | String | `follow` tracks the active release and current profile. `pinned` keeps the saved release and profile selection. |
| `release` | String or null | A pin stores the full 64-character hexadecimal release ID shown by `rigsmith context`. A version label such as `2.0.0` cannot identify the archive. Following sets this field to `null`. |
| `profile_snapshot` | Object or null | A pin saves the profile contents. Following sets this field to `null` so Rigsmith looks up the profile on each run. |

### Following the active release

```json
{
  "schema_version": 1,
  "profile": "default",
  "policy": "follow",
  "release": null,
  "profile_snapshot": null
}
```

### Pinning a release and profile

This example uses an illustrative hash and a small profile. Each machine needs the archive identified by the project's actual hash. The archive supplies the files for the selected components.

```json
{
  "schema_version": 1,
  "profile": "review",
  "policy": "pinned",
  "release": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "profile_snapshot": {
    "id": "review",
    "description": "Review code changes and test coverage",
    "agents": ["code-reviewer"],
    "skills": ["harness-code-review"],
    "standards": ["standards/testing.md"],
    "workflows": []
  }
}
```

The [profile schema](../../schemas/profile.schema.json) requires all six fields. Each list accepts unique, nonempty strings. An empty list selects no entries in that category.

| Snapshot field | What it records |
| --- | --- |
| `id` | Profile identifier. Rigsmith rejects a snapshot whose ID differs from the top-level `profile`. |
| `description` | A short explanation of the profile's purpose. |
| `agents` | Role names that Rigsmith resolves to canonical agent IDs. For example, `code-reviewer` maps to `harness-code-reviewer`. |
| `skills` | Skill IDs selected for the project. The release inventory can list additional skills. |
| `standards` | Paths to guidance files relative to the release directory. |
| `workflows` | Workflow IDs available for selection with `rigsmith context --workflow`. |

Reinstalling the same pin with the same profile can reuse the saved snapshot even after the original profile changes. Pinning a different release captures the applicable profile for that release.

### Checking a manifest

The settings reader checks that the JSON root is an object, the format version is `1`, the profile is a string and the policy is recognized. It checks the type and matching ID of any non-null snapshot. These checks alone allow missing `release` or `profile_snapshot` fields. A missing snapshot can cause a named profile lookup, and a supplied snapshot can override that lookup even under `follow`.

Run `rigsmith context` from the project root. Compare the reported policy, full release ID, profile, selected components and dependency status with the intended selection. If the manifest has mixed settings, [review the project plan](../guides/manage-projects.md) before applying a correction.

## Resolution order

1. The [CLI](../../rigsmith/cli.py) passes the project path to the manager. In [core.py](../../rigsmith/core.py), `_resolved_project` reads settings, selects the release ID, verifies the archive and checks the registered project identity.
2. `context` passes the profile name, verified release ID and any snapshot to `instructions`. The manager loads the selected guidance and reports component IDs and dependencies. It adds the policy and release directory, then appends local `.rigsmith/context.md` notes when present.
3. `rigsmith context --workflow feature-development` calls `workflow_details` for the selected workflow. Its output identifies the approval stage. See [Follow workflows](../guides/follow-workflows.md) for an example.

## Failures and test coverage

If a pin is unavailable, retain the full ID from the error and [check the archive](../guides/troubleshooting.md#release-errors). If a project moved, compare the registration with its current root before [updating the path](../guides/project-registration.md#move-or-rename-a-project).

The [project tests](../../tests/test_rigsmith.py) cover a missing archive in `test_context_surfaces_unavailable_pinned_release` and changes to a saved profile in `test_pinned_profile_snapshot_survives_profile_edit_and_update`.

[Pin and unpin a project](../guides/pinning.md) · [Verify installation](../guides/verify-installation.md) · [Update and roll back](../guides/update-and-rollback.md) · [Documentation index](../README.md)
