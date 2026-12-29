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

You can also run it directly from a checkout with `python -m rigsmith serve`, or use `webui\serve.bat` on Windows and `sh webui/serve.sh` on Unix-like systems. The CLI and dashboard share the same management engine and local state.

[Documentation index](../README.md)
