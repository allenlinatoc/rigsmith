"""Ownership-aware planning for project-scoped Codex role files.

The planner does not publish files or create its database tables. Publication
and recovery must additionally guard file handles and journal every mutation.
"""

import copy
import json
import os
import re
import sqlite3
import stat
import uuid
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from .core import RigsmithError, check_path, digest, json_bytes
from .native_paths import (create_directory_exclusive, create_file_guarded, guard_existing_directory,
                           guard_inspection_root, guard_owned_file, rename_guarded_file_no_replace,
                           require_case_insensitive_directory, reserve_absent_file, watch_directory_changes)
from .native_roles import _observe_role_files, preview_project_roles
from .native_skills import _read_checked_file


_ROLE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_ROLE_RELEASE_JOURNAL_VERSION = 2
_ROLE_SCOPED_REMOVAL_VERSION = 2
_RECEIPT_COLUMNS = ("project_id", "project_path", "role_id", "destination", "release_id",
                    "content_hash", "file_dev", "file_ino", "handle_identity")
_OPERATION_COLUMNS = ("id", "project_id", "project_path", "role_id", "action",
                      "before_state", "after_state", "state")


def initialize_role_schema(manager) -> None:
    """Create role ownership tables without changing existing skill receipts."""
    with manager.lock(), manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS native_role_receipts ("
                   "project_id TEXT NOT NULL, project_path TEXT NOT NULL, role_id TEXT NOT NULL, "
                   "destination TEXT NOT NULL UNIQUE, release_id TEXT NOT NULL, content_hash TEXT NOT NULL, "
                   "file_dev TEXT NOT NULL, file_ino TEXT NOT NULL, handle_identity TEXT NOT NULL, "
                   "PRIMARY KEY (project_id, role_id))")
        db.execute("CREATE TABLE IF NOT EXISTS native_role_operations ("
                   "id TEXT PRIMARY KEY, project_id TEXT NOT NULL, project_path TEXT NOT NULL, "
                   "role_id TEXT NOT NULL, action TEXT NOT NULL, before_state TEXT, "
                   "after_state TEXT, state TEXT NOT NULL)")
        _check_schema(db)


def _check_schema(db) -> bool:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                           "AND name IN ('native_role_receipts', 'native_role_operations')")}
    if not tables:
        return False
    if tables != {"native_role_receipts", "native_role_operations"}:
        raise RigsmithError("Native role ownership schema is incomplete")
    for table, expected in (("native_role_receipts", _RECEIPT_COLUMNS),
                            ("native_role_operations", _OPERATION_COLUMNS)):
        if tuple(row[1] for row in db.execute(f"PRAGMA table_info({table})")) != expected:
            raise RigsmithError("Native role ownership schema is invalid")
    return True


def _check_transition_link_schema(db) -> bool:
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='native_role_transition_links'").fetchone()
    if not exists:
        return False
    columns = [(row[1], row[2].upper(), row[3], row[5])
               for row in db.execute("PRAGMA table_info(native_role_transition_links)")]
    if columns != [("operation_id", "TEXT", 0, 1), ("transition_id", "TEXT", 1, 0),
                   ("review_revision", "TEXT", 1, 0)]:
        raise RigsmithError("Native role transition link schema is invalid")
    return True


def _receipt(row: tuple, project_id: str, project: Path) -> dict:
    owner, path, name, destination, release, content_hash, dev, ino, encoded_identity = row
    try:
        identity = json.loads(encoded_identity)
        valid_identity = (isinstance(identity, list) and len(identity) == 3
                          and all(type(item) is int and item >= 0 for item in identity)
                          and identity[0] != 0 and (identity[1] != 0 or identity[2] != 0))
        expected = project / ".codex" / "agents" / f"{name}.toml"
        if (owner != project_id or not isinstance(owner, str) or not owner or path != str(project)
                or not project.is_absolute() or ".." in project.parts or not isinstance(name, str)
                or not _ROLE_ID.fullmatch(name) or len(name) > 64 or destination != str(expected)
                or not isinstance(release, str) or not _HASH.fullmatch(release)
                or not isinstance(content_hash, str) or not _HASH.fullmatch(content_hash)
                or not isinstance(dev, str) or not dev.isdecimal() or int(dev) == 0
                or not isinstance(ino, str) or not ino.isdecimal() or int(ino) == 0 or not valid_identity):
            raise ValueError("invalid receipt")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RigsmithError("Native role ownership receipt is invalid") from exc
    return {"project_id": owner, "project_path": path, "role_id": name, "destination": destination,
            "release": release, "hash": content_hash, "identity": [dev, ino], "handle_identity": identity}


def _registered_project(db, manager, project: Path) -> tuple[str, dict]:
    project_id = manager._live_identity(db, project)
    if not project_id:
        raise RigsmithError("Project registration identity must be verified before role planning")
    if db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared' LIMIT 1", (str(project),)).fetchone():
        raise RigsmithError("An interrupted project operation requires recovery before role planning")
    receipts = dict(db.execute("SELECT path, hash FROM receipts WHERE scope=?", (str(project),)))
    result = {}
    for name in ("project.json", "RIGSMITH.md"):
        path = project / ".rigsmith" / name
        check_path(project, path)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or info.st_nlink != 1 or not info.st_ino):
            raise RigsmithError("Registered project files are not safe regular files")
        actual = digest(_read_checked_file(path, info))
        if receipts.get(name) != actual:
            raise RigsmithError("Registered project files changed since their receipt")
        result[name] = actual
    return project_id, result


def _matches_held_receipt(root: Path, leaf: str, receipt: dict) -> bool:
    """Check the recorded Windows file identity while the path is protected."""
    try:
        with guard_existing_directory(root, prevent_replacement=True) as parent:
            with guard_owned_file(parent, leaf, receipt["hash"], allow_delete=False,
                                  prevent_replacement=True) as held:
                info = (root / leaf).lstat()
                return ([str(info.st_dev), str(info.st_ino)] == receipt["identity"]
                        and list(held["identity"]) == receipt["handle_identity"])
    except (OSError, RigsmithError):
        return False


@contextmanager
def _guard_profile_source(path: Path, *, reserve_absent: bool = False):
    """Hold one existing profile source, or detect an initially absent one."""
    with guard_inspection_root(path.parent) as existing:
        if existing != path.parent:
            if reserve_absent:
                with reserve_absent_file(path) as verify_reserved:
                    yield verify_reserved
                return
            missing = []
            candidate = path
            while candidate != existing:
                missing.append(candidate)
                candidate = candidate.parent

            def verify_missing() -> None:
                for candidate in reversed(missing):
                    try:
                        candidate.lstat()
                    except FileNotFoundError:
                        continue
                    raise RigsmithError("Profile source appeared during role mutation")

            verify_missing()
            yield verify_missing
            verify_missing()
            return
        with guard_existing_directory(path.parent, prevent_replacement=True) as parent:
            require_case_insensitive_directory(parent)
            try:
                info = path.lstat()
            except FileNotFoundError:
                if reserve_absent:
                    with reserve_absent_file(path) as verify_reserved:
                        yield verify_reserved
                    return
                def verify_absent() -> None:
                    try:
                        path.lstat()
                    except FileNotFoundError:
                        return
                    raise RigsmithError("Profile source appeared during role mutation")

                verify_absent()
                yield verify_absent
                verify_absent()
                return
            if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or info.st_nlink != 1 or not info.st_ino):
                raise RigsmithError("Profile source is not a safe regular file")
            expected = digest(_read_checked_file(path, info))
            with guard_owned_file(parent, path.name, expected, allow_delete=False, prevent_replacement=True) as held:
                opened = path.lstat()
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise RigsmithError("Profile source changed during role mutation")
                held["verify"]()
                yield held["verify"]
                held["verify"]()


@contextmanager
def _guard_project_registration(manager, project: Path, after: dict):
    """Hold reviewed project files and existing following-profile sources."""
    with ExitStack() as stack:
        if "transition_id" in after:
            from .native_lifecycle import reviewed_transition_role

            reviewed = reviewed_transition_role(manager, after["transition_id"], project, after["review_revision"])
            verify_parent = stack.enter_context(_guard_role_transition(manager, reviewed, after["transition_id"]))
        else:
            verify_parent = lambda: None
        parent = stack.enter_context(guard_existing_directory(project / ".rigsmith", prevent_replacement=True))
        held = [stack.enter_context(guard_owned_file(parent, name, after["project_receipts"][name],
                                                     allow_delete=False, prevent_replacement=True))
                for name in ("project.json", "RIGSMITH.md")]
        source_checks = []
        if after["policy"] == "follow":
            release = manager.release(after["release"])
            for source, reserve in ((manager.root / "active.json", False),
                                    (release / "profiles" / f"{after['profile']}.json", False),
                                    (manager.root / "profiles" / f"{after['profile']}.json", True)):
                source_checks.append(stack.enter_context(_guard_profile_source(source, reserve_absent=reserve)))

        def verify() -> None:
            verify_parent()
            for item in held:
                item["verify"]()
            for check in source_checks:
                check()

        verify()
        yield verify
        verify()


def plan_registered_roles(manager, project: Path) -> dict:
    """Plan selected and previously owned roles without writing files or state.

    An unchanged receipt permits KEEP, UPDATE or REMOVE. Missing, altered or
    unowned files remain conflicts; matching bytes alone never prove ownership.
    """
    return _plan_registered_roles(manager, project)


def plan_candidate_roles(manager, project: Path, candidate_release: str, *,
                         settings_override: dict | None = None, profile_override: dict | None = None,
                         enabled: bool = True) -> dict:
    """Inspect a candidate selection without authorizing any role mutation.

    Pinned projects continue using their pinned release and profile snapshot.
    A projected plan is deliberately incompatible with prepare_role_operations;
    publication must first bind it to a durable, reviewed release transition.
    """
    if type(enabled) is not bool:
        raise RigsmithError("Invalid native role selection")
    manager.verify_release(candidate_release)
    project = manager._checked_project_path(project)
    current = manager.project_settings(project)
    settings = copy.deepcopy(current if settings_override is None else settings_override)
    if (not isinstance(settings, dict) or settings.get("schema_version") != 1
            or not isinstance(settings.get("profile"), str) or not _ROLE_ID.fullmatch(settings["profile"])
            or settings.get("policy") not in {"follow", "pinned"}):
        raise RigsmithError("Projected project settings are invalid")
    snapshot = settings.get("profile_snapshot")
    if snapshot is not None and (not isinstance(snapshot, dict) or snapshot.get("id") != settings["profile"]):
        raise RigsmithError("Projected project profile snapshot is invalid")
    release = settings.get("release") if settings["policy"] == "pinned" else candidate_release
    manifest = manager.verify_release(release)
    profile = snapshot if snapshot is not None else copy.deepcopy(profile_override)
    resolve_profile = profile is None
    if profile is None:
        profile = manager.profiles(release).get(settings["profile"])
    if not isinstance(profile, dict) or profile.get("id") != settings["profile"]:
        raise RigsmithError("Projected project profile is unavailable")
    files = manager._render_project_roles(release, profile, manifest)
    inputs = {"release": release, "profile": settings["profile"],
              "profile_hash": digest(json_bytes(profile)), "files": files if enabled else {}}
    projection = {"candidate_release": candidate_release, "settings": settings,
                  "profile_hash": inputs["profile_hash"], "enabled": enabled}
    result = _plan_registered_roles(manager, project, projected_inputs=inputs,
                                    projected_settings=settings, projection=projection)
    if manager.project_settings(project) != current:
        raise RigsmithError("Project settings changed while planning candidate roles")
    if resolve_profile and manager.profiles(release).get(settings["profile"]) != profile:
        raise RigsmithError("Project profile changed while planning candidate roles")
    manager.verify_release(candidate_release)
    if release != candidate_release:
        manager.verify_release(release)
    try:
        database = manager.root / "state.db"
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if _registered_project(db, manager, project) != (result["project_id"], result["project_receipts"]):
                raise RigsmithError("Project registration changed while planning candidate roles")
    except (sqlite3.Error, OSError) as exc:
        raise RigsmithError("Cannot recheck project registration after candidate role planning") from exc
    return result


def _plan_registered_roles(manager, project: Path, *, projected_inputs: dict | None = None,
                           projected_settings: dict | None = None, projection: dict | None = None) -> dict:
    project = manager._checked_project_path(project)
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        raise RigsmithError("Project registration identity is unavailable")
    config = project / ".rigsmith"
    with guard_inspection_root(config) as existing:
        if existing != config:
            raise RigsmithError("Project registration identity is unavailable")
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                project_id, project_receipts = _registered_project(db, manager, project)
                if _check_schema(db):
                    if db.execute("SELECT 1 FROM native_role_operations WHERE COALESCE(state, '') NOT IN "
                                  "('completed', 'cancelled') LIMIT 1").fetchone():
                        raise RigsmithError("An interrupted native role operation requires recovery")
                    rows = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                                      " FROM native_role_receipts ORDER BY destination, project_id, role_id").fetchall()
                else:
                    rows = []
            all_receipts = [_receipt(row, row[0], Path(row[1])) for row in rows]
            receipts = {item["role_id"]: item for item in all_receipts if item["project_id"] == project_id}
            if any(item["project_path"] != str(project) for item in receipts.values()):
                raise RigsmithError("Native role ownership belongs to a different project path")
            owners = {}
            for item in all_receipts:
                key = os.path.normcase(os.path.normpath(item["destination"]))
                if key in owners:
                    raise RigsmithError("Native role ownership has colliding destinations")
                owners[key] = item["project_id"]
            settings = manager.project_settings(project) if projected_settings is None else projected_settings
            payloads = manager.project_role_payloads(project) if projected_inputs is None else projected_inputs
            release = payloads["release"]
            role_preview = preview_project_roles(manager, project, settings["profile"], settings["policy"],
                                                 settings.get("release"), _inputs=projected_inputs)
            if role_preview["release"] != release or role_preview["profile"] != settings["profile"]:
                raise RigsmithError("Project selection changed while planning native roles")
            desired = {Path(path).stem: {"path": path, "hash": digest(data)}
                       for path, data in payloads["files"].items()}
            if (len(desired) != len(payloads["files"])
                    or any(not _ROLE_ID.fullmatch(name) or len(name) > 64
                           or item["path"] != f".codex/agents/{name}.toml" for name, item in desired.items())):
                raise RigsmithError("Invalid native role payload destination")
            expected_hashes = {item["name"]: item["after"] for item in role_preview["actions"]}
            if {name: item["hash"] for name, item in desired.items()} != expected_hashes:
                raise RigsmithError("Role payloads changed while planning native roles")

            observed = role_preview["observed"]
            actions = []
            for name in sorted(set(desired) | set(receipts)):
                leaf = f"{name}.toml"
                prior = receipts.get(name)
                matches = [item for item in observed if item["scope"] == "project"
                           and item["name"].casefold() == leaf.casefold()]
                owned = (len(matches) == 1 and prior is not None and matches[0]["name"] == leaf
                         and matches[0]["kind"] == "file" and matches[0]["hash"] == prior["hash"]
                         and matches[0]["identity"] == prior["identity"]
                         and _matches_held_receipt(project / ".codex" / "agents", leaf, prior))
                conflicts = []
                destination_key = os.path.normcase(os.path.normpath(str(project / ".codex" / "agents" / leaf)))
                if destination_key in owners and owners[destination_key] != project_id:
                    conflicts.append("Destination is owned by another project")
                if prior and not owned:
                    conflicts.append("Owned role is missing, replaced or modified")
                elif matches and not owned:
                    conflicts.append("Destination is not owned by this project")
                if name in desired:
                    for item in observed:
                        if owned and item is matches[0]:
                            continue
                        if item["kind"] != "file":
                            conflicts.append(f"Cannot inspect {item['scope']} role: {item['name']}")
                        elif (item["name"].casefold() == leaf.casefold()
                              or item["declared_name"].casefold() == name.casefold()):
                            conflicts.append(f"Role collides with {item['scope']} file: {item['name']}")
                if conflicts:
                    action = "CONFLICT"
                elif name not in desired:
                    action = "REMOVE"
                elif prior is None:
                    action = "CREATE"
                elif prior["hash"] == desired[name]["hash"]:
                    action = "KEEP"
                else:
                    action = "UPDATE"
                actions.append({"name": name, "path": f".codex/agents/{leaf}", "action": action,
                                "before": matches[0] if len(matches) == 1 else None,
                                "receipt": prior, "after": desired.get(name, {}).get("hash"),
                                "conflicts": conflicts})
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if _registered_project(db, manager, project) != (project_id, project_receipts):
                    raise RigsmithError("Project registration changed while planning native roles")
                if _check_schema(db):
                    current = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                                         " FROM native_role_receipts ORDER BY destination, project_id, role_id").fetchall()
                    pending = db.execute("SELECT 1 FROM native_role_operations WHERE COALESCE(state, '') NOT IN "
                                         "('completed', 'cancelled') LIMIT 1").fetchone()
                else:
                    current, pending = [], None
                if current != rows or pending:
                    raise RigsmithError("Native role ownership changed while planning")
        except (sqlite3.Error, OSError, KeyError, TypeError) as exc:
            raise RigsmithError("Cannot inspect native role ownership safely") from exc
    result = {"project": str(project), "project_id": project_id, "release": release,
              "profile": settings["profile"], "policy": settings["policy"],
              "project_receipts": project_receipts, "ownership_hash": digest(json_bytes(rows)),
              "observation": role_preview, "actions": actions}
    if projection is not None:
        result["projection"] = projection
    return {**result, "revision": digest(json_bytes(result))}


@contextmanager
def _guard_role_transition(manager, reviewed: dict, transition_id: str):
    """Hold the exact parent journal while preparing its reviewed role batch."""
    from .native_lifecycle import verify_transition_role

    with guard_existing_directory(manager.root, prevent_replacement=True) as parent:
        path = parent["path"] / "native-release-operation.json"
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise RigsmithError("Native role release journal is unavailable") from exc
        if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or info.st_nlink != 1 or not info.st_ino):
            raise RigsmithError("Native role release journal is not a safe regular file")
        expected = digest(_read_checked_file(path, info))
        with guard_owned_file(parent, path.name, expected, allow_delete=False, prevent_replacement=True) as held:
            opened = path.lstat()
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise RigsmithError("Native role release journal changed during preparation")

            def verify() -> None:
                held["verify"]()
                verify_transition_role(manager, transition_id, reviewed)

            verify()
            yield verify
            verify()


def prepare_role_operations(manager, reviewed: dict, *, _transition_id: str | None = None) -> list[str]:
    """Journal reviewed role changes without making native filesystem writes.

    This is an internal transaction step, not a publication interface. A
    caller must execute or recover the resulting batch while holding the
    shared operation lock and must supply the first-install authorization.
    """
    if not isinstance(reviewed, dict) or not isinstance(reviewed.get("project"), str):
        raise RigsmithError("Invalid reviewed native role plan")
    with manager.lock(), ExitStack() as stack:
        project = manager._checked_project_path(Path(reviewed["project"]))
        if _transition_id is None:
            verify_parent = lambda: None
            replan = lambda: plan_registered_roles(manager, project)
        else:
            if not isinstance(_transition_id, str) or not re.fullmatch(r"[0-9a-f]{32}", _transition_id):
                raise RigsmithError("Invalid native role release transition identity")
            verify_parent = stack.enter_context(_guard_role_transition(manager, reviewed, _transition_id))
            projection = reviewed.get("projection")
            if not isinstance(projection, dict) or manager.project_settings(project) != projection.get("settings"):
                raise RigsmithError("Project settings differ from the reviewed role transition")
            replan = lambda: plan_candidate_roles(manager, project, projection["candidate_release"],
                                                   enabled=projection["enabled"])
        fresh = replan()
        if fresh != reviewed:
            raise RigsmithError("Native roles changed since preview; review a new plan")
        if any(action["action"] == "CONFLICT" for action in fresh["actions"]):
            raise RigsmithError("Native role plan contains conflicts requiring review")
        changes = [action for action in fresh["actions"] if action["action"] in {"CREATE", "UPDATE", "REMOVE"}]
        if not changes:
            return []
        initialize_role_schema(manager)
        verify_parent()
        if replan() != fresh:
            raise RigsmithError("Native roles changed while preparing their journal")
        operations = []
        batch_id = uuid.uuid4().hex
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            project_id, project_receipts = _registered_project(db, manager, project)
            if (project_id != fresh["project_id"] or project_receipts != fresh["project_receipts"]
                    or not _check_schema(db)):
                raise RigsmithError("Project identity changed while preparing native roles")
            if db.execute("SELECT 1 FROM native_role_operations WHERE COALESCE(state, '') NOT IN "
                          "('completed', 'cancelled') LIMIT 1").fetchone():
                raise RigsmithError("An interrupted native role operation requires recovery")
            rows = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                              " FROM native_role_receipts ORDER BY destination, project_id, role_id").fetchall()
            if digest(json_bytes(rows)) != fresh["ownership_hash"]:
                raise RigsmithError("Native role ownership changed while preparing their journal")
            verify_parent()
            if _transition_id is not None:
                db.execute("CREATE TABLE IF NOT EXISTS native_role_transition_links "
                           "(operation_id TEXT PRIMARY KEY, transition_id TEXT NOT NULL, review_revision TEXT NOT NULL)")
                _check_transition_link_schema(db)
            for action in changes:
                operation_id = uuid.uuid4().hex
                after = {"phase": "prepared", "destination": action["path"], "hash": action["after"],
                         "release": fresh["release"], "profile": fresh["profile"], "policy": fresh["policy"],
                         "review_revision": fresh["revision"], "root_state": fresh["observation"]["root_state"],
                         "profile_hash": fresh["observation"]["profile_hash"], "batch_id": batch_id,
                         "project_receipts": project_receipts,
                         "root_phase": "initial",
                         "user_scope": {key: fresh["observation"][key] for key in
                                        ("user_role_root", "client_home_identity", "user_root_identity")},
                         "user_observed": [item for item in fresh["observation"]["observed"] if item["scope"] == "user"],
                         "backup_leaf": f".rigsmith-role-{operation_id}.backup",
                         "staging_leaf": f".rigsmith-role-{operation_id}.stage"}
                if _transition_id is not None:
                    after["transition_id"] = _transition_id
                db.execute("INSERT INTO native_role_operations VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared')",
                           (operation_id, project_id, str(project), action["name"], action["action"],
                            json.dumps(action, sort_keys=True), json.dumps(after, sort_keys=True)))
                if _transition_id is not None:
                    db.execute("INSERT INTO native_role_transition_links VALUES (?, ?, ?)",
                               (operation_id, _transition_id, fresh["revision"]))
                operations.append(operation_id)
            verify_parent()
        return operations


def _prepared_operation(db, operation_id: str, expected_action: str) -> tuple[tuple, dict, dict]:
    row = db.execute("SELECT id, project_id, project_path, role_id, action, before_state, after_state, state "
                     "FROM native_role_operations WHERE id=?", (operation_id,)).fetchone()
    if row is None:
        raise RigsmithError("Native role operation is unavailable")
    try:
        ident, owner, project_path, name, action, before_json, after_json, state = row
        before, after = json.loads(before_json), json.loads(after_json)
        if (not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{32}", ident)
                or not isinstance(owner, str) or not owner or not isinstance(project_path, str)
                or not Path(project_path).is_absolute() or ".." in Path(project_path).parts
                or not isinstance(name, str) or not _ROLE_ID.fullmatch(name) or len(name) > 64
                or action != expected_action or action not in {"CREATE", "UPDATE", "REMOVE"} or state != "prepared"
                or not isinstance(before, dict) or not isinstance(after, dict)
                or before.get("name") != name or before.get("action") != action
                or (action == "CREATE" and (before.get("receipt") is not None or before.get("before") is not None))
                or (action in {"UPDATE", "REMOVE"} and (not isinstance(before.get("receipt"), dict)
                                                         or not isinstance(before.get("before"), dict)))
                or before.get("path") != f".codex/agents/{name}.toml"
                or after.get("destination") != before["path"] or after.get("hash") != before.get("after")
                or (action in {"CREATE", "UPDATE"} and
                    (not isinstance(after.get("hash"), str) or not _HASH.fullmatch(after["hash"])))
                or (action == "REMOVE" and after.get("hash") is not None)
                or not isinstance(after.get("release"), str) or not _HASH.fullmatch(after["release"])
                or not isinstance(after.get("profile_hash"), str) or not _HASH.fullmatch(after["profile_hash"])
                or not isinstance(after.get("review_revision"), str) or not _HASH.fullmatch(after["review_revision"])
                or not isinstance(after.get("batch_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", after["batch_id"])
                or not isinstance(after.get("profile"), str)
                or not _ROLE_ID.fullmatch(after["profile"])
                or after.get("policy") not in {"follow", "pinned"}
                or not isinstance(after.get("project_receipts"), dict)
                or set(after["project_receipts"]) != {"project.json", "RIGSMITH.md"}
                or any(not isinstance(value, str) or not _HASH.fullmatch(value)
                       for value in after["project_receipts"].values())
                or after.get("staging_leaf") != f".rigsmith-role-{ident}.stage"
                or after.get("backup_leaf") != f".rigsmith-role-{ident}.backup"
                or not isinstance(after.get("user_scope"), dict) or not isinstance(after.get("user_observed"), list)):
            raise ValueError("invalid operation")
        if ("transition_id" in after and (not isinstance(after["transition_id"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", after["transition_id"]))):
            raise ValueError("invalid release transition")
        link = (db.execute("SELECT transition_id, review_revision FROM native_role_transition_links WHERE operation_id=?",
                           (operation_id,)).fetchone() if _check_transition_link_schema(db) else None)
        if (("transition_id" in after and link != (after["transition_id"], after["review_revision"]))
                or ("transition_id" not in after and link is not None)):
            raise ValueError("release transition link changed")
        roots = after.get("root_state")
        if (not isinstance(roots, list) or len(roots) != 2
                or any(not isinstance(entry, dict) for entry in roots)
                or [entry.get("path") for entry in roots] != [".codex", ".codex/agents"]
                or any(entry.get("identity") is not None and
                       (not isinstance(entry["identity"], list) or len(entry["identity"]) != 2
                        or any(not isinstance(item, str) or not item.isdecimal() or int(item) == 0
                               for item in entry["identity"])) for entry in roots)):
            raise ValueError("invalid root state")
    except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise RigsmithError(f"Invalid pending role {expected_action.lower()}: {operation_id}") from exc
    return row, before, after


def _prepared_create(db, operation_id: str) -> tuple[tuple, dict, dict]:
    return _prepared_operation(db, operation_id, "CREATE")


def _update_batch_roots(db, project_id: str, after: dict, expected: str, replacement: str,
                        *, identity: list[int] | None = None, created: list[dict] | None = None) -> None:
    rows = db.execute("SELECT id, after_state FROM native_role_operations "
                      "WHERE project_id=? AND state='prepared' ORDER BY id", (project_id,)).fetchall()
    updated = 0
    for operation_id, encoded in rows:
        try:
            item = json.loads(encoded)
            if not isinstance(item, dict):
                raise ValueError("invalid operation state")
            if item.get("batch_id") != after["batch_id"]:
                raise ValueError("unexpected pending batch")
            if (item.get("root_phase") != expected or item.get("root_state") != after["root_state"]
                    or item.get("review_revision") != after["review_revision"]):
                raise ValueError("inconsistent batch")
            item["root_phase"] = replacement
            if identity is not None:
                item["root_identity"] = identity
                item["created_roots"] = created
            change = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                                "AND state='prepared'", (json.dumps(item, sort_keys=True), operation_id, encoded))
            if change.rowcount != 1:
                raise RigsmithError("Native role batch changed during staging")
            updated += 1
        except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise RigsmithError("Invalid native role batch") from exc
    if not updated:
        raise RigsmithError("Native role batch disappeared")


def _verify_transition_role_action(manager, project: Path, before: dict, after: dict) -> dict:
    from .native_lifecycle import reviewed_transition_role

    reviewed = reviewed_transition_role(manager, after["transition_id"], project, after["review_revision"])
    actions = [item for item in reviewed["actions"] if item.get("name") == before.get("name")]
    projection = reviewed["projection"]
    observation = reviewed["observation"]
    expected_scope = {key: observation[key] for key in ("user_role_root", "client_home_identity", "user_root_identity")}
    if (len(actions) != 1 or actions[0] != before or after["release"] != reviewed["release"]
            or after["profile"] != reviewed["profile"] or after["policy"] != reviewed["policy"]
            or after["profile_hash"] != projection["profile_hash"]
            or after["project_receipts"] != reviewed["project_receipts"]
            or after["root_state"] != observation["root_state"] or after["user_scope"] != expected_scope
            or after["user_observed"] != [item for item in observation["observed"] if item["scope"] == "user"]):
        raise RigsmithError("Native role operation differs from its reviewed release transition")
    return reviewed


def _transition_role_inputs(manager, project: Path, before: dict, after: dict) -> dict:
    """Re-render only the role action authorized by the held parent review."""
    reviewed = _verify_transition_role_action(manager, project, before, after)
    projection = reviewed["projection"]
    settings = manager.project_settings(project)
    if settings != projection["settings"]:
        raise RigsmithError("Project settings changed during native role release transition")
    candidate = projection["candidate_release"]
    manager.verify_release(candidate)
    release = settings.get("release") if settings["policy"] == "pinned" else candidate
    manifest = manager.verify_release(release)
    profile = settings.get("profile_snapshot")
    if profile is None:
        profile = manager.profiles(release).get(settings["profile"])
    if (not isinstance(profile, dict) or profile.get("id") != settings["profile"]
            or digest(json_bytes(profile)) != projection["profile_hash"] or release != reviewed["release"]):
        raise RigsmithError("Native role selection changed during release transition")
    files = manager._render_project_roles(release, profile, manifest)
    return {"release": release, "profile": settings["profile"], "profile_hash": projection["profile_hash"],
            "files": files if projection["enabled"] else {}}


def _stage_prepared_role(manager, operation_id: str, expected_action: str) -> dict:
    """Stage a journaled role payload while holding verified directory handles.

    This internal step never publishes the destination. Interrupted stages
    remain pending; only a recorded stage identity can authorize recovery.
    """
    if os.name != "nt":
        raise RigsmithError("Handle-bound role staging is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            if not _check_schema(db):
                raise RigsmithError("Native role ownership schema is unavailable")
            row, before, after = _prepared_operation(db, operation_id, expected_action)
        project = manager._checked_project_path(Path(row[2]))
        name = row[3]
        if after.get("phase") != "prepared" or after.get("root_phase") not in {"initial", "ready"}:
            raise RigsmithError("Native role operation requires recovery before staging")
        payloads = (_transition_role_inputs(manager, project, before, after) if "transition_id" in after
                    else manager.project_role_payloads(project))
        settings = manager.project_settings(project)
        data = payloads["files"].get(before["path"])
        if (payloads["release"] != after["release"] or payloads["profile"] != after["profile"]
                or settings["policy"] != after["policy"] or not isinstance(data, bytes)
                or digest(data) != after["hash"]):
            raise RigsmithError("Selected role payload changed before staging")
        preview = preview_project_roles(manager, project, after["profile"], after["policy"],
                                        after["release"] if after["policy"] == "pinned" else None,
                                        _inputs=payloads if "transition_id" in after else None)
        user_scope = {key: preview[key] for key in ("user_role_root", "client_home_identity", "user_root_identity")}
        user_observed = [item for item in preview["observed"] if item["scope"] == "user"]
        action = next((item for item in preview["actions"] if item["name"] == name), None)
        if (preview["release"] != after["release"] or preview["profile_hash"] != after["profile_hash"]
                or user_scope != after["user_scope"] or user_observed != after["user_observed"]
                or action is None or action["after"] != after["hash"]
                or (expected_action == "CREATE" and action["action"] != "CREATE")
                or (after["root_phase"] == "initial" and preview["root_state"] != after["root_state"])):
            raise RigsmithError("Native role destinations or selection changed before staging")
        if expected_action == "UPDATE":
            _verify_update_observation(project, name, before, preview, after, target_kind="old")
        with ExitStack() as stack:
            verify_sources = stack.enter_context(_guard_project_registration(manager, project, after))
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if _registered_project(db, manager, project) != (row[1], after["project_receipts"]):
                    raise RigsmithError("Project identity changed before staging native roles")
                current, _, current_after = _prepared_operation(db, operation_id, expected_action)
                if current != row:
                    raise RigsmithError("Native role operation changed before staging")
                if expected_action == "UPDATE":
                    _require_original_role_receipt(db, row, before, project)
                if current_after["root_phase"] == "initial":
                    _update_batch_roots(db, row[1], current_after, "initial", "creating")
            if after["root_phase"] == "initial":
                parent = stack.enter_context(guard_existing_directory(project, allow_create=True,
                                                                       prevent_replacement=True))
                created = []
                for component, expected in zip((".codex", "agents"), after["root_state"]):
                    verify_sources()
                    path = parent["path"] / component
                    if expected["identity"] is None:
                        parent = stack.enter_context(create_directory_exclusive(parent, component))
                        created.append({"path": str(path), "identity": list(parent["identity"])})
                    else:
                        parent = stack.enter_context(guard_existing_directory(path, allow_create=True,
                                                                             prevent_replacement=True))
                        info = path.lstat()
                        if [str(info.st_dev), str(info.st_ino)] != expected["identity"]:
                            raise RigsmithError(f"Native role directory changed before staging: {path}")
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if _registered_project(db, manager, project) != (row[1], after["project_receipts"]):
                        raise RigsmithError("Project identity changed while creating role directories")
                    _update_batch_roots(db, row[1], after, "creating", "ready",
                                        identity=list(parent["identity"]), created=created)
            else:
                parent = stack.enter_context(guard_existing_directory(project / ".codex" / "agents",
                                                                       allow_create=True, prevent_replacement=True))
                if list(parent["identity"]) != after.get("root_identity"):
                    raise RigsmithError("Native role root changed before staging")
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row, current_before, after = _prepared_operation(db, operation_id, expected_action)
                if (after.get("phase") != "prepared" or after.get("root_phase") != "ready"
                        or list(parent["identity"]) != after.get("root_identity")
                        or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
                    raise RigsmithError("Native role operation changed while preparing its stage")
                if "transition_id" in after:
                    _verify_transition_role_action(manager, project, current_before, after)
                old = row[6]
                after["phase"] = "staging"
                changed = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                                     "AND state='prepared'", (json.dumps(after, sort_keys=True), operation_id, old))
                if changed.rowcount != 1:
                    raise RigsmithError("Native role operation changed before staging")
            verify_sources()
            with create_file_guarded(parent, after["staging_leaf"], data) as held:
                info = (parent["path"] / after["staging_leaf"]).lstat()
                held["verify"]()
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current, current_before, current_after = _prepared_operation(db, operation_id, expected_action)
                    if (current_after.get("phase") != "staging" or current_after.get("root_phase") != "ready"
                            or current_after.get("root_identity") != list(parent["identity"])
                            or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
                        raise RigsmithError("Native role stage changed before recording its identity")
                    if "transition_id" in current_after:
                        _verify_transition_role_action(manager, project, current_before, current_after)
                    current_after.update(phase="staged", stage_identity=[str(info.st_dev), str(info.st_ino)],
                                         stage_handle_identity=list(held["identity"]))
                    changed = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                                         "AND state='prepared'",
                                         (json.dumps(current_after, sort_keys=True), operation_id, current[6]))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native role operation changed while recording its stage")
                held["verify"]()
                return {"operation_id": operation_id, "stage": str(parent["path"] / after["staging_leaf"]),
                        "identity": list(held["identity"]), "hash": after["hash"]}


def stage_prepared_role_create(manager, operation_id: str) -> dict:
    return _stage_prepared_role(manager, operation_id, "CREATE")


def stage_prepared_role_update(manager, operation_id: str) -> dict:
    return _stage_prepared_role(manager, operation_id, "UPDATE")


def _staged_identity(after: dict) -> None:
    file_id = after.get("stage_identity")
    handle_id = after.get("stage_handle_identity")
    root_id = after.get("root_identity")
    if (after.get("root_phase") != "ready" or not isinstance(file_id, list) or len(file_id) != 2
            or any(not isinstance(item, str) or not item.isdecimal() or int(item) == 0 for item in file_id)
            or not isinstance(handle_id, list) or len(handle_id) != 3
            or any(type(item) is not int or item < 0 for item in handle_id)
            or not handle_id[0] or not (handle_id[1] or handle_id[2])
            or not isinstance(root_id, list) or len(root_id) != 3
            or any(type(item) is not int or item < 0 for item in root_id)
            or not root_id[0] or not (root_id[1] or root_id[2])):
        raise RigsmithError("Recorded native role stage identity is invalid")


def _verify_create_inputs(manager, project: Path, name: str, before: dict, after: dict,
                          *, target_exists: bool) -> None:
    inputs = _verify_selected_payload(manager, project, before, after)
    preview = preview_project_roles(manager, project, after["profile"], after["policy"],
                                    after["release"] if after["policy"] == "pinned" else None, _inputs=inputs)
    user_scope = {key: preview[key] for key in ("user_role_root", "client_home_identity", "user_root_identity")}
    if (preview["release"] != after["release"] or preview["profile_hash"] != after["profile_hash"]
            or user_scope != after["user_scope"]
            or [item for item in preview["observed"] if item["scope"] == "user"] != after["user_observed"]):
        raise RigsmithError("Role selection or user scope changed during publication")
    leaf = f"{name}.toml"
    target = [item for item in preview["observed"]
              if item["scope"] == "project" and item["name"].casefold() == leaf.casefold()]
    if target_exists:
        if (len(target) != 1 or target[0]["name"] != leaf or target[0]["kind"] != "file"
                or target[0]["hash"] != after["hash"] or target[0]["identity"] != after["stage_identity"]):
            raise RigsmithError("Published role does not match the recorded stage")
    elif target:
        raise RigsmithError("Role destination appeared during publication")
    for item in preview["observed"]:
        if target_exists and item is target[0]:
            continue
        if (item["kind"] != "file" or item["name"].casefold() == leaf.casefold()
                or item["declared_name"].casefold() == name.casefold()):
            raise RigsmithError("A visible role conflicts with the pending publication")


def _verify_selected_payload(manager, project: Path, before: dict, after: dict) -> dict | None:
    if "transition_id" in after:
        inputs = _transition_role_inputs(manager, project, before, after)
        data = inputs["files"].get(before["path"])
        if not isinstance(data, bytes) or digest(data) != after["hash"]:
            raise RigsmithError("Selected candidate role payload changed during publication")
        return inputs
    payloads = manager.project_role_payloads(project)
    settings = manager.project_settings(project)
    inputs = manager.project_role_installation_inputs(project, after["profile"], after["policy"],
                                                      after["release"] if after["policy"] == "pinned" else None)
    data = payloads["files"].get(before["path"])
    if (payloads["release"] != after["release"] or payloads["profile"] != after["profile"]
            or settings["policy"] != after["policy"] or inputs["release"] != after["release"]
            or inputs["profile_hash"] != after["profile_hash"] or not isinstance(data, bytes)
            or digest(data) != after["hash"]):
        raise RigsmithError("Selected role payload changed during publication")
    return None


def _verify_update_observation(project: Path, name: str, before: dict, preview: dict,
                               after: dict, *, target_kind: str) -> None:
    leaf = f"{name}.toml"
    targets = [item for item in preview["observed"]
               if item["scope"] == "project" and item["name"].casefold() == leaf.casefold()]
    if target_kind == "missing":
        if targets:
            raise RigsmithError("Role destination appeared during update")
    else:
        expected_hash = before["receipt"]["hash"] if target_kind == "old" else after["hash"]
        expected_identity = before["receipt"]["identity"] if target_kind == "old" else after["stage_identity"]
        if (len(targets) != 1 or targets[0]["name"] != leaf or targets[0]["kind"] != "file"
                or targets[0]["hash"] != expected_hash or targets[0]["identity"] != expected_identity):
            raise RigsmithError("Role destination does not match the reviewed update")
        if target_kind == "old" and not _matches_held_receipt(project / ".codex" / "agents", leaf, before["receipt"]):
            raise RigsmithError("Owned role identity changed before update")
    for item in preview["observed"]:
        if targets and item is targets[0]:
            continue
        if (item["kind"] != "file" or item["name"].casefold() == leaf.casefold()
                or item["declared_name"].casefold() == name.casefold()):
            raise RigsmithError("A visible role conflicts with the pending update")


def _verify_update_inputs(manager, project: Path, name: str, before: dict, after: dict,
                          *, target_kind: str) -> None:
    inputs = _verify_selected_payload(manager, project, before, after)
    preview = preview_project_roles(manager, project, after["profile"], after["policy"],
                                    after["release"] if after["policy"] == "pinned" else None, _inputs=inputs)
    user_scope = {key: preview[key] for key in ("user_role_root", "client_home_identity", "user_root_identity")}
    if (preview["release"] != after["release"] or preview["profile_hash"] != after["profile_hash"]
            or user_scope != after["user_scope"]
            or [item for item in preview["observed"] if item["scope"] == "user"] != after["user_observed"]):
        raise RigsmithError("Role selection or user scope changed during update")
    _verify_update_observation(project, name, before, preview, after, target_kind=target_kind)


@contextmanager
def _guard_user_roles(after: dict):
    scope = after["user_scope"]
    root = Path(scope["user_role_root"])
    with guard_inspection_root(root) as existing, watch_directory_changes(existing, names_only=existing != root) as verify_watch:
        def verify() -> None:
            verify_watch()
            missing = []
            candidate = root
            while candidate != existing:
                missing.append(candidate)
                candidate = candidate.parent
            for candidate in reversed(missing):
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    continue
                raise RigsmithError("Visible user roles changed during publication")
            home = root.parent
            home_exists = home == existing or home in existing.parents
            if home_exists:
                info = home.lstat()
                home_identity = [str(info.st_dev), str(info.st_ino)]
            else:
                home_identity = None
            if existing == root:
                info = root.lstat()
                root_identity = [str(info.st_dev), str(info.st_ino)]
            else:
                root_identity = None
            observed = _observe_role_files(root, "user", exists=existing == root)
            if (home_identity != scope["client_home_identity"] or root_identity != scope["user_root_identity"]
                    or observed != after["user_observed"]):
                raise RigsmithError("Visible user roles changed during publication")
        verify()
        yield verify
        verify()


def _commit_created_role(manager, project: Path, operation_id: str, after: dict,
                         parent: dict, held: dict, verify_user, verify_sources) -> None:
    leaf = Path(after["destination"]).name
    held["verify"]()
    info = (parent["path"] / leaf).lstat()
    if ([str(info.st_dev), str(info.st_ino)] != after["stage_identity"]
            or list(held["identity"]) != after["stage_handle_identity"]):
        raise RigsmithError("Published role identity differs from its recorded stage")
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row, before, current = _prepared_create(db, operation_id)
        if (current != after or current.get("phase") != "publishing"
                or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
            raise RigsmithError("Native role operation changed before receipt finalization")
        _require_unowned_destination(db, row, parent["path"] / leaf)
        verify_sources()
        if "transition_id" in after:
            _verify_transition_role_action(manager, project, before, after)
        verify_user()
        held["verify"]()
        db.execute("INSERT INTO native_role_receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (row[1], str(project), row[3], str(parent["path"] / leaf), after["release"], after["hash"],
                    str(info.st_dev), str(info.st_ino), json.dumps(list(held["identity"]))))
        complete = dict(after, phase="published")
        changed = db.execute("UPDATE native_role_operations SET after_state=?, state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?",
                             (json.dumps(complete, sort_keys=True), operation_id, row[6]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role operation changed during receipt finalization")
        held["verify"]()


def _require_unowned_destination(db, row: tuple, path: Path) -> None:
    if db.execute("SELECT 1 FROM native_role_receipts WHERE project_id=? AND role_id=?", (row[1], row[3])).fetchone():
        raise RigsmithError("A native role receipt already exists")
    target_key = os.path.normcase(os.path.normpath(str(path)))
    for other in db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) + " FROM native_role_receipts"):
        receipt = _receipt(other, other[0], Path(other[1]))
        if os.path.normcase(os.path.normpath(receipt["destination"])) == target_key:
            raise RigsmithError("Native role destination gained another owner")


def publish_staged_role_create(manager, operation_id: str) -> dict:
    """Publish or recover one recorded CREATE without replacing a destination.

    The caller must supply the reviewed install transaction; this internal
    primitive does not itself establish first-install client consent.
    """
    if os.name != "nt":
        raise RigsmithError("Handle-bound role publication is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            if not _check_schema(db):
                raise RigsmithError("Native role ownership schema is unavailable")
            row, before, after = _prepared_create(db, operation_id)
        if after.get("phase") not in {"staged", "publishing"}:
            raise RigsmithError("Native role stage requires inspection before publication")
        _staged_identity(after)
        project = manager._checked_project_path(Path(row[2]))
        root = project / ".codex" / "agents"
        leaf = f"{row[3]}.toml"
        with ExitStack() as stack:
            verify_sources = stack.enter_context(_guard_project_registration(manager, project, after))
            parent = stack.enter_context(guard_existing_directory(root, allow_create=True, prevent_replacement=True))
            if list(parent["identity"]) != after["root_identity"]:
                raise RigsmithError("Native role root changed before publication")
            entries = [entry.name for entry in root.iterdir()]
            stage_names = [name for name in entries if name.casefold() == after["staging_leaf"].casefold()]
            target_names = [name for name in entries if name.casefold() == leaf.casefold()]
            if (len(stage_names) > 1 or len(target_names) > 1
                    or (stage_names and stage_names[0] != after["staging_leaf"])
                    or (target_names and target_names[0] != leaf)):
                raise RigsmithError("Native role staging or destination has a case-colliding alias")
            staged, target = bool(stage_names), bool(target_names)
            if staged == target or (after["phase"] == "staged" and target):
                raise RigsmithError("Native role staging and destination require inspection")
            _verify_create_inputs(manager, project, row[3], before, after, target_exists=target)
            verify_user = stack.enter_context(_guard_user_roles(after))
            source = leaf if target else after["staging_leaf"]
            held = stack.enter_context(guard_owned_file(parent, source, after["hash"], allow_delete=True))
            info = (root / source).lstat()
            if ([str(info.st_dev), str(info.st_ino)] != after["stage_identity"]
                    or list(held["identity"]) != after["stage_handle_identity"]):
                raise RigsmithError("Native role file does not match its recorded stage")
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current, _, saved = _prepared_create(db, operation_id)
                if current != row or _registered_project(db, manager, project) != (row[1], after["project_receipts"]):
                    raise RigsmithError("Native role operation changed before publication")
                _require_unowned_destination(db, row, root / leaf)
                if after["phase"] == "staged":
                    after = dict(after, phase="publishing")
                    changed = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                                         "AND state='prepared'", (json.dumps(after, sort_keys=True), operation_id, current[6]))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native role operation changed before publication")
            if staged:
                verify_sources()
                _verify_selected_payload(manager, project, before, after)
                rename_guarded_file_no_replace(parent, held, leaf)
            verify_sources()
            _verify_selected_payload(manager, project, before, after)
            _commit_created_role(manager, project, operation_id, after, parent, held, verify_user, verify_sources)
            return {"operation_id": operation_id, "path": str(root / leaf), "hash": after["hash"]}


def _verify_remove_inputs(manager, project: Path, before: dict, after: dict) -> None:
    if "transition_id" in after:
        inputs = _transition_role_inputs(manager, project, before, after)
        if before["path"] in inputs["files"]:
            raise RigsmithError("Candidate role selection changed before removal")
        return
    payloads = manager.project_role_payloads(project)
    settings = manager.project_settings(project)
    inputs = manager.project_role_installation_inputs(project, after["profile"], after["policy"],
                                                      after["release"] if after["policy"] == "pinned" else None)
    if (payloads["release"] != after["release"] or payloads["profile"] != after["profile"]
            or settings["policy"] != after["policy"] or inputs["release"] != after["release"]
            or inputs["profile_hash"] != after["profile_hash"] or before["path"] in payloads["files"]):
        raise RigsmithError("Role selection changed before removal")


def _require_original_role_receipt(db, row: tuple, before: dict, project: Path) -> dict:
    receipt_row = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                             " FROM native_role_receipts WHERE project_id=? AND role_id=?", (row[1], row[3])).fetchone()
    if receipt_row is None:
        raise RigsmithError("Owned role receipt disappeared before removal")
    receipt = _receipt(receipt_row, row[1], project)
    if receipt != before.get("receipt"):
        raise RigsmithError("Owned role receipt changed before removal")
    target_key = os.path.normcase(os.path.normpath(receipt["destination"]))
    for other in db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) + " FROM native_role_receipts"):
        if other == receipt_row:
            continue
        other_receipt = _receipt(other, other[0], Path(other[1]))
        if os.path.normcase(os.path.normpath(other_receipt["destination"])) == target_key:
            raise RigsmithError("Native role destination has another owner")
    return receipt


def _commit_removed_role(manager, project: Path, operation_id: str, after: dict, root: Path,
                         verify_sources, *, target_marked: bool) -> None:
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row, before, current = _prepared_operation(db, operation_id, "REMOVE")
        if (current != after or current.get("phase") != "removing"
                or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
            raise RigsmithError("Native role operation changed before removal finalization")
        _require_original_role_receipt(db, row, before, project)
        verify_sources()
        if "transition_id" in after:
            _verify_transition_role_action(manager, project, before, after)
        if not target_marked and any(entry.name.casefold() == f"{row[3]}.toml".casefold() for entry in root.iterdir()):
            raise RigsmithError("Role destination appeared before removal finalization")
        changed = db.execute("DELETE FROM native_role_receipts WHERE project_id=? AND role_id=?", (row[1], row[3]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role receipt changed during removal")
        completed = dict(after, phase="removed")
        changed = db.execute("UPDATE native_role_operations SET after_state=?, state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?",
                             (json.dumps(completed, sort_keys=True), operation_id, row[6]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role operation changed during removal finalization")


def _delete_held_role(held: dict) -> None:
    held["delete"]()


def remove_prepared_role(manager, operation_id: str) -> dict:
    """Remove or recover a reviewed, unchanged owned role by its held identity.

    This internal step does not authorize enrollment or profile changes. An
    ambiguous or replaced destination remains pending for inspection.
    """
    if os.name != "nt":
        raise RigsmithError("Handle-bound role removal is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            if not _check_schema(db):
                raise RigsmithError("Native role ownership schema is unavailable")
            row, before, after = _prepared_operation(db, operation_id, "REMOVE")
        if after.get("phase") not in {"prepared", "removing"} or after.get("root_phase") not in {"initial", "ready"}:
            raise RigsmithError("Native role removal requires inspection before recovery")
        project = manager._checked_project_path(Path(row[2]))
        root = project / ".codex" / "agents"
        leaf = f"{row[3]}.toml"
        _verify_remove_inputs(manager, project, before, after)
        with ExitStack() as stack:
            verify_sources = stack.enter_context(_guard_project_registration(manager, project, after))
            parent = stack.enter_context(guard_existing_directory(root, allow_create=True, prevent_replacement=True))
            if after["root_phase"] == "initial":
                for path, expected in zip((project / ".codex", root), after["root_state"]):
                    info = path.lstat()
                    if expected["identity"] is None or [str(info.st_dev), str(info.st_ino)] != expected["identity"]:
                        raise RigsmithError("Native role root changed before removal")
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    current, _, saved = _prepared_operation(db, operation_id, "REMOVE")
                    if (current != row or _registered_project(db, manager, project) !=
                            (row[1], after["project_receipts"])):
                        raise RigsmithError("Native role operation changed before removal")
                    _require_original_role_receipt(db, row, before, project)
                    _update_batch_roots(db, row[1], saved, "initial", "ready",
                                        identity=list(parent["identity"]), created=[])
                with manager.connect() as db:
                    row, before, after = _prepared_operation(db, operation_id, "REMOVE")
            if list(parent["identity"]) != after.get("root_identity"):
                raise RigsmithError("Native role root changed before removal")
            names = [entry.name for entry in root.iterdir() if entry.name.casefold() == leaf.casefold()]
            if len(names) > 1 or (names and names[0] != leaf):
                raise RigsmithError("Native role destination has a case-colliding alias")
            if not names and after["phase"] != "removing":
                raise RigsmithError("Owned role disappeared before removal")
            held_guards = stack.enter_context(ExitStack())
            held = None
            if names:
                receipt = before["receipt"]
                held = held_guards.enter_context(guard_owned_file(parent, leaf, receipt["hash"], allow_delete=True))
                info = (root / leaf).lstat()
                if ([str(info.st_dev), str(info.st_ino)] != receipt["identity"]
                        or list(held["identity"]) != receipt["handle_identity"]):
                    raise RigsmithError("Owned role identity changed before removal")
            _verify_remove_inputs(manager, project, before, after)
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                current, _, saved = _prepared_operation(db, operation_id, "REMOVE")
                if current != row or _registered_project(db, manager, project) != (row[1], after["project_receipts"]):
                    raise RigsmithError("Native role operation changed before removal")
                _require_original_role_receipt(db, row, before, project)
                if after["phase"] == "prepared":
                    after = dict(after, phase="removing")
                    changed = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                                         "AND state='prepared'", (json.dumps(after, sort_keys=True), operation_id, current[6]))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native role operation changed before removal")
            if held is not None:
                verify_sources()
                _verify_remove_inputs(manager, project, before, after)
                _delete_held_role(held)
            verify_sources()
            _commit_removed_role(manager, project, operation_id, after, root, verify_sources, target_marked=held is not None)
            held_guards.close()
            parent["verify"]()
            if any(entry.name.casefold() == leaf.casefold() for entry in root.iterdir()):
                raise RigsmithError("Role destination remains after removal; inspect the project before retrying")
            return {"operation_id": operation_id, "path": str(root / leaf), "removed": True}


def _require_updated_role_receipt(db, row: tuple, after: dict, project: Path) -> dict:
    receipt_row = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                             " FROM native_role_receipts WHERE project_id=? AND role_id=?", (row[1], row[3])).fetchone()
    if receipt_row is None:
        raise RigsmithError("Updated role receipt is unavailable")
    receipt = _receipt(receipt_row, row[1], project)
    if (receipt["release"] != after["release"] or receipt["hash"] != after["hash"]
            or receipt["identity"] != after["stage_identity"]
            or receipt["handle_identity"] != after["stage_handle_identity"]):
        raise RigsmithError("Updated role receipt differs from the recorded stage")
    target_key = os.path.normcase(os.path.normpath(receipt["destination"]))
    for other in db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) + " FROM native_role_receipts"):
        if other == receipt_row:
            continue
        item = _receipt(other, other[0], Path(other[1]))
        if os.path.normcase(os.path.normpath(item["destination"])) == target_key:
            raise RigsmithError("Native role destination has another owner")
    return receipt


def _transition_role_update(manager, project: Path, operation_id: str, after: dict, phase: str) -> dict:
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row, before, current = _prepared_operation(db, operation_id, "UPDATE")
        if (current != after or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
            raise RigsmithError("Native role update changed during transition")
        if after["phase"] == "staged" and phase == "replacing":
            _require_original_role_receipt(db, row, before, project)
        elif after["phase"] == "cleanup" and phase == "cleaning":
            _require_updated_role_receipt(db, row, after, project)
        else:
            raise RigsmithError("Invalid native role update transition")
        changed_state = dict(after, phase=phase)
        changed = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                             "AND state='prepared'", (json.dumps(changed_state, sort_keys=True), operation_id, row[6]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role update changed during transition")
    return changed_state


def _commit_role_update(manager, project: Path, operation_id: str, after: dict,
                        parent: dict, old: dict, new: dict, verify_user, verify_sources) -> dict:
    leaf = Path(after["destination"]).name
    new_info = (parent["path"] / leaf).lstat()
    old_info = (parent["path"] / after["backup_leaf"]).lstat()
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row, before, current = _prepared_operation(db, operation_id, "UPDATE")
        if (current != after or after["phase"] != "replacing"
                or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
            raise RigsmithError("Native role update changed before receipt finalization")
        receipt = _require_original_role_receipt(db, row, before, project)
        if ([str(old_info.st_dev), str(old_info.st_ino)] != receipt["identity"]
                or list(old["identity"]) != receipt["handle_identity"]
                or [str(new_info.st_dev), str(new_info.st_ino)] != after["stage_identity"]
                or list(new["identity"]) != after["stage_handle_identity"]):
            raise RigsmithError("Native role update identities changed before finalization")
        verify_sources()
        if "transition_id" in after:
            _verify_transition_role_action(manager, project, before, after)
        verify_user()
        old["verify"]()
        new["verify"]()
        changed = db.execute("UPDATE native_role_receipts SET release_id=?, content_hash=?, file_dev=?, file_ino=?, "
                             "handle_identity=? WHERE project_id=? AND role_id=?",
                             (after["release"], after["hash"], str(new_info.st_dev), str(new_info.st_ino),
                              json.dumps(list(new["identity"])), row[1], row[3]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role receipt changed during update")
        result = dict(after, phase="cleanup")
        changed = db.execute("UPDATE native_role_operations SET after_state=? WHERE id=? AND after_state=? "
                             "AND state='prepared'", (json.dumps(result, sort_keys=True), operation_id, row[6]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role update changed during receipt finalization")
        old["verify"]()
        new["verify"]()
    return result


def _finish_role_update(manager, project: Path, operation_id: str, after: dict,
                        parent: dict, new: dict, verify_user, verify_sources, *, backup_marked: bool) -> None:
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row, before, current = _prepared_operation(db, operation_id, "UPDATE")
        if (current != after or after["phase"] != "cleaning"
                or _registered_project(db, manager, project) != (row[1], after["project_receipts"])):
            raise RigsmithError("Native role update changed before cleanup finalization")
        _require_updated_role_receipt(db, row, after, project)
        if not backup_marked and any(entry.name.casefold() == after["backup_leaf"].casefold()
                                     for entry in parent["path"].iterdir()):
            raise RigsmithError("Native role backup appeared before cleanup finalization")
        verify_sources()
        if "transition_id" in after:
            _verify_transition_role_action(manager, project, before, after)
        verify_user()
        new["verify"]()
        completed = dict(after, phase="updated")
        changed = db.execute("UPDATE native_role_operations SET after_state=?, state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?",
                             (json.dumps(completed, sort_keys=True), operation_id, row[6]))
        if changed.rowcount != 1:
            raise RigsmithError("Native role update changed during cleanup finalization")


def publish_staged_role_update(manager, operation_id: str) -> dict:
    """Publish or recover a reviewed UPDATE while preserving its owned backup."""
    if os.name != "nt":
        raise RigsmithError("Handle-bound role update is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            if not _check_schema(db):
                raise RigsmithError("Native role ownership schema is unavailable")
            row, before, after = _prepared_operation(db, operation_id, "UPDATE")
        if after.get("phase") not in {"staged", "replacing", "cleanup", "cleaning"}:
            raise RigsmithError("Native role update requires inspection before recovery")
        _staged_identity(after)
        project = manager._checked_project_path(Path(row[2]))
        root = project / ".codex" / "agents"
        leaf = f"{row[3]}.toml"
        with ExitStack() as stack:
            verify_sources = stack.enter_context(_guard_project_registration(manager, project, after))
            parent = stack.enter_context(guard_existing_directory(root, allow_create=True, prevent_replacement=True))
            if list(parent["identity"]) != after["root_identity"]:
                raise RigsmithError("Native role root changed before update")
            entries = [entry.name for entry in root.iterdir()]
            groups = [[name for name in entries if name.casefold() == expected.casefold()]
                      for expected in (leaf, after["staging_leaf"], after["backup_leaf"])]
            if any(len(group) > 1 or (group and group[0] != expected)
                   for group, expected in zip(groups, (leaf, after["staging_leaf"], after["backup_leaf"]))):
                raise RigsmithError("Native role update has a case-colliding alias")
            target, staged, backup = map(bool, groups)
            phase = after["phase"]
            if phase in {"staged", "replacing"}:
                if target and staged and not backup:
                    target_kind = "old"
                elif not target and staged and backup:
                    target_kind = "missing"
                elif target and not staged and backup:
                    target_kind = "new"
                else:
                    raise RigsmithError("Native role update files require inspection")
                if phase == "staged" and target_kind != "old":
                    raise RigsmithError("Native role update changed before replacement")
            else:
                if not target or staged or (not backup and phase != "cleaning"):
                    raise RigsmithError("Native role update cleanup requires inspection")
                target_kind = "new"
            _verify_update_inputs(manager, project, row[3], before, after, target_kind=target_kind)
            verify_user = stack.enter_context(_guard_user_roles(after))
            file_guards = stack.enter_context(ExitStack())
            old = None
            if target_kind == "old" or backup:
                old_name = leaf if target_kind == "old" else after["backup_leaf"]
                old = file_guards.enter_context(guard_owned_file(parent, old_name, before["receipt"]["hash"],
                                                                 allow_delete=True))
                old_info = (root / old_name).lstat()
                if ([str(old_info.st_dev), str(old_info.st_ino)] != before["receipt"]["identity"]
                        or list(old["identity"]) != before["receipt"]["handle_identity"]):
                    raise RigsmithError("Owned role backup identity changed during update")
            new_name = after["staging_leaf"] if staged else leaf
            new = file_guards.enter_context(guard_owned_file(parent, new_name, after["hash"], allow_delete=True))
            new_info = (root / new_name).lstat()
            if ([str(new_info.st_dev), str(new_info.st_ino)] != after["stage_identity"]
                    or list(new["identity"]) != after["stage_handle_identity"]):
                raise RigsmithError("New role file differs from its recorded stage")
            if phase == "staged":
                after = _transition_role_update(manager, project, operation_id, after, "replacing")
            if after["phase"] == "replacing":
                verify_sources()
                _verify_selected_payload(manager, project, before, after)
                if target_kind == "old":
                    rename_guarded_file_no_replace(parent, old, after["backup_leaf"])
                    verify_sources()
                    _verify_selected_payload(manager, project, before, after)
                if staged:
                    rename_guarded_file_no_replace(parent, new, leaf)
                verify_sources()
                _verify_selected_payload(manager, project, before, after)
                after = _commit_role_update(manager, project, operation_id, after, parent, old, new, verify_user, verify_sources)
            if after["phase"] == "cleanup":
                after = _transition_role_update(manager, project, operation_id, after, "cleaning")
            if old is not None:
                verify_sources()
                _verify_selected_payload(manager, project, before, after)
                _delete_held_role(old)
            verify_sources()
            _finish_role_update(manager, project, operation_id, after, parent, new, verify_user, verify_sources,
                                backup_marked=old is not None)
            file_guards.close()
            parent["verify"]()
            if any(item.name.casefold() == after["backup_leaf"].casefold() for item in root.iterdir()):
                raise RigsmithError("Role backup remains after update; inspect before retrying")
            return {"operation_id": operation_id, "path": str(root / leaf), "hash": after["hash"]}


def resume_transition_role_batch(manager, transition_id: str, reviewed: dict) -> dict:
    """Resume exactly one attempted role batch from its parent release journal.

    Unrecorded stages and directories remain pending for inspection. This
    primitive never publishes the active release pointer or completes the
    parent transition.
    """
    from .native_lifecycle import verify_transition_role

    with manager.lock():
        verify_transition_role(manager, transition_id, reviewed)
        project = manager._checked_project_path(Path(reviewed["project"]))
        expected = {item["name"]: item for item in reviewed["actions"]
                    if item["action"] in {"CREATE", "UPDATE", "REMOVE"}}

        def read_batch() -> list[tuple]:
            database = manager.root / "state.db"
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if not _check_schema(db):
                    return []
                if not _check_transition_link_schema(db):
                    if db.execute("SELECT 1 FROM native_role_operations WHERE state='prepared' LIMIT 1").fetchone():
                        raise RigsmithError("Unlinked native role operations require inspection")
                    return []
                rows = db.execute("SELECT o.id, o.role_id, o.action, o.before_state, o.after_state, o.state, "
                                  "l.review_revision FROM native_role_operations o "
                                  "JOIN native_role_transition_links l ON l.operation_id=o.id "
                                  "WHERE l.transition_id=? AND o.project_id=? ORDER BY o.id",
                                  (transition_id, reviewed["project_id"])).fetchall()
                if db.execute("SELECT 1 FROM native_role_transition_links l LEFT JOIN native_role_operations o "
                              "ON o.id=l.operation_id WHERE l.transition_id=? AND o.id IS NULL LIMIT 1",
                              (transition_id,)).fetchone():
                    raise RigsmithError("Native role transition has an orphaned operation link")
                if db.execute("SELECT 1 FROM native_role_operations o LEFT JOIN native_role_transition_links l "
                              "ON l.operation_id=o.id WHERE o.state='prepared' "
                              "AND (l.transition_id IS NULL OR l.transition_id<>? OR o.project_id<>?) LIMIT 1",
                              (transition_id, reviewed["project_id"])).fetchone():
                    raise RigsmithError("Another native role batch requires inspection")
                return rows

        rows = read_batch()
        if not rows and expected:
            prepare_role_operations(manager, reviewed, _transition_id=transition_id)
            rows = read_batch()
        try:
            batch = []
            for operation_id, name, action, before_json, after_json, state, revision in rows:
                before, after = json.loads(before_json), json.loads(after_json)
                if (name not in expected or before != expected[name] or action != before["action"]
                        or revision != reviewed["revision"] or not isinstance(after, dict)
                        or after.get("transition_id") != transition_id or after.get("review_revision") != revision
                        or after.get("hash") != before["after"] or after.get("release") != reviewed["release"]
                        or state not in {"prepared", "completed"}):
                    raise ValueError("operation differs from review")
                if state == "completed" and after.get("phase") != {"CREATE": "published", "UPDATE": "updated",
                                                                      "REMOVE": "removed"}[action]:
                    raise ValueError("invalid completed operation")
                batch.append((operation_id, name, action, after, state))
            if (len(batch) != len(expected) or {item[1] for item in batch} != set(expected)
                    or (batch and len({item[3].get("batch_id") for item in batch}) != 1)):
                raise ValueError("incomplete or duplicate batch")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RigsmithError("Native role batch differs from the recorded release review") from exc

        for operation_id, _, action, after, state in batch:
            if state == "completed":
                continue
            phase, root_phase = after.get("phase"), after.get("root_phase")
            if action in {"CREATE", "UPDATE"}:
                if phase == "prepared" and root_phase in {"initial", "ready"}:
                    (stage_prepared_role_create if action == "CREATE" else stage_prepared_role_update)(manager, operation_id)
                elif phase not in ({"staged", "publishing"} if action == "CREATE"
                                   else {"staged", "replacing", "cleanup", "cleaning"}):
                    raise RigsmithError("Native role stage has an unrecorded identity; inspect the release journal")
                (publish_staged_role_create if action == "CREATE" else publish_staged_role_update)(manager, operation_id)
            else:
                if phase not in {"prepared", "removing"} or root_phase not in {"initial", "ready"}:
                    raise RigsmithError("Native role removal requires inspection before recovery")
                remove_prepared_role(manager, operation_id)

        verify_transition_role(manager, transition_id, reviewed)
        projection = reviewed["projection"]
        fresh = plan_candidate_roles(manager, project, projection["candidate_release"], enabled=projection["enabled"])
        desired = {item["name"]: item["after"] for item in reviewed["actions"] if item["after"] is not None}
        if (fresh["project_id"] != reviewed["project_id"] or fresh["projection"] != projection
                or fresh["project_receipts"] != reviewed["project_receipts"]
                or {item["name"]: item["after"] for item in fresh["actions"]} != desired
                or any(item["action"] != "KEEP" or item["receipt"]["release"] != fresh["release"]
                       for item in fresh["actions"])):
            raise RigsmithError("Native role batch is not synchronized with the reviewed release")
        original = reviewed["observation"]
        current = fresh["observation"]
        scope_keys = ("user_role_root", "client_home_identity", "user_root_identity")
        if (any(original[key] != current[key] for key in scope_keys)
                or [item for item in original["observed"] if item["scope"] == "user"] !=
                   [item for item in current["observed"] if item["scope"] == "user"]):
            raise RigsmithError("Visible user roles changed since the release review")
        verify_transition_role(manager, transition_id, reviewed)
        return {"project": str(project), "project_id": reviewed["project_id"],
                "release": fresh["release"], "operations": [item[0] for item in batch], "state": "synchronized"}


def _check_completed_transition_role_records(db, transition_id: str, reviewed: dict) -> None:
    expected = {item["name"]: item for item in reviewed["actions"]
                if item["action"] in {"CREATE", "UPDATE", "REMOVE"}}
    if not _check_schema(db):
        if expected:
            raise RigsmithError("Completed native role operations are unavailable")
        return
    if db.execute("SELECT 1 FROM native_role_operations WHERE state='prepared' LIMIT 1").fetchone():
        raise RigsmithError("Native role operations remain pending before release publication")
    if not _check_transition_link_schema(db):
        if expected:
            raise RigsmithError("Completed native role transition links are unavailable")
        return
    if db.execute("SELECT 1 FROM native_role_transition_links l LEFT JOIN native_role_operations o "
                  "ON o.id=l.operation_id WHERE l.transition_id=? AND o.id IS NULL LIMIT 1",
                  (transition_id,)).fetchone():
        raise RigsmithError("Native role transition has an orphaned operation link")
    rows = db.execute("SELECT o.role_id, o.action, o.before_state, o.after_state, o.state, l.review_revision "
                      "FROM native_role_operations o JOIN native_role_transition_links l ON l.operation_id=o.id "
                      "WHERE l.transition_id=? AND o.project_id=? ORDER BY o.id",
                      (transition_id, reviewed["project_id"])).fetchall()
    try:
        seen, batches = set(), set()
        for name, action, before_json, after_json, state, revision in rows:
            before, after = json.loads(before_json), json.loads(after_json)
            if (name in seen or name not in expected or before != expected[name] or action != before["action"]
                    or revision != reviewed["revision"] or not isinstance(after, dict)
                    or after.get("transition_id") != transition_id or after.get("review_revision") != revision
                    or after.get("hash") != before["after"] or after.get("release") != reviewed["release"]
                    or state != "completed" or after.get("phase") != {"CREATE": "published", "UPDATE": "updated",
                                                                          "REMOVE": "removed"}[action]):
                raise ValueError("completed operation differs from review")
            seen.add(name)
            batches.add(after.get("batch_id"))
        if seen != set(expected) or (rows and (len(batches) != 1 or None in batches)):
            raise ValueError("completed role batch is incomplete")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RigsmithError("Completed native role batch differs from the release review") from exc


@contextmanager
def guard_completed_transition_roles(manager, transition_id: str, reviewed: dict):
    """Hold verified role files and sources while the parent publishes its pointer."""
    from .native_lifecycle import _discovery_choices, verify_completed_transition_role

    entry = verify_completed_transition_role(manager, transition_id, reviewed)
    project = manager._checked_project_path(Path(reviewed["project"]))
    projection = reviewed["projection"]
    fresh = plan_candidate_roles(manager, project, projection["candidate_release"], enabled=projection["enabled"])
    desired = {item["name"]: item["after"] for item in reviewed["actions"] if item["after"] is not None}
    if (fresh["project_id"] != reviewed["project_id"] or fresh["projection"] != projection
            or fresh["project_receipts"] != reviewed["project_receipts"]
            or {item["name"]: item["after"] for item in fresh["actions"]} != desired
            or any(item["action"] != "KEEP" or item["receipt"]["release"] != fresh["release"]
                   for item in fresh["actions"])):
        raise RigsmithError("Completed native roles do not match the reviewed release")
    original, observed = reviewed["observation"], fresh["observation"]
    scope_keys = ("user_role_root", "client_home_identity", "user_root_identity")
    user_observed = [item for item in original["observed"] if item["scope"] == "user"]
    if (any(original[key] != observed[key] for key in scope_keys)
            or user_observed != [item for item in observed["observed"] if item["scope"] == "user"]):
        raise RigsmithError("Visible user roles changed since the release review")
    with ExitStack() as stack:
        config = stack.enter_context(guard_existing_directory(project / ".rigsmith", prevent_replacement=True))
        project_files = [stack.enter_context(guard_owned_file(config, name, reviewed["project_receipts"][name],
                                                               allow_delete=False, prevent_replacement=True))
                         for name in ("project.json", "RIGSMITH.md")]
        source_checks = []
        if projection["settings"].get("profile_snapshot") is None:
            release = manager.release(fresh["release"])
            for path, reserve in ((release / "profiles" / f"{fresh['profile']}.json", False),
                                  (manager.root / "profiles" / f"{fresh['profile']}.json", True)):
                source_checks.append(stack.enter_context(_guard_profile_source(path, reserve_absent=reserve)))
        user = {"user_scope": {key: original[key] for key in scope_keys}, "user_observed": user_observed}
        verify_user = stack.enter_context(_guard_user_roles(user))
        held = []
        if fresh["actions"]:
            root = stack.enter_context(guard_existing_directory(project / ".codex" / "agents", prevent_replacement=True))
            for action in fresh["actions"]:
                receipt = action["receipt"]
                item = stack.enter_context(guard_owned_file(root, f"{action['name']}.toml", action["after"],
                                                            allow_delete=False, prevent_replacement=True))
                info = (root["path"] / f"{action['name']}.toml").lstat()
                if ([str(info.st_dev), str(info.st_ino)] != receipt["identity"]
                        or list(item["identity"]) != receipt["handle_identity"]):
                    raise RigsmithError("Completed native role identity changed before release publication")
                held.append(item)
        expected_receipts = {item["name"]: item["receipt"] for item in fresh["actions"]}

        def verify(db) -> None:
            manager.verify_release(projection["candidate_release"])
            if fresh["release"] != projection["candidate_release"]:
                manager.verify_release(fresh["release"])
            if _registered_project(db, manager, project) != (reviewed["project_id"], reviewed["project_receipts"]):
                raise RigsmithError("Project registration changed before role release publication")
            if _discovery_choices(db).get(reviewed["project_id"]) != entry["choice"]:
                raise RigsmithError("Project role selection changed before release publication")
            if _check_schema(db):
                rows = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                                  " FROM native_role_receipts WHERE project_id=? ORDER BY role_id",
                                  (reviewed["project_id"],)).fetchall()
                actual = {_receipt(row, reviewed["project_id"], project)["role_id"]:
                          _receipt(row, reviewed["project_id"], project) for row in rows}
            else:
                actual = {}
            if actual != expected_receipts:
                raise RigsmithError("Native role receipts changed before release publication")
            _check_completed_transition_role_records(db, transition_id, reviewed)
            for item in project_files + held:
                item["verify"]()
            for check in source_checks:
                check()
            verify_user()
            verify_completed_transition_role(manager, transition_id, reviewed)

        yield verify


def inspect_role_recovery(manager, project: Path) -> dict:
    """Describe pending role operations without creating or changing state."""
    project = manager._checked_project_path(project)
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        raise RigsmithError("Project registration identity is unavailable")
    with guard_inspection_root(project / ".rigsmith") as existing:
        if existing != project / ".rigsmith":
            raise RigsmithError("Project registration identity is unavailable")
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                project_id, receipts = _registered_project(db, manager, project)
                if not _check_schema(db):
                    return {"project": str(project), "project_id": project_id, "operations": []}
                rows = db.execute("SELECT id, role_id, action, after_state, state FROM native_role_operations "
                                  "WHERE project_id=? AND COALESCE(state, '') NOT IN ('completed', 'cancelled') ORDER BY id",
                                  (project_id,)).fetchall()
                operations = []
                for operation_id, name, action, encoded, state in rows:
                    if action == "CREATE" and state == "prepared":
                        row, _, after = _prepared_create(db, operation_id)
                        if row[1] != project_id or row[2] != str(project):
                            raise RigsmithError("Pending role operation has a different project identity")
                        phase, root_phase = after.get("phase"), after.get("root_phase")
                        if after["project_receipts"] != receipts:
                            next_action = "Restore or review the changed project registration before recovery."
                        elif root_phase == "creating":
                            next_action = "Inspect the role directories and journal; preserve entries with unrecorded identities."
                        elif phase == "staging":
                            next_action = "Inspect the stage and journal; preserve it because its identity was not recorded."
                        elif phase in {"staged", "publishing"}:
                            _staged_identity(after)
                            next_action = "Resume the recorded create with publish_staged_role_create; it rechecks identity and conflicts."
                        elif phase == "prepared" and root_phase == "initial":
                            next_action = "Resume staging or cancel an unchanged batch with recover_unstarted_role_operations."
                        elif phase == "prepared" and root_phase == "ready":
                            next_action = "Resume staging with stage_prepared_role_create after reviewing the batch."
                        else:
                            next_action = "Inspect the pending operation and preserve its files before taking action."
                        if "transition_id" in after:
                            next_action = "Preserve this batch and resume its reviewed release transition when role publication is available."
                        operations.append({"id": operation_id, "role": name, "action": action,
                                           "phase": phase, "root_phase": root_phase,
                                           "stage": str(project / ".codex" / "agents" / after["staging_leaf"]),
                                           "destination": str(project / ".codex" / "agents" / f"{name}.toml"),
                                           "next_action": next_action})
                    elif action == "REMOVE" and state == "prepared":
                        row, _, after = _prepared_operation(db, operation_id, "REMOVE")
                        if row[1] != project_id or row[2] != str(project):
                            raise RigsmithError("Pending role operation has a different project identity")
                        if after["project_receipts"] != receipts:
                            next_action = "Restore or review the changed project registration before recovery."
                        elif after.get("phase") in {"prepared", "removing"} and after.get("root_phase") in {"initial", "ready"}:
                            next_action = "Resume the recorded removal with remove_prepared_role; it rechecks ownership and identity."
                        else:
                            next_action = "Inspect the pending removal and preserve its files before taking action."
                        if "transition_id" in after:
                            next_action = "Preserve this batch and resume its reviewed release transition when role publication is available."
                        operations.append({"id": operation_id, "role": name, "action": action,
                                           "phase": after.get("phase"), "root_phase": after.get("root_phase"),
                                           "destination": str(project / ".codex" / "agents" / f"{name}.toml"),
                                           "next_action": next_action})
                    elif action == "UPDATE" and state == "prepared":
                        row, _, after = _prepared_operation(db, operation_id, "UPDATE")
                        if row[1] != project_id or row[2] != str(project):
                            raise RigsmithError("Pending role operation has a different project identity")
                        phase, root_phase = after.get("phase"), after.get("root_phase")
                        if after["project_receipts"] != receipts:
                            next_action = "Restore or review the changed project registration before recovery."
                        elif root_phase == "creating":
                            next_action = "Inspect the role directories and journal; preserve entries with unrecorded identities."
                        elif phase == "staging":
                            next_action = "Inspect the stage and journal; preserve it because its identity was not recorded."
                        elif phase in {"staged", "replacing", "cleanup", "cleaning"}:
                            _staged_identity(after)
                            next_action = "Resume the recorded update with publish_staged_role_update; it rechecks both file identities."
                        elif phase == "prepared" and root_phase == "initial":
                            next_action = "Resume staging or cancel an unchanged batch with recover_unstarted_role_operations."
                        elif phase == "prepared" and root_phase == "ready":
                            next_action = "Resume staging with stage_prepared_role_update after reviewing the batch."
                        else:
                            next_action = "Inspect the pending operation and preserve its files before taking action."
                        if "transition_id" in after:
                            next_action = "Preserve this batch and resume its reviewed release transition when role publication is available."
                        operations.append({"id": operation_id, "role": name, "action": action,
                                           "phase": phase, "root_phase": root_phase,
                                           "stage": str(project / ".codex" / "agents" / after["staging_leaf"]),
                                           "backup": str(project / ".codex" / "agents" / after["backup_leaf"]),
                                           "destination": str(project / ".codex" / "agents" / f"{name}.toml"),
                                           "next_action": next_action})
                    else:
                        operations.append({"id": operation_id, "role": name, "action": action,
                                           "phase": state, "next_action":
                                           "Inspect the operation; only unstarted update and removal cancellation is implemented."})
                return {"project": str(project), "project_id": project_id, "operations": operations}
        except (sqlite3.Error, OSError, KeyError, TypeError, ValueError) as exc:
            raise RigsmithError("Cannot inspect pending native role recovery safely") from exc


def recover_unstarted_role_operations(manager, project: Path) -> list[str]:
    """Cancel only prepared role operations proven not to have started.

    This deliberately leaves staged, published, changed or malformed work
    pending for a later recovery implementation or explicit inspection.
    """
    with manager.lock():
        project = manager._checked_project_path(project)
        database = manager.root / "state.db"
        check_path(manager.root, database)
        if not database.is_file():
            raise RigsmithError("Project registration identity is unavailable")
        config = project / ".rigsmith"
        root = project / ".codex" / "agents"
        with guard_inspection_root(config) as config_existing, guard_inspection_root(root) as root_existing:
            if config_existing != config:
                raise RigsmithError("Project registration identity is unavailable")
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                project_id, _ = _registered_project(db, manager, project)
                if not _check_schema(db):
                    return []
                if db.execute("SELECT 1 FROM native_role_operations WHERE project_id=? AND "
                              "COALESCE(state, '') NOT IN ('prepared', 'completed', 'cancelled') LIMIT 1",
                              (project_id,)).fetchone():
                    raise RigsmithError("Native role operation has an unsupported state; inspect it before recovery")
                rows = db.execute("SELECT id, project_id, project_path, role_id, action, before_state, after_state, state "
                                  "FROM native_role_operations WHERE project_id=? AND state='prepared' ORDER BY id",
                                  (project_id,)).fetchall()
                entries = ({item.name.casefold() for item in root.iterdir()} if root_existing == root else set())
                for operation_id, owner, path, name, action, before_json, after_json, state in rows:
                    try:
                        before, after = json.loads(before_json), json.loads(after_json)
                        link = (db.execute("SELECT 1 FROM native_role_transition_links WHERE operation_id=?", (operation_id,)).fetchone()
                                if _check_transition_link_schema(db) else None)
                        if link is not None or (isinstance(after, dict) and "transition_id" in after):
                            raise RigsmithError("Candidate role operations require their parent release recovery")
                        if (not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                                or owner != project_id or path != str(project) or not isinstance(name, str)
                                or not _ROLE_ID.fullmatch(name) or len(name) > 64
                                or action not in {"CREATE", "UPDATE", "REMOVE"} or state != "prepared"
                                or not isinstance(before, dict) or not isinstance(after, dict)
                                or before.get("name") != name or before.get("action") != action
                                or before.get("path") != f".codex/agents/{name}.toml"
                                or after.get("destination") != before["path"] or after.get("hash") != before.get("after")
                                or after.get("phase") != "prepared"
                                or after.get("root_phase", "initial") != "initial"
                                or after.get("staging_leaf") != f".rigsmith-role-{operation_id}.stage"
                                or after.get("backup_leaf") != f".rigsmith-role-{operation_id}.backup"
                                or not isinstance(after.get("review_revision"), str)
                                or not _HASH.fullmatch(after["review_revision"])
                                or not isinstance(after.get("release"), str) or not _HASH.fullmatch(after["release"])
                                or (action in {"CREATE", "UPDATE"} and
                                    (not isinstance(after.get("hash"), str) or not _HASH.fullmatch(after["hash"])))
                                or (action == "REMOVE" and after.get("hash") is not None)):
                            raise ValueError("invalid operation")
                        if after["staging_leaf"].casefold() in entries:
                            raise RigsmithError(f"Role staging exists; inspect pending operation {operation_id}")
                        if after["backup_leaf"].casefold() in entries:
                            raise RigsmithError(f"Role backup exists; inspect pending operation {operation_id}")
                        receipt_row = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                                                 " FROM native_role_receipts WHERE project_id=? AND role_id=?",
                                                 (project_id, name)).fetchone()
                        if action == "CREATE":
                            if (before.get("receipt") is not None or before.get("before") is not None
                                    or receipt_row is not None or f"{name}.toml".casefold() in entries):
                                raise RigsmithError(f"Role destination changed; inspect pending operation {operation_id}")
                        else:
                            if (receipt_row is None or _receipt(receipt_row, project_id, project) != before.get("receipt")
                                    or not _matches_held_receipt(root, f"{name}.toml", before["receipt"])):
                                raise RigsmithError(f"Owned role changed; inspect pending operation {operation_id}")
                    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                        raise RigsmithError(f"Cannot safely recover pending role operation {operation_id}") from exc
                for operation_id, _, _, _, _, before_json, after_json, _ in rows:
                    changed = db.execute("UPDATE native_role_operations SET state='cancelled' "
                                         "WHERE id=? AND state='prepared' AND before_state=? AND after_state=?",
                                         (operation_id, before_json, after_json))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native role operation changed during recovery")
                return [row[0] for row in rows]
