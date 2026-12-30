"""Rigsmith command-line entry point."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from rigsmith.core import Manager, RigsmithError, ROUTERS, SOURCE_ROOT, atomic_write, check_path, exclusive_write, find_project, json_bytes, read_json, requires_review

_PROJECT_REMOVAL_CLI_VERSION = 4


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="rigsmith")
    cli.add_argument("--home", type=Path, help="use an alternate home directory")
    commands = cli.add_subparsers(dest="command", required=True)
    activate = commands.add_parser("activate")
    activate.add_argument("--client", choices=sorted(ROUTERS), action="append", default=[])
    activate.add_argument("--upstream")
    activate.add_argument("--overwrite-all", action="store_true")
    activate.add_argument("--preserve-conflicts", action="store_true")
    activate.add_argument("--source", type=Path, default=SOURCE_ROOT)
    for name in ("install", "plan", "uninstall"):
        sub = commands.add_parser(name)
        sub.add_argument("--project", type=Path)
        if name == "install":
            sub.add_argument("--native-revision", help="reviewed project role transition")
        if name == "uninstall":
            sub.add_argument("--removal-revision", help="reviewed uninstall revision for project-owned agents")
        if name != "uninstall":
            sub.add_argument("--profile", help="profile to use (defaults to the project's current profile)")
            sub.add_argument("--pin", metavar="RELEASE_HASH")
            sub.add_argument("--client", choices=sorted(ROUTERS), action="append", default=[])
            sub.add_argument("--no-agents", action="store_true", help="do not publish selected Codex agents")
            sub.add_argument("--no-skills", action="store_true", help="do not publish selected Codex skills")
            sub.add_argument("--router-only", action="store_true", help="install only project guidance")
            sub.add_argument("--enroll", action="store_true", help="review publication for a legacy project with an unchanged router")
            if name == "install":
                sub.add_argument("--discovery-revision", help="reviewed first-install discovery revision")
        if name != "plan":
            sub.add_argument("--apply", action="store_true")
            sub.add_argument("--overwrite-all", action="store_true")
            sub.add_argument("--preserve-conflicts", action="store_true")
    skills = commands.add_parser("skills", help="manage project approvals for routine bundled use")
    actions = skills.add_subparsers(dest="action", required=True)
    for action in ("trust", "untrust"):
        sub = actions.add_parser(action)
        sub.add_argument("skill", help="exact bundled skill ID")
        sub.add_argument("--project", type=Path)
        sub.add_argument("--release", help="confirm the full reviewed release ID without a prompt")
    for name in ("status", "context", "unpin"):
        sub = commands.add_parser(name)
        sub.add_argument("--project", type=Path)
        if name == "context":
            sub.add_argument("--workflow", help="show a selected workflow and its approval stages")
        if name == "unpin":
            sub.add_argument("--native-revision", help="reviewed following role transition")
            sub.add_argument("--overwrite-all", action="store_true")
            sub.add_argument("--preserve-conflicts", action="store_true")
    pin = commands.add_parser("pin")
    pin.add_argument("--native-revision", help="reviewed pinned role transition")
    pin.add_argument("release")
    pin.add_argument("--project", type=Path)
    pin.add_argument("--overwrite-all", action="store_true")
    pin.add_argument("--preserve-conflicts", action="store_true")
    projects = commands.add_parser("projects")
    projects.add_argument("action", nargs="?", choices=["list", "forget", "relocate", "reconcile", "auto-relocate"], default="list")
    projects.add_argument("--project", type=Path, help="project to forget or candidate to discover")
    projects.add_argument("--from", dest="source", type=Path, help="registered original project path")
    projects.add_argument("--to", dest="destination", type=Path, help="new project path")
    projects.add_argument("--search-root", type=Path, action="append", default=[], help="scan immediate children of this directory")
    projects.add_argument("--apply", action="store_true", help="apply the reviewed mapping or verified matches")
    projects.add_argument("--revision", help="require the revision from a previous relocation preview")
    preference = projects.add_mutually_exclusive_group()
    preference.add_argument("--enable", action="store_true")
    preference.add_argument("--disable", action="store_true")
    projects.add_argument("--retarget-backup", action="append", default=[], metavar="ID")
    projects.add_argument("--retain-backup", action="append", default=[], metavar="ID")
    projects.add_argument("--review-pending", action="store_true", help="confirm the listed safe interrupted operations")
    profiles = commands.add_parser("profiles")
    profile_commands = profiles.add_subparsers(dest="profile_command")
    profile_commands.add_parser("list")
    show_profile = profile_commands.add_parser("show")
    show_profile.add_argument("name")
    save_profile = profile_commands.add_parser("save")
    save_profile.add_argument("file", type=Path)
    save_profile.add_argument("--native-revision", help="reviewed role changes for following projects")
    delete_profile = profile_commands.add_parser("delete")
    delete_profile.add_argument("name")
    commands.add_parser("validate")
    instructions = commands.add_parser("instructions")
    instructions.add_argument("--profile", default="default")
    instructions.add_argument("--release")
    commands.add_parser("backups")
    commands.add_parser("recover")
    first_install = commands.add_parser("first-install", help="inspect or resume a pending first installation")
    first_commands = first_install.add_subparsers(dest="first_install_action", required=True)
    first_commands.add_parser("status")
    for action in ("resume", "cancel"):
        sub = first_commands.add_parser(action)
        sub.add_argument("operation_id")
    project_removal = commands.add_parser("project-removal", help="inspect or resume a pending project removal")
    removal_commands = project_removal.add_subparsers(dest="project_removal_action", required=True)
    removal_commands.add_parser("status")
    for action in ("resume", "cancel"):
        sub = removal_commands.add_parser(action)
        sub.add_argument("operation_id")
    native = commands.add_parser("native", help="review and manage native skill copies")
    native_commands = native.add_subparsers(dest="native_action", required=True)
    native_commands.add_parser("status")
    for action in ("publish", "remove", "refresh", "repair", "migrate"):
        sub = native_commands.add_parser(action)
        if action in {"publish", "remove", "migrate"}:
            sub.add_argument("--client", choices=["codex"], default="codex")
            sub.add_argument("--scope", choices=["user", "project"], default="user")
            sub.add_argument("--project", type=Path)
            sub.add_argument("--strategy", choices=["copy"], default="copy")
        if action in {"publish", "migrate"}:
            sub.add_argument("--skill", dest="skills", action="append", help="publish a user-scope subset")
        if action in {"refresh", "repair"}:
            sub.add_argument("--intent", dest="intent_id", required=action == "repair")
        sub.add_argument("--apply", action="store_true")
        sub.add_argument("--revision", help="revision from the reviewed native preview")
    migrate = commands.add_parser("migrate-legacy")
    migrate.add_argument("--apply", action="store_true")
    migrate.add_argument("--overwrite-all", action="store_true")
    migrate.add_argument("--preserve-conflicts", action="store_true")
    restore = commands.add_parser("restore")
    restore.add_argument("backup_id")
    restore.add_argument("--confirm-historical", action="store_true", help="confirm restoration to the listed historical destination")
    restore_review = restore.add_mutually_exclusive_group()
    restore_review.add_argument("--preview-native", action="store_true", help="preview active pointer backup reconciliation")
    restore_review.add_argument("--native-revision", help="apply the reviewed active pointer backup revision")
    update = commands.add_parser("update")
    update.add_argument("--upstream")
    update.add_argument("--branch")
    check_update = commands.add_parser("check-update")
    check_update.add_argument("--upstream")
    check_update.add_argument("--branch")
    rollback = commands.add_parser("rollback")
    rollback.add_argument("release")
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--no-browser", action="store_true", help="start the server without opening a browser")
    deactivate = commands.add_parser("deactivate")
    for sub in (activate, update, rollback, deactivate):
        review = sub.add_mutually_exclusive_group()
        review.add_argument("--preview-native", action="store_true", help="preview native release reconciliation")
        review.add_argument("--native-revision", help="apply the reviewed native reconciliation revision")
        sub.add_argument("--accept-incomplete-native", action="store_true", help="accept reviewed native conflicts")
    return cli


def launcher(manager: Manager) -> None:
    root = manager.root
    script = ("import importlib.util, json, os, re, sqlite3, stat, sys\n"
              "from contextlib import closing\n"
              "from pathlib import Path\n"
              f"root = Path({str(root)!r})\n"
              "active = root / 'active.json'\n"
              "journal = root / 'native-release-operation.json'\n"
              "removal = root / 'native-project-removal.json'\n"
              "database = root / 'state.db'\n"
              "def regular(path):\n"
              "    try:\n"
              "        info = path.lstat()\n"
              "    except FileNotFoundError:\n"
              "        return False\n"
              "    if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:\n"
              "        raise SystemExit('Project removal recovery path is not a safe regular file.')\n"
              "    return True\n"
              "has_removal = regular(removal)\n"
              "has_database = regular(database)\n"
              "if not has_removal and has_database:\n"
              "    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:\n"
              "        table = db.execute(\"SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_project_removal_state'\").fetchone()\n"
              "        pending_removal = table and db.execute(\"SELECT 1 FROM native_project_removal_state WHERE state<>'cancelled' LIMIT 1\").fetchone()\n"
              "    if pending_removal:\n"
              "        raise SystemExit('Project removal journal is missing. Inspect recovery before continuing.')\n"
              "if has_removal:\n"
              "    pending = json.loads(removal.read_text(encoding='utf-8'))\n"
              "    release = pending['review']['native']['role_transition']['release']\n"
              "elif 'recover' in sys.argv[1:] and journal.is_file():\n"
              "    pending = json.loads(journal.read_text(encoding='utf-8'))\n"
              "    release = pending['preview']['release']\n"
              "elif active.is_file():\n"
              "    release = json.loads(active.read_text(encoding='utf-8'))['release']\n"
              "else:\n"
              "    raise SystemExit('Rigsmith is not activated. Use an archived release or checkout to activate.')\n"
              "if not isinstance(release, str) or not re.fullmatch(r'[0-9a-f]{64}', release):\n"
              "    raise SystemExit('Invalid Rigsmith release identifier.')\n"
              "release_root = root / 'releases' / release\n"
              "package = release_root / 'rigsmith'\n"
              "def bootstrap():\n"
              "    for directory in (root / 'releases', release_root, package):\n"
              "        info = directory.lstat()\n"
              "        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:\n"
              "            raise ValueError(f'invalid directory {directory}')\n"
              "        if directory != root / 'releases':\n"
              "            with os.scandir(directory) as entries:\n"
              "                next(entries, None)\n"
              "    for entry in (package / '__init__.py', package / '__main__.py'):\n"
              "        info = entry.lstat()\n"
              "        if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:\n"
              "            raise ValueError(f'invalid package file {entry}')\n"
              "    spec = importlib.util.spec_from_file_location('rigsmith', package / '__init__.py',\n"
              "                                                 submodule_search_locations=[str(package)])\n"
              "    if spec is None or spec.origin != str(package / '__init__.py'):\n"
              "        raise ValueError('invalid package origin')\n"
              "    main = importlib.util.spec_from_file_location('rigsmith.__main__', package / '__main__.py')\n"
              "    if main is None or main.origin != str(package / '__main__.py'):\n"
              "        raise ValueError('invalid entry point origin')\n"
              "    return spec, main, spec.loader.get_code(spec.name), main.loader.get_code(main.name)\n"
              "try:\n"
              "    spec, main, package_code, main_code = bootstrap()\n"
              "except (OSError, ValueError, ImportError, SyntaxError) as error:\n"
              "    cause = f'missing {error.filename}' if isinstance(error, FileNotFoundError) else str(error)\n"
              "    raise SystemExit(f'Cannot load Rigsmith release {release}: {cause}. Check archive readability from this environment.')\n"
              "if journal.is_file() and not (package / 'native_lifecycle.py').is_file():\n"
              "    raise SystemExit('Pending native release transition. Run recover from a native-capable Rigsmith checkout.')\n"
              "if has_removal:\n"
              "    required = {'rigsmith/project_removal.py': b'_PROJECT_REMOVAL_PARENT_VERSION = 11',\n"
              "                'rigsmith/native_lifecycle.py': b'_PROJECT_REMOVAL_FILE_HANDOFF_VERSION = 2',\n"
              "                'rigsmith/native_skills.py': b'_PROJECT_REMOVAL_SKILL_GUARD_VERSION = 4',\n"
              "                'rigsmith/core.py': b'_PROJECT_REMOVAL_GUARD_VERSION = 1',\n"
              "                'rigsmith/cli.py': b'_PROJECT_REMOVAL_CLI_VERSION = 4'}\n"
              "    if any(not (release_root / name).is_file() or marker not in (release_root / name).read_bytes().splitlines()\n"
              "           for name, marker in required.items()):\n"
              "        raise SystemExit('Pending project removal requires a compatible release. Inspect recovery.')\n"
              "if not any(arg == '--home' or arg.startswith('--home=') for arg in sys.argv[1:]):\n"
              "    sys.argv[1:1] = ['--home', str(root.parent)]\n"
              "sys.path.insert(0, str(release_root))\n"
              "module = importlib.util.module_from_spec(spec)\n"
              "sys.modules['rigsmith'] = module\n"
              "exec(package_code, vars(module))\n"
              "entry = importlib.util.module_from_spec(main)\n"
              "entry.__name__ = '__main__'\n"
              "sys.modules['__main__'] = entry\n"
              "sys.argv[0] = main.origin\n"
              "exec(main_code, vars(entry))\n")
    def write_launcher(path, data):
        if path.exists():
            if path.read_bytes() == data:
                return
            manager.backup(path)
        atomic_write(path, data)

    write_launcher(root / "bin" / "rigsmith.py", script.encode("utf-8"))
    if os.name == "nt":
        content = f'@"{sys.executable}" "%~dp0rigsmith.py" %*\r\n'
        write_launcher(root / "bin" / "rigsmith.cmd", content.encode("utf-8"))
    else:
        import shlex
        content = f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(root / 'bin' / 'rigsmith.py'))} \"$@\"\n"
        path = root / "bin" / "rigsmith"
        write_launcher(path, content.encode("utf-8"))
        path.chmod(0o755)


def notify_windows_environment() -> None:
    """Ask running Windows shells to reload the user environment."""
    import ctypes
    try:
        result = ctypes.c_size_t()
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(result))
    except (AttributeError, OSError):
        pass


def unix_path_lines(bin_path: str) -> tuple[str, str, str]:
    import shlex
    quoted = shlex.quote(bin_path)
    legacy = f'export PATH={quoted}:"$PATH" # Rigsmith'
    guarded = f'case ":$PATH:" in *:{quoted}:*) ;; *) export PATH={quoted}:"$PATH" ;; esac # Rigsmith'
    fish_quoted = "'" + bin_path.replace("\\", "\\\\").replace("'", "\\'") + "'"
    fish = f"contains -- {fish_quoted} $PATH; or set -gx PATH {fish_quoted} $PATH # Rigsmith"
    return legacy, guarded, fish


def unix_path_record(manager: Manager) -> dict[str, str]:
    legacy, guarded, fish = unix_path_lines(str(manager.root / "bin"))
    allowed = {".profile": legacy, ".bashrc": guarded, ".bash_profile": guarded,
               ".bash_login": guarded, ".zprofile": guarded, ".zshrc": guarded,
               ".config/fish/config.fish": fish}
    record = read_json(manager.root / "unix-path-registration.json", {})
    if not isinstance(record, dict) or any(name not in allowed or allowed[name] != line for name, line in record.items()):
        raise RigsmithError("Invalid shell PATH registration record")
    return record


def save_unix_path_record(manager: Manager, record: dict[str, str]) -> None:
    path = manager.root / "unix-path-registration.json"
    if record:
        atomic_write(path, json_bytes(record))
    else:
        path.unlink(missing_ok=True)


def register_unix_path(manager: Manager, shell: str) -> None:
    legacy, guarded, fish = unix_path_lines(str(manager.root / "bin"))
    record = unix_path_record(manager)
    targets = [(manager.home / ".profile", legacy)]
    name = Path(shell).name
    if name == "zsh":
        targets += [(manager.home / ".zprofile", guarded), (manager.home / ".zshrc", guarded)]
    elif name == "bash":
        targets.append((manager.home / ".bashrc", guarded))
        for filename in (".bash_profile", ".bash_login"):
            candidate = manager.home / filename
            if candidate.exists():
                targets.append((candidate, guarded))
                break
    elif name == "fish":
        targets.append((manager.home / ".config" / "fish" / "config.fish", fish))
    for path, line in targets:
        check_path(manager.home, path)
        existed = path.exists()
        old_data = path.read_bytes() if existed else b""
        old = old_data.decode("utf-8")
        if line not in old.splitlines():
            updated = old_data + (b"\n" if old_data and not old_data.endswith(b"\n") else b"") + (line + "\n").encode("utf-8")
            if existed:
                manager.backup(path)
                check_path(manager.home, path)
                if path.read_bytes() != old_data:
                    raise RigsmithError(f"Shell startup file changed during backup: {path}")
                atomic_write(path, updated)
            else:
                exclusive_write(path, updated)
            record[path.relative_to(manager.home).as_posix()] = line
            try:
                save_unix_path_record(manager, record)
            except OSError as exc:
                try:
                    check_path(manager.home, path)
                    if path.read_bytes() != updated:
                        raise RigsmithError("Shell startup file changed after the PATH entry was added")
                    if existed:
                        atomic_write(path, old_data)
                    else:
                        path.unlink()
                except (OSError, RigsmithError) as rollback_exc:
                    raise RigsmithError(f"Could not record or restore the shell PATH entry; review {path} manually") from rollback_exc
                raise RigsmithError(f"Could not record the shell PATH entry; {path} was restored") from exc


def unregister_unix_path(manager: Manager) -> None:
    record = unix_path_record(manager)
    for name, line in list(record.items()):
        path = manager.home / name
        if path.exists() or path.is_symlink():
            check_path(manager.home, path)
            original_data = path.read_bytes()
            original = original_data.decode("utf-8")
            parts = original.splitlines(keepends=True)
            for index in range(len(parts) - 1, -1, -1):
                if parts[index].rstrip("\r\n") == line:
                    del parts[index]
                    updated = "".join(parts)
                    manager.backup(path)
                    check_path(manager.home, path)
                    if path.read_bytes() != original_data:
                        raise RigsmithError(f"Shell startup file changed during backup: {path}")
                    atomic_write(path, updated.encode("utf-8"))
                    break
        del record[name]
        save_unix_path_record(manager, record)


def register_path(manager: Manager) -> str:
    bin_path = str(manager.root / "bin")
    if os.name == "nt":
        if manager.home != Path.home().resolve():
            return f"Add {bin_path} to PATH for this alternate home."
        import winreg
        record_path = manager.root / "path-registration.json"
        record = read_json(record_path, {})
        if not isinstance(record, dict):
            raise RigsmithError("Invalid PATH registration record")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            try:
                current, kind = winreg.QueryValueEx(key, "Path")
                had_path = True
            except FileNotFoundError:
                current, kind = "", winreg.REG_EXPAND_SZ
                had_path = False
            entries = current.split(";") if current else []
            present = any(os.path.normcase(os.path.normpath(entry)) == os.path.normcase(os.path.normpath(bin_path)) for entry in entries)
            if not present:
                winreg.SetValueEx(key, "Path", 0, kind, ";".join([*entries, bin_path]))
                try:
                    atomic_write(record_path, json_bytes({"path": bin_path, "owned": True}))
                except OSError as exc:
                    try:
                        if had_path:
                            winreg.SetValueEx(key, "Path", 0, kind, current)
                        else:
                            winreg.DeleteValue(key, "Path")
                    except OSError as rollback_exc:
                        raise RigsmithError("Could not save PATH ownership or restore the previous PATH; review the user PATH manually") from rollback_exc
                    raise RigsmithError("Could not save PATH ownership; the previous PATH was restored") from exc
                notify_windows_environment()
            elif record.get("path") != bin_path:
                atomic_write(record_path, json_bytes({"path": bin_path, "owned": False}))
        return ("Rigsmith is on the user PATH. Existing terminals and AI clients may still have an older PATH. "
                "Restart the parent terminal or AI application; a sign-out may be required.\n"
                'For immediate use in the current PowerShell session, run: $env:Path += ";$HOME/.rigsmith/bin"')
    register_unix_path(manager, os.environ.get("SHELL", ""))
    return "Added Rigsmith to shell startup files. Open a new terminal to use it."


def unregister_path(manager: Manager) -> None:
    bin_path = str(manager.root / "bin")
    if os.name == "nt":
        if manager.home != Path.home().resolve():
            return
        import winreg
        record_path = manager.root / "path-registration.json"
        record = read_json(record_path, {})
        if not isinstance(record, dict) or record.get("path") != bin_path or record.get("owned") is not True:
            return
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
                current, kind = winreg.QueryValueEx(key, "Path")
                entries = current.split(";")
                for index in range(len(entries) - 1, -1, -1):
                    if os.path.normcase(os.path.normpath(entries[index])) == os.path.normcase(os.path.normpath(bin_path)):
                        del entries[index]
                        winreg.SetValueEx(key, "Path", 0, kind, ";".join(entries))
                        notify_windows_environment()
                        break
        except FileNotFoundError:
            pass
        record_path.unlink(missing_ok=True)
    else:
        unregister_unix_path(manager)


def _review_role_selection(transition: dict | None, revision: str | None) -> None:
    if transition and transition.get("role_entries") and revision != transition["revision"]:
        print(json.dumps({"roles": transition["role_entries"]}, indent=2, ensure_ascii=False))
        raise RigsmithError(f"Review the role actions and repeat with --native-revision {transition['revision']}")


def choose_conflicts(plan: list[dict], args, *, path_prefix: str = "") -> set[str]:
    conflicts = [action for action in plan if requires_review(action["status"])]
    for action in plan:
        print(f"{action['status']:16} {path_prefix}{action['path']}")
    if not conflicts:
        return set()
    if args.overwrite_all and args.preserve_conflicts:
        raise RigsmithError("Choose one conflict policy")
    if args.overwrite_all:
        return set()
    if args.preserve_conflicts:
        return {action["path"] for action in conflicts}
    if not sys.stdin.isatty():
        raise RigsmithError("Files requiring review need --overwrite-all or --preserve-conflicts in non-interactive mode")
    print("\nFiles requiring review:")
    for number, action in enumerate(conflicts, 1):
        print(f"{number}. {path_prefix}{action['path']}")
    while True:
        try:
            answer = input("A to overwrite/remove all, numbers to preserve, N to preserve all, Q to cancel: ").strip().lower()
        except EOFError as exc:
            raise RigsmithError("Files requiring review need --overwrite-all or --preserve-conflicts in non-interactive mode") from exc
        if answer == "a":
            return set()
        if answer == "n":
            return {action["path"] for action in conflicts}
        if answer == "q":
            raise RigsmithError("Operation cancelled")
        try:
            numbers = {int(part.strip()) for part in answer.split(",")}
            if numbers and all(1 <= number <= len(conflicts) for number in numbers):
                return {conflicts[number - 1]["path"] for number in numbers}
        except ValueError:
            pass
        print("Enter A, N, Q, or valid comma-separated numbers.")


def choose_clients() -> list[str]:
    clients = sorted(ROUTERS)
    print("Select AI clients to integrate:")
    for number, client in enumerate(clients, 1):
        print(f"{number}. {client}")
    while True:
        try:
            answer = input("Enter numbers separated by commas, A for all, or N for none: ").strip().lower()
        except EOFError as exc:
            raise RigsmithError("Client selection cancelled because input ended") from exc
        if answer == "a":
            return clients
        if answer in {"", "n"}:
            return []
        try:
            numbers = {int(part.strip()) for part in answer.split(",")}
            if numbers and all(1 <= number <= len(clients) for number in numbers):
                return [clients[number - 1] for number in sorted(numbers)]
        except ValueError:
            pass
        print("Enter A, N, or valid comma-separated numbers.")


def relocation_diagnostic(manager: Manager, project: Path, *, allow_auto: bool, lock_held: bool) -> list[str]:
    try:
        project = find_project(manager._checked_project_path(project))
    except (RigsmithError, OSError) as exc:
        if lock_held:
            raise
        print(f"Project path needs review before relocation: {exc}", file=sys.stderr)
        return []
    try:
        hints = manager.relocation_hints(project)
    except (RigsmithError, OSError, sqlite3.Error) as exc:
        if lock_held:
            raise
        print(f"Relocation diagnostics are unavailable: {exc}", file=sys.stderr)
        return []
    if not hints:
        if (project / ".rigsmith" / "project.json").is_file():
            registrations = manager.projects()
            key = os.path.normcase(os.path.normpath(str(project)))
            if (not any(os.path.normcase(os.path.normpath(item["path"])) == key for item in registrations)
                    and any(not item["exists"] for item in registrations)):
                print("This project is unregistered and some registrations are missing or unavailable. "
                      "If it was moved, review an explicit mapping with rigsmith projects relocate --from OLD --to NEW.",
                      file=sys.stderr)
        return []
    if allow_auto and manager.auto_relocate_enabled():
        def reconcile():
            return manager.reconcile_relocations(candidate=project, apply=True, require_enabled=True,
                                                  backfill=False, candidate_only=True)
        try:
            if lock_held:
                result = reconcile()
            else:
                with manager.lock():
                    result = reconcile()
            for item in result["results"]:
                if item["status"] == "relocated":
                    print(f"Relocated {item['old']} -> {item['new']} ({item['receipts']} receipts, {item['backups']} backups).", file=sys.stderr)
                elif item["status"] in {"review", "error"}:
                    detail = item.get("reason") or "; ".join(item.get("reasons", []))
                    print(f"Automatic relocation needs review: {detail or 'match was not verified'}", file=sys.stderr)
            if result["incomplete"]:
                print("Automatic relocation skipped because discovery was incomplete.", file=sys.stderr)
            for warning in result["warnings"][:3]:
                print(f"Relocation discovery: {warning}", file=sys.stderr)
        except (RigsmithError, OSError, sqlite3.Error) as exc:
            print(f"Automatic relocation needs review: {exc}", file=sys.stderr)
        hints = manager.relocation_hints(project)
    if hints:
        print(f"Possible relocated project from {hints[0]}; review with rigsmith projects relocate --from \"{hints[0]}\" --to \"{project}\".", file=sys.stderr)
    return hints


def check_project_options(args) -> None:
    provided = {"project": args.project is not None, "source": args.source is not None,
                "destination": args.destination is not None, "search_root": bool(args.search_root),
                "apply": args.apply, "revision": args.revision is not None, "enable": args.enable, "disable": args.disable,
                "retarget_backup": bool(args.retarget_backup), "retain_backup": bool(args.retain_backup),
                "review_pending": args.review_pending}
    allowed = {"list": set(), "forget": {"project"},
               "relocate": {"source", "destination", "apply", "revision", "retarget_backup", "retain_backup", "review_pending"},
               "reconcile": {"project", "search_root", "apply"}, "auto-relocate": {"enable", "disable"}}[args.action]
    invalid = [name.replace("_", "-") for name, present in provided.items() if present and name not in allowed]
    if invalid:
        raise RigsmithError(f"Options not valid for projects {args.action}: {', '.join(invalid)}")
    if args.action == "relocate" and (args.source is None or args.destination is None):
        raise RigsmithError("Provide both --from and --to")
    if args.action == "relocate" and not args.apply and (args.revision or args.retarget_backup or args.retain_backup or args.review_pending):
        raise RigsmithError("Revision, backup and recovery decisions require --apply")
    if args.revision is not None and (len(args.revision) != 64 or any(character not in "0123456789abcdef" for character in args.revision)):
        raise RigsmithError("Revision must be a SHA-256 value from a relocation preview")
    if set(args.retarget_backup) & set(args.retain_backup):
        raise RigsmithError("A backup cannot be both retargeted and retained")


def run(args) -> int:
    manager = Manager(args.home)
    def reviewed_release(plan):
        if args.preview_native:
            print(json.dumps(plan, indent=2, ensure_ascii=False))
            return None
        if args.native_revision != plan["revision"]:
            raise RigsmithError("Native release state changed since preview; review a new plan")
        return plan

    native_review = getattr(args, "preview_native", False) or getattr(args, "native_revision", None) is not None
    if getattr(args, "accept_incomplete_native", False) and not getattr(args, "native_revision", None):
        raise RigsmithError("Accepting incomplete native synchronization requires --native-revision")
    if hasattr(args, "project") and args.project is None and args.command not in {"projects", "native"}:
        args.project = find_project(Path.cwd())
    if args.command == "projects":
        check_project_options(args)
    if args.command in {"context", "status", "plan", "install", "uninstall", "pin", "unpin"}:
        mutating = args.command in {"pin", "unpin"} or (args.command in {"install", "uninstall"} and args.apply)
        relocation_diagnostic(manager, args.project, allow_auto=args.command == "context" or mutating,
                              lock_held=mutating)
    if args.command == "activate":
        from rigsmith.project_removal import pending_project_removal

        if pending_project_removal(manager):
            raise RigsmithError("A project removal requires recovery before activation")
        if not args.client and sys.stdin.isatty() and not args.preview_native:
            args.client = choose_clients()
        args.client = list(dict.fromkeys(args.client))
        reviewed = {target: manager.router_state(target) for target in args.client}
        client_plan = [{"path": state["path"], "status": "CONFLICT"} for state in reviewed.values()
                       if state["hash"] is not None]
        preserved = set() if args.preview_native else choose_conflicts(client_plan, args)
        for target, state in reviewed.items():
            if state["path"] not in preserved and manager.router_state(target) != state:
                raise RigsmithError("Client instructions changed since the preview. Review them again.")
        commit = None
        if (args.source / ".git").exists():
            result = subprocess.run(["git", "-C", str(args.source), "rev-parse", "HEAD"], capture_output=True, text=True)
            if result.returncode == 0:
                commit = result.stdout.strip()
            if not args.upstream:
                result = subprocess.run(["git", "-C", str(args.source), "remote", "get-url", "origin"], capture_output=True, text=True)
                if result.returncode == 0:
                    args.upstream = result.stdout.strip()
        manifest = manager.stage_release(args.source.resolve(), commit)
        native_preview = reviewed_release(manager.plan_release_activation(manifest["version_hash"], args.upstream, commit,
                                                                           check_following_components=True)) if native_review else None
        if args.preview_native:
            return 0
        activation = manager.activate_release(manifest["version_hash"], args.upstream, commit,
                                              check_following_components=True, native_preview=native_preview,
                                              accept_incomplete=args.accept_incomplete_native)
        launcher(manager)
        path_message = register_path(manager)
        for client in args.client:
            if reviewed[client]["path"] not in preserved:
                manager.install_router(client, reviewed[client])
        print(f"Activated Rigsmith {manifest['version']} ({manifest['version_hash']}).")
        if "native_sync" in activation:
            print(json.dumps(activation["native_sync"], indent=2))
        if not args.client:
            print("No AI client router selected. Use activate --client CLIENT to add one.")
        print(path_message)
    elif args.command in {"plan", "install", "uninstall"}:
        wanted = None
        identity = None
        print(f"Project: {args.project.expanduser().resolve()}")
        if args.command != "uninstall":
            project_path = str(args.project.expanduser().resolve())
            key = os.path.normcase(os.path.normpath(project_path))
            existing = next((project for project in manager.project_views()
                             if os.path.normcase(os.path.normpath(project["path"])) == key), None)
            if existing and existing.get("settings_error"):
                print(f"Current project settings unavailable; using the last registration: {existing['settings_error']}")
            profile = args.profile or (existing["profile"] if existing else "default")
            release = args.pin or (existing["release"] if existing and existing["policy"] == "pinned" else None)
            policy = "pinned" if release else "follow"
            wanted, identity = manager.installation_inputs(args.project, profile, policy, release)
            print(f"Release: {identity['version']} ({identity['release']})\nProfile: {profile}")
            discovery_requested = bool(args.client or args.no_agents or args.no_skills or args.router_only or args.enroll)
            if getattr(args, "discovery_revision", None) and not discovery_requested:
                raise RigsmithError("A discovery revision requires an explicit client or router-only selection")
            if discovery_requested:
                from rigsmith.project_discovery import (apply_reviewed_first_install, preview_fresh_project,
                                                        preview_legacy_enrollment)

                review = preview_legacy_enrollment if args.enroll else preview_fresh_project
                preview = review(manager, args.project, profile, clients=list(dict.fromkeys(args.client)),
                                 policy=policy, release_id=release, agents=False if args.no_agents else None,
                                 skills=False if args.no_skills else None, router_only=args.router_only)
                print(json.dumps({"first_install": preview}, indent=2, ensure_ascii=False))
                if args.command == "plan" or not args.apply:
                    if getattr(args, "discovery_revision", None):
                        raise RigsmithError("A discovery revision requires --apply")
                    print("Dry run. Review the discovery revision before applying.")
                    return 0
                if args.discovery_revision != preview["revision"]:
                    raise RigsmithError("Apply requires the current reviewed first-install discovery revision")
                result = apply_reviewed_first_install(manager, preview)
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return 0 if result["complete"] else 2
        plan = manager.plan_project(args.project, wanted)
        from rigsmith.project_removal import review_project_changes, start_reviewed_uninstall

        native_changes, removal = review_project_changes(manager, args.project, wanted, plan)
        if getattr(args, "removal_revision", None) and not removal:
            raise RigsmithError("Project removal changed since preview; review a new plan")
        if native_changes:
            print(json.dumps({"native": native_changes}, indent=2, ensure_ascii=False))
        if args.command == "plan" or not args.apply:
            for action in plan:
                print(f"{action['status']:16} .rigsmith/{action['path']}")
            if removal:
                print(f"Prepare with --apply --removal-revision {removal['revision']}, then resume the reviewed stages.")
            else:
                print("Dry run. Use --apply to make changes.")
        else:
            if removal and args.removal_revision != removal["revision"]:
                raise RigsmithError("Uninstall requires the current reviewed --removal-revision")
            preserve = choose_conflicts(plan, args, path_prefix=".rigsmith/")
            if removal:
                result = start_reviewed_uninstall(manager, removal, preserve)
                print(json.dumps(result, indent=2, ensure_ascii=False))
                return 2
            if identity is not None:
                current_wanted, current_identity = manager.installation_inputs(args.project, profile, policy, release)
                if current_wanted != wanted or current_identity != identity:
                    raise RigsmithError("Release or profile changed since the preview. Generate a new plan.")
            revision = getattr(args, "native_revision", None)
            _review_role_selection((native_changes or {}).get("transition"), revision)
            result = manager.apply_project(args.project, wanted, plan, preserve, native_revision=revision)
            print("Applied. Preserved files:", ", ".join(f".rigsmith/{name}" for name in sorted(preserve)) or "none")
            if not result["complete"]:
                print("Operation is incomplete because managed files were preserved.")
                return 2
    elif args.command == "profiles":
        if args.profile_command == "save":
            from rigsmith.native_lifecycle import plan_profile_refresh

            profile = json.loads(args.file.read_text(encoding="utf-8"))
            if isinstance(profile, dict) and isinstance(profile.get("id"), str):
                _review_role_selection(plan_profile_refresh(manager, profile=profile), args.native_revision)
            manager.save_profile(profile, native_revision=args.native_revision)
            print("Profile saved.")
        elif args.profile_command == "delete":
            manager.delete_profile(args.name)
            print("Profile deleted.")
        else:
            result = manager.profiles()
            if args.profile_command == "show":
                if args.name not in result:
                    raise RigsmithError(f"Unknown profile: {args.name}")
                result = result[args.name]
            print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "projects" and args.action == "forget":
        if args.project is None:
            raise RigsmithError("Provide the missing path with --project")
        manager.forget_missing_project(args.project)
        print("Missing project forgotten. Existing backups remain available.")
    elif args.command == "projects" and args.action == "relocate":
        try:
            preview = manager.plan_relocation(args.source, args.destination)
        except RigsmithError:
            # A confirmed exact replay is idempotent only when the audit and live
            # identity prove that this particular mapping was already committed.
            if not args.apply:
                raise
            old = manager._relocation_path(args.source)
            new = manager._relocation_path(args.destination)
            with manager.connect() as db:
                source_exists = db.execute("SELECT 1 FROM projects WHERE path=?", (str(old),)).fetchone()
            if source_exists:
                raise
            preview = {"old": str(old), "new": str(new)}
            if args.revision:
                preview["revision"] = args.revision
        if args.apply:
            if args.revision and preview.get("revision") and args.revision != preview["revision"]:
                raise RigsmithError("Relocation state changed since the reviewed revision. Generate a new preview.")
            decisions = {backup_id: "retarget" for backup_id in args.retarget_backup}
            decisions.update({backup_id: "retain" for backup_id in args.retain_backup})
            result = manager.apply_relocation(preview, confirmed=True, backup_decisions=decisions,
                                              review_pending=args.review_pending)
        else:
            result = preview
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "projects" and args.action == "reconcile":
        candidate = find_project(manager._checked_project_path(args.project)) if args.project else find_project(Path.cwd())
        roots = [manager._checked_project_path(root) for root in args.search_root]
        result = manager.reconcile_relocations(candidate=candidate, search_roots=roots, apply=args.apply)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if result["incomplete"] or any(item["status"] == "error" for item in result["results"]):
            return 2
    elif args.command == "projects" and args.action == "auto-relocate":
        if args.enable or args.disable:
            result = manager.set_auto_relocate(args.enable)
        else:
            result = {"enabled": manager.auto_relocate_enabled()}
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command in {"status", "projects", "validate", "backups"}:
        result = {"status": lambda: manager.project_status(find_project(args.project)), "projects": manager.project_views,
                  "validate": lambda: manager.validate_release(manager.active()["release"]),
                  "backups": manager.backups}[args.command]()
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "skills":
        def confirm(action, root, skill, release):
            if not sys.stdin.isatty():
                return False
            print(f"Project: {root}\nRelease: {release}")
            if action == "Trust":
                print("Approve only after reviewing this bundled skill. Routine use will skip repeat review.")
            try:
                return input(f"{action} {skill} for this release? [y/N] ").strip().lower() in {"y", "yes"}
            except EOFError:
                return False

        print(manager.change_skill_trust(args.project, args.skill, approve=args.action == "trust",
                                         expected_release=args.release, confirm=confirm))
    elif args.command == "context":
        project = find_project(args.project)
        if getattr(args, "workflow", None):
            print(json.dumps(manager.workflow_details(project, args.workflow), indent=2, ensure_ascii=False))
        else:
            print(manager.context(project), end="")
    elif args.command == "instructions":
        print(manager.instructions(args.profile, args.release), end="")
    elif args.command == "migrate-legacy":
        legacy = manager.legacy_plan()
        display = [{**item, "path": f"{item['target']}:{item['path']}"} for item in legacy]
        if args.apply:
            preserve = choose_conflicts(display, args)
            manager.apply_legacy(legacy, preserve)
            print("Legacy cleanup completed. Backups are available under ~/.rigsmith/backups.")
        else:
            for item in display:
                print(f"{item['status']:16} {item['path']}")
            print("Dry run. Use --apply to clean up the listed legacy files.")
    elif args.command in {"pin", "unpin"}:
        status = manager.project_status(args.project)
        print(f"Project: {args.project.expanduser().resolve()}")
        release_id = args.release if args.command == "pin" else None
        profile = status["settings"]["profile"]
        policy = "pinned" if release_id else "follow"
        wanted, identity = manager.installation_inputs(args.project, profile, policy, release_id)
        print(f"Release: {identity['version']} ({identity['release']})\nProfile: {profile}")
        plan = manager.plan_project(args.project, wanted)
        from rigsmith.native_lifecycle import plan_project_native_changes

        native_changes = plan_project_native_changes(manager, args.project, wanted)
        if native_changes:
            print(json.dumps({"native": native_changes}, indent=2, ensure_ascii=False))
        preserve = choose_conflicts(plan, args, path_prefix=".rigsmith/")
        current_wanted, current_identity = manager.installation_inputs(args.project, profile, policy, release_id)
        if current_wanted != wanted or current_identity != identity:
            raise RigsmithError("Release or profile changed since the preview. Generate a new plan.")
        _review_role_selection((native_changes or {}).get("transition"), args.native_revision)
        result = manager.apply_project(args.project, wanted, plan, preserve, native_revision=args.native_revision)
        if not result["complete"]:
            print("Operation is incomplete because managed files were preserved.")
            return 2
    elif args.command == "first-install":
        from rigsmith.project_discovery import (cancel_unstarted_fresh_install, inspect_fresh_installs,
                                                resume_first_install)

        if args.first_install_action == "status":
            result = inspect_fresh_installs(manager)
        elif args.first_install_action == "cancel":
            result = cancel_unstarted_fresh_install(manager, args.operation_id)
        else:
            result = resume_first_install(manager, args.operation_id)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "project-removal":
        from rigsmith.project_removal import (cancel_unstarted_project_removal, pending_project_removal,
                                               resume_project_removal)

        if args.project_removal_action == "status":
            result = pending_project_removal(manager)
        elif args.project_removal_action == "cancel":
            result = cancel_unstarted_project_removal(manager, args.operation_id)
        else:
            result = resume_project_removal(manager, args.operation_id)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if isinstance(result, dict) and result.get("complete") is False:
            return 2
    elif args.command == "native":
        from rigsmith.native_lifecycle import apply_native_action, plan_native_action, registration_status

        if args.native_action == "status":
            result = registration_status(manager)
        else:
            selection = {key: getattr(args, key) for key in ("client", "scope", "project", "skills", "strategy", "intent_id")
                         if hasattr(args, key)}
            if selection.get("scope") == "project" and selection.get("project") is None:
                selection["project"] = find_project(Path.cwd())
            preview = plan_native_action(manager, args.native_action, **selection)
            if args.apply:
                if args.revision != preview["revision"]:
                    raise RigsmithError("Apply requires the current reviewed native revision; generate a new preview")
                result = apply_native_action(manager, preview)
            else:
                if args.revision is not None:
                    raise RigsmithError("--revision requires --apply")
                result = preview
        print(json.dumps(result, indent=2, ensure_ascii=False))
    elif args.command == "update":
        native_preview = reviewed_release(manager.plan_update(args.upstream, args.branch)) if native_review else None
        if args.preview_native:
            return 0
        print(json.dumps(manager.update(args.upstream, args.branch, native_preview=native_preview,
                                        accept_incomplete=args.accept_incomplete_native), indent=2))
    elif args.command == "check-update":
        print(json.dumps(manager.check_update(args.upstream, args.branch), indent=2))
    elif args.command == "rollback":
        native_preview = reviewed_release(manager.plan_release_activation(args.release)) if native_review else None
        if args.preview_native:
            return 0
        print(json.dumps(manager.activate_release(args.release, native_preview=native_preview,
                                                   accept_incomplete=args.accept_incomplete_native), indent=2))
    elif args.command == "restore":
        restore_review = reviewed_release(manager.plan_active_pointer_restore(args.backup_id)) if native_review else None
        if args.preview_native:
            return 0
        manager.restore_backup(args.backup_id, confirm_historical=args.confirm_historical, reviewed_restore=restore_review)
    elif args.command == "recover":
        operations = manager.recover()
        print(json.dumps(operations, indent=2))
        if any(operation["state"] == "needs_review" for operation in operations):
            return 2
    elif args.command == "deactivate":
        from rigsmith.native_lifecycle import plan_release_transition

        native_preview = reviewed_release(plan_release_transition(manager, manager.active()["release"], deactivate=True)) if native_review else None
        if args.preview_native:
            return 0
        native_sync = manager.deactivate(native_preview=native_preview, accept_incomplete=args.accept_incomplete_native)
        if native_sync is not None:
            print(json.dumps(native_sync, indent=2))
        print("Rigsmith deactivated. Archived releases and project data remain available.")
    elif args.command == "serve":
        from webui.server import serve
        serve(manager, args.port, open_browser=not args.no_browser)
    return 0


def main() -> int:
    try:
        args = parser().parse_args()
        if (args.command in {"activate", "install", "uninstall", "pin", "unpin", "update", "rollback", "restore", "deactivate", "profiles", "migrate-legacy", "recover"}
                or (args.command == "native" and getattr(args, "apply", False))
                or (args.command == "projects" and (args.action == "forget"
                    or args.action in {"relocate", "reconcile"} and args.apply
                    or args.action == "auto-relocate" and (args.enable or args.disable)))):
            with Manager(args.home).lock():
                return run(args)
        return run(args)
    except (RigsmithError, OSError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        print(f"Rigsmith: {exc}", file=sys.stderr)
        return 2
