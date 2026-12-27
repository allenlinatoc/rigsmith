"""Read-only planning for project-scoped Codex roles."""

import os
import stat
import tomllib
from pathlib import Path

from .core import RigsmithError, check_path, digest, json_bytes
from .native_paths import guard_inspection_root
from .native_skills import _read_checked_file


def _paths_overlap(first: Path, second: Path) -> bool:
    def normalized(path: Path) -> str:
        value = os.path.normcase(os.path.normpath(str(path)))
        if os.name == "nt" and value.startswith("\\\\?\\unc\\"):
            value = "\\\\" + value[8:]
        elif os.name == "nt" and value.startswith("\\\\?\\"):
            value = value[4:]
        return os.path.normpath(value)

    first_path, second_path = normalized(first), normalized(second)
    try:
        common = os.path.commonpath([first_path, second_path])
    except ValueError:
        return False
    return common in {first_path, second_path}


def _observe_role_files(root: Path, scope: str, *, exists: bool) -> list[dict]:
    observed = []
    if not exists:
        return observed
    for path in sorted(root.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
        if not path.name.casefold().endswith(".toml"):
            continue
        info = path.lstat()
        record = {"scope": scope, "name": path.name, "kind": "uninspectable", "hash": None,
                  "declared_name": None, "identity": [str(info.st_dev), str(info.st_ino)]}
        if (stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
                and info.st_nlink == 1 and info.st_size <= 1024 * 1024):
            data = _read_checked_file(path, info)
            record["hash"] = digest(data)
            try:
                parsed = tomllib.loads(data.decode("utf-8"))
            except (UnicodeError, ValueError):
                record["kind"] = "invalid"
            else:
                name = parsed.get("name")
                if isinstance(name, str) and name:
                    record.update(kind="file", declared_name=name)
                else:
                    record["kind"] = "invalid"
        observed.append(record)
    return observed


def preview_project_roles(manager, project: Path, profile: str, policy: str = "follow",
                          release_id: str | None = None, *, _inputs: dict | None = None) -> dict:
    """Inspect proposed role files without taking ownership or writing destinations.

    Existing files are conflicts until a lifecycle receipt proves ownership.
    """
    project = manager._checked_project_path(project)
    root = project / ".codex" / "agents"
    configured_home = os.environ.get("CODEX_HOME") if manager.home == Path.home().resolve() else None
    client_home = Path(configured_home).expanduser() if configured_home else manager.home / ".codex"
    if not client_home.is_absolute():
        raise RigsmithError("Codex home must be an absolute path for role conflict inspection")
    user_root = client_home / "agents"
    if _paths_overlap(user_root, root):
        raise RigsmithError("Project and user role roots overlap; review the shared destination")
    with guard_inspection_root(root) as project_existing, guard_inspection_root(user_root) as user_existing:
        return _preview_project_roles(manager, project, profile, policy, release_id, client_home,
                                      project_existing, user_existing, _inputs)


def _preview_project_roles(manager, project: Path, profile: str, policy: str, release_id: str | None,
                           client_home: Path, project_existing: Path, user_existing: Path,
                           inputs: dict | None = None) -> dict:
    if not project.is_dir():
        raise RigsmithError(f"Project directory does not exist: {project}")
    if inputs is None:
        inputs = manager.project_role_installation_inputs(project, profile, policy, release_id)
    codex = project / ".codex"
    root = codex / "agents"
    root_state = []
    for directory in (codex, root):
        check_path(project, directory)
        if directory == project_existing or directory in project_existing.parents:
            if not directory.is_dir():
                raise RigsmithError(f"Native role root is not a directory: {directory}")
            info = directory.stat()
            if not info.st_ino:
                raise RigsmithError(f"Native role directory identity is unavailable: {directory}")
            root_state.append({"path": directory.relative_to(project).as_posix(),
                               "identity": [str(info.st_dev), str(info.st_ino)]})
        else:
            root_state.append({"path": directory.relative_to(project).as_posix(), "identity": None})

    observed = _observe_role_files(root, "project", exists=project_existing == root)
    check_path(Path(client_home.anchor), client_home)
    client_home_exists = client_home == user_existing or client_home in user_existing.parents
    if client_home_exists and not client_home.is_dir():
        raise RigsmithError(f"Codex home is not a directory: {client_home}")
    if client_home_exists:
        info = client_home.stat()
        if not info.st_ino:
            raise RigsmithError(f"Codex home identity is unavailable: {client_home}")
        client_home_identity = [str(info.st_dev), str(info.st_ino)]
    else:
        client_home_identity = None
    user_root = client_home / "agents"
    check_path(Path(user_root.anchor), user_root)
    if user_existing == user_root:
        info = user_root.stat()
        if not info.st_ino:
            raise RigsmithError(f"User role directory identity is unavailable: {user_root}")
        user_identity = [str(info.st_dev), str(info.st_ino)]
        observed.extend(_observe_role_files(user_root, "user", exists=True))
    else:
        user_identity = None

    actions = []
    for relative, data in sorted(inputs["files"].items()):
        leaf = Path(relative).name
        canonical_id = leaf[:-5]
        conflicts = []
        for item in observed:
            if item["name"].casefold() == leaf.casefold():
                label = "Destination already exists" if item["scope"] == "project" else "User role filename collides"
                conflicts.append(f"{label}: {item['name']}")
            elif (item["declared_name"] is not None
                  and item["declared_name"].casefold() == canonical_id.casefold()):
                conflicts.append(f"Role name is also declared by {item['scope']} file {item['name']}")
            elif item["kind"] != "file":
                conflicts.append(f"Cannot determine role name in {item['name']}")
        actions.append({"name": canonical_id, "path": relative, "after": digest(data),
                        "action": "CONFLICT" if conflicts else "CREATE", "conflicts": conflicts})
    project_info = project.stat()
    if not project_info.st_ino:
        raise RigsmithError(f"Project directory identity is unavailable: {project}")
    preview = {"project": str(project), "project_identity": [str(project_info.st_dev), str(project_info.st_ino)],
               "release": inputs["release"], "profile": inputs["profile"], "policy": policy,
               "root_state": root_state, "user_role_root": str(user_root),
               "client_home_identity": client_home_identity, "user_root_identity": user_identity,
               "profile_hash": inputs["profile_hash"], "observed": observed, "actions": actions,
               "warnings": ["Client role precedence can vary; inspect any other configured scopes."]}
    return {**preview, "revision": digest(json_bytes(preview))}
