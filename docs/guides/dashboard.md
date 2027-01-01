# Web dashboard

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

## Move a pin to the active release

After an [update](update-and-rollback.md), use **Preview install** to change a project's pin. **Preview repair** checks an existing native registration and proposes repairs to its managed copies.

1. Note the full active release ID at the top of the dashboard. Click **Select** beside the registered project and confirm its path and profile.
2. Under **Release**, choose the entry matching the first 12 characters of the active ID. Choosing **Follow active release** switches the project to automatic updates.
3. Click **Preview install**. Compare the full release ID in **Review changes** with the active ID. Review the proposed agent and skill changes.
4. Clear the box beside `.rigsmith/project.json` if it appears so Rigsmith can save the new pin. Keep other boxes checked for files you want to preserve. If a [native role conflict](troubleshooting.md#native-role-conflicts) blocks the change, resolve it and generate a fresh preview.
5. Click **Apply changes**. From the project root, run `rigsmith context` and confirm `Policy: pinned`, the target release ID and the expected profile. Run `rigsmith native status` to check synchronization for the project's registered roles and skills.

See [Pinning and rollback](pinning.md#what-happens-after-an-update) for how moving the pin affects the saved profile.

You can also run it directly from a checkout with `python -m rigsmith serve`, or use `webui\serve.bat` on Windows and `sh webui/serve.sh` on Unix-like systems. The CLI and dashboard share the same management engine and local state.

[Documentation index](../README.md)
