# Update Rigsmith and roll back a release

Start in a project root. An active release change affects every following project in this Rigsmith home and can update managed client copies. Coordinate with their owners first.

1. **Inspect** the starting state. In each project record the full release ID, profile and policy. Save local changes and back up any managed files you need. Keep the prior archive available.

```powershell
rigsmith projects list
rigsmith status
rigsmith context
rigsmith native status
rigsmith check-update
```

For example, Shop follows active release A. Reports is pinned to A. Use the actual full hash from Shop for A. If the upstream is missing or unexpected, stop and [confirm the source](../README.md#check-for-and-install-updates).

2. **Preview** the update. Rigsmith can fetch and stage a validated candidate B for review while A remains active. Check B's ID, affected registrations, removals and conflicts. If B causes problems after activation, use step 5 to restore A for followers.

```powershell
rigsmith update --preview-native
```

3. **Activate** only the reviewed change. Substitute the native reconciliation revision from that preview. Keep the same upstream and branch options if you supplied them. If the revision expires, preview again.

```powershell
rigsmith update --native-revision REVISION
```

4. **Verify** with `rigsmith context` in each root. Shop should resolve B and Reports should still resolve A with its saved profile. Check `rigsmith native status` for synchronization.

   **Optional project change.** To refresh a project's wrapper, preview `rigsmith plan` there. Save the original and review local differences before applying `rigsmith install --apply`. Verify context again. If you need the earlier wrapper, review [file backups](../README.md#review-file-conflicts) separately.

5. **Roll back** if B causes problems. Save B's ID for reversal. Preview A first using its full ID. Check every affected project and native destination. Stop on conflicts or incompatible archives.

```powershell
rigsmith rollback RELEASE_HASH --preview-native
```

**Apply** using the revision from this rollback preview.

```powershell
rigsmith rollback RELEASE_HASH --native-revision REVISION
rigsmith native status
```

Repeat the context check in both roots. Shop should return to A and Reports should retain its pin. Rollback changes the active release and reconciles registered copies. Project edits, refreshed wrappers and saved pins need separate review. To return to B, repeat the reviewed rollback sequence with B's ID.

## Change one project's policy

1. **Inspect** the target archive in the dashboard and save the current policy, ID and profile. For a following project preview `rigsmith plan --pin RELEASE_HASH` using the full target ID.
2. **Change** with `rigsmith pin RELEASE_HASH` after review. Check for `Policy: pinned` in context. Pinning another release can replace the saved profile. To resume following, review the active profile and managed changes before running `rigsmith unpin`. Expect `Policy: follow`. Stop if a role transition needs further review.

[Pinning details](../README.md#pinning-and-rollback) · [Guide index](README.md) · [Troubleshooting](troubleshooting.md)
