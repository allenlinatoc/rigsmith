# Troubleshooting the launcher and client

If an older launcher repeats `bin/rigsmith.py` until `RecursionError`, check access to the selected release from the same account and sandbox. New launchers report `Cannot load Rigsmith release` with the release ID and cause. Check that you can list the archive and its `rigsmith` directory and read both `__init__.py` and `__main__.py`. Project pins resolve after startup, so the bootstrap archive also needs to be readable. Activation from a corrected checkout generates the launcher and backs up changed launcher files in the target home.

## `rigsmith` is missing from PATH

Restart your terminal or AI application to pick up the user PATH registered during activation. On Windows, an application may inherit an outdated PATH from its parent process. Use the installed launcher directly in PowerShell if necessary.

```powershell
& "$HOME/.rigsmith/bin/rigsmith.cmd" --help
$env:Path += ";$HOME/.rigsmith/bin"
```

On Unix-like systems, run `~/.rigsmith/bin/rigsmith --help`. Rigsmith updates `~/.profile` and standard startup files for Bash, zsh or fish based on `SHELL`. Other shells and custom startup files may require adding `~/.rigsmith/bin` to PATH yourself.

## My assistant cannot find Rigsmith skills

Run `rigsmith context` from the project and verify the selected profile, skill inventory and release directory. Check that the assistant has loaded the relevant global instruction file and can read `.rigsmith/RIGSMITH.md` and run the command. For older router files, reactivate with your selected clients and reinstall the project to refresh them.

For opted-in native copies, inspect `rigsmith native status` and compare the effective release and destination to the client's actual skill root. Preview `rigsmith native refresh` for stale content or `rigsmith native repair --intent INTENT_ID` for a missing owned package. Review and apply the returned revision, then reload skills or start a fresh session. Resolve duplicate names across user and project scope before relying on a pinned version. A locally modified package or foreign file needs review before replacement or removal. Direct contextual skill loading remains available through `rigsmith context` even when a native picker is unavailable.

## An update failed or a release archive is damaged

Run `rigsmith validate` to check the active release. Use `rigsmith rollback RELEASE_HASH` or activate a healthy archive in the dashboard. If the installed launcher cannot start, run `python -m rigsmith serve` from a trusted checkout to access the recovery controls.

[Documentation index](../README.md)
