# Pinning and rollback

Pin a registered project when it needs to keep using the same guidance while other projects receive updates. Open a terminal in its root. You need the target archive in the same Rigsmith home and a compatible profile.

## Pin a release

To move an existing pin to the latest active release, follow the [dashboard steps](dashboard.md#move-a-pin-to-the-active-release). Use the dashboard or CLI to save the pin. Editing `.rigsmith/project.json` directly can cause a [native role conflict](troubleshooting.md#native-role-conflicts) because Rigsmith checks the file against its installation record.

To pin a specific archive from the command line, follow these steps.

1. Run `rigsmith context` and record the current policy, full release ID and profile. To keep the current release, copy its entire hash. For a different archive, copy its full hash from the [dashboard](dashboard.md).
2. Replace `RELEASE_HASH` with that hash. Run `rigsmith plan --pin RELEASE_HASH` and review the proposed changes, including managed agents and skills. Stop on unresolved conflicts.
3. Apply the selection and verify it.

```sh
rigsmith pin RELEASE_HASH
rigsmith context
```

Expect `Policy: pinned`, the target ID and the original profile name. If Rigsmith requests a role transition, review the actions before repeating `rigsmith pin RELEASE_HASH --native-revision REVISION` with the exact revision it printed. If the plan changed, preview again.

## What happens after an update

A pin stores both the release hash and a snapshot of the profile. Later edits or deletion of the original profile leave that snapshot usable. Reinstalling the same pin preserves the snapshot, while explicitly pinning another release takes that release's applicable profile, including any custom profile with the selected ID.

For example, if Shop follows release A and Reports pins A, activating B moves Shop to B. Run `rigsmith context` in Reports to confirm it still uses A. If A is missing, [check the archive](troubleshooting.md#release-errors).

If B adds bundled skill approvals, `rigsmith skills trust --help` can work in both projects while Reports still uses A's review instructions. [Check the status in each project](troubleshooting.md#bundled-skill-approvals). If pinning or unpinning changes the release ID, [review the project's approvals](update-and-rollback.md#bundled-skills-after-a-release-change).

## Resume following

1. Verify that the active release offers the profile and components the project needs. Save the pinned ID before switching.
2. Run `rigsmith unpin`. If a role review is required, inspect the actions and repeat with `--native-revision REVISION` using the reviewed revision.
3. Run `rigsmith context`. Expect `Policy: follow` and the active release ID. Check the selected skills and roles again. A new pin can capture a changed profile, so save any custom profile settings you may need before unpinning.

[How Rigsmith resolves a pin](../technical/release-resolution.md) · [Roll back the active release for all followers](update-and-rollback.md)

[Documentation index](../README.md)
