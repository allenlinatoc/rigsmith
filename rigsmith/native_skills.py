"""Verified package inputs for native skill registration.

This module is deliberately independent of the CLI and dashboard so that both
can use the same registration engine.  It does not publish anything on import.
"""

from __future__ import annotations

import re
import os
import stat
import json
import sqlite3
import uuid
from contextvars import ContextVar
from contextlib import ExitStack, closing, contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

_PROJECT_REMOVAL_SKILL_GUARD_VERSION = 4
_project_removal_skill_scope = ContextVar("project_removal_skill_scope", default=None)

from .core import Manager, RigsmithError, check_path, digest, exclusive_write, json_bytes, validate_profile_files
from .native_paths import (create_directory_exclusive, create_file_exclusive, create_file_guarded, delete_empty_directory, guard_existing_directory,
                           guard_inspection_root,
                           guard_or_create_directory, guard_owned_file, guard_owned_link, rename_directory_no_replace,
                           rename_guarded_file_no_replace, volume_is_read_only, set_directory_junction)


_SKILL_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?\Z", re.I)


def _native_mutation_available() -> bool:
    """Whether the current platform has the guarded mutation implementation."""
    return os.name == "nt"


def codex_user_skill_root(manager: Manager) -> Path:
    """Use the verified compatibility root for this runtime or isolated home."""
    override = os.environ.get("CODEX_HOME") if manager.home == Path.home().resolve() else None
    base = Path(override).expanduser() if override else manager.home / ".codex"
    if not base.is_absolute() or ".." in base.parts:
        raise RigsmithError("CODEX_HOME must be an absolute path without parent traversal")
    return base / "skills"


def initialize_project_backup_schema(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS native_skill_project_backups ("
               "backup_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, relative_path TEXT NOT NULL, origin TEXT NOT NULL)")


def initialize_registration_schema(manager: Manager) -> None:
    """Create separate native-registration tables under the shared operation lock.

    Existing launcher tables are intentionally left intact: old releases use
    positional inserts into them.  Read-only previews must not call this.
    """
    with manager.lock():
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_intents ("
                       "id TEXT PRIMARY KEY, client TEXT NOT NULL, scope TEXT NOT NULL, "
                       "project_id TEXT, project_path TEXT, selection TEXT NOT NULL, "
                       "requested_strategy TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_destinations ("
                       "destination_key TEXT PRIMARY KEY, parent TEXT NOT NULL, leaf TEXT NOT NULL, "
                       "scope TEXT NOT NULL, project_id TEXT, release TEXT NOT NULL, version TEXT NOT NULL, "
                       "skills TEXT NOT NULL, strategy TEXT NOT NULL, identity TEXT NOT NULL, "
                       "backup TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_consumers ("
                       "intent_id TEXT NOT NULL, destination_key TEXT NOT NULL, "
                       "PRIMARY KEY(intent_id, destination_key))")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_operations ("
                       "id TEXT PRIMARY KEY, destination_key TEXT NOT NULL, action TEXT NOT NULL, "
                       "before_state TEXT, after_state TEXT, backup TEXT, state TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_mirrors ("
                       "release TEXT PRIMARY KEY, path TEXT NOT NULL, root_identity TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_policies ("
                       "intent_id TEXT PRIMARY KEY, selection TEXT NOT NULL, remove_stale INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS native_skill_repairs ("
                       "id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, destination_key TEXT NOT NULL, "
                       "original_receipt TEXT NOT NULL, revision TEXT NOT NULL)")
            initialize_project_backup_schema(db)


def _journal_intent_context(context: dict, fresh: dict) -> None:
    """Bind a batch to the full intent seen in its reviewed preview."""
    matches = [list(row) for row in fresh["ownership_state"]["intents"]
               if tuple(row[1:4]) == (context["client"], context["scope"], context["project_id"])]
    if len(matches) > 1 or (matches and matches[0][0] != context["intent_id"]):
        raise RigsmithError("Native registration intent changed during preparation")
    context["expected_intent"] = matches[0] if matches else None
    context["intent_batch"] = uuid.uuid4().hex


@contextmanager
def _authorize_project_removal_skill(parent: dict, operation_id: str, verify_parent, verify_roles):
    """Authorize one parent-bound operation only while its external guards are held."""
    token = _project_removal_skill_scope.set((parent, operation_id, verify_parent, verify_roles))
    try:
        yield
    finally:
        _project_removal_skill_scope.reset(token)


def _check_journaled_intent(db, context: dict, operation_id: str) -> None:
    """Reject intent changes not made by an earlier completed operation in this batch."""
    removal_state = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                               "AND name='native_project_removal_state'").fetchone()
    pending = removal_state and db.execute(
        "SELECT id, review_revision, state FROM native_project_removal_state WHERE state<>'cancelled' ORDER BY id").fetchall()
    if context.get("project_removal_id") is not None or pending:
        scope = _project_removal_skill_scope.get()
        if scope is None:
            raise RigsmithError("Project removal skill operations require parent recovery")
        parent, approved_id, verify_parent, verify_roles = scope
        from .project_removal import _validated_skill_batches

        if (pending != [(parent["id"], parent["review"]["revision"], "roles_completed")]
                or approved_id != operation_id or context.get("project_removal_id") != parent["id"]
                or context.get("project_removal_revision") != parent["review"]["revision"]):
            raise RigsmithError("Project removal skill authorization changed")
        batches = _validated_skill_batches(db, parent)
        if operation_id not in batches.get(context.get("intent_id"), []):
            raise RigsmithError("Native skill operation is not bound to the project removal")
        verify_parent()
        verify_roles(db)
    prior = context.get("expected_intent", False)
    batch = context.get("intent_batch")
    if ((prior is not None and (not isinstance(prior, list) or len(prior) != 7))
            or not isinstance(batch, str) or not re.fullmatch(r"[0-9a-f]{32}", batch)):
        raise RigsmithError("Native operation lacks reviewed intent evidence")
    rows = db.execute("SELECT id, client, scope, project_id, project_path, selection, requested_strategy "
                      "FROM native_skill_intents WHERE client=? AND scope=? AND project_id IS ?",
                      (context["client"], context["scope"], context["project_id"])).fetchall()
    current = list(rows[0]) if len(rows) == 1 else None
    if len(rows) > 1:
        raise RigsmithError("Native registration intent changed during operation")
    expected_policy = context.get("expected_policy", False)
    policy_matches = True
    if expected_policy is not False:
        policy = db.execute("SELECT selection, remove_stale FROM native_skill_policies WHERE intent_id=?",
                            (context["intent_id"],)).fetchone()
        policy_matches = (list(policy) if policy else None) == expected_policy
        if not policy_matches and (context.get("transition_id") or policy != (
                json.dumps(context["selection_request"], sort_keys=True), int(context["remove_stale"]))):
            raise RigsmithError("Native registration policy changed during operation")
    if current == prior and policy_matches:
        return
    selection = json.dumps(context["skills"], sort_keys=True)
    published = [context["intent_id"], context["client"], context["scope"], context["project_id"],
                 context["project"], selection, context["requested_strategy"]]
    detached = list(prior) if prior is not None else None
    if detached is not None:
        detached[5:] = [selection, context["requested_strategy"]]
    for sibling_id, action, after_json in db.execute(
            "SELECT id, action, after_state FROM native_skill_operations WHERE state='completed' AND id<>?",
            (operation_id,)):
        try:
            sibling = json.loads(after_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(sibling, dict) or sibling.get("context") != context:
            continue
        if ((action in {"CREATE", "UPDATE", "CREATE_LINK"} and current == published)
                or (action in {"REMOVE", "DETACH", "REMOVE_LINK", "DETACH_LINK"} and current == detached)):
            return
    raise RigsmithError("Native registration intent changed during operation")


def _lock_journaled_mutation(db, operation_id: str, key: str, context: dict, after_json: str) -> None:
    """Hold the ownership state stable for a journaled filesystem mutation."""
    db.execute("BEGIN IMMEDIATE")
    row = db.execute("SELECT after_state FROM native_skill_operations WHERE id=? AND state='prepared'",
                     (operation_id,)).fetchone()
    if not row or row[0] != after_json:
        raise RigsmithError("Native operation changed before mutation")
    _check_journaled_intent(db, context, operation_id)
    _check_exclusive_consumer(db, key, context)


def _record_copy_policy(db, context: dict) -> None:
    if "selection_request" in context and not context.get("transition_id"):
        db.execute("INSERT OR REPLACE INTO native_skill_policies VALUES (?, ?, ?)",
                   (context["intent_id"], json.dumps(context["selection_request"], sort_keys=True),
                    int(context["remove_stale"])))


def _safe_parts(relative: str) -> tuple[str, ...]:
    """Validate manifest paths on every host, including Windows aliases."""
    path = PurePosixPath(relative)
    parts = path.parts
    if (not relative or not parts or path.is_absolute() or path.as_posix() != relative
            or any(part in {"", ".", ".."} or part.endswith((".", " "))
                   or any(ord(char) < 32 or char in '\\:<>"|?*' for char in part)
                   or _WINDOWS_RESERVED.fullmatch(part) for part in parts)):
        raise RigsmithError(f"Unsafe skill package path: {relative!r}")
    return parts


def _check_skill_name(name: str, data: bytes) -> None:
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeError as exc:
        raise RigsmithError(f"Invalid UTF-8 in skill {name}") from exc
    if not lines or lines[0] != "---":
        raise RigsmithError(f"Missing skill frontmatter: {name}")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise RigsmithError(f"Unterminated skill frontmatter: {name}") from exc
    names = [line.partition(":")[2].strip().strip("'\"") for line in lines[1:end]
             if re.match(r"^name\s*:", line)]
    if names != [name]:
        raise RigsmithError(f"Skill name does not match its folder: {name}")


def _read_checked_file(path: Path, info: os.stat_result) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
            raise RigsmithError(f"File changed during inspection: {path}")
        data = handle.read()
        after = os.fstat(handle.fileno())
        if (after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
                opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
            raise RigsmithError(f"File changed during inspection: {path}")
    return data


def inspect_destination(root: Path, leaf: str, *, guarded_inspection: bool = False) -> dict:
    """Read a native destination without following its leaf or any child link.

    Root authorization belongs to the caller.  The leaf is deliberately kept
    unresolved so separate publications to one archive retain separate owners.
    """
    valid_leaf = _SKILL_ID.fullmatch(leaf) or re.fullmatch(r"\.rigsmith-stage-[0-9a-f]{32}", leaf)
    if not root.is_absolute() or not valid_leaf or len(leaf) > 64:
        raise RigsmithError("Invalid native destination")
    check_path(Path(root.anchor), root)
    path = root / leaf
    if root.exists():
        if not root.is_dir():
            raise RigsmithError(f"Native root is not a directory: {root}")
        aliases = [entry.name for entry in root.iterdir() if entry.name.casefold() == leaf.casefold()]
        if any(name != leaf for name in aliases) or len(aliases) > 1:
            raise RigsmithError(f"Case-colliding native destination: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"kind": "missing"}
    if stat.S_ISLNK(info.st_mode):
        return {"kind": "symlink", "target": os.readlink(path)}
    if getattr(info, "st_file_attributes", 0) & 0x400:
        return {"kind": "reparse", "tag": getattr(info, "st_reparse_tag", None)}
    if not stat.S_ISDIR(info.st_mode):
        return {"kind": "foreign"}

    files = {}
    directories = []
    seen = {}

    def visit(directory: Path, prefix: str, expected: os.stat_result) -> None:
        if guarded_inspection:
            with guard_existing_directory(directory, prevent_replacement=True) as held:
                observed = directory.lstat()
                if (observed.st_dev, observed.st_ino) != (expected.st_dev, expected.st_ino):
                    raise RigsmithError(f"Native directory changed during inspection: {directory}")
                scan(directory, prefix)
                held["verify"]()
        else:
            scan(directory, prefix)

    def scan(directory: Path, prefix: str) -> None:
        with os.scandir(directory) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
        for entry in entries:
            name = f"{prefix}/{entry.name}" if prefix else entry.name
            _safe_parts(name)
            previous = seen.setdefault(name.casefold(), name)
            if previous != name:
                raise RigsmithError(f"Case-colliding native destination: {path / name}")
            # DirEntry.stat on Windows may omit the link count.  lstat obtains
            # it without following the object, so hard links can be rejected.
            entry_info = Path(entry.path).lstat()
            if stat.S_ISLNK(entry_info.st_mode) or getattr(entry_info, "st_file_attributes", 0) & 0x400:
                raise RigsmithError(f"Link inside native destination: {entry.path}")
            if stat.S_ISDIR(entry_info.st_mode):
                directories.append(name)
                visit(Path(entry.path), name, entry_info)
            elif stat.S_ISREG(entry_info.st_mode) and entry_info.st_nlink == 1:
                files[name] = digest(_read_checked_file(Path(entry.path), entry_info))
            else:
                raise RigsmithError(f"Unsupported object inside native destination: {entry.path}")

    visit(path, "", info)
    return {"kind": "directory", "files": files, "directories": sorted(directories)}


def classify_destination(observed: dict, owned: dict | None, desired: dict | None,
                         *, remove_stale: bool = False) -> str:
    """Classify only; identical foreign content never confers ownership."""
    if owned is None:
        if observed != {"kind": "missing"}:
            return "CONFLICT"
        return "CREATE" if desired is not None else "KEEP"
    if observed != owned:
        return "CONFLICT"
    if desired is None:
        return "REMOVE" if remove_stale else "STALE"
    return "KEEP" if observed == desired else "UPDATE"


def _native_root_state(root: Path) -> dict:
    """Describe existing native-root ancestors without following links."""
    if not root.is_absolute() or ".." in root.parts:
        raise RigsmithError("Invalid native root")
    current = Path(root.anchor)
    existing = []
    missing = []
    for part in (None, *root.parts[1:]):
        if part is not None:
            current /= part
        if missing:
            missing.append(str(current))
            continue
        try:
            info = current.lstat()
        except FileNotFoundError:
            missing.append(str(current))
            continue
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400 or not info.st_ino):
            raise RigsmithError(f"Unsafe native root ancestor: {current}")
        existing.append({"path": str(current), "identity": [info.st_dev, info.st_ino]})
    return {"existing": existing, "missing": missing}


def observe_archive_directory_volumes(release: Path, manifest: dict) -> dict:
    """Observe verified archive directory volumes without authorizing links.

    Results are snapshots. They do not cover file-level mounts, ACL changes or
    later remounts and therefore cannot establish publication protection.
    """
    checked = 0
    root_read_only = None
    try:
        with guard_existing_directory(release) as directory:
            root_read_only = volume_is_read_only(directory)
        checked += 1
        if not root_read_only:
            return {"root_read_only": False, "all_directory_volumes_read_only": False, "checked_directories": checked}
        directories = set()
        for name in manifest["files"]:
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or path.as_posix() != name:
                raise RigsmithError("Invalid archive manifest path")
            for parent in path.parents:
                if str(parent) != ".":
                    directories.add(parent.as_posix())
        for relative in sorted(directories):
            with guard_existing_directory(release.joinpath(*PurePosixPath(relative).parts)) as directory:
                readonly = volume_is_read_only(directory)
            checked += 1
            if not readonly:
                return {"root_read_only": True, "all_directory_volumes_read_only": False, "checked_directories": checked}
        return {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": checked}
    except (OSError, RigsmithError, KeyError, TypeError):
        return {"root_read_only": root_read_only, "all_directory_volumes_read_only": None, "checked_directories": checked}


def windows_readonly_archive_evidence(manager: Manager, release_id: str) -> dict:
    """Check a verified skill tree on one read-only Windows volume.

    This is a point-in-time capability check, not an executor authorization.
    Callers must repeat it around publication and handle later volume changes.
    """
    if os.name != "nt":
        return {"status": "unsupported"}
    release = manager.release(release_id)
    try:
        with guard_existing_directory(release) as guarded:
            if not volume_is_read_only(guarded):
                return {"status": "not-read-only"}
            initial = manager.verify_release(release_id)
            root_info = release.lstat()
            skills = release / "skills"
            if not skills.is_dir():
                raise RigsmithError("Release skill directory is unavailable")

            def check_entry(path: Path) -> None:
                info = path.lstat()
                if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                        or info.st_dev != root_info.st_dev or not info.st_ino
                        or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                        or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                    raise RigsmithError("Release skill tree contains an unsafe object or volume")

            def raise_walk_error(error: OSError) -> None:
                raise error

            check_entry(skills)
            for folder, dirs, files in os.walk(skills, topdown=True, followlinks=False, onerror=raise_walk_error):
                for name in [*dirs, *files]:
                    check_entry(Path(folder) / name)
            guarded["verify"]()
            if not volume_is_read_only(guarded) or manager.verify_release(release_id) != initial:
                raise RigsmithError("Release protection changed during inspection")
            return {"status": "read-only-volume", "release": release_id,
                    "root_identity": list(guarded["identity"])}
    except (OSError, RigsmithError, TypeError, ValueError):
        return {"status": "unavailable"}


def _verify_readonly_skill_mirror(manager: Manager, release_id: str, mirror: Path) -> dict:
    """Inspect a separate protected skill tree without changing release resolution.

    This is point-in-time evidence only; registration does not yet use mirrors.
    """
    if os.name != "nt" or not mirror.is_absolute() or ".." in mirror.parts:
        raise RigsmithError("Protected skill mirror is unavailable")
    manifest = manager.verify_release(release_id)
    verified_packages(manager, release_id)
    expected = {name: value for name, value in manifest["files"].items() if name.startswith("skills/")}
    if not expected:
        raise RigsmithError("Protected skill mirror has no verified packages")
    with guard_existing_directory(mirror) as guarded:
        if not volume_is_read_only(guarded):
            raise RigsmithError("Protected skill mirror volume is not read-only")
        root_info = mirror.lstat()
        skills = mirror / "skills"
        found = {}

        def inspect(path: Path) -> os.stat_result:
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or info.st_dev != root_info.st_dev or not info.st_ino
                    or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                    or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                raise RigsmithError("Protected skill mirror contains an unsafe object or volume")
            return info

        if not stat.S_ISDIR(inspect(skills).st_mode):
            raise RigsmithError("Protected skill mirror directory is unavailable")

        def raise_walk_error(error: OSError) -> None:
            raise error

        for folder, dirs, files in os.walk(skills, topdown=True, followlinks=False, onerror=raise_walk_error):
            for name in [*dirs, *files]:
                path = Path(folder) / name
                info = inspect(path)
                relative = path.relative_to(mirror).as_posix()
                _safe_parts(relative)
                if stat.S_ISREG(info.st_mode):
                    found[relative] = digest(path.read_bytes())
        if found != expected:
            raise RigsmithError("Protected skill mirror differs from the verified release")
        guarded["verify"]()
        if not volume_is_read_only(guarded) or manager.verify_release(release_id) != manifest:
            raise RigsmithError("Protected skill mirror or release changed during inspection")
        return {"status": "read-only-mirror", "release": release_id, "path": str(mirror),
                "root_identity": list(guarded["identity"])}


def plan_readonly_skill_mirror(manager: Manager, release_id: str, mirror: Path) -> dict:
    """Review a separate protected skill tree without writing registration state."""
    if not isinstance(mirror, Path):
        raise RigsmithError("Invalid protected skill mirror path")
    return _verify_readonly_skill_mirror(manager, release_id, mirror)


def recorded_readonly_skill_mirror(manager: Manager, release_id: str) -> dict | None:
    """Read a recorded mirror identity without accessing or changing its path."""
    if not isinstance(release_id, str) or not re.fullmatch(r"[0-9a-f]{64}", release_id):
        raise RigsmithError("Invalid release hash")
    database = manager.root / "state.db"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_skill_mirrors'").fetchone():
            return None
        try:
            row = db.execute("SELECT path, root_identity FROM native_skill_mirrors WHERE release=?", (release_id,)).fetchone()
            if row is None:
                return None
            result = {"status": "read-only-mirror", "release": release_id, "path": row[0],
                      "root_identity": json.loads(row[1])}
        except (sqlite3.OperationalError, TypeError, ValueError) as exc:
            raise RigsmithError("Invalid protected skill mirror record") from exc
    if not _valid_archive_protection(result, release_id):
        raise RigsmithError("Invalid protected skill mirror record")
    return result


def record_readonly_skill_mirror(manager: Manager, reviewed: dict, *, replace: dict | None = None) -> None:
    """Record a reverified mirror, or replace an unused reviewed mapping."""
    if (not isinstance(reviewed, dict)
            or set(reviewed) != {"status", "release", "path", "root_identity"}
            or reviewed.get("status") != "read-only-mirror"
            or not isinstance(reviewed.get("release"), str)
            or not isinstance(reviewed.get("path"), str)
            or not isinstance(reviewed.get("root_identity"), list)
            or len(reviewed["root_identity"]) != 3
            or any(type(value) is not int or value < 0 for value in reviewed["root_identity"])
            or reviewed["root_identity"][0] == 0
            or not (reviewed["root_identity"][1] or reviewed["root_identity"][2])):
        raise RigsmithError("Invalid reviewed protected skill mirror")
    with manager.lock():
        if plan_readonly_skill_mirror(manager, reviewed["release"], Path(reviewed["path"])) != reviewed:
            raise RigsmithError("Protected skill mirror changed since review")
        initialize_registration_schema(manager)
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone():
                raise RigsmithError("Recover pending native operations before recording a mirror")
            if plan_readonly_skill_mirror(manager, reviewed["release"], Path(reviewed["path"])) != reviewed:
                raise RigsmithError("Protected skill mirror changed since review")
            identity = json.dumps(reviewed["root_identity"])
            existing = db.execute("SELECT path, root_identity FROM native_skill_mirrors WHERE release=?",
                                  (reviewed["release"],)).fetchone()
            old = None
            if existing:
                try:
                    old = {"status": "read-only-mirror", "release": reviewed["release"], "path": existing[0],
                           "root_identity": json.loads(existing[1])}
                except (TypeError, ValueError) as exc:
                    raise RigsmithError("Invalid protected skill mirror record") from exc
                if not _valid_archive_protection(old, reviewed["release"]):
                    raise RigsmithError("Invalid protected skill mirror record")
            if replace is not None and replace != old:
                raise RigsmithError("Protected skill mirror record changed since review")
            if existing and existing != (reviewed["path"], identity):
                if replace is None:
                    raise RigsmithError("A different protected skill mirror is already recorded for this release")
                if db.execute("SELECT 1 FROM native_skill_destinations WHERE release=? "
                              "AND strategy IN ('grouped-link', 'individual-links')", (reviewed["release"],)).fetchone():
                    raise RigsmithError("Remove owned links before replacing a protected skill mirror")
                db.execute("UPDATE native_skill_mirrors SET path=?, root_identity=? WHERE release=?",
                           (reviewed["path"], identity, reviewed["release"]))
            if not existing:
                db.execute("INSERT INTO native_skill_mirrors VALUES (?, ?, ?)",
                           (reviewed["release"], reviewed["path"], identity))


def forget_readonly_skill_mirror(manager: Manager, reviewed: dict) -> None:
    """Forget an unchanged, unused mirror record without touching its files."""
    if (not isinstance(reviewed, dict) or reviewed.get("status") != "read-only-mirror"
            or not isinstance(reviewed.get("release"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", reviewed["release"])
            or not _valid_archive_protection(reviewed, reviewed["release"])):
        raise RigsmithError("Invalid reviewed protected skill mirror")
    if not (manager.root / "state.db").is_file():
        raise RigsmithError("Protected skill mirror record changed since review")
    with manager.lock():
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT path, root_identity FROM native_skill_mirrors WHERE release=?",
                                 (reviewed["release"],)).fetchone()
                matches = bool(row and row[0] == reviewed["path"] and json.loads(row[1]) == reviewed["root_identity"])
            except (sqlite3.OperationalError, TypeError, ValueError) as exc:
                raise RigsmithError("Invalid protected skill mirror record") from exc
            if not matches:
                raise RigsmithError("Protected skill mirror record changed since review")
            if db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone():
                raise RigsmithError("Recover pending native operations before forgetting a mirror")
            if db.execute("SELECT 1 FROM native_skill_destinations WHERE release=? "
                          "AND strategy IN ('grouped-link', 'individual-links')", (reviewed["release"],)).fetchone():
                raise RigsmithError("Remove owned links before forgetting a protected skill mirror")
            db.execute("DELETE FROM native_skill_mirrors WHERE release=?", (reviewed["release"],))


def _valid_archive_protection(evidence: object, release_id: str) -> bool:
    """Require complete, release-specific Windows volume identity evidence."""
    if not isinstance(evidence, dict):
        return False
    status = evidence.get("status")
    if not isinstance(status, str):
        return False
    expected_keys = {"status", "release", "root_identity"} | ({"path"} if status == "read-only-mirror" else set())
    if set(evidence) != expected_keys or status not in {"read-only-volume", "read-only-mirror"}:
        return False
    identity = evidence["root_identity"]
    path = evidence.get("path")
    return (evidence["release"] == release_id
            and isinstance(identity, list) and len(identity) == 3
            and all(type(value) is int and value >= 0 for value in identity)
            and identity[0] != 0 and bool(identity[1] or identity[2])
            and (status != "read-only-mirror" or (isinstance(path, str) and Path(path).is_absolute()
                                                  and ".." not in Path(path).parts)))


def _protected_source_root(manager: Manager, db, release_id: str, evidence: dict) -> Path:
    """Resolve only the exact protected source bound to the release record."""
    if not _valid_archive_protection(evidence, release_id):
        raise RigsmithError("Invalid native archive protection evidence")
    if evidence["status"] == "read-only-volume":
        return manager.release(release_id)
    try:
        row = db.execute("SELECT path, root_identity FROM native_skill_mirrors WHERE release=?", (release_id,)).fetchone()
        if not row or row[0] != evidence["path"] or json.loads(row[1]) != evidence["root_identity"]:
            raise RigsmithError("Protected skill mirror record changed since review")
    except (sqlite3.OperationalError, TypeError, ValueError) as exc:
        raise RigsmithError("Protected skill mirror record is invalid") from exc
    return Path(evidence["path"])


def _recheck_archive_protection(manager: Manager, release_id: str, evidence: dict) -> bool:
    if not _valid_archive_protection(evidence, release_id):
        return False
    if evidence["status"] == "read-only-volume":
        return windows_readonly_archive_evidence(manager, release_id) == evidence
    try:
        with manager.connect() as db:
            mirror = _protected_source_root(manager, db, release_id, evidence)
        return plan_readonly_skill_mirror(manager, release_id, mirror) == evidence
    except (OSError, RigsmithError, TypeError, ValueError):
        return False


def unmanifested_skill_entries(release: Path, manifest: dict) -> list[str]:
    """Find potential skill entries even in directories excluded from releases."""
    root = release / "skills"
    found = []

    def raise_walk_error(error: OSError) -> None:
        raise error

    with guard_existing_directory(root) as guarded:
        for folder, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=raise_walk_error):
            for name in [*dirs, *files]:
                path = Path(folder) / name
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise RigsmithError("Release skill tree contains a link or reparse point")
                relative = path.relative_to(release).as_posix()
                if name.casefold() == "skill.md" and relative not in manifest["files"]:
                    found.append(relative)
        guarded["verify"]()
    return sorted(found)


def inspect_link_destination(root: Path, leaf: str) -> dict:
    """Inspect a link object without resolving the destination leaf into its target."""
    if not root.is_absolute() or not isinstance(leaf, str) or not _SKILL_ID.fullmatch(leaf) or len(leaf) > 64:
        raise RigsmithError("Invalid native link destination")
    root_before = _native_root_state(root)
    path = root / leaf
    if not root_before["missing"]:
        aliases = [entry.name for entry in root.iterdir() if entry.name.casefold() == leaf.casefold()]
        if any(name != leaf for name in aliases) or len(aliases) > 1:
            raise RigsmithError(f"Case-colliding native destination: {path}")
    try:
        before = path.lstat()
    except FileNotFoundError:
        if _native_root_state(root) != root_before:
            raise RigsmithError("Native root changed during link inspection")
        return {"kind": "missing"}
    tag = getattr(before, "st_reparse_tag", 0) or 0
    attributes = getattr(before, "st_file_attributes", 0)
    if tag == 0xA0000003:
        kind = "junction"
    elif stat.S_ISLNK(before.st_mode) and os.name == "nt" and not attributes & 0x10:
        return {"kind": "file-symlink"}
    elif stat.S_ISLNK(before.st_mode):
        kind = "symlink"
    elif attributes & 0x400:
        kind = "unsupported-reparse"
    else:
        return {"kind": "foreign"}
    if kind == "unsupported-reparse":
        return {"kind": kind, "tag": tag}
    if not before.st_ino:
        raise RigsmithError("Native link identity is unavailable")
    target = os.readlink(path)
    after = path.lstat()
    if (target != os.readlink(path) or (before.st_dev, before.st_ino, before.st_mode, tag, attributes) !=
            (after.st_dev, after.st_ino, after.st_mode, getattr(after, "st_reparse_tag", 0) or 0,
             getattr(after, "st_file_attributes", 0))
            or _native_root_state(root) != root_before):
        raise RigsmithError("Native link changed during inspection")
    return {"kind": kind, "target": target, "identity": [before.st_dev, before.st_ino, tag]}


def _link_target_key(root: Path, target: str) -> str:
    if os.name == "nt":
        if target.lower().startswith("\\\\?\\unc\\"):
            target = "\\\\" + target[8:]
        elif target.startswith("\\\\?\\"):
            target = target[4:]
    if not os.path.isabs(target):
        target = os.path.join(str(root), target)
    return os.path.normcase(os.path.normpath(target))


def _validate_link_receipt(prior: dict) -> None:
    if (not isinstance(prior, dict) or set(prior) != {"kind", "target", "identity"}
            or prior["kind"] not in {"symlink", "junction"}
            or not isinstance(prior["target"], str)
            or not isinstance(prior["identity"], list) or len(prior["identity"]) != 3
            or not all(isinstance(value, int) for value in prior["identity"])):
        raise RigsmithError("Invalid native link ownership identity")


def plan_link_destinations(root: Path, targets: dict[str, dict], owned: dict[str, dict],
                           *, remove_stale: bool = False) -> dict:
    """Preview link objects using caller-authorized targets and ownership receipts.

    This low-level planner does not establish archive protection or authorize
    publication. Link identity belongs to the leaf rather than its target.
    """
    actions = []
    for name in sorted(set(targets) | set(owned)):
        desired = targets.get(name)
        prior = owned.get(name)
        if desired is not None and (not isinstance(desired, dict) or set(desired) != {"kind", "target"}
                                    or desired["kind"] not in {"symlink", "junction"}
                                    or not isinstance(desired["target"], str) or not Path(desired["target"]).is_absolute()):
            raise RigsmithError("Invalid native link target")
        if prior is not None:
            _validate_link_receipt(prior)
        try:
            observed = inspect_link_destination(root, name)
        except (OSError, RigsmithError) as exc:
            observed = {"kind": "unsafe", "reason": str(exc)}
        if observed["kind"] == "unsafe":
            status = "CONFLICT"
        elif prior is None:
            status = "CREATE" if observed == {"kind": "missing"} and desired is not None else "CONFLICT"
        elif observed != prior:
            status = "CONFLICT"
        elif desired is None:
            status = "REMOVE" if remove_stale else "STALE"
        elif (observed["kind"] == desired["kind"]
              and _link_target_key(root, observed["target"]) == _link_target_key(root, desired["target"])):
            status = "KEEP"
        else:
            status = "RETARGET"
        actions.append({"name": name, "status": status, "observed": observed, "owned": prior, "desired": desired})
    payload = {"root": str(root), "strategy": "links", "remove_stale": remove_stale, "actions": actions}
    revision = digest(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return {**payload, "revision": revision}


def _validate_copy_receipt(identity: dict) -> None:
    if (set(identity) != {"kind", "files", "directories"} or identity.get("kind") != "directory"
            or not isinstance(identity.get("files"), dict) or not isinstance(identity.get("directories"), list)):
        raise RigsmithError("Invalid native copy ownership identity")
    files = identity["files"]
    directories = identity["directories"]
    if ("SKILL.md" not in files or not all(isinstance(name, str) and isinstance(value, str)
                                           and re.fullmatch(r"[0-9a-f]{64}", value)
                                           for name, value in files.items())
            or not all(isinstance(name, str) for name in directories)
            or directories != sorted(set(directories))):
        raise RigsmithError("Invalid native copy ownership identity")
    required_dirs = set()
    aliases = {}
    for name in files:
        parts = _safe_parts(name)
        for length in range(1, len(parts) + 1):
            component = "/".join(parts[:length])
            previous = aliases.setdefault(component.casefold(), component)
            if previous != component:
                raise RigsmithError("Case-colliding native copy ownership identity")
            if length < len(parts):
                required_dirs.add(component)
    if required_dirs != set(directories) or set(files) & required_dirs:
        raise RigsmithError("Invalid native copy ownership directories")


def plan_copy_destinations(root: Path, packages: dict[str, dict[str, bytes]],
                           owned: dict[str, dict], *, remove_stale: bool = False,
                           nested_as_conflict: bool = False,
                           _guarded_inspection: bool = False, _root_missing: bool = False) -> dict:
    """Preview copies at an already-authorized root using caller-verified receipts.

    This low-level preview performs no writes.  It is not an apply token until
    the registration layer binds it to verified release, scope, and DB state.
    """
    actions = []
    for name in sorted(set(packages) | set(owned)):
        if not _SKILL_ID.fullmatch(name) or len(name) > 64:
            raise RigsmithError(f"Invalid native skill name: {name!r}")
        contents = packages.get(name)
        desired = None
        nested = []
        if contents is not None:
            if "SKILL.md" not in contents:
                raise RigsmithError(f"Missing skill entry point: {name}")
            files = {}
            directories = set()
            paths = {}
            for relative, data in sorted(contents.items()):
                parts = _safe_parts(relative)
                if relative != "SKILL.md" and relative.casefold().endswith("/skill.md"):
                    if not nested_as_conflict:
                        raise RigsmithError(f"Nested skill would be discovered: {name}/{relative}")
                    nested.append(relative)
                if not isinstance(data, bytes):
                    raise RigsmithError(f"Invalid skill resource: {name}/{relative}")
                for length in range(1, len(parts) + 1):
                    component = "/".join(parts[:length])
                    previous = paths.setdefault(component.casefold(), component)
                    if previous != component:
                        raise RigsmithError(f"Case-colliding skill resource: {name}/{relative}")
                    if length < len(parts):
                        directories.add(component)
                files[relative] = digest(data)
            if set(files) & directories:
                raise RigsmithError(f"Skill resource is both a file and directory: {name}")
            desired = {"kind": "directory", "files": files, "directories": sorted(directories)}
        try:
            if _root_missing:
                observed = {"kind": "missing"}
            elif _guarded_inspection:
                observed = inspect_destination(root, name, guarded_inspection=True)
            else:
                observed = inspect_destination(root, name)
        except (RigsmithError, OSError) as exc:
            # An unsafe or unreadable object remains visible in the plan but is
            # never eligible for an automatic write or removal.
            observed = {"kind": "unsafe", "reason": str(exc)}
        prior = owned.get(name)
        status = ("CONFLICT" if observed["kind"] == "unsafe" or nested else
                  classify_destination(observed, prior, desired, remove_stale=remove_stale))
        action = {"name": name, "status": status, "observed": observed, "owned": prior, "desired": desired}
        if nested:
            action["reason"] = "Nested skill entries would be discovered: " + ", ".join(nested)
        actions.append(action)
    payload = {"root": str(root), "strategy": "copy", "remove_stale": remove_stale, "actions": actions}
    revision = digest(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return {**payload, "revision": revision}


@contextmanager
def stage_verified_copy(manager: Manager, release_id: str, skill: str, *, capture: dict | None = None):
    """Stage one verified package in user-local state, not in a native root.

    The shared operation lock remains held for the lifetime of the stage.
    """
    check_path(Path(manager.root.anchor), manager.root)
    with manager.lock():
        with _stage_verified_copy_locked(manager, release_id, skill, capture=capture) as staged:
            yield staged


@contextmanager
def _stage_verified_copy_locked(manager: Manager, release_id: str, skill: str, *, capture: dict | None = None):
    """Keep unexpected or edited staging content for review."""
    packages = verified_packages(manager, release_id)["packages"]
    if skill not in packages:
        raise RigsmithError(f"Skill is unavailable in release: {skill}")
    package = packages[skill]
    staging_parent = manager.root / "native-staging"
    check_path(Path(staging_parent.anchor), staging_parent)
    desired = plan_copy_destinations(staging_parent, {skill: package}, {})["actions"][0]["desired"]
    stage_name = f"stage-{uuid.uuid4().hex}"
    staging = staging_parent / stage_name
    stage_handles = ExitStack()
    stage_directory_identity = None
    directory_identities = {}
    file_identities = {}
    directory_guards = {}
    if os.name == "nt":
        try:
            parent = stage_handles.enter_context(guard_or_create_directory(staging_parent))
            stage_guard = stage_handles.enter_context(create_directory_exclusive(parent, stage_name))
            stage_directory_identity = stage_guard["identity"]
            directory_guards[""] = stage_guard
            directory_identities[""] = stage_directory_identity
        except BaseException:
            stage_handles.close()
            raise
    else:
        staging_parent.mkdir(parents=True, exist_ok=True)
        check_path(Path(staging_parent.anchor), staging_parent)
        staging.mkdir()
    completed = False
    try:
        if os.name == "nt":
            for relative in sorted(desired["directories"], key=lambda value: (value.count("/"), value)):
                folder = PurePosixPath(relative)
                parent_name = "" if str(folder.parent) == "." else str(folder.parent)
                guard = stage_handles.enter_context(create_directory_exclusive(directory_guards[parent_name], folder.name))
                directory_guards[relative] = guard
                directory_identities[relative] = guard["identity"]
        for relative, data in sorted(package.items()):
            destination = staging.joinpath(*_safe_parts(relative))
            if os.name == "nt":
                path = PurePosixPath(relative)
                parent_name = "" if str(path.parent) == "." else str(path.parent)
                with create_file_guarded(directory_guards[parent_name], path.name, data) as held:
                    file_identities[relative] = held["identity"]
            else:
                check_path(staging, destination)
                destination.parent.mkdir(parents=True, exist_ok=True)
                check_path(staging, destination)
                with destination.open("xb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
        observed = inspect_destination(staging_parent, staging.name)
        if observed != desired:
            raise RigsmithError(f"Staged package verification failed: {staging}")
        if capture is not None and os.name == "nt":
            capture.update({"directories": directory_identities, "files": file_identities})
        yield staging, desired
        completed = True
    finally:
        stage_handles.close()
        # A partially written tree is intentionally retained: without a full
        # receipt an interrupted stage cannot be distinguished from additions.
        if completed:
            if os.name == "nt":
                _delete_verified_stage(staging_parent, staging.name, desired, stage_directory_identity,
                                       directory_identities, file_identities)
            else:
                if inspect_destination(staging_parent, staging.name) != desired:
                    raise RigsmithError(f"Staged package changed; inspect retained files: {staging}")
                for relative, expected_hash in sorted(desired["files"].items(), reverse=True):
                    destination = staging.joinpath(*_safe_parts(relative))
                    check_path(staging, destination)
                    if not destination.is_file() or digest(destination.read_bytes()) != expected_hash:
                        raise RigsmithError(f"Staged file changed; inspect retained files: {destination}")
                    destination.unlink()
                for relative in sorted(desired["directories"], key=lambda item: (item.count("/"), item), reverse=True):
                    (staging / relative).rmdir()
                staging.rmdir()


def plan_registration(manager: Manager, *, client: str, scope: str, project: Path | None = None,
                      skills: list[str] | None = None, strategy: str = "auto",
                      remove_stale: bool = False, _candidate_release: str | None = None,
                      _transition_id: str | None = None,
                      _projected_releases: dict | None = None,
                      _settings_override: dict | None = None,
                      _profile_override: dict | None = None,
                      _guarded_inspection: bool = False) -> dict:
    """Preview a Codex registration against verified packages and stored ownership.

    No schema migration, receipt write, or filesystem publication happens here.
    Link requests show a copy alternative until archive write protection is proven.
    """
    if client != "codex" or scope not in {"user", "project"}:
        raise RigsmithError("Client or scope has not been verified for native skill registration")
    if strategy not in {"auto", "copy", "grouped-link", "individual-links"}:
        raise RigsmithError("Unknown native skill strategy")
    if (scope == "project") != (project is not None):
        raise RigsmithError("Project scope requires a project; user scope does not accept one")
    if skills is not None and (not isinstance(skills, list) or not all(isinstance(name, str) for name in skills)
                               or len(set(skills)) != len(skills)):
        raise RigsmithError("Invalid native skill selection")
    database = manager.root / "state.db"
    project_id = None
    project_path = None
    profile_hash = None
    if scope == "project":
        project_path = manager._checked_project_path(project)
        settings = _settings_override or manager.project_settings(project_path)
        release_id = (settings.get("release") if settings["policy"] == "pinned"
                      else _candidate_release or manager.active()["release"])
        profile = settings.get("profile_snapshot") or _profile_override or manager.profiles(release_id).get(settings["profile"])
        if not isinstance(profile, dict):
            raise RigsmithError("Project profile is unavailable")
        validate_profile_files(profile, manager.release(release_id))
        profile_hash = digest(json.dumps({"settings": settings, "profile": profile}, sort_keys=True,
                                         separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        selected = profile["skills"] if skills is None else skills
        if not set(selected) <= set(profile["skills"]):
            raise RigsmithError("Project skills must belong to its effective profile")
        root = project_path / ".agents" / "skills"
        if not database.is_file():
            raise RigsmithError("Project registration identity is unavailable")
    else:
        release_id = _candidate_release or manager.active()["release"]
        selected = skills
        root = codex_user_skill_root(manager)
    check_path(Path(root.anchor), root)
    root_state = _native_root_state(root)
    source = verified_packages(manager, release_id)
    inventory = source["packages"]
    if selected is None:
        selected = sorted(inventory)
    if (not isinstance(selected, list) or not all(isinstance(name, str) for name in selected)
            or len(set(selected)) != len(selected) or not set(selected) <= set(inventory)):
        raise RigsmithError("Invalid or unavailable native skill selection")
    selected = sorted(selected)

    rows = []
    consumers = []
    intents = []
    pending = []
    policies = []
    mirror_record = None
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if project_path is not None:
                try:
                    project_id = manager._live_identity(db, project_path)
                except sqlite3.OperationalError as exc:
                    raise RigsmithError("Project registration identity is unavailable") from exc
                if not project_id:
                    raise RigsmithError("Project registration identity must be verified before publication")
            native_tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'native_skill_%'")}
            required_tables = {"native_skill_destinations", "native_skill_intents", "native_skill_consumers", "native_skill_operations"}
            if native_tables and not required_tables <= native_tables:
                raise RigsmithError("Native registration schema is incomplete")
            if required_tables <= native_tables:
                rows = db.execute("SELECT destination_key, parent, leaf, scope, project_id, release, version, skills, strategy, identity, backup "
                                  "FROM native_skill_destinations").fetchall()
                try:
                    consumers = db.execute("SELECT intent_id, destination_key FROM native_skill_consumers ORDER BY 1, 2").fetchall()
                    intents = db.execute("SELECT id, client, scope, project_id, project_path, selection, requested_strategy "
                                         "FROM native_skill_intents ORDER BY 1").fetchall()
                    if "native_skill_policies" in native_tables:
                        policies = db.execute("SELECT intent_id, selection, remove_stale FROM native_skill_policies ORDER BY 1").fetchall()
                    pending = db.execute("SELECT id, destination_key, action, before_state, after_state, backup, state "
                                         "FROM native_skill_operations WHERE state='prepared' ORDER BY 1").fetchall()
                    if strategy in {"grouped-link", "individual-links"} and "native_skill_mirrors" in native_tables:
                        mirror_record = db.execute("SELECT path, root_identity FROM native_skill_mirrors WHERE release=?",
                                                   (release_id,)).fetchone()
                except sqlite3.OperationalError as exc:
                    raise RigsmithError("Native registration schema is incomplete") from exc
    if pending:
        raise RigsmithError("An interrupted native registration requires recovery before planning")
    owned = {}
    cross_scope_conflicts = []
    scope_overlaps = []
    root_key = os.path.normcase(os.path.normpath(str(root)))
    intent_ids = {row[0] for row in intents}
    matching = [row[0] for row in intents if row[1:4] == (client, scope, project_id)]
    if len(matching) > 1:
        raise RigsmithError("Duplicate native registration intents for client and scope")
    current_intent = matching[0] if matching else None
    for row in intents:
        try:
            selection = json.loads(row[5])
        except (ValueError, TypeError) as exc:
            raise RigsmithError("Invalid native registration intent") from exc
        if (not isinstance(row[0], str) or not isinstance(row[1], str) or row[2] not in {"user", "project"}
                or not isinstance(selection, list) or not all(isinstance(item, str) for item in selection)
                or len(set(selection)) != len(selection) or row[6] not in {"auto", "copy", "grouped-link", "individual-links"}):
            raise RigsmithError("Invalid native registration intent")
    for intent_id, destination_key in consumers:
        if intent_id not in intent_ids or destination_key not in {row[0] for row in rows}:
            raise RigsmithError("Invalid native registration consumer record")
    shared = []
    incompatible = []
    managed_links = {}
    for key, parent, leaf, row_scope, row_project, row_release, row_version, row_skills, row_strategy, identity, backup in rows:
        if (not isinstance(parent, str) or not isinstance(leaf, str) or not _SKILL_ID.fullmatch(leaf)
                or len(leaf) > 64 or not Path(parent).is_absolute() or ".." in Path(parent).parts
                or key != os.path.normcase(os.path.normpath(str(Path(parent) / leaf)))
                or row_scope not in {"user", "project"}
                or (row_scope == "user" and row_project is not None)
                or (row_scope == "project" and not isinstance(row_project, str))
                or not isinstance(row_release, str) or not re.fullmatch(r"[0-9a-f]{64}", row_release)
                or not isinstance(row_version, str) or not row_version
                or row_strategy not in {"copy", "grouped-link", "individual-links"}
                or (backup is not None and not isinstance(backup, str))):
            raise RigsmithError("Invalid native ownership destination")
        try:
            recorded_skills = json.loads(row_skills)
            recorded_identity = json.loads(identity)
        except (ValueError, TypeError) as exc:
            raise RigsmithError("Invalid native ownership record") from exc
        if (not isinstance(recorded_skills, list) or not all(isinstance(item, str) and len(item) <= 64
                                                              and _SKILL_ID.fullmatch(item) for item in recorded_skills)
                or len(set(recorded_skills)) != len(recorded_skills)
                or not isinstance(recorded_identity, dict)):
            raise RigsmithError("Invalid native ownership record")
        if ((current_intent, key) in consumers and os.path.normcase(os.path.normpath(parent)) != root_key):
            raise RigsmithError(f"Native registration root changed; review the recorded destination: {parent}")
        if os.path.normcase(os.path.normpath(parent)) == root_key:
            expected_key = os.path.normcase(os.path.normpath(str(root / leaf)))
            if (key != expected_key or row_scope != scope or row_project != project_id
                    or leaf in owned or leaf in managed_links):
                raise RigsmithError(f"Incompatible ownership at native destination: {leaf}")
            users = [intent_id for intent_id, destination_key in consumers if destination_key == key]
            if not users:
                raise RigsmithError(f"Native ownership has no consumer: {leaf}")
            other_users = [intent_id for intent_id in users if intent_id != current_intent]
            # A destination consumed only by another client is relevant when
            # selected for sharing, never as this client's stale removal.
            relevant = leaf in selected if row_strategy != "grouped-link" else bool(set(recorded_skills) & set(selected))
            if current_intent not in users and not relevant:
                continue
            if other_users:
                shared.append(leaf)
                requested_actual = strategy if strategy in {"grouped-link", "individual-links"} else "copy"
                if relevant and (row_release != release_id or row_version != source["version"] or row_strategy != requested_actual
                        or (row_strategy != "copy" and sorted(recorded_skills) != selected)):
                    incompatible.append(leaf)
            if row_strategy == "copy":
                _validate_copy_receipt(recorded_identity)
                owned[leaf] = recorded_identity
            else:
                _validate_link_receipt(recorded_identity)
                if row_strategy == "grouped-link" and leaf != "rigsmith":
                    raise RigsmithError("Invalid grouped native link destination")
                managed_links[leaf] = {"strategy": row_strategy, "identity": recorded_identity,
                                       "skills": recorded_skills}
        elif (current_intent, key) in consumers:
            raise RigsmithError(
                f"Native registration root changed: owned destination {key}. "
                "Restore the previous root and review removal before changing roots."
            )
        elif row_scope != scope:
            effective = (_projected_releases or {}).get(key, row_release)
            overlap = ({leaf} if row_strategy == "copy" else set(recorded_skills)) & set(selected)
            if overlap and effective is not None:
                scope_overlaps.append({"destination": key, "scope": row_scope, "skills": sorted(overlap), "release": effective})
                if effective != release_id:
                    cross_scope_conflicts.append({"destination": key, "skills": sorted(overlap)})
    if _guarded_inspection:
        with guard_inspection_root(root) as existing:
            if _native_root_state(root) != root_state:
                raise RigsmithError("Native skill root changed during registration planning")
            preview = plan_copy_destinations(root, {name: inventory[name] for name in selected}, owned,
                                             remove_stale=remove_stale, nested_as_conflict=True,
                                             _guarded_inspection=True, _root_missing=existing != root)
    else:
        preview = plan_copy_destinations(root, {name: inventory[name] for name in selected}, owned,
                                         remove_stale=remove_stale, nested_as_conflict=True)
    for action in preview["actions"]:
        if action["name"] in shared and action["status"] == "REMOVE":
            action["status"] = "DETACH"
    preview_payload = {key: value for key, value in preview.items() if key != "revision"}
    preview["revision"] = digest(json.dumps(preview_payload, sort_keys=True, separators=(",", ":"),
                                            ensure_ascii=False).encode("utf-8"))
    shared_mutation_conflicts = sorted(set(incompatible) | {action["name"] for action in preview["actions"]
                                       if action["name"] in shared and action["status"] == "UPDATE"})
    link_candidate = None
    if strategy in {"grouped-link", "individual-links"}:
        release = manager.release(release_id)
        manifest = manager.verify_release(release_id)
        mirror_preview = None
        if mirror_record is not None:
            try:
                mirror_path, identity_json = mirror_record
                identity = json.loads(identity_json)
                if (not isinstance(mirror_path, str) or not Path(mirror_path).is_absolute()
                        or ".." in Path(mirror_path).parts or not isinstance(identity, list) or len(identity) != 3
                        or any(type(value) is not int or value < 0 for value in identity)
                        or identity[0] == 0 or not (identity[1] or identity[2])):
                    raise ValueError("invalid mirror record")
            except (TypeError, ValueError) as exc:
                raise RigsmithError("Invalid protected skill mirror record") from exc
            recorded = {"status": "read-only-mirror", "release": release_id,
                        "path": mirror_path, "root_identity": identity}
            try:
                observed = plan_readonly_skill_mirror(manager, release_id, Path(mirror_path))
            except (OSError, RigsmithError, TypeError, ValueError):
                observed = None
            mirror_preview = {"recorded": recorded, "status": "verified" if observed == recorded else "unavailable",
                              "publication_supported": False}
        if mirror_preview is not None:
            release = Path(mirror_preview["recorded"]["path"])
            mirror_manifest = {"files": {name: value for name, value in manifest["files"].items()
                                          if name.startswith("skills/")}}
            volume_observation = observe_archive_directory_volumes(release, mirror_manifest)
            if (mirror_preview["status"] == "verified"
                    and volume_observation["all_directory_volumes_read_only"] is True):
                protection_evidence = mirror_preview["recorded"]
                mirror_preview["publication_supported"] = True
            else:
                protection_evidence = {"status": "unavailable"}
        else:
            volume_observation = observe_archive_directory_volumes(release, manifest)
            if volume_observation["all_directory_volumes_read_only"] is True:
                protection_evidence = windows_readonly_archive_evidence(manager, release_id)
            elif volume_observation["all_directory_volumes_read_only"] is False:
                protection_evidence = {"status": "not-read-only"}
            else:
                protection_evidence = {"status": "unavailable"}
        discoverable = sorted(path for path in manifest["files"]
                              if path.casefold().startswith("skills/") and path.casefold().endswith("/skill.md"))
        direct = {f"skills/{name}/SKILL.md" for name in inventory}
        nested = [path for path in discoverable if path not in direct]
        blockers = ([] if _valid_archive_protection(protection_evidence, release_id)
                    else ["Archive write protection has not been established"])
        try:
            unmanifested = unmanifested_skill_entries(release, manifest)
        except (OSError, RigsmithError, KeyError, TypeError):
            unmanifested = []
            blockers.append("The exposed skill tree could not be inspected safely")
        def proposed_kind(name: str) -> str:
            existing = managed_links.get(name)
            if existing is not None and existing["strategy"] == strategy:
                return existing["identity"]["kind"]
            if os.name == "nt":
                release_path = str(release).removeprefix("\\\\?\\")
                if len(release_path) >= 3 and release_path[1:3] == ":\\":
                    return "junction"
                if "Windows junction creation requires a local drive target" not in blockers:
                    blockers.append("Windows junction creation requires a local drive target")
            return "symlink"
        if strategy == "grouped-link":
            targets = ({"rigsmith": {"kind": proposed_kind("rigsmith"), "target": str(release / "skills")}}
                       if selected else {})
            if selected and selected != sorted(inventory):
                blockers.append("A grouped link would expose unselected skills")
            if selected and nested:
                blockers.append("A grouped link could expose nested skills")
            if selected and unmanifested:
                blockers.append("A grouped link could expose unmanifested skills")
        else:
            targets = {name: {"kind": proposed_kind(name), "target": str(release / "skills" / name)} for name in selected}
            nested = [path for path in nested if any(path.casefold().startswith(f"skills/{name}/".casefold()) for name in selected)]
            if nested:
                blockers.append("Individual links could expose nested skills")
            unmanifested = [path for path in unmanifested
                            if any(path.casefold().startswith(f"skills/{name}/".casefold()) for name in selected)]
            if unmanifested:
                blockers.append("Individual links could expose unmanifested skills")
        link_owned = {name: item["identity"] for name, item in managed_links.items() if item["strategy"] == strategy}
        link_preview = plan_link_destinations(root, targets, link_owned, remove_stale=remove_stale)
        if any(action["status"] == "RETARGET" and action["owned"]["kind"] != "junction"
               for action in link_preview["actions"]):
            blockers.append("The owned link type cannot be retargeted safely")
        shared_mutation_conflicts = sorted(set(shared_mutation_conflicts) | {
            action["name"] for action in link_preview["actions"]
            if action["name"] in shared and action["status"] == "RETARGET"
        })
        for action in link_preview["actions"]:
            if action["name"] in shared and action["status"] == "REMOVE":
                action["status"] = "DETACH"
        removal_without_protection = (any(action["status"] in {"REMOVE", "DETACH"} for action in link_preview["actions"])
                                      and all(action["status"] in {"REMOVE", "DETACH", "STALE"}
                                              for action in link_preview["actions"]))
        payload = {key: value for key, value in link_preview.items() if key != "revision"}
        link_preview["revision"] = digest(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                                     ensure_ascii=False).encode("utf-8"))
        link_candidate = {"strategy": strategy, "preview": link_preview,
                          "nested_skills": nested, "unmanifested_skills": unmanifested, "blockers": blockers,
                          "mirror": mirror_preview,
                          "removal_available_without_archive_protection": removal_without_protection and _native_mutation_available(),
                          "ownership_available": True,
                          "root_volume_read_only": volume_observation["root_read_only"],
                          "archive_protection_evidence": protection_evidence,
                          "archive_directory_volumes": volume_observation}
    platform_available = _native_mutation_available()
    link_ready = bool(link_candidate and platform_available
                      and _valid_archive_protection(link_candidate["archive_protection_evidence"], release_id)
                      and not link_candidate["blockers"])
    result = {"client": client, "scope": scope, "project": str(project_path) if project_path else None,
              "project_id": project_id, "release": release_id, "version": source["version"],
              "project_profile_hash": profile_hash,
              "skills": selected, "requested_strategy": strategy, "actual_strategy": strategy if link_ready else "copy",
              "fallback_required": bool(link_candidate and not link_ready),
              "fallback_reason": (("Requested link strategy is unavailable and the copy alternative has conflicts"
                                   if any(action["status"] == "CONFLICT" for action in preview["actions"])
                                   else "Requested link strategy requires a reviewed copy alternative")
                                  if link_candidate and not link_ready else None),
              "platform_mutation_available": platform_available,
              "platform_mutation_reason": (None if platform_available else
                                           "Race-safe native registration mutation is unavailable on this platform"),
              "link_candidate": link_candidate,
              "intent_id": current_intent,
              "root_state": root_state,
              "link_transition_conflicts": sorted(managed_links),
              "cross_scope_conflicts": cross_scope_conflicts, "scope_overlaps": scope_overlaps,
              "shared_destinations": sorted(shared),
              "shared_mutation_conflicts": shared_mutation_conflicts,
              "ownership_state": {"destinations": sorted(rows, key=lambda row: row[0]),
                                  "consumers": consumers, "intents": intents}, "preview": preview}
    if strategy in {"auto", "copy"}:
        # Preserve the opt-in selection itself. An inventory/profile selection
        # includes new packages, while an explicit subset does not.
        result["selection_request"] = None if skills is None else sorted(skills)
        result["ownership_state"]["policies"] = policies
    if _candidate_release is not None:
        result["candidate_release"] = _candidate_release
        result["transition_id"] = _transition_id
        result["projected_releases"] = _projected_releases or {}
    revision = digest(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    return {**result, "revision": revision}


def _replan_copy(manager: Manager, reviewed: dict) -> dict:
    """Repeat the same reviewed selection against its original release boundary."""
    from .project_removal import pending_project_removal

    if pending_project_removal(manager):
        raise RigsmithError("A project removal requires parent recovery before changing native registrations")
    candidate = reviewed.get("candidate_release")
    transition = reviewed.get("transition_id")
    from .native_lifecycle import pending_transition, verify_transition_release
    if candidate is not None:
        verify_transition_release(manager, transition, candidate, reviewed.get("projected_releases"), reviewed)
    elif pending_transition(manager):
        raise RigsmithError("Recover the pending native release transition before changing registrations")
    return plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"],
                             project=Path(reviewed["project"]) if reviewed["project"] else None,
                             skills=reviewed.get("selection_request", reviewed["skills"]),
                             strategy=reviewed["requested_strategy"],
                             remove_stale=reviewed["preview"]["remove_stale"],
                             _candidate_release=candidate, _transition_id=transition,
                             _projected_releases=reviewed.get("projected_releases"))


def _prepare_copy_operations(manager: Manager, reviewed: dict) -> list[str]:
    """Revalidate a reviewed preview and durably journal planned file changes.

    This is an internal phase, not an apply interface.  It intentionally makes
    no native filesystem changes.  A caller must execute or recover every
    returned operation while holding the shared operation lock.
    """
    with manager.lock():
        initialize_registration_schema(manager)
        try:
            fresh = _replan_copy(manager, reviewed)
        except (KeyError, TypeError) as exc:
            raise RigsmithError("Invalid reviewed native registration preview") from exc
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        if fresh["fallback_required"]:
            raise RigsmithError("Review and explicitly choose the proposed copy alternative")
        if fresh["cross_scope_conflicts"] or fresh["shared_mutation_conflicts"] or fresh["link_transition_conflicts"]:
            raise RigsmithError("Native registration has incompatible shared or overlapping destinations")
        if any(action["status"] == "CONFLICT" for action in fresh["preview"]["actions"]):
            raise RigsmithError("Native registration contains conflicts requiring review")
        root = Path(fresh["preview"]["root"])
        operations = []
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy",
                                                "actual_strategy", "intent_id", "revision")}
        context["selection_request"] = fresh["selection_request"]
        context["remove_stale"] = fresh["preview"]["remove_stale"]
        if fresh.get("candidate_release"):
            context["candidate_release"] = fresh["candidate_release"]
            context["transition_id"] = fresh["transition_id"]
        context["intent_id"] = context["intent_id"] or uuid.uuid4().hex
        context["expected_policy"] = next((list(row[1:]) for row in fresh["ownership_state"]["policies"]
                                            if row[0] == context["intent_id"]), None)
        _journal_intent_context(context, fresh)
        with manager.connect() as db:
            for action in fresh["preview"]["actions"]:
                if action["status"] not in {"CREATE", "UPDATE", "REMOVE", "DETACH"}:
                    continue
                operation_id = uuid.uuid4().hex
                destination_key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                before = {"parent": str(root), "leaf": action["name"], "observed": action["observed"],
                          "owned": action["owned"], "root_state": fresh["root_state"]}
                after = {"desired": action["desired"], "context": context,
                         "staging_leaf": f".rigsmith-stage-{operation_id}"}
                db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (operation_id, destination_key, action["status"],
                            json.dumps(before, sort_keys=True), json.dumps(after, sort_keys=True), None, "prepared"))
                operations.append(operation_id)
        return operations


def _validate_pending_copy_operation(manager: Manager, db, row: tuple) -> tuple:
    operation_id, key, action, before_json, after_json = row
    try:
        before = json.loads(before_json)
        after = json.loads(after_json)
        context = after["context"]
        root = Path(before["parent"])
        leaf = before["leaf"]
        observed_before = before["observed"]
        owned = before["owned"]
        desired = after["desired"]
        if (not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                or action not in {"CREATE", "UPDATE", "REMOVE", "DETACH"} or not root.is_absolute()
                or not isinstance(leaf, str) or not _SKILL_ID.fullmatch(leaf) or len(leaf) > 64
                or key != os.path.normcase(os.path.normpath(str(root / leaf)))
                or context["client"] != "codex" or context["scope"] not in {"user", "project"}
                or context["actual_strategy"] != "copy"
                or after["staging_leaf"] != f".rigsmith-stage-{operation_id}"):
            raise ValueError("invalid operation")
        if action == "CREATE":
            if owned is not None or observed_before != {"kind": "missing"}:
                raise ValueError("invalid create")
        else:
            _validate_copy_receipt(owned)
            if observed_before != owned:
                raise ValueError("invalid owned state")
        if action in {"REMOVE", "DETACH"}:
            if desired is not None:
                raise ValueError("invalid removal")
        else:
            _validate_copy_receipt(desired)
        if context["scope"] == "user":
            if context["project"] is not None or context["project_id"] is not None:
                raise ValueError("invalid user scope")
            approved_root = codex_user_skill_root(manager)
        else:
            project = manager._checked_project_path(Path(context["project"]))
            if not context["project_id"] or manager._live_identity(db, project) != context["project_id"]:
                raise ValueError("project identity changed")
            approved_root = project / ".agents" / "skills"
        if (not approved_root.is_absolute() or
                os.path.normcase(os.path.normpath(str(root))) != os.path.normcase(os.path.normpath(str(approved_root)))):
            raise ValueError("unapproved destination")
        receipt = db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
        if ((action == "CREATE" and receipt is not None) or
                (action != "CREATE" and (receipt is None or json.loads(receipt[0]) != owned))):
            raise ValueError("ownership changed")
    except (KeyError, TypeError, ValueError, RigsmithError, OSError) as exc:
        raise RigsmithError(f"Invalid or unsafe pending native operation: {operation_id}") from exc
    return root, leaf, observed_before, owned, desired, context


def _verify_prepared_inputs(manager: Manager, root: Path, leaf: str, desired: dict | None, context: dict) -> dict[str, bytes]:
    """Recheck release, selection and project profile before a native write."""
    try:
        release_id = context["release"]
        selection = context["skills"]
        if (not isinstance(selection, list) or not all(isinstance(item, str) for item in selection)
                or selection != sorted(set(selection))
                or (desired is None and leaf in selection) or (desired is not None and leaf not in selection)
                or context["requested_strategy"] not in ({"auto", "copy", "grouped-link", "individual-links"}
                                                          if desired is None else {"auto", "copy"})
                or not isinstance(context["intent_id"], str)):
            raise RigsmithError("Invalid pending native registration inputs")
        candidate = context.get("candidate_release")
        if candidate is not None:
            from .native_lifecycle import verify_transition_release
            verify_transition_release(manager, context.get("transition_id"), candidate, registration=context)
        if context["scope"] == "user":
            effective_release = candidate or manager.active()["release"]
            if context["project_profile_hash"] is not None:
                raise RigsmithError("Invalid user registration profile")
        else:
            project = manager._checked_project_path(Path(context["project"]))
            settings = manager.project_settings(project)
            effective_release = (settings.get("release") if settings["policy"] == "pinned"
                                 else candidate or manager.active()["release"])
            profile = settings.get("profile_snapshot") or manager.profiles(effective_release).get(settings["profile"])
            if not isinstance(profile, dict):
                raise RigsmithError("Project profile is unavailable")
            validate_profile_files(profile, manager.release(effective_release))
            profile_hash = digest(json.dumps({"settings": settings, "profile": profile}, sort_keys=True,
                                             separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            if profile_hash != context["project_profile_hash"] or not set(selection) <= set(profile["skills"]):
                raise RigsmithError("Project profile changed since native preview")
        if release_id != effective_release:
            raise RigsmithError("Effective release changed since native preview")
        source = verified_packages(manager, release_id)
        if source["version"] != context["version"] or not set(selection) <= set(source["packages"]):
            raise RigsmithError("Native release inputs changed since preview")
        if desired is None:
            return {}
        package = source["packages"][leaf]
        expected = plan_copy_destinations(root, {leaf: package}, {})["actions"][0]["desired"]
        if expected != desired:
            raise RigsmithError("Native package changed since preview")
        return package
    except (KeyError, TypeError, ValueError) as exc:
        raise RigsmithError("Invalid pending native registration inputs") from exc


def _set_prepared_after(manager: Manager, operation_id: str, previous: str, after: dict) -> str:
    serialized = json.dumps(after, sort_keys=True)
    with manager.connect() as db:
        result = db.execute("UPDATE native_skill_operations SET after_state=? "
                            "WHERE id=? AND state='prepared' AND after_state=?", (serialized, operation_id, previous))
        if result.rowcount != 1:
            raise RigsmithError("Native operation changed during staging")
    return serialized


def _verify_held_tree(directories: dict, files: dict) -> None:
    """Verify all held file handles and the exact directory entry set."""
    expected_children = {name: set() for name in directories}
    for relative in [*(name for name in directories if name), *files]:
        path = PurePosixPath(relative)
        folder = "" if str(path.parent) == "." else str(path.parent)
        expected_children[folder].add(path.name)
    for held in files.values():
        held["verify"]()
    for relative, directory in directories.items():
        directory["verify"]()
        with os.scandir(directory["path"]) as entries:
            actual = {entry.name for entry in entries}
        if actual != expected_children[relative]:
            raise RigsmithError(f"Native directory contents changed: {directory['path']}")
        directory["verify"]()


def _commit_created_copy(manager: Manager, operation_id: str, root: Path, leaf: str,
                         desired: dict, context: dict, after_json: str) -> None:
    key = os.path.normcase(os.path.normpath(str(root / leaf)))
    intent_id = context["intent_id"]
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        operation = db.execute("SELECT action, before_state, backup FROM native_skill_operations WHERE id=? AND state='prepared'",
                               (operation_id,)).fetchone()
        if not operation:
            raise RigsmithError("Native operation changed during publication")
        if operation[0] == "CREATE" and db.execute(
                "SELECT 1 FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchone():
            raise RigsmithError("Native copy consumers appeared before creation receipt")
        _check_journaled_intent(db, context, operation_id)
        existing = db.execute("SELECT id FROM native_skill_intents WHERE client=? AND scope=? AND project_id IS ?",
                              (context["client"], context["scope"], context["project_id"])).fetchall()
        if len(existing) > 1 or (existing and existing[0][0] != intent_id):
            raise RigsmithError("Native registration intent changed during publication")
        selection = json.dumps(context["skills"], sort_keys=True)
        if existing:
            db.execute("UPDATE native_skill_intents SET project_path=?, selection=?, requested_strategy=? WHERE id=?",
                       (context["project"], selection, context["requested_strategy"], intent_id))
        else:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (intent_id, context["client"], context["scope"], context["project_id"], context["project"],
                        selection, context["requested_strategy"]))
        if operation[0] == "CREATE":
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), leaf, context["scope"], context["project_id"], context["release"], context["version"],
                        selection, "copy", json.dumps(desired, sort_keys=True), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", (intent_id, key))
        elif operation[0] == "UPDATE":
            _check_exclusive_consumer(db, key, context)
            before = json.loads(operation[1])
            current = db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
            if not current or json.loads(current[0]) != before["owned"]:
                raise RigsmithError("Native ownership changed during update")
            _validate_recovery_backups(manager, db, root, leaf, before["owned"], operation[2], "update")
            db.execute("UPDATE native_skill_destinations SET release=?, version=?, skills=?, identity=?, backup=? "
                       "WHERE destination_key=?", (context["release"], context["version"], selection,
                                                   json.dumps(desired, sort_keys=True), operation[2], key))
        else:
            raise RigsmithError("Unsupported native publication operation")
        _record_copy_policy(db, context)
        updated = db.execute("UPDATE native_skill_operations SET state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?", (operation_id, after_json))
        if updated.rowcount != 1:
            raise RigsmithError("Native operation changed during publication")


def _publish_prepared_create(manager: Manager, operation_id: str) -> None:
    """Publish one journaled new copy using handle-relative Windows operations.

    This internal phase leaves a prepared journal and any partial staging tree
    intact on failure.  It does not resolve conflicts or replace destinations.
    """
    if os.name != "nt":
        raise RigsmithError("Race-safe native copy publication is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row or row[2] not in {"CREATE", "UPDATE"}:
                raise RigsmithError("Prepared native create operation not found")
            root, leaf, _, _, desired, context = _validate_pending_copy_operation(manager, db, row)
            _check_journaled_intent(db, context, operation_id)
            after_json = row[4]
            after = json.loads(after_json)
            if "stage_identity" in after:
                raise RigsmithError("Native staging requires recovery before retrying")
            if row[2] == "UPDATE" and after.get("phase") != "update-removed":
                raise RigsmithError("Native update requires verified removal before publication")
        package = _verify_prepared_inputs(manager, root, leaf, desired, context)
        stage_name = after["staging_leaf"]
        with guard_or_create_directory(root) as parent:
            if (inspect_destination(root, leaf) != {"kind": "missing"}
                    or inspect_destination(root.parent, stage_name) != {"kind": "missing"}):
                raise RigsmithError("Native destination or staging path changed before publication")
            prior_root = after.get("root_identity")
            if prior_root is not None and tuple(prior_root) != parent["identity"]:
                raise RigsmithError("Native root identity changed during publication")
            after["root_identity"] = parent["identity"]
            if "created_directories" not in after:
                after["created_directories"] = parent["created"]
            after_json = _set_prepared_after(manager, operation_id, after_json, after)
            with guard_existing_directory(root.parent, allow_create=True) as source_parent:
                after["staging_parent_identity"] = source_parent["identity"]
                after_json = _set_prepared_after(manager, operation_id, after_json, after)
                with create_directory_exclusive(source_parent, stage_name) as stage:
                    after["stage_identity"] = stage["identity"]
                    after_json = _set_prepared_after(manager, operation_id, after_json, after)
                    with ExitStack() as stage_directories_stack, ExitStack() as stage_files_stack:
                        directories = {"": stage}
                        directory_stacks = {}
                        for relative in sorted(desired["directories"], key=lambda value: (value.count("/"), value)):
                            folder = PurePosixPath(relative)
                            parent_name = "" if str(folder.parent) == "." else str(folder.parent)
                            directory_stacks[relative] = ExitStack()
                            stage_directories_stack.callback(directory_stacks[relative].close)
                            directories[relative] = directory_stacks[relative].enter_context(
                                create_directory_exclusive(directories[parent_name], folder.name))
                        staged_files = {}
                        for relative in sorted(package, key=lambda value: (value == "SKILL.md", value)):
                            filename = PurePosixPath(relative)
                            parent_name = "" if str(filename.parent) == "." else str(filename.parent)
                            staged_files[relative] = stage_files_stack.enter_context(
                                create_file_guarded(directories[parent_name], filename.name, package[relative]))
                        _verify_held_tree(directories, staged_files)
                        after["staged_directories"] = {name: directory["identity"] for name, directory in directories.items()}
                        after["staged_files"] = {name: file["identity"] for name, file in staged_files.items()}
                        after_json = _set_prepared_after(manager, operation_id, after_json, after)
                        _verify_prepared_inputs(manager, root, leaf, desired, context)
                        if inspect_destination(root, leaf) != {"kind": "missing"}:
                            raise RigsmithError("Native destination changed before publication")
                        after["phase"] = "publishing"
                        after_json = _set_prepared_after(manager, operation_id, after_json, after)
                        with create_directory_exclusive(parent, leaf) as installed:
                            after["installed_identity"] = installed["identity"]
                            after["installed_directories"] = {}
                            after["installed_files"] = {}
                            after_json = _set_prepared_after(manager, operation_id, after_json, after)
                            with ExitStack() as installed_directories_stack, ExitStack() as installed_files_stack:
                                installed_directories = {"": installed}
                                for relative in sorted(desired["directories"], key=lambda value: (value.count("/"), value)):
                                    folder = PurePosixPath(relative)
                                    parent_name = "" if str(folder.parent) == "." else str(folder.parent)
                                    installed_directories[relative] = installed_directories_stack.enter_context(
                                        create_directory_exclusive(installed_directories[parent_name], folder.name))
                                    after["installed_directories"][relative] = installed_directories[relative]["identity"]
                                    after_json = _set_prepared_after(manager, operation_id, after_json, after)
                                installed_files = {}
                                for relative in sorted(package, key=lambda value: (value == "SKILL.md", value)):
                                    if relative == "SKILL.md":
                                        _verify_held_tree(installed_directories, installed_files)
                                        _verify_prepared_inputs(manager, root, leaf, desired, context)
                                    filename = PurePosixPath(relative)
                                    parent_name = "" if str(filename.parent) == "." else str(filename.parent)
                                    temporary_name = f".rigsmith-entry-{operation_id}" if relative == "SKILL.md" else filename.name
                                    installed_files[relative] = installed_files_stack.enter_context(
                                        create_file_guarded(installed_directories[parent_name], temporary_name, package[relative]))
                                    if relative == "SKILL.md":
                                        after["entry_temporary_identity"] = installed_files[relative]["identity"]
                                        after_json = _set_prepared_after(manager, operation_id, after_json, after)
                                        rename_guarded_file_no_replace(installed_directories[parent_name],
                                                                       installed_files[relative], filename.name)
                                    after["installed_files"][relative] = installed_files[relative]["identity"]
                                    after_json = _set_prepared_after(manager, operation_id, after_json, after)
                                _verify_held_tree(installed_directories, installed_files)
                                _verify_held_tree(directories, staged_files)
                                after["phase"] = "cleaning-stage"
                                after_json = _set_prepared_after(manager, operation_id, after_json, after)
                                for relative in sorted(staged_files):
                                    staged_files[relative]["delete"]()
                                stage_files_stack.close()
                                for relative in sorted(directory_stacks, key=lambda value: (value.count("/"), value), reverse=True):
                                    delete_empty_directory(directories[relative])
                                    directory_stacks[relative].close()
                                delete_empty_directory(stage)
                                _verify_held_tree(installed_directories, installed_files)
                                _verify_prepared_inputs(manager, root, leaf, desired, context)
                                parent["verify"]()
                                _commit_created_copy(manager, operation_id, root, leaf, desired, context, after_json)


def _backup_prepared_copy(manager: Manager, operation_id: str) -> dict[str, str]:
    """Back up unchanged owned files and record each backup in the journal.

    No native file is modified.  A failure retains both the prepared operation
    and any successfully written backups for inspection or a later retry.
    """
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row:
                raise RigsmithError("Prepared native operation not found")
            root, leaf, _, _, _, _ = _validate_pending_copy_operation(manager, db, row)
            if row[2] not in {"UPDATE", "REMOVE"}:
                raise RigsmithError("Native backups require an owned update or removal")
        with guard_existing_directory(root / leaf) as guard:
            backups = _backup_prepared_copy_guarded(manager, operation_id)
            guard["verify"]()
            return backups


@contextmanager
def _write_copy_backup(directory: Path, data: bytes, metadata: bytes, bind_identity: bool):
    if not bind_identity:
        directory.mkdir(parents=True, exist_ok=False)
        check_path(Path(directory.anchor), directory)
        exclusive_write(directory / "content", data)
        exclusive_write(directory / "backup.json", metadata)
        yield None
        return
    with (guard_or_create_directory(directory.parent) as parent,
          create_directory_exclusive(parent, directory.name) as folder,
          create_file_guarded(folder, "content", data) as content,
          create_file_guarded(folder, "backup.json", metadata) as record):
        yield {"directory": list(folder["identity"]), "content": list(content["identity"]),
               "metadata": list(record["identity"])}


def _backup_prepared_copy_guarded(manager: Manager, operation_id: str) -> dict[str, str]:
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state, backup "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row:
                raise RigsmithError("Prepared native operation not found")
            root, leaf, before, owned, _, context = _validate_pending_copy_operation(manager, db, row[:5])
            if row[2] not in {"UPDATE", "REMOVE"}:
                raise RigsmithError("Native backups require an owned update or removal")
            try:
                backups = json.loads(row[5]) if row[5] else {}
            except (TypeError, ValueError) as exc:
                raise RigsmithError("Invalid native operation backup records") from exc
            if (not isinstance(backups, dict) or not set(backups) <= set(owned["files"])
                    or not all(isinstance(key, str) and isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
                               for key, value in backups.items()) or len(set(backups.values())) != len(backups)):
                raise RigsmithError("Invalid native operation backup records")
        bind_identity = row[2] == "REMOVE" and context.get("project_removal_id") is not None
        after_json = row[4]
        after = json.loads(after_json)
        if bind_identity and set(after.get("backup_identities", {})) != set(backups.values()):
            raise RigsmithError("Project skill backup identity evidence is incomplete")
        if inspect_destination(root, leaf) != before:
            raise RigsmithError("Native destination changed before backup")
        for relative, expected_hash in sorted(owned["files"].items()):
            source = (root / leaf).joinpath(*_safe_parts(relative))
            check_path(Path(root.anchor), source)
            if relative in backups:
                backup_id = backups[relative]
                expected_path = manager.root / "backups" / backup_id / "content"
                with manager.connect() as db:
                    record = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
                if (not record or os.path.normcase(os.path.normpath(record[0])) != os.path.normcase(os.path.normpath(str(source)))
                        or os.path.normcase(os.path.normpath(record[1])) != os.path.normcase(os.path.normpath(str(expected_path)))
                        or record[2] != expected_hash):
                    raise RigsmithError(f"Invalid native backup record: {backup_id}")
                check_path(Path(expected_path.anchor), expected_path)
                if digest(_read_checked_file(expected_path, expected_path.lstat())) != expected_hash:
                    raise RigsmithError(f"Native backup integrity failed: {backup_id}")
                continue
            info = source.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400):
                raise RigsmithError(f"Unsafe native file during backup: {source}")
            data = _read_checked_file(source, info)
            if digest(data) != expected_hash:
                raise RigsmithError(f"Native file changed during backup: {source}")
            backup_id = uuid.uuid4().hex
            backup_dir = manager.root / "backups" / backup_id
            check_path(Path(backup_dir.anchor), backup_dir)
            stored = backup_dir / "content"
            created = datetime.now(timezone.utc).isoformat()
            metadata = json_bytes({"original": str(source), "hash": expected_hash, "created": created})
            previous = json.dumps(backups, sort_keys=True) if backups else None
            backups[relative] = backup_id
            with _write_copy_backup(backup_dir, data, metadata, bind_identity) as identity, manager.connect() as db:
                if identity is not None:
                    after.setdefault("backup_identities", {})[backup_id] = identity
                elif digest(_read_checked_file(stored, stored.lstat())) != expected_hash:
                    raise RigsmithError(f"Native backup verification failed: {backup_id}")
                db.execute("INSERT INTO backups VALUES (?, ?, ?, ?, ?)",
                           (backup_id, str(source), str(stored), expected_hash, created))
                if context["scope"] == "project":
                    db.execute("INSERT INTO native_skill_project_backups VALUES (?, ?, ?, ?)",
                               (backup_id, context["project_id"], f"{leaf}/{relative}", str(source)))
                next_after = json.dumps(after, sort_keys=True) if bind_identity else after_json
                updated = db.execute("UPDATE native_skill_operations SET backup=?, after_state=? WHERE id=? "
                                     "AND state='prepared' AND backup IS ? AND after_state=?",
                                     (json.dumps(backups, sort_keys=True), next_after, operation_id, previous, after_json))
                if updated.rowcount != 1:
                    raise RigsmithError("Native operation changed during backup")
                after_json = next_after
        if inspect_destination(root, leaf) != before:
            raise RigsmithError("Native destination changed during backup")
        return backups


@contextmanager
def _guard_owned_copy(root: Path, leaf: str, identity: dict):
    """Hold owned files and directory identities while checking the full tree."""
    _validate_copy_receipt(identity)
    if os.name != "nt":
        raise RigsmithError("Handle-bound native copy mutation is unavailable on this platform")
    if inspect_destination(root, leaf) != identity:
        raise RigsmithError("Native destination changed since ownership review")
    with ExitStack() as directories_stack, ExitStack() as files_stack:
        parent = directories_stack.enter_context(guard_existing_directory(root, allow_create=True))
        package = directories_stack.enter_context(guard_existing_directory(root / leaf, allow_create=True,
                                                                             allow_rename=True, deny_write=True))
        directories = {"": package}
        for relative in sorted(identity["directories"], key=lambda value: (value.count("/"), value)):
            directories[relative] = directories_stack.enter_context(
                guard_existing_directory((root / leaf).joinpath(*_safe_parts(relative)), allow_create=True,
                                         allow_rename=True, deny_write=True))
        files = {}
        for relative, expected in sorted(identity["files"].items()):
            path = PurePosixPath(relative)
            folder = "" if str(path.parent) == "." else str(path.parent)
            files[relative] = files_stack.enter_context(guard_owned_file(directories[folder], path.name, expected))
        expected_children = {name: set() for name in directories}
        for relative in [*identity["directories"], *identity["files"]]:
            path = PurePosixPath(relative)
            folder = "" if str(path.parent) == "." else str(path.parent)
            expected_children[folder].add(path.name)
        for relative, directory in directories.items():
            directory["verify"]()
            with os.scandir(directory["path"]) as entries:
                actual = {entry.name for entry in entries}
            if actual != expected_children[relative]:
                raise RigsmithError(f"Native directory contents changed: {directory['path']}")
            directory["verify"]()
        yield {"parent": parent, "directories": directories, "files": files,
               "release_files": files_stack.close}


def _delete_verified_stage(root: Path, leaf: str, identity: dict, expected_directory_identity=None,
                           expected_directories=None, expected_files=None) -> None:
    """Remove only the held, verified objects in a completed Windows stage."""
    if inspect_destination(root, leaf) != identity:
        raise RigsmithError(f"Staged package changed; inspect retained files: {root / leaf}")
    with _guard_owned_copy(root, leaf, identity) as held:
        if (expected_directory_identity is not None
                and held["directories"][""]["identity"] != tuple(expected_directory_identity)):
            raise RigsmithError("Staged package directory identity changed during cleanup")
        if expected_directories is not None and (
                set(expected_directories) != set(held["directories"])
                or any(tuple(expected_directories[name]) != directory["identity"]
                       for name, directory in held["directories"].items())):
            raise RigsmithError("Staged package directory identity changed during cleanup")
        if expected_files is not None and (
                set(expected_files) != set(held["files"])
                or any(tuple(expected_files[name]) != file["identity"] for name, file in held["files"].items())):
            raise RigsmithError("Staged package file identity changed during cleanup")
        directory_ids = {name: value["identity"] for name, value in held["directories"].items()}
        for file in held["files"].values():
            file["delete"]()
        held["release_files"]()
        empty = {"kind": "directory", "files": {}, "directories": identity["directories"]}
        if inspect_destination(root, leaf) != empty:
            raise RigsmithError("Staged package changed during cleanup")
        for directory in held["directories"].values():
            directory["verify"]()
    for relative in sorted(directory_ids, key=lambda value: (value.count("/"), value), reverse=True):
        path = root / leaf if not relative else (root / leaf).joinpath(*_safe_parts(relative))
        with guard_existing_directory(path, allow_rename=True, deny_write=True) as directory:
            if directory["identity"] != directory_ids[relative]:
                raise RigsmithError("Staged package directory changed during cleanup")
            delete_empty_directory(directory)


def _check_exclusive_consumer(db, key: str, context: dict) -> None:
    consumers = db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchall()
    if consumers != [(context["intent_id"],)]:
        raise RigsmithError("Native destination has other or changed consumers")


def _detach_prepared_copy(manager: Manager, operation_id: str) -> None:
    """Remove this intent's reference while preserving a shared owned copy."""
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row or row[2] != "DETACH":
                raise RigsmithError("Prepared native detach operation not found")
            root, leaf, _, owned, desired, context = _validate_pending_copy_operation(manager, db, row)
            _check_journaled_intent(db, context, operation_id)
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        with _guard_owned_copy(root, leaf, owned) as guard:
            _verify_prepared_inputs(manager, root, leaf, desired, context)
            _verify_held_tree(guard["directories"], guard["files"])
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                _check_journaled_intent(db, context, operation_id)
                consumers = {item[0] for item in db.execute(
                    "SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (row[1],))}
                if context["intent_id"] not in consumers or len(consumers) < 2:
                    raise RigsmithError("Native shared consumers changed during detach")
                receipt = db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?", (row[1],)).fetchone()
                if not receipt or json.loads(receipt[0]) != owned:
                    raise RigsmithError("Native ownership changed during detach")
                _verify_held_tree(guard["directories"], guard["files"])
                db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?",
                           (context["intent_id"], row[1]))
                changed = db.execute("UPDATE native_skill_intents SET selection=?, requested_strategy=? WHERE id=?",
                                     (json.dumps(context["skills"], sort_keys=True), context["requested_strategy"], context["intent_id"]))
                if changed.rowcount != 1:
                    raise RigsmithError("Native registration intent changed during detach")
                _record_copy_policy(db, context)
                after = json.loads(row[4])
                if context.get("project_removal_id") is not None:
                    after["detached_identity"] = {
                        "root": list(guard["parent"]["identity"]),
                        "directories": {name: list(item["identity"]) for name, item in guard["directories"].items()},
                        "files": {name: list(item["identity"]) for name, item in guard["files"].items()},
                    }
                updated = db.execute("UPDATE native_skill_operations SET state='completed', after_state=? "
                                     "WHERE id=? AND state='prepared' AND after_state=?",
                                     (json.dumps(after, sort_keys=True), operation_id, row[4]))
                if updated.rowcount != 1:
                    raise RigsmithError("Native operation changed during detach")


def _commit_kept_copies(manager: Manager, reviewed: dict) -> str:
    """Record a reviewed intent and consumers for unchanged owned copies.

    This finalization phase only accepts a preview with no pending mutations.
    It must not adopt foreign copies or change native files.
    """
    with manager.lock():
        initialize_registration_schema(manager)
        try:
            fresh = _replan_copy(manager, reviewed)
        except (KeyError, TypeError) as exc:
            raise RigsmithError("Invalid reviewed native registration preview") from exc
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        if (fresh["fallback_required"] or fresh["cross_scope_conflicts"] or fresh["shared_mutation_conflicts"]
                or fresh["link_transition_conflicts"]):
            raise RigsmithError("Native registration has unresolved strategy or destination conflicts")
        actions = fresh["preview"]["actions"]
        if any(action["status"] not in {"KEEP", "STALE"} for action in actions):
            raise RigsmithError("Native registration still requires mutations or conflict resolution")
        root = Path(fresh["preview"]["root"])
        intent_id = fresh["intent_id"] or uuid.uuid4().hex
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy",
                                                "actual_strategy")}
        context["intent_id"] = intent_id
        if fresh.get("candidate_release"):
            context["candidate_release"] = fresh["candidate_release"]
            context["transition_id"] = fresh["transition_id"]
        with ExitStack() as stack:
            guarded = []
            for action in actions:
                if action["status"] != "KEEP":
                    continue
                _verify_prepared_inputs(manager, root, action["name"], action["desired"], context)
                guard = stack.enter_context(_guard_owned_copy(root, action["name"], action["owned"]))
                guarded.append((action, guard))
            for action, guard in guarded:
                _verify_held_tree(guard["directories"], guard["files"])
                _verify_prepared_inputs(manager, root, action["name"], action["desired"], context)
            expected_rows = {row[0]: row for row in fresh["ownership_state"]["destinations"]}
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute("SELECT id, client, scope, project_id, project_path, selection, requested_strategy "
                                      "FROM native_skill_intents WHERE client=? AND scope=? AND project_id IS ?",
                                      (fresh["client"], fresh["scope"], fresh["project_id"])).fetchall()
                expected_intents = [tuple(row) for row in fresh["ownership_state"]["intents"]
                                    if tuple(row[1:4]) == (fresh["client"], fresh["scope"], fresh["project_id"])]
                if existing != expected_intents or len(existing) > 1 or (existing and existing[0][0] != intent_id):
                    raise RigsmithError("Native registration intent changed during finalization")
                policy = db.execute("SELECT intent_id, selection, remove_stale FROM native_skill_policies WHERE intent_id=?",
                                    (intent_id,)).fetchone()
                expected_policy = next((row for row in fresh["ownership_state"]["policies"] if row[0] == intent_id), None)
                if policy != expected_policy:
                    raise RigsmithError("Native registration policy changed during finalization")
                selection = json.dumps(fresh["skills"], sort_keys=True)
                if existing:
                    db.execute("UPDATE native_skill_intents SET project_path=?, selection=?, requested_strategy=? WHERE id=?",
                               (fresh["project"], selection, fresh["requested_strategy"], intent_id))
                else:
                    db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (intent_id, fresh["client"], fresh["scope"], fresh["project_id"],
                                fresh["project"], selection, fresh["requested_strategy"]))
                if not fresh.get("transition_id"):
                    db.execute("INSERT OR REPLACE INTO native_skill_policies VALUES (?, ?, ?)",
                               (intent_id, json.dumps(fresh["selection_request"], sort_keys=True),
                                int(fresh["preview"]["remove_stale"])))
                for action, guard in guarded:
                    key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                    row = db.execute("SELECT destination_key, parent, leaf, scope, project_id, release, version, "
                                     "skills, strategy, identity, backup FROM native_skill_destinations WHERE destination_key=?",
                                     (key,)).fetchone()
                    if row != expected_rows.get(key):
                        raise RigsmithError("Native ownership changed during finalization")
                    _verify_held_tree(guard["directories"], guard["files"])
                    consumers = {item[0] for item in db.execute(
                        "SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))}
                    expected_consumers = {item[0] for item in fresh["ownership_state"]["consumers"] if item[1] == key}
                    if consumers != expected_consumers:
                        raise RigsmithError("Native copy consumers changed during finalization")
                    if not consumers - {intent_id}:
                        db.execute("UPDATE native_skill_destinations SET release=?, version=?, skills=? WHERE destination_key=?",
                                   (fresh["release"], fresh["version"], selection, key))
                    db.execute("INSERT OR IGNORE INTO native_skill_consumers VALUES (?, ?)", (intent_id, key))
                for action, guard in guarded:
                    _verify_prepared_inputs(manager, root, action["name"], action["desired"], context)
                    _verify_held_tree(guard["directories"], guard["files"])
        return intent_id


def apply_registration(manager: Manager, reviewed: dict) -> dict:
    """Apply reviewed copy or protected link changes and shared-consumer changes.

    Interrupted operations remain journaled for review.
    """
    if not _native_mutation_available():
        raise RigsmithError("Race-safe native registration mutation is unavailable on this platform")
    with manager.lock():
        initialize_registration_schema(manager)
        try:
            fresh = _replan_copy(manager, reviewed)
        except (KeyError, TypeError) as exc:
            raise RigsmithError("Invalid reviewed native registration preview") from exc
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        if fresh["requested_strategy"] in {"grouped-link", "individual-links"}:
            if fresh["fallback_required"]:
                if fresh["link_candidate"]["removal_available_without_archive_protection"]:
                    return {"intent_id": fresh["intent_id"], "operations": remove_registration_links(manager, fresh)}
                raise RigsmithError("Review and explicitly choose the proposed copy alternative")
            try:
                return _apply_link_registration(manager, fresh)
            except OSError as exc:
                raise RigsmithError("Native link operation failed; inspect and recover any pending operations, "
                                    "then review an explicit copy alternative if appropriate") from exc
        operations = _prepare_copy_operations(manager, fresh)
        for operation_id in operations:
            with manager.connect() as db:
                row = db.execute("SELECT action FROM native_skill_operations WHERE id=? AND state='prepared'",
                                 (operation_id,)).fetchone()
            if not row:
                raise RigsmithError("Prepared native operation disappeared")
            if row[0] == "CREATE":
                _publish_prepared_create(manager, operation_id)
            elif row[0] == "REMOVE":
                _remove_prepared_copy(manager, operation_id)
            elif row[0] == "DETACH":
                _detach_prepared_copy(manager, operation_id)
            elif row[0] == "UPDATE":
                _update_prepared_copy(manager, operation_id)
            else:
                raise RigsmithError("Unsupported prepared native operation")
        completed = _replan_copy(manager, fresh)
        intent_id = _commit_kept_copies(manager, completed)
        return {"intent_id": intent_id, "operations": operations}


def _apply_link_registration(manager: Manager, reviewed: dict) -> dict:
    """Execute protected links after the public preview permits that strategy."""
    with manager.lock():
        project = Path(reviewed["project"]) if reviewed["project"] else None
        actions = reviewed["link_candidate"]["preview"]["actions"]
        if any(action["status"] == "RETARGET" for action in actions):
            if any(action["status"] in {"REMOVE", "DETACH"} for action in actions):
                _review_link_retargets(manager, reviewed, _allow_create=True, _allow_remove=True)
                removed = remove_registration_links(manager, reviewed, _allow_pending_create=True,
                                                    _allow_pending_retarget=True)
                updated = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                            skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                            remove_stale=reviewed["preview"]["remove_stale"])
                retained = [item for item in actions if item["status"] not in {"REMOVE", "DETACH"}]
                root = Path(reviewed["preview"]["root"])
                keys = {os.path.normcase(os.path.normpath(str(root / item["name"])))
                        for item in retained if item["status"] != "CREATE"}
                if (updated["link_candidate"]["preview"]["actions"] != retained
                        or any(updated[key] != reviewed[key] for key in
                               ("client", "scope", "project", "project_id", "project_profile_hash", "release",
                                "version", "skills", "requested_strategy", "root_state"))
                        or {tuple(item) for item in reviewed["ownership_state"]["consumers"] if item[1] in keys}
                        != {tuple(item) for item in updated["ownership_state"]["consumers"] if item[1] in keys}):
                    raise RigsmithError("Native links changed during removal; review a new plan")
                remaining = _apply_link_registration(manager, updated)
                return {"intent_id": remaining["intent_id"], "operations": removed + remaining["operations"]}
            if any(action["status"] not in {"RETARGET", "KEEP", "STALE", "CREATE"} for action in actions):
                raise RigsmithError("Mixed native link retarget and removal requires review")
            operations = _prepare_link_retargets(manager, reviewed, _allow_create=True)
            for operation_id in operations:
                _execute_prepared_link_retarget(manager, operation_id)
            completed = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                          skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                          remove_stale=reviewed["preview"]["remove_stale"])
            expected = {action["name"]: action for action in actions}
            current = {action["name"]: action for action in completed["link_candidate"]["preview"]["actions"]}
            if (set(expected) != set(current) or any(completed[key] != reviewed[key] for key in
                    ("client", "scope", "project", "project_id", "project_profile_hash", "release",
                     "version", "skills", "requested_strategy", "root_state"))):
                raise RigsmithError("Native links changed during retarget; review a new plan")
            old_intents = [tuple(item) for item in reviewed["ownership_state"]["intents"]
                           if item[0] == reviewed["intent_id"]]
            new_intents = [tuple(item) for item in completed["ownership_state"]["intents"]
                           if item[0] == reviewed["intent_id"]]
            if old_intents != new_intents:
                raise RigsmithError("Native registration intent changed during retarget; review a new plan")
            for name, old_action in expected.items():
                new_action = current[name]
                if old_action["status"] == "RETARGET":
                    if (new_action["status"] != "KEEP" or new_action["desired"] != old_action["desired"]
                            or new_action["observed"].get("identity") != old_action["owned"]["identity"]):
                        raise RigsmithError("Native links changed during retarget; review a new plan")
                elif new_action != old_action:
                    raise RigsmithError("Native links changed during retarget; review a new plan")
            keys = {os.path.normcase(os.path.normpath(str(Path(reviewed["preview"]["root"]) / name)))
                    for name, action in expected.items() if action["status"] != "CREATE"}
            if ({tuple(item) for item in reviewed["ownership_state"]["consumers"] if item[1] in keys}
                    != {tuple(item) for item in completed["ownership_state"]["consumers"] if item[1] in keys}):
                raise RigsmithError("Native link consumers changed during retarget; review a new plan")
            if any(action["status"] == "CREATE" for action in actions):
                created = _prepare_link_creations(manager, completed)
                for operation_id in created:
                    _publish_prepared_link(manager, operation_id)
                operations.extend(created)
                completed = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                              skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                              remove_stale=reviewed["preview"]["remove_stale"])
            intent_id = _commit_kept_links(manager, completed)
            return {"intent_id": intent_id, "operations": operations}
        removals = [action for action in actions if action["status"] in {"REMOVE", "DETACH"}]
        removed_operations = []
        if removals:
            if any(action["status"] not in {"KEEP", "STALE", "CREATE", "REMOVE", "DETACH"} for action in actions):
                raise RigsmithError("Native link retargeting or conflicts require review")
            candidate = reviewed["link_candidate"]
            if (reviewed["cross_scope_conflicts"] or reviewed["shared_mutation_conflicts"]
                    or not _valid_archive_protection(candidate["archive_protection_evidence"], reviewed["release"])
                    or any(item != "Archive write protection has not been established" for item in candidate["blockers"])
                    or not _recheck_archive_protection(manager, reviewed["release"], candidate["archive_protection_evidence"])):
                raise RigsmithError("Native link candidate has conflicts or lacks archive protection")
            removed_operations = remove_registration_links(manager, reviewed, _allow_pending_create=True)
            updated = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                        skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                        remove_stale=reviewed["preview"]["remove_stale"])
            old_kept = [action for action in actions if action["status"] in {"KEEP", "STALE", "CREATE"}]
            root = Path(reviewed["preview"]["root"])
            kept_keys = {os.path.normcase(os.path.normpath(str(root / action["name"])))
                         for action in old_kept if action["status"] in {"KEEP", "STALE"}}
            prior_consumers = {tuple(item) for item in reviewed["ownership_state"]["consumers"] if item[1] in kept_keys}
            current_consumers = {tuple(item) for item in updated["ownership_state"]["consumers"] if item[1] in kept_keys}
            if (updated["link_candidate"]["preview"]["actions"] != old_kept
                    or prior_consumers != current_consumers
                    or any(updated[key] != reviewed[key] for key in
                           ("client", "scope", "project", "project_id", "project_profile_hash", "release",
                            "version", "skills", "requested_strategy", "root_state"))):
                raise RigsmithError("Native links changed during removal; review a new plan")
            if any(action["status"] == "CREATE" for action in old_kept):
                created = _prepare_link_creations(manager, updated)
                for operation_id in created:
                    _publish_prepared_link(manager, operation_id)
                updated = plan_registration(manager, client=updated["client"], scope=updated["scope"], project=project,
                                            skills=updated["skills"], strategy=updated["requested_strategy"],
                                            remove_stale=updated["preview"]["remove_stale"])
                removed_operations.extend(created)
                old_kept = updated["link_candidate"]["preview"]["actions"]
            if not any(action["status"] == "KEEP" for action in old_kept):
                return {"intent_id": reviewed["intent_id"], "operations": removed_operations}
            intent_id = _commit_kept_links(manager, updated)
            return {"intent_id": intent_id, "operations": removed_operations}
        operations = _prepare_link_creations(manager, reviewed)
        for operation_id in operations:
            _publish_prepared_link(manager, operation_id)
        completed = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                      skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                      remove_stale=reviewed["preview"]["remove_stale"])
        intent_id = _commit_kept_links(manager, completed)
        return {"intent_id": intent_id, "operations": operations}


def _advance_link_root_snapshots(manager: Manager, completed_id: str, operations: list[str], *, db=None, parent=None) -> None:
    """Record only root directories created by an earlier operation in this batch."""
    with (manager.connect() if db is None else nullcontext(db)) as db:
        row = db.execute("SELECT before_state, after_state FROM native_skill_operations "
                         "WHERE id=? AND action='CREATE_LINK' AND state='completed'", (completed_id,)).fetchone()
        if not row:
            raise RigsmithError("Completed native link operation disappeared")
        before, after = map(json.loads, row)
        if (not isinstance(operations, list) or not operations or len(set(operations)) != len(operations)
                or completed_id not in operations or after.get("batch") != operations):
            raise RigsmithError("Native link batch changed during root creation")
        old = before["root_state"]
        root = Path(before["parent"])
        created = after.get("created_directories", [])
        with ExitStack() as stack:
            parent = parent or stack.enter_context(guard_existing_directory(root, allow_create=True, allow_rename=True))
            if parent["path"] != root:
                raise RigsmithError("Native root guard changed during link batch")
            current = _native_root_state(root)
            if current != old:
                if (current["missing"] or current["existing"][:len(old["existing"])] != old["existing"]
                        or [item["path"] for item in created] != old["missing"]
                        or [item["path"] for item in current["existing"][len(old["existing"]):]] != old["missing"]):
                    raise RigsmithError("Native root changed outside the reviewed link batch")
                for item in created:
                    identity = item.get("identity")
                    if (not isinstance(identity, list) or len(identity) != 3
                            or not all(isinstance(value, int) for value in identity)):
                        raise RigsmithError("Invalid created native root identity")
                    directory = stack.enter_context(guard_existing_directory(Path(item["path"])))
                    if list(directory["identity"]) != identity:
                        raise RigsmithError("Native root changed outside the reviewed link batch")
                parent["verify"]()
                if _native_root_state(root) != current:
                    raise RigsmithError("Native root changed outside the reviewed link batch")
            for operation_id in operations:
                if operation_id == completed_id:
                    continue
                pending = db.execute("SELECT before_state, after_state, state FROM native_skill_operations "
                                     "WHERE id=? AND action='CREATE_LINK'", (operation_id,)).fetchone()
                if not pending:
                    raise RigsmithError("Native link batch member disappeared")
                pending_before, pending_after = map(json.loads, pending[:2])
                if (pending_after.get("context") != after.get("context")
                        or pending_after.get("protection") != after.get("protection")
                        or pending_after.get("batch") != operations):
                    raise RigsmithError("Pending native link changed during root creation")
                if pending[2] == "completed":
                    continue
                if pending[2] != "prepared":
                    raise RigsmithError("Native link batch member is no longer prepared")
                if (pending_before["parent"] != str(root) or pending_before["root_state"] != old
                        or pending_before.get("original_root_state") != before.get("original_root_state")
                        or pending_after.get("phase") is not None
                        or inspect_link_destination(root, pending_before["leaf"]) != {"kind": "missing"}):
                    raise RigsmithError("Pending native link changed during root creation")
                parent["verify"]()
                pending_before["root_state"] = current
                changed = db.execute("UPDATE native_skill_operations SET before_state=? "
                                     "WHERE id=? AND state='prepared' AND before_state=? AND after_state=?",
                                     (json.dumps(pending_before, sort_keys=True), operation_id, pending[0], pending[1]))
                if changed.rowcount != 1:
                    raise RigsmithError("Pending native link changed during root creation")


def _commit_kept_links(manager: Manager, reviewed: dict) -> str:
    """Attach a consumer only to the exact protected, owned links reviewed."""
    if os.name != "nt":
        raise RigsmithError("Handle-bound native link registration is unavailable on this platform")
    with manager.lock():
        project = Path(reviewed["project"]) if reviewed["project"] else None
        fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"],
                                  project=project, skills=reviewed["skills"],
                                  strategy=reviewed["requested_strategy"],
                                  remove_stale=reviewed["preview"]["remove_stale"])
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        candidate = fresh["link_candidate"]
        if (not candidate or not _valid_archive_protection(candidate["archive_protection_evidence"], fresh["release"])
                or fresh["cross_scope_conflicts"] or fresh["shared_mutation_conflicts"]
                or any(item != "Archive write protection has not been established" for item in candidate["blockers"])):
            raise RigsmithError("Native link candidate has conflicts or lacks archive protection")
        actions = candidate["preview"]["actions"]
        if any(action["status"] not in {"KEEP", "STALE"} for action in actions):
            raise RigsmithError("Native link registration still requires changes or conflict resolution")
        root = Path(fresh["preview"]["root"])
        intent_id = fresh["intent_id"] or uuid.uuid4().hex
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy")}
        context.update(intent_id=intent_id, actual_strategy=fresh["requested_strategy"])
        after = {"protection": candidate["archive_protection_evidence"]}
        expected_rows = {row[0]: row for row in fresh["ownership_state"]["destinations"]}
        with ExitStack() as stack:
            if _native_root_state(root) != fresh["root_state"]:
                raise RigsmithError("Native root changed since link review")
            held = []
            if any(action["status"] == "KEEP" for action in actions):
                parent = stack.enter_context(guard_existing_directory(root, allow_create=True, allow_rename=True))
                for action in actions:
                    if action["status"] == "KEEP":
                        link = stack.enter_context(guard_owned_link(parent, action["name"], action["owned"]))
                        held.append((action, link))
            _verify_link_creation_inputs(manager, root, context, after, uuid.uuid4().hex)
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute("SELECT id, client, scope, project_id, project_path, selection, requested_strategy "
                                      "FROM native_skill_intents WHERE client=? AND scope=? AND project_id IS ?",
                                      (fresh["client"], fresh["scope"], fresh["project_id"])).fetchall()
                expected_intents = [tuple(row) for row in fresh["ownership_state"]["intents"]
                                    if tuple(row[1:4]) == (fresh["client"], fresh["scope"], fresh["project_id"])]
                if existing != expected_intents or len(existing) > 1 or (existing and existing[0][0] != intent_id):
                    raise RigsmithError("Native registration intent changed during link finalization")
                selection = json.dumps(fresh["skills"], sort_keys=True)
                if existing:
                    db.execute("UPDATE native_skill_intents SET project_path=?, selection=?, requested_strategy=? WHERE id=?",
                               (fresh["project"], selection, fresh["requested_strategy"], intent_id))
                else:
                    db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (intent_id, fresh["client"], fresh["scope"], fresh["project_id"],
                                fresh["project"], selection, fresh["requested_strategy"]))
                for action, link in held:
                    key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                    row = db.execute("SELECT destination_key, parent, leaf, scope, project_id, release, version, "
                                     "skills, strategy, identity, backup FROM native_skill_destinations "
                                     "WHERE destination_key=?", (key,)).fetchone()
                    if row != expected_rows.get(key):
                        raise RigsmithError("Native link ownership changed during finalization")
                    expected_consumers = {item[0] for item in fresh["ownership_state"]["consumers"] if item[1] == key}
                    consumers = {item[0] for item in db.execute(
                        "SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))}
                    if consumers != expected_consumers:
                        raise RigsmithError("Native link consumers changed during finalization")
                    link["verify"]()
                    if not consumers - {intent_id}:
                        db.execute("UPDATE native_skill_destinations SET release=?, version=?, skills=? WHERE destination_key=?",
                                   (fresh["release"], fresh["version"], selection, key))
                    db.execute("INSERT OR IGNORE INTO native_skill_consumers VALUES (?, ?)", (intent_id, key))
                _verify_link_creation_inputs(manager, root, context, after, uuid.uuid4().hex)
                for _, link in held:
                    link["verify"]()
        return intent_id


def _review_link_retargets(manager: Manager, reviewed: dict, *, _allow_create: bool = False,
                           _allow_remove: bool = False) -> list[str]:
    """Revalidate exclusively owned retarget candidates without mutating them.

    The returned names do not authorize a later mutation. Callers must repeat
    these checks while holding the link objects through any journaled change.
    """
    if os.name != "nt":
        raise RigsmithError("Handle-bound native link retargeting is unavailable")
    with manager.lock():
        project = Path(reviewed["project"]) if reviewed["project"] else None
        fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                  skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                  remove_stale=reviewed["preview"]["remove_stale"])
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        candidate = fresh["link_candidate"]
        if (not candidate or not _valid_archive_protection(candidate["archive_protection_evidence"], fresh["release"])
                or fresh["cross_scope_conflicts"] or fresh["shared_mutation_conflicts"]
                or any(item != "Archive write protection has not been established" for item in candidate["blockers"])):
            raise RigsmithError("Native link candidate has conflicts or lacks archive protection")
        actions = candidate["preview"]["actions"]
        allowed = ({"RETARGET", "KEEP", "STALE"} | ({"CREATE"} if _allow_create else set())
                   | ({"REMOVE", "DETACH"} if _allow_remove else set()))
        if not any(item["status"] == "RETARGET" for item in actions) or any(
                item["status"] not in allowed for item in actions):
            raise RigsmithError("Native link retarget requires an isolated reviewed candidate")
        if not fresh["intent_id"]:
            raise RigsmithError("Native link retarget requires an existing owner")
        if (fresh["requested_strategy"] == "grouped-link" and
                any(action["status"] != "CREATE" for action in fresh["preview"]["actions"])):
            raise RigsmithError("Grouped link would overlap existing native entries")
        root = Path(fresh["preview"]["root"])
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy", "intent_id")}
        context["actual_strategy"] = fresh["requested_strategy"]
        after = {"protection": candidate["archive_protection_evidence"]}
        expected_rows = {row[0]: row for row in fresh["ownership_state"]["destinations"]}
        with ExitStack() as stack:
            parent = stack.enter_context(guard_existing_directory(root, allow_create=True, allow_rename=True))
            if _native_root_state(root) != fresh["root_state"]:
                raise RigsmithError("Native root changed since link review")
            held = []
            for action in actions:
                if action["status"] != "RETARGET":
                    continue
                link = stack.enter_context(guard_owned_link(parent, action["name"], action["owned"]))
                held.append((action, link))
            _verify_link_creation_inputs(manager, root, context, after, uuid.uuid4().hex)
            with manager.connect() as db:
                for action, link in held:
                    key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                    row = db.execute("SELECT destination_key, parent, leaf, scope, project_id, release, version, "
                                     "skills, strategy, identity, backup FROM native_skill_destinations "
                                     "WHERE destination_key=?", (key,)).fetchone()
                    if row != expected_rows.get(key):
                        raise RigsmithError("Native link ownership changed during retarget review")
                    _check_exclusive_consumer(db, key, context)
                    link["verify"]()
            _verify_link_creation_inputs(manager, root, context, after, uuid.uuid4().hex)
            for _, link in held:
                link["verify"]()
        return [action["name"] for action, _ in held]


def _prepare_link_retargets(manager: Manager, reviewed: dict, *, _allow_create: bool = False) -> list[str]:
    """Journal isolated, reviewed junction retargets without filesystem writes."""
    with manager.lock():
        names = _review_link_retargets(manager, reviewed, _allow_create=_allow_create)
        project = Path(reviewed["project"]) if reviewed["project"] else None
        fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"], project=project,
                                  skills=reviewed["skills"], strategy=reviewed["requested_strategy"],
                                  remove_stale=reviewed["preview"]["remove_stale"])
        if fresh["revision"] != reviewed["revision"]:
            raise RigsmithError("Native registration changed since preview; review a new plan")
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy", "intent_id", "revision")}
        context["actual_strategy"] = fresh["requested_strategy"]
        _journal_intent_context(context, fresh)
        root = Path(fresh["preview"]["root"])
        actions = {action["name"]: action for action in fresh["link_candidate"]["preview"]["actions"]}
        expected_rows = {row[0]: row for row in fresh["ownership_state"]["destinations"]}
        operations = []
        with manager.connect() as db:
            for name in names:
                action = actions[name]
                if action["owned"]["kind"] != "junction" or action["desired"]["kind"] != "junction":
                    raise RigsmithError("Only owned junctions can be retargeted")
                key = os.path.normcase(os.path.normpath(str(root / name)))
                row = db.execute("SELECT destination_key, parent, leaf, scope, project_id, release, version, "
                                 "skills, strategy, identity, backup FROM native_skill_destinations WHERE destination_key=?",
                                 (key,)).fetchone()
                if row != expected_rows.get(key):
                    raise RigsmithError("Native link ownership changed during retarget preparation")
                _check_exclusive_consumer(db, key, context)
                operation_id = uuid.uuid4().hex
                before = {"parent": str(root), "leaf": name, "observed": action["observed"],
                          "owned": action["owned"], "root_state": fresh["root_state"], "receipt": row}
                after = {"context": context, "desired": action["desired"],
                         "protection": fresh["link_candidate"]["archive_protection_evidence"]}
                db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (operation_id, key, "RETARGET_LINK", json.dumps(before, sort_keys=True),
                            json.dumps(after, sort_keys=True), None, "prepared"))
                operations.append(operation_id)
        return operations


def _validate_pending_link_retarget(manager: Manager, db, row: tuple) -> tuple:
    """Validate retarget journal scope, old ownership and expected new target."""
    operation_id, key, action, before_json, after_json = row
    try:
        before, after = json.loads(before_json), json.loads(after_json)
        context = after["context"]
        synthetic = dict(context)
        synthetic["skills"] = [] if context["actual_strategy"] == "grouped-link" else [
            item for item in context["skills"] if item != before["leaf"]]
        _validate_pending_link_removal(manager, db, (operation_id, key, "REMOVE_LINK", before_json,
                                                       json.dumps({"context": synthetic})))
        root, leaf = Path(before["parent"]), before["leaf"]
        if (action != "RETARGET_LINK" or before["owned"]["kind"] != "junction"
                or not isinstance(context["skills"], list) or context["skills"] != sorted(set(context["skills"]))
                or (context["actual_strategy"] == "grouped-link" and not context["skills"])
                or (context["actual_strategy"] == "individual-links" and leaf not in context["skills"])):
            raise ValueError("invalid retarget context")
        target = _protected_source_root(manager, db, context["release"], after["protection"]) / "skills"
        if context["actual_strategy"] == "individual-links":
            target /= leaf
        if after["desired"] != {"kind": "junction", "target": str(target)}:
            raise ValueError("invalid retarget target")
        receipt = db.execute("SELECT destination_key, parent, leaf, scope, project_id, release, version, skills, "
                             "strategy, identity, backup FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
        if list(receipt or ()) != before["receipt"]:
            raise ValueError("retarget receipt changed")
        _check_exclusive_consumer(db, key, context)
        return root, leaf, before["owned"], context, after
    except (KeyError, TypeError, ValueError, RigsmithError, OSError) as exc:
        raise RigsmithError(f"Invalid or unsafe pending native link retarget: {operation_id}: {exc}") from exc


def _commit_retargeted_link(manager: Manager, row: tuple, identity: dict, after_json: str, *, db=None) -> None:
    with (manager.connect() if db is None else nullcontext(db)) as db:
        root, leaf, old, context, after = _validate_pending_link_retarget(manager, db, (*row[:4], after_json))
        if (after.get("phase") != "retargeted" or after.get("new_identity") != identity
                or identity["identity"] != old["identity"]
                or _link_target_key(root, identity["target"]) != _link_target_key(root, after["desired"]["target"])):
            raise RigsmithError("Native retarget identity changed before receipt")
        before = json.loads(row[3])
        changed = db.execute("UPDATE native_skill_destinations SET release=?, version=?, skills=?, identity=? "
                             "WHERE destination_key=? AND identity=?",
                             (context["release"], context["version"], json.dumps(context["skills"], sort_keys=True),
                              json.dumps(identity, sort_keys=True), row[1], before["receipt"][9]))
        if changed.rowcount != 1:
            raise RigsmithError("Native ownership changed during retarget receipt")
        changed = db.execute("UPDATE native_skill_operations SET state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?", (row[0], after_json))
        if changed.rowcount != 1:
            raise RigsmithError("Native retarget operation changed during receipt")


def _execute_prepared_link_retarget(manager: Manager, operation_id: str) -> None:
    """Retarget the verified owned junction, retaining a recoverable journal."""
    if os.name != "nt":
        raise RigsmithError("Handle-bound native link retargeting is unavailable")
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row:
                raise RigsmithError("Prepared native link retarget not found")
            root, leaf, old, context, after = _validate_pending_link_retarget(manager, db, row)
            _check_journaled_intent(db, context, operation_id)
        if after.get("phase") is not None:
            raise RigsmithError("Native retarget requires recovery")
        _verify_link_creation_inputs(manager, root, context, after, operation_id)
        with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
            with guard_owned_link(parent, leaf, old, allow_retarget=True) as held:
                _verify_link_creation_inputs(manager, root, context, after, operation_id)
                after["root_identity"] = parent["identity"]
                after["object_identity"] = held["object_identity"]
                after["phase"] = "retargeting"
                after_json = _set_prepared_after(manager, operation_id, row[4], after)
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    _validate_pending_link_retarget(manager, db, (*row[:4], after_json))
                    _check_journaled_intent(db, context, operation_id)
                    _verify_link_creation_inputs(manager, root, context, after, operation_id)
                    held["verify"]()
                    identity = held["retarget"](Path(after["desired"]["target"]))
                    after["new_identity"] = identity
                    after["phase"] = "retargeted"
                    serialized = json.dumps(after, sort_keys=True)
                    changed = db.execute("UPDATE native_skill_operations SET after_state=? "
                                         "WHERE id=? AND state='prepared' AND after_state=?",
                                         (serialized, operation_id, after_json))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native retarget operation changed during mutation")
                    _verify_link_creation_inputs(manager, root, context, after, operation_id)
                    held["verify"]()
                    _commit_retargeted_link(manager, row, identity, serialized, db=db)


def _validate_pending_link_creation(manager: Manager, db, row: tuple) -> tuple:
    operation_id, key, action, before_json, after_json = row
    try:
        before = json.loads(before_json)
        after = json.loads(after_json)
        context = after["context"]
        root = Path(before["parent"])
        leaf = before["leaf"]
        desired = after["desired"]
        if (not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                or action != "CREATE_LINK" or not root.is_absolute() or not isinstance(leaf, str)
                or not _SKILL_ID.fullmatch(leaf) or len(leaf) > 64
                or before["observed"] != {"kind": "missing"} or before["owned"] is not None
                or key != os.path.normcase(os.path.normpath(str(root / leaf)))
                or context["client"] != "codex" or context["scope"] not in {"user", "project"}
                or context["actual_strategy"] not in {"grouped-link", "individual-links"}
                or context["requested_strategy"] != context["actual_strategy"]
                or not isinstance(context["skills"], list) or context["skills"] != sorted(set(context["skills"]))
                or not isinstance(context["intent_id"], str) or not context["intent_id"]
                or not isinstance(desired, dict) or set(desired) != {"kind", "target"} or desired["kind"] != "junction"):
            raise ValueError("invalid link creation")
        if "batch" in after:
            batch = after["batch"]
            if (not isinstance(batch, list) or not batch or operation_id not in batch
                    or not all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{32}", item) for item in batch)
                    or len(batch) != len(set(batch)) or len(batch) > len(context["skills"])
                    or (context["actual_strategy"] == "grouped-link" and len(batch) != 1)
                    or not isinstance(before.get("original_root_state"), dict)):
                raise ValueError("invalid link batch")
        release = _protected_source_root(manager, db, context["release"], after["protection"])
        if context["actual_strategy"] == "grouped-link":
            if leaf != "rigsmith" or not context["skills"]:
                raise ValueError("invalid grouped link")
            target = release / "skills"
        else:
            if leaf not in context["skills"]:
                raise ValueError("invalid individual link")
            target = release / "skills" / leaf
        if desired["target"] != str(target):
            raise ValueError("unapproved link target")
        if context["scope"] == "user":
            if context["project"] is not None or context["project_id"] is not None:
                raise ValueError("invalid user scope")
            approved = codex_user_skill_root(manager)
        else:
            project = manager._checked_project_path(Path(context["project"]))
            if not context["project_id"] or manager._live_identity(db, project) != context["project_id"]:
                raise ValueError("project identity changed")
            approved = project / ".agents" / "skills"
        if (not approved.is_absolute() or os.path.normcase(os.path.normpath(str(root))) !=
                os.path.normcase(os.path.normpath(str(approved)))
                or db.execute("SELECT 1 FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()):
            raise ValueError("unapproved or owned destination")
    except (KeyError, TypeError, ValueError, RigsmithError, OSError) as exc:
        raise RigsmithError(f"Invalid or unsafe pending native link creation: {operation_id}: {exc}") from exc
    return root, leaf, context, desired


def _prepare_link_creations(manager: Manager, reviewed: dict) -> list[str]:
    """Journal reviewed new junctions without changing native destinations."""
    if os.name != "nt":
        raise RigsmithError("Handle-bound native junction creation is unavailable on this platform")
    with manager.lock():
        initialize_registration_schema(manager)
        try:
            project = Path(reviewed["project"]) if reviewed["project"] else None
            fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"],
                                      project=project, skills=reviewed["skills"],
                                      strategy=reviewed["requested_strategy"],
                                      remove_stale=reviewed["preview"]["remove_stale"])
        except (KeyError, TypeError) as exc:
            raise RigsmithError("Invalid reviewed native registration preview") from exc
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        candidate = fresh["link_candidate"]
        if not candidate or not _valid_archive_protection(candidate["archive_protection_evidence"], fresh["release"]):
            raise RigsmithError("Native link archive protection has not been established")
        if not _recheck_archive_protection(manager, fresh["release"], candidate["archive_protection_evidence"]):
            raise RigsmithError("Native link archive protection changed since preview")
        if (fresh["cross_scope_conflicts"] or fresh["shared_mutation_conflicts"]
                or any(item != "Archive write protection has not been established" for item in candidate["blockers"])):
            raise RigsmithError("Native link candidate has conflicts requiring review")
        actions = candidate["preview"]["actions"]
        if any(action["status"] not in {"CREATE", "KEEP", "STALE"} for action in actions):
            raise RigsmithError("Native link candidate has changes requiring review")
        if (fresh["requested_strategy"] == "grouped-link" and
                any(action["status"] != "CREATE" for action in fresh["preview"]["actions"])):
            raise RigsmithError("Grouped link would overlap existing native entries")
        root = Path(fresh["preview"]["root"])
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy", "revision")}
        context["actual_strategy"] = fresh["requested_strategy"]
        context["intent_id"] = fresh["intent_id"] or uuid.uuid4().hex
        _journal_intent_context(context, fresh)
        operations = [uuid.uuid4().hex for action in actions if action["status"] == "CREATE"]
        operation_ids = iter(operations)
        with manager.connect() as db:
            for action in actions:
                if action["status"] != "CREATE":
                    continue
                if action["desired"]["kind"] != "junction":
                    raise RigsmithError("Native link kind is not supported for creation")
                operation_id = next(operation_ids)
                key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                before = {"parent": str(root), "leaf": action["name"], "observed": action["observed"],
                          "owned": None, "root_state": fresh["root_state"],
                          "original_root_state": fresh["root_state"]}
                after = {"context": context, "desired": action["desired"], "batch": operations,
                         "protection": candidate["archive_protection_evidence"]}
                db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (operation_id, key, "CREATE_LINK", json.dumps(before, sort_keys=True),
                            json.dumps(after, sort_keys=True), None, "prepared"))
        return operations


def _verify_link_creation_inputs(manager: Manager, root: Path, context: dict, after: dict, operation_id: str) -> None:
    sentinel = "rigsmith-verify-" + operation_id
    if sentinel in context["skills"]:
        raise RigsmithError("Native link verification name conflicts with selection")
    _verify_prepared_inputs(manager, root, sentinel, None, context)
    source = verified_packages(manager, context["release"])
    manifest = manager.verify_release(context["release"])
    direct = {f"skills/{name}/SKILL.md" for name in source["packages"]}
    nested = [name for name in manifest["files"]
              if name.casefold().startswith("skills/") and name.casefold().endswith("/skill.md") and name not in direct]
    evidence = after.get("protection")
    if not _recheck_archive_protection(manager, context["release"], evidence):
        raise RigsmithError("Native link archive protection changed since review")
    with manager.connect() as db:
        protected_root = _protected_source_root(manager, db, context["release"], evidence)
    unmanifested = unmanifested_skill_entries(protected_root, manifest)
    if context["actual_strategy"] == "grouped-link":
        if context["skills"] != sorted(source["packages"]) or nested or unmanifested:
            raise RigsmithError("Grouped native link would expose unexpected skills")
    else:
        prefixes = tuple(f"skills/{name}/".casefold() for name in context["skills"])
        if any(path.casefold().startswith(prefixes) for path in [*nested, *unmanifested]):
            raise RigsmithError("Native links would expose unexpected skills")
    if not _recheck_archive_protection(manager, context["release"], evidence):
        raise RigsmithError("Native link archive protection changed since review")


def _commit_created_link(manager: Manager, row: tuple, root: Path, leaf: str,
                         context: dict, identity: dict, after_json: str, parent: dict) -> None:
    key = row[1]
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchone():
            raise RigsmithError("Native link consumers appeared before creation receipt")
        _check_journaled_intent(db, context, row[0])
        protection = json.loads(after_json).get("protection")
        _protected_source_root(manager, db, context["release"], protection)
        if not _recheck_archive_protection(manager, context["release"], protection):
            raise RigsmithError("Native link archive protection changed before receipt")
        existing = db.execute("SELECT id FROM native_skill_intents WHERE client=? AND scope=? AND project_id IS ?",
                              (context["client"], context["scope"], context["project_id"])).fetchall()
        if len(existing) > 1 or (existing and existing[0][0] != context["intent_id"]):
            raise RigsmithError("Native registration intent changed during publication")
        selection = json.dumps(context["skills"], sort_keys=True)
        if existing:
            db.execute("UPDATE native_skill_intents SET project_path=?, selection=?, requested_strategy=? WHERE id=?",
                       (context["project"], selection, context["requested_strategy"], context["intent_id"]))
        else:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (context["intent_id"], context["client"], context["scope"], context["project_id"],
                        context["project"], selection, context["requested_strategy"]))
        db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (key, str(root), leaf, context["scope"], context["project_id"], context["release"], context["version"],
                    selection, context["actual_strategy"], json.dumps(identity, sort_keys=True), None))
        db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", (context["intent_id"], key))
        changed = db.execute("UPDATE native_skill_operations SET state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?", (row[0], after_json))
        if changed.rowcount != 1:
            raise RigsmithError("Native link operation changed during publication")
        batch = json.loads(after_json).get("batch")
        if batch is not None:
            _advance_link_root_snapshots(manager, row[0], batch, db=db, parent=parent)


def _publish_prepared_link(manager: Manager, operation_id: str) -> None:
    """Publish a prepared Windows junction after rechecking archive protection."""
    if os.name != "nt":
        raise RigsmithError("Handle-bound native junction creation is unavailable")
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row:
                raise RigsmithError("Prepared native link creation not found")
            root, leaf, context, desired = _validate_pending_link_creation(manager, db, row)
            _check_journaled_intent(db, context, operation_id)
            before = json.loads(row[3])
            after = json.loads(row[4])
            if after.get("phase") is not None or _native_root_state(root) != before["root_state"]:
                raise RigsmithError("Native link creation requires review")
        _verify_link_creation_inputs(manager, root, context, after, operation_id)
        with guard_or_create_directory(root) as parent:
            if inspect_link_destination(root, leaf) != {"kind": "missing"}:
                raise RigsmithError("Native link destination changed before publication")
            after["root_identity"] = parent["identity"]
            after["created_directories"] = parent["created"]
            after_json = _set_prepared_after(manager, operation_id, row[4], after)
            with create_directory_exclusive(parent, leaf) as directory:
                after["directory_identity"] = directory["identity"]
                after["phase"] = "creating-link"
                after_json = _set_prepared_after(manager, operation_id, after_json, after)
                _verify_link_creation_inputs(manager, root, context, after, operation_id)
                set_directory_junction(directory, Path(desired["target"]))
                identity = inspect_link_destination(root, leaf)
                if (identity.get("kind") != "junction" or
                        _link_target_key(root, identity.get("target", "")) != _link_target_key(root, desired["target"])):
                    raise RigsmithError("Native link target changed during publication")
                after["link_identity"] = identity
                after["phase"] = "link-created"
                after_json = _set_prepared_after(manager, operation_id, after_json, after)
            with guard_owned_link(parent, leaf, identity) as held:
                try:
                    _verify_link_creation_inputs(manager, root, context, after, operation_id)
                except (OSError, RigsmithError):
                    held["delete"]()
                    raise
                held["verify"]()
                _commit_created_link(manager, row, root, leaf, context, identity, after_json, parent)


def _validate_pending_link_removal(manager: Manager, db, row: tuple) -> tuple:
    operation_id, key, action, before_json, after_json = row
    try:
        before = json.loads(before_json)
        after = json.loads(after_json)
        context = after["context"]
        root = Path(before["parent"])
        leaf = before["leaf"]
        owned = before["owned"]
        _validate_link_receipt(owned)
        if (not isinstance(operation_id, str) or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                or action not in {"REMOVE_LINK", "DETACH_LINK"} or not root.is_absolute() or not _SKILL_ID.fullmatch(leaf)
                or len(leaf) > 64 or before["observed"] != owned
                or key != os.path.normcase(os.path.normpath(str(root / leaf)))
                or context["client"] != "codex" or context["scope"] not in {"user", "project"}
                or context["actual_strategy"] not in {"grouped-link", "individual-links"}
                or context["requested_strategy"] != context["actual_strategy"]
                or (context["actual_strategy"] == "grouped-link" and (leaf != "rigsmith" or context["skills"]))
                or (context["actual_strategy"] == "individual-links" and leaf in context["skills"])):
            raise ValueError("invalid link removal")
        if context["scope"] == "user":
            if context["project"] is not None or context["project_id"] is not None:
                raise ValueError("invalid user scope")
            approved = codex_user_skill_root(manager)
        else:
            project = manager._checked_project_path(Path(context["project"]))
            if not context["project_id"] or manager._live_identity(db, project) != context["project_id"]:
                raise ValueError("project identity changed")
            approved = project / ".agents" / "skills"
        if (not approved.is_absolute() or os.path.normcase(os.path.normpath(str(root))) !=
                os.path.normcase(os.path.normpath(str(approved)))):
            raise ValueError("unapproved destination")
        if _native_root_state(root) != before["root_state"]:
            raise ValueError("root identity changed during link recovery")
        receipt = db.execute("SELECT strategy, identity FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
        if not receipt or receipt[0] != context["actual_strategy"] or json.loads(receipt[1]) != owned:
            raise ValueError("link ownership changed")
    except (KeyError, TypeError, ValueError, RigsmithError, OSError) as exc:
        raise RigsmithError(f"Invalid or unsafe pending native link removal: {operation_id}: {exc}") from exc
    return root, leaf, owned, context


def _commit_removed_link(manager: Manager, row: tuple, owned: dict, context: dict) -> None:
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _check_journaled_intent(db, context, row[0])
        receipt = db.execute("SELECT identity, strategy, parent, leaf FROM native_skill_destinations WHERE destination_key=?",
                             (row[1],)).fetchone()
        before = json.loads(row[3])
        if (not receipt or json.loads(receipt[0]) != owned or receipt[1] != context["actual_strategy"]
                or os.path.normcase(os.path.normpath(receipt[2])) != os.path.normcase(os.path.normpath(before["parent"]))
                or receipt[3] != before["leaf"]):
            raise RigsmithError("Native link ownership changed during removal")
        _check_exclusive_consumer(db, row[1], context)
        db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?", (context["intent_id"], row[1]))
        db.execute("DELETE FROM native_skill_destinations WHERE destination_key=?", (row[1],))
        changed = db.execute("UPDATE native_skill_intents SET selection=?, requested_strategy=? WHERE id=?",
                             (json.dumps(context["skills"], sort_keys=True), context["requested_strategy"], context["intent_id"]))
        if changed.rowcount != 1:
            raise RigsmithError("Native registration intent changed during link removal")
        changed = db.execute("UPDATE native_skill_operations SET state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?", (row[0], row[4]))
        if changed.rowcount != 1:
            raise RigsmithError("Native link operation changed during removal")


def _remove_prepared_link(manager: Manager, operation_id: str) -> None:
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row:
                raise RigsmithError("Prepared native link removal not found")
            root, leaf, owned, context = _validate_pending_link_removal(manager, db, row)
            _check_exclusive_consumer(db, row[1], context)
            _check_journaled_intent(db, context, operation_id)
            after = json.loads(row[4])
            if after.get("phase") is not None:
                raise RigsmithError("Native link removal requires recovery")
        _verify_prepared_inputs(manager, root, leaf, None, context)
        with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
            if _native_root_state(root) != json.loads(row[3])["root_state"]:
                raise RigsmithError("Native root changed since link review")
            with guard_owned_link(parent, leaf, owned) as held:
                with manager.connect() as db:
                    _check_exclusive_consumer(db, row[1], context)
                    _check_journaled_intent(db, context, operation_id)
                _verify_prepared_inputs(manager, root, leaf, None, context)
                after["root_identity"] = parent["identity"]
                after["phase"] = "removing-link"
                after_json = _set_prepared_after(manager, operation_id, row[4], after)
                with manager.connect() as db:
                    _lock_journaled_mutation(db, operation_id, row[1], context, after_json)
                    held["verify"]()
                    held["delete"]()
        with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
            if parent["identity"] != tuple(after["root_identity"]):
                raise RigsmithError("Native root identity changed during link removal")
            if inspect_link_destination(root, leaf) != {"kind": "missing"}:
                raise RigsmithError("Native link destination changed during removal")
            _verify_prepared_inputs(manager, root, leaf, None, context)
            _commit_removed_link(manager, (*row[:4], after_json), owned, context)


def _detach_prepared_link(manager: Manager, operation_id: str) -> None:
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row or row[2] != "DETACH_LINK":
                raise RigsmithError("Prepared native link detach not found")
            root, leaf, owned, context = _validate_pending_link_removal(manager, db, row)
            _check_journaled_intent(db, context, operation_id)
        _verify_prepared_inputs(manager, root, leaf, None, context)
        with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
            if _native_root_state(root) != json.loads(row[3])["root_state"]:
                raise RigsmithError("Native root changed since link review")
            with guard_owned_link(parent, leaf, owned) as held:
                _verify_prepared_inputs(manager, root, leaf, None, context)
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    _check_journaled_intent(db, context, operation_id)
                    consumers = {item[0] for item in db.execute(
                        "SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (row[1],))}
                    if context["intent_id"] not in consumers or len(consumers) < 2:
                        raise RigsmithError("Native shared link consumers changed during detach")
                    receipt = db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?", (row[1],)).fetchone()
                    if not receipt or json.loads(receipt[0]) != owned:
                        raise RigsmithError("Native link ownership changed during detach")
                    held["verify"]()
                    db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?",
                               (context["intent_id"], row[1]))
                    changed = db.execute("UPDATE native_skill_intents SET selection=?, requested_strategy=? WHERE id=?",
                                         (json.dumps(context["skills"], sort_keys=True), context["requested_strategy"], context["intent_id"]))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native registration intent changed during link detach")
                    changed = db.execute("UPDATE native_skill_operations SET state='completed' "
                                         "WHERE id=? AND state='prepared' AND after_state=?", (operation_id, row[4]))
                    if changed.rowcount != 1:
                        raise RigsmithError("Native link operation changed during detach")


def remove_registration_links(manager: Manager, reviewed: dict, *, _allow_pending_create: bool = False,
                              _allow_pending_retarget: bool = False) -> list[str]:
    """Remove or detach owned links from a reviewed native link preview."""
    if os.name != "nt":
        raise RigsmithError("Handle-bound native link removal is unavailable on this platform")
    with manager.lock():
        initialize_registration_schema(manager)
        try:
            project = Path(reviewed["project"]) if reviewed["project"] else None
            fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"],
                                      project=project, skills=reviewed["skills"],
                                      strategy=reviewed["requested_strategy"],
                                      remove_stale=reviewed["preview"]["remove_stale"])
        except (KeyError, TypeError) as exc:
            raise RigsmithError("Invalid reviewed native registration preview") from exc
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native registration changed since preview; review a new plan")
        candidate = fresh["link_candidate"]
        if candidate is None or not fresh["intent_id"]:
            raise RigsmithError("A reviewed owned-link removal is required")
        actions = candidate["preview"]["actions"]
        allowed = ({"REMOVE", "DETACH", "KEEP", "STALE"} | ({"CREATE"} if _allow_pending_create else set())
                   | ({"RETARGET"} if _allow_pending_retarget else set()))
        if any(action["status"] not in allowed for action in actions):
            raise RigsmithError("Native link registration contains conflicts or changes requiring review")
        root = Path(fresh["preview"]["root"])
        context = {key: fresh[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                "project_profile_hash", "skills", "requested_strategy", "intent_id", "revision")}
        context["actual_strategy"] = fresh["requested_strategy"]
        _journal_intent_context(context, fresh)
        operations = []
        with manager.connect() as db:
            for action in actions:
                if action["status"] not in {"REMOVE", "DETACH"}:
                    continue
                key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                if action["status"] == "REMOVE":
                    _check_exclusive_consumer(db, key, context)
                operation_id = uuid.uuid4().hex
                before = {"parent": str(root), "leaf": action["name"], "observed": action["observed"],
                          "owned": action["owned"], "root_state": fresh["root_state"]}
                after = {"context": context}
                db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (operation_id, key, "REMOVE_LINK" if action["status"] == "REMOVE" else "DETACH_LINK",
                            json.dumps(before, sort_keys=True),
                            json.dumps(after, sort_keys=True), None, "prepared"))
                operations.append(operation_id)
        for operation in operations:
            with manager.connect() as db:
                action = db.execute("SELECT action FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0]
            if action == "REMOVE_LINK":
                _remove_prepared_link(manager, operation)
            else:
                _detach_prepared_link(manager, operation)
        return operations


@contextmanager
def _guard_removal_backups(manager: Manager, operation_id: str, owned: dict, after_json: str):
    after = json.loads(after_json)
    if after["context"].get("project_removal_id") is None:
        yield after_json
        return
    with manager.connect() as db:
        row = db.execute("SELECT backup, after_state FROM native_skill_operations "
                         "WHERE id=? AND state='prepared' AND action='REMOVE'", (operation_id,)).fetchone()
    if not row:
        raise RigsmithError("Project skill removal is unavailable")
    current = json.loads(row[1])
    identities = current.pop("backup_identities", {})
    after.pop("backup_identities", None)
    backups = json.loads(row[0])
    if (current != after or set(backups) != set(owned["files"]) or set(identities) != set(backups.values())
            or len(backups) != len(identities)):
        raise RigsmithError("Project skill backup identity evidence changed")
    with ExitStack() as stack:
        for relative, backup_id in backups.items():
            if not re.fullmatch(r"[0-9a-f]{32}", backup_id):
                raise RigsmithError("Invalid project skill backup")
            folder = stack.enter_context(guard_existing_directory(manager.root / "backups" / backup_id,
                                                                   prevent_replacement=True))
            content = stack.enter_context(guard_owned_file(folder, "content", owned["files"][relative],
                                                           allow_delete=False, prevent_replacement=True))
            metadata = stack.enter_context(guard_owned_file(folder, "backup.json",
                                                            digest((folder["path"] / "backup.json").read_bytes()),
                                                            allow_delete=False, prevent_replacement=True))
            if identities[backup_id] != {"directory": list(folder["identity"]), "content": list(content["identity"]),
                                         "metadata": list(metadata["identity"])}:
                raise RigsmithError("Project skill backup identity changed")
        yield row[1]


def _remove_prepared_copy(manager: Manager, operation_id: str) -> None:
    """Remove only unchanged owned files, retaining backups and pending state on failure."""
    if os.name != "nt":
        raise RigsmithError("Race-safe native copy removal is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row or row[2] != "REMOVE":
                raise RigsmithError("Prepared native remove operation not found")
            root, leaf, _, owned, desired, context = _validate_pending_copy_operation(manager, db, row)
            _check_exclusive_consumer(db, row[1], context)
            _check_journaled_intent(db, context, operation_id)
            after_json = row[4]
            after = json.loads(after_json)
            if after.get("phase") is not None:
                raise RigsmithError("Native removal requires recovery before retrying")
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        _backup_prepared_copy(manager, operation_id)
        with (_guard_removal_backups(manager, operation_id, owned, after_json) as after_json,
              _guard_owned_copy(root, leaf, owned) as held):
            after = json.loads(after_json)
            _verify_prepared_inputs(manager, root, leaf, desired, context)
            with manager.connect() as db:
                _check_exclusive_consumer(db, row[1], context)
                _check_journaled_intent(db, context, operation_id)
            directory_ids = {name: value["identity"] for name, value in held["directories"].items()}
            after["directory_identities"] = directory_ids
            after["file_identities"] = {name: value["identity"] for name, value in held["files"].items()}
            after["phase"] = "removing-files"
            after_json = _set_prepared_after(manager, operation_id, after_json, after)
            with manager.connect() as db:
                _lock_journaled_mutation(db, operation_id, row[1], context, after_json)
                for relative in sorted(held["files"]):
                    held["files"][relative]["delete"]()
            held["release_files"]()
            empty_tree = {"kind": "directory", "files": {}, "directories": owned["directories"]}
            if inspect_destination(root, leaf) != empty_tree:
                raise RigsmithError("Native destination changed during removal; recovery is required")
            for directory in held["directories"].values():
                directory["verify"]()
        after["phase"] = "removing-directories"
        after_json = _set_prepared_after(manager, operation_id, after_json, after)
        with manager.connect() as db:
            _lock_journaled_mutation(db, operation_id, row[1], context, after_json)
            for relative in sorted(directory_ids, key=lambda value: (value.count("/"), value), reverse=True):
                path = root / leaf if not relative else (root / leaf).joinpath(*_safe_parts(relative))
                with guard_existing_directory(path, allow_rename=True, deny_write=True) as directory:
                    if directory["identity"] != directory_ids[relative]:
                        raise RigsmithError(f"Native directory identity changed during removal: {path}")
                    delete_empty_directory(directory)
        if inspect_destination(root, leaf) != {"kind": "missing"}:
            raise RigsmithError("Native destination changed after removal; recovery is required")
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        _commit_removed_copy(manager, row[1], operation_id, owned, context, after_json)


def _commit_removed_copy(manager: Manager, key: str, operation_id: str, owned: dict,
                         context: dict, after_json: str) -> None:
    with manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _check_journaled_intent(db, context, operation_id)
        current = db.execute("SELECT identity, parent, leaf FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
        if not current or json.loads(current[0]) != owned:
            raise RigsmithError("Native ownership changed during removal")
        _check_exclusive_consumer(db, key, context)
        operation = db.execute("SELECT backup FROM native_skill_operations WHERE id=? AND state='prepared'",
                               (operation_id,)).fetchone()
        if not operation:
            raise RigsmithError("Native operation changed during removal")
        root = Path(current[1])
        leaf = current[2]
        _validate_recovery_backups(manager, db, root, leaf, owned, operation[0], "removal")
        db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?", (context["intent_id"], key))
        db.execute("DELETE FROM native_skill_destinations WHERE destination_key=?", (key,))
        intent = db.execute("UPDATE native_skill_intents SET selection=?, requested_strategy=? WHERE id=?",
                            (json.dumps(context["skills"], sort_keys=True), context["requested_strategy"], context["intent_id"]))
        if intent.rowcount != 1:
            raise RigsmithError("Native registration intent changed during removal")
        _record_copy_policy(db, context)
        updated = db.execute("UPDATE native_skill_operations SET state='completed' "
                             "WHERE id=? AND state='prepared' AND after_state=?", (operation_id, after_json))
        if updated.rowcount != 1:
            raise RigsmithError("Native operation changed during removal")


def _update_prepared_copy(manager: Manager, operation_id: str) -> None:
    """Replace an exclusively owned unchanged copy after staging and backup."""
    if os.name != "nt":
        raise RigsmithError("Race-safe native copy update is unavailable on this platform")
    with manager.lock():
        with manager.connect() as db:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state "
                             "FROM native_skill_operations WHERE id=? AND state='prepared'", (operation_id,)).fetchone()
            if not row or row[2] != "UPDATE":
                raise RigsmithError("Prepared native update operation not found")
            root, leaf, _, owned, desired, context = _validate_pending_copy_operation(manager, db, row)
            _check_exclusive_consumer(db, row[1], context)
            _check_journaled_intent(db, context, operation_id)
            after_json = row[4]
            after = json.loads(after_json)
            if after.get("phase") is not None:
                raise RigsmithError("Native update requires recovery before retrying")
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        stage_objects = {}
        with stage_verified_copy(manager, context["release"], leaf, capture=stage_objects) as (stage, staged_identity):
            if staged_identity != desired:
                raise RigsmithError("Staged native update does not match reviewed package")
            with guard_existing_directory(stage) as stage_guard:
                after["verification_stage"] = str(stage)
                after["verification_stage_identity"] = stage_guard["identity"]
                after["verification_stage_objects"] = stage_objects
                after_json = _set_prepared_after(manager, operation_id, after_json, after)
            _backup_prepared_copy(manager, operation_id)
            with _guard_owned_copy(root, leaf, owned) as held:
                _verify_prepared_inputs(manager, root, leaf, desired, context)
                with manager.connect() as db:
                    _check_exclusive_consumer(db, row[1], context)
                    _check_journaled_intent(db, context, operation_id)
                if inspect_destination(stage.parent, stage.name) != staged_identity:
                    raise RigsmithError("Staged native update changed before removal")
                directory_ids = {name: value["identity"] for name, value in held["directories"].items()}
                after["directory_identities"] = directory_ids
                after["file_identities"] = {name: value["identity"] for name, value in held["files"].items()}
                after["phase"] = "update-removing-files"
                after_json = _set_prepared_after(manager, operation_id, after_json, after)
                with manager.connect() as db:
                    _lock_journaled_mutation(db, operation_id, row[1], context, after_json)
                    for relative in sorted(held["files"], key=lambda value: (value != "SKILL.md", value)):
                        held["files"][relative]["delete"]()
                held["release_files"]()
                empty_tree = {"kind": "directory", "files": {}, "directories": owned["directories"]}
                if inspect_destination(root, leaf) != empty_tree:
                    raise RigsmithError("Native destination changed during update; recovery is required")
                for directory in held["directories"].values():
                    directory["verify"]()
            after["phase"] = "update-removing-directories"
            after_json = _set_prepared_after(manager, operation_id, after_json, after)
            with manager.connect() as db:
                _lock_journaled_mutation(db, operation_id, row[1], context, after_json)
                for relative in sorted(directory_ids, key=lambda value: (value.count("/"), value), reverse=True):
                    path = root / leaf if not relative else (root / leaf).joinpath(*_safe_parts(relative))
                    with guard_existing_directory(path, allow_rename=True, deny_write=True) as directory:
                        if directory["identity"] != directory_ids[relative]:
                            raise RigsmithError(f"Native directory identity changed during update: {path}")
                        delete_empty_directory(directory)
            if inspect_destination(root, leaf) != {"kind": "missing"}:
                raise RigsmithError("Native destination changed during update; recovery is required")
            if inspect_destination(stage.parent, stage.name) != staged_identity:
                raise RigsmithError("Staged native update changed; recovery is required")
            after["phase"] = "update-removed"
            _set_prepared_after(manager, operation_id, after_json, after)
            _publish_prepared_create(manager, operation_id)


def recover_unchanged_operations(manager: Manager, *, _operation_ids: set[str] | None = None,
                                 _inspect_only: bool = False) -> list[dict]:
    """Cancel prepared copy operations only when their original state remains.

    This never changes a native destination or a receipt.  Any changed or
    partially applied destination remains prepared for explicit recovery.
    """
    results = []
    with manager.lock():
        from .project_removal import pending_project_removal

        if pending_project_removal(manager):
            raise RigsmithError("A project removal requires parent recovery before native recovery")
        initialize_registration_schema(manager)
        with manager.connect() as db:
            rows = db.execute("SELECT id, destination_key, action, before_state, after_state "
                              "FROM native_skill_operations WHERE state='prepared' ORDER BY id").fetchall()
            cancelled_now = set()
            for row in rows:
                operation_id = row[0]
                if _operation_ids is not None and operation_id not in _operation_ids:
                    continue
                if _inspect_only:
                    if row[2] != "CREATE":
                        raise RigsmithError("Targeted native recovery requires reviewed copy creation")
                    root, leaf, _, _, _, _ = _validate_pending_copy_operation(manager, db, row)
                    results.append({"id": operation_id, "destination": str(root / leaf), "state": "needs_review"})
                    continue
                if row[2] == "RETARGET_LINK":
                    root, leaf, owned, _, after = _validate_pending_link_retarget(manager, db, row)
                    try:
                        unchanged = after.get("phase") is None and inspect_link_destination(root, leaf) == owned
                    except (OSError, RigsmithError, ValueError, TypeError):
                        unchanged = False
                    if unchanged:
                        db.execute("UPDATE native_skill_operations SET state='cancelled' WHERE id=? AND state='prepared'", (operation_id,))
                        results.append({"id": operation_id, "destination": str(root / leaf), "state": "cancelled"})
                    else:
                        results.append({"id": operation_id, "destination": str(root / leaf), "state": "needs_review"})
                    continue
                if row[2] == "CREATE_LINK":
                    root, leaf, context, _ = _validate_pending_link_creation(manager, db, row)
                    try:
                        before = json.loads(row[3])
                        unchanged = (_native_root_state(root) == before["root_state"]
                                     and inspect_link_destination(root, leaf) == {"kind": "missing"})
                        after = json.loads(row[4])
                        batch = after.get("batch")
                        if batch is not None:
                            if (not isinstance(batch, list) or not batch or operation_id not in batch
                                    or not all(isinstance(item, str) and re.fullmatch(r"[0-9a-f]{32}", item) for item in batch)
                                    or len(set(batch)) != len(batch)):
                                unchanged = False
                            else:
                                for member in batch:
                                    other = db.execute("SELECT after_state, state, before_state FROM native_skill_operations "
                                                       "WHERE id=? AND action='CREATE_LINK'", (member,)).fetchone()
                                    if not other or (other[1] not in {"prepared", "completed"} and member not in cancelled_now):
                                        unchanged = False
                                        break
                                    other_after = json.loads(other[0])
                                    if (other_after.get("batch") != batch or other_after.get("context") != after.get("context")
                                            or other_after.get("protection") != after.get("protection")):
                                        unchanged = False
                                        break
                                    other_before = json.loads(other[2])
                                    if other_before.get("parent") != str(root):
                                        unchanged = False
                                        break
                                    observed = inspect_link_destination(root, other_before["leaf"])
                                    if other[1] == "completed":
                                        member_key = os.path.normcase(os.path.normpath(str(root / other_before["leaf"])))
                                        receipt = db.execute("SELECT scope, project_id, release, version, skills, strategy, identity "
                                                             "FROM native_skill_destinations WHERE destination_key=?",
                                                             (member_key,)).fetchone()
                                        if (other_after.get("phase") != "link-created" or not receipt
                                                or receipt[:4] != (context["scope"], context["project_id"], context["release"], context["version"])
                                                or json.loads(receipt[4]) != context["skills"]
                                                or receipt[5] != context["actual_strategy"]
                                                or json.loads(receipt[6]) != other_after.get("link_identity")
                                                or not db.execute("SELECT 1 FROM native_skill_consumers WHERE intent_id=? AND destination_key=?",
                                                                  (context["intent_id"], member_key)).fetchone()
                                                or observed != other_after.get("link_identity")):
                                            unchanged = False
                                            break
                                    elif (other_after.get("phase") is not None
                                          or other_before.get("root_state") != before["root_state"]
                                          or observed != {"kind": "missing"}):
                                        unchanged = False
                                        break
                    except (OSError, RigsmithError, ValueError, TypeError, KeyError):
                        unchanged = False
                    if unchanged:
                        db.execute("UPDATE native_skill_operations SET state='cancelled' WHERE id=? AND state='prepared'", (operation_id,))
                        cancelled_now.add(operation_id)
                        results.append({"id": operation_id, "destination": str(root / leaf), "state": "cancelled"})
                    else:
                        results.append({"id": operation_id, "destination": str(root / leaf), "state": "needs_review"})
                    continue
                if row[2] in {"REMOVE_LINK", "DETACH_LINK"}:
                    root, leaf, owned, _ = _validate_pending_link_removal(manager, db, row)
                    try:
                        unchanged = inspect_link_destination(root, leaf) == owned
                    except (OSError, RigsmithError):
                        unchanged = False
                    if unchanged:
                        db.execute("UPDATE native_skill_operations SET state='cancelled' WHERE id=? AND state='prepared'", (operation_id,))
                        results.append({"id": operation_id, "destination": str(root / leaf), "state": "cancelled"})
                    else:
                        results.append({"id": operation_id, "destination": str(root / leaf), "state": "needs_review"})
                    continue
                root, leaf, observed_before, _, _, _ = _validate_pending_copy_operation(manager, db, row)
                try:
                    current = inspect_destination(root, leaf)
                    staging = inspect_destination(root.parent, f".rigsmith-stage-{operation_id}")
                    before = json.loads(row[3])
                    if "root_state" in before and _native_root_state(root) != before["root_state"]:
                        staging = {"kind": "native-root-changed"}
                    after = json.loads(row[4])
                    if "root_state" not in before and after.get("created_directories"):
                        staging = {"kind": "native-root-changed"}
                    verification_stage = after.get("verification_stage")
                    if verification_stage is not None:
                        stage_path = Path(verification_stage)
                        stage_parent = manager.root / "native-staging"
                        if (stage_path.parent != stage_parent or not re.fullmatch(r"stage-[0-9a-f]{32}", stage_path.name)):
                            raise RigsmithError("Invalid native verification stage")
                        if inspect_destination(stage_parent, stage_path.name) != {"kind": "missing"}:
                            staging = {"kind": "retained-verification-stage"}
                except (OSError, RigsmithError, ValueError, TypeError):
                    current = {"kind": "unsafe"}
                    staging = {"kind": "unsafe"}
                if current == observed_before and staging == {"kind": "missing"}:
                    db.execute("UPDATE native_skill_operations SET state='cancelled' WHERE id=? AND state='prepared'", (operation_id,))
                    results.append({"id": operation_id, "destination": str(root / leaf), "state": "cancelled"})
                else:
                    results.append({"id": operation_id, "destination": str(root / leaf), "state": "needs_review"})
    return results


def _cleanup_recovered_verification_stage(manager: Manager, after: dict, desired: dict, result: dict) -> None:
    stage = after.get("verification_stage")
    if stage is None:
        return
    try:
        stage_path = Path(stage)
        parent = manager.root / "native-staging"
        identity = after.get("verification_stage_identity")
        objects = after.get("verification_stage_objects")
        if (stage_path.parent != parent or not re.fullmatch(r"stage-[0-9a-f]{32}", stage_path.name)
                or not isinstance(identity, list) or len(identity) != 3
                or not all(isinstance(value, int) for value in identity)
                or not isinstance(objects, dict) or not isinstance(objects.get("directories"), dict)
                or not isinstance(objects.get("files"), dict)):
            raise RigsmithError("Invalid native verification stage record")
        if not os.path.lexists(stage_path):
            return
        with guard_existing_directory(stage_path) as guard:
            if guard["identity"] != tuple(identity):
                raise RigsmithError("Native verification stage identity changed")
            _delete_verified_stage(parent, stage_path.name, desired, identity, objects["directories"], objects["files"])
    except (OSError, RigsmithError, TypeError, ValueError):
        key = "retained_verification_stage" if "retained_stage" in result else "retained_stage"
        result[key] = str(stage)


def _recover_creating_link(manager: Manager, row: tuple, root: Path, leaf: str,
                           context: dict, desired: dict, after: dict, parent: dict) -> tuple | None:
    """Resume only the exact empty directory or junction recorded before creation."""
    expected = after.get("directory_identity")
    if not isinstance(expected, list) or len(expected) != 3 or not all(isinstance(item, int) for item in expected):
        return None
    observed = inspect_link_destination(root, leaf)
    if observed.get("kind") == "foreign":
        if inspect_destination(root, leaf) != {"kind": "directory", "files": {}, "directories": []}:
            return None
        _verify_link_creation_inputs(manager, root, context, after, row[0])
        with guard_existing_directory(root / leaf, allow_create=True, allow_rename=True) as directory:
            if directory["identity"] != tuple(expected):
                raise RigsmithError("Native link creation object identity changed")
            set_directory_junction(directory, Path(desired["target"]))
        observed = inspect_link_destination(root, leaf)
    if (observed.get("kind") != "junction" or
            _link_target_key(root, observed.get("target", "")) != _link_target_key(root, desired["target"])):
        return None
    with guard_owned_link(parent, leaf, observed) as held:
        if list(held["object_identity"]) != expected:
            raise RigsmithError("Native link creation object identity changed")
        try:
            _verify_link_creation_inputs(manager, root, context, after, row[0])
        except (OSError, RigsmithError):
            held["delete"]()
            raise
        after["link_identity"] = observed
        after["phase"] = "link-created"
        after_json = _set_prepared_after(manager, row[0], row[4], after)
        held["verify"]()
        _commit_created_link(manager, row, root, leaf, context, observed, after_json, parent)
    return observed, after_json


def _cleanup_recovered_publication_stage(root: Path, after: dict, desired: dict, result: dict) -> None:
    path = root.parent / after["staging_leaf"]
    if not os.path.lexists(path):
        return
    try:
        identity = after.get("stage_identity")
        directories = after.get("staged_directories")
        files = after.get("staged_files")
        if (not isinstance(identity, list) or not isinstance(directories, dict) or not isinstance(files, dict)):
            raise RigsmithError("Native publication stage identities are unavailable")
        _delete_verified_stage(root.parent, path.name, desired, identity, directories, files)
    except (OSError, RigsmithError, TypeError, ValueError):
        result["retained_stage"] = str(path)


def _cleanup_created_native_roots(root: Path, before: dict, after: dict) -> bool:
    """Remove only recorded, unchanged empty ancestors created by a create operation."""
    snapshot = before.get("root_state")
    created = after.get("created_directories")
    if not isinstance(snapshot, dict) or not isinstance(created, list) or not created:
        return False
    existing = snapshot.get("existing")
    missing = snapshot.get("missing")
    if not isinstance(existing, list) or not isinstance(missing, list):
        return False
    chain = []
    current = Path(root.anchor)
    for part in (None, *root.parts[1:]):
        if part is not None:
            current /= part
        chain.append(str(current))
    if (not all(isinstance(item, dict) and isinstance(item.get("path"), str) for item in existing)
            or [item["path"] for item in existing] + missing != chain
            or not all(isinstance(item, dict) and isinstance(item.get("path"), str)
                       and isinstance(item.get("identity"), list) and len(item["identity"]) == 3
                       and all(isinstance(value, int) for value in item["identity"]) for item in created)
            or [item["path"] for item in created] != missing):
        return False
    current_state = _native_root_state(root)
    if current_state["existing"][:len(existing)] != existing:
        return False
    live_paths = [item["path"] for item in current_state["existing"][len(existing):]]
    if live_paths != missing[:len(live_paths)]:
        return False
    recorded = {item["path"]: tuple(item["identity"]) for item in created}
    for path in reversed(live_paths):
        with guard_existing_directory(Path(path), allow_rename=True, deny_write=True) as directory:
            if directory["identity"] != recorded[path]:
                return False
            with os.scandir(path) as entries:
                if next(entries, None) is not None:
                    return False
            delete_empty_directory(directory)
    return _native_root_state(root) == snapshot


def _validate_recovery_backups(manager: Manager, db, root: Path, leaf: str, owned: dict,
                               serialized: str, action: str) -> None:
    try:
        backups = json.loads(serialized)
        if (not isinstance(backups, dict) or set(backups) != set(owned["files"])
                or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value)
                           for value in backups.values())
                or len(set(backups.values())) != len(backups)):
            raise ValueError("invalid backup map")
        for relative, expected in owned["files"].items():
            backup_id = backups[relative]
            original = (root / leaf).joinpath(*_safe_parts(relative))
            stored = manager.root / "backups" / backup_id / "content"
            record = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
            if (not record or os.path.normcase(os.path.normpath(record[0])) != os.path.normcase(os.path.normpath(str(original)))
                    or os.path.normcase(os.path.normpath(record[1])) != os.path.normcase(os.path.normpath(str(stored)))
                    or record[2] != expected):
                raise ValueError("invalid backup record")
            check_path(Path(stored.anchor), stored)
            if digest(_read_checked_file(stored, stored.lstat())) != expected:
                raise ValueError("invalid backup content")
    except (TypeError, ValueError, OSError, RigsmithError) as exc:
        raise RigsmithError(f"Native {action} backups require review") from exc


def _finish_interrupted_directories(root: Path, leaf: str, owned: dict, after: dict) -> bool:
    """Delete only recorded empty directories remaining after file removal."""
    identities = after.get("directory_identities")
    expected = {"", *owned["directories"]}
    if (not isinstance(identities, dict) or set(identities) != expected
            or any(not isinstance(value, list) or len(value) != 3
                   or not all(isinstance(part, int) for part in value) for value in identities.values())):
        raise RigsmithError("Native removal directory identities require review")
    observed = inspect_destination(root, leaf)
    if observed == {"kind": "missing"}:
        return True
    if (observed.get("kind") != "directory" or observed.get("files")
            or not set(observed.get("directories", [])) <= set(owned["directories"])):
        return False
    remaining = {"", *observed["directories"]}
    for relative in sorted(remaining, key=lambda value: (value.count("/"), value), reverse=True):
        path = root / leaf if not relative else (root / leaf).joinpath(*_safe_parts(relative))
        with guard_existing_directory(path, allow_rename=True, deny_write=True) as directory:
            if directory["identity"] != tuple(identities[relative]):
                raise RigsmithError(f"Native directory identity changed during recovery: {path}")
            delete_empty_directory(directory)
    return inspect_destination(root, leaf) == {"kind": "missing"}


def _finish_interrupted_files(root: Path, leaf: str, owned: dict, after: dict) -> bool:
    """Delete remaining recorded files only when their held identities match."""
    directories = after.get("directory_identities")
    files = after.get("file_identities")
    if (not isinstance(directories, dict) or set(directories) != {"", *owned["directories"]}
            or not isinstance(files, dict) or set(files) != set(owned["files"])
            or any(not isinstance(value, list) or len(value) != 3
                   or not all(isinstance(part, int) for part in value)
                   for value in [*directories.values(), *files.values()])):
        raise RigsmithError("Native removal object identities require review")
    observed = inspect_destination(root, leaf)
    if (observed.get("kind") != "directory" or observed.get("directories") != owned["directories"]
            or not set(observed.get("files", {})) <= set(owned["files"])
            or any(owned["files"][name] != value for name, value in observed.get("files", {}).items())):
        return False
    with ExitStack() as directory_stack, ExitStack() as file_stack:
        directory_stack.enter_context(guard_existing_directory(root, allow_create=True))
        held_directories = {"": directory_stack.enter_context(
            guard_existing_directory(root / leaf, allow_create=True, allow_rename=True, deny_write=True))}
        for relative in sorted(owned["directories"], key=lambda value: (value.count("/"), value)):
            held_directories[relative] = directory_stack.enter_context(
                guard_existing_directory((root / leaf).joinpath(*_safe_parts(relative)), allow_create=True,
                                         allow_rename=True, deny_write=True))
        for name, guard in held_directories.items():
            if guard["identity"] != tuple(directories[name]):
                raise RigsmithError("Native directory identity changed during recovery")
        held_files = {}
        for relative in sorted(observed["files"]):
            path = PurePosixPath(relative)
            folder = "" if str(path.parent) == "." else str(path.parent)
            held_files[relative] = file_stack.enter_context(
                guard_owned_file(held_directories[folder], path.name, owned["files"][relative]))
            if held_files[relative]["identity"] != tuple(files[relative]):
                raise RigsmithError("Native file identity changed during recovery")
        _verify_held_tree(held_directories, held_files)
        for relative in sorted(held_files, key=lambda value: (value != "SKILL.md", value)):
            held_files[relative]["delete"]()
        file_stack.close()
        empty = {"kind": "directory", "files": {}, "directories": owned["directories"]}
        if inspect_destination(root, leaf) != empty:
            raise RigsmithError("Native destination changed during recovery")
        for directory in held_directories.values():
            directory["verify"]()
    return True


def _recover_partial_publication(manager: Manager, row: tuple, root: Path, leaf: str,
                                 desired: dict, context: dict, after: dict, result: dict) -> bool:
    """Finish a publication only when every existing object has a recorded identity."""
    if os.name != "nt" or after.get("phase") != "publishing" or "installed_identity" not in after:
        return False
    recorded_directories = after.get("installed_directories")
    recorded_files = after.get("installed_files")
    if not isinstance(recorded_directories, dict) or not isinstance(recorded_files, dict):
        return False
    if not set(recorded_directories) <= set(desired["directories"]) or not set(recorded_files) <= set(desired["files"]):
        return False
    observed = inspect_destination(root, leaf)
    if observed.get("kind") != "directory" or set(observed["directories"]) != set(recorded_directories):
        return False
    temporary = f".rigsmith-entry-{row[0]}"
    expected_files = dict(recorded_files)
    temp_identity = after.get("entry_temporary_identity")
    if temporary in observed["files"]:
        if "SKILL.md" in observed["files"] or "SKILL.md" in expected_files or temp_identity is None:
            return False
        expected_files[temporary] = temp_identity
    elif "SKILL.md" in observed["files"] and "SKILL.md" not in expected_files and temp_identity is not None:
        expected_files["SKILL.md"] = temp_identity
    if set(observed["files"]) != set(expected_files):
        return False
    for relative, actual_hash in observed["files"].items():
        source_name = "SKILL.md" if relative == temporary else relative
        if actual_hash != desired["files"].get(source_name):
            return False
    if ("SKILL.md" in observed["files"] or temporary in observed["files"]) and (
            set(desired["files"]) - {"SKILL.md"} - set(observed["files"])):
        return False
    package = _verify_prepared_inputs(manager, root, leaf, desired, context)
    if row[2] == "UPDATE":
        with manager.connect() as db:
            _check_exclusive_consumer(db, row[1], context)
            owned = json.loads(row[3])["owned"]
            _validate_recovery_backups(manager, db, root, leaf, owned, row[5], "update")
    after_json = row[4]
    with ExitStack() as directories_stack, ExitStack() as files_stack:
        parent = directories_stack.enter_context(guard_existing_directory(root, allow_create=True))
        if list(parent["identity"]) != after.get("root_identity"):
            raise RigsmithError("Native root identity changed during recovery")
        directories = {"": directories_stack.enter_context(
            guard_existing_directory(root / leaf, allow_create=True, allow_rename=True))}
        if list(directories[""]["identity"]) != after["installed_identity"]:
            raise RigsmithError("Native published object identities require review")
        for relative in sorted(desired["directories"], key=lambda value: (value.count("/"), value)):
            path = PurePosixPath(relative)
            parent_name = "" if str(path.parent) == "." else str(path.parent)
            if relative in recorded_directories:
                guard = directories_stack.enter_context(guard_existing_directory(
                    (root / leaf).joinpath(*_safe_parts(relative)), allow_create=True, allow_rename=True))
                if list(guard["identity"]) != recorded_directories[relative]:
                    raise RigsmithError("Native published object identities require review")
            else:
                guard = directories_stack.enter_context(create_directory_exclusive(directories[parent_name], path.name))
                after["installed_directories"][relative] = guard["identity"]
                after_json = _set_prepared_after(manager, row[0], after_json, after)
            directories[relative] = guard
        held_files = {}
        for relative in sorted(expected_files):
            path = PurePosixPath(relative)
            parent_name = "" if str(path.parent) == "." else str(path.parent)
            source_name = "SKILL.md" if relative == temporary else relative
            held = files_stack.enter_context(guard_owned_file(directories[parent_name], path.name, desired["files"][source_name]))
            if list(held["identity"]) != expected_files[relative]:
                raise RigsmithError("Native published object identities require review")
            held_files[relative] = held
        if temporary in held_files:
            _verify_held_tree(directories, held_files)
            rename_guarded_file_no_replace(directories[""], held_files[temporary], "SKILL.md")
            held_files["SKILL.md"] = held_files.pop(temporary)
            after["installed_files"]["SKILL.md"] = held_files["SKILL.md"]["identity"]
            after_json = _set_prepared_after(manager, row[0], after_json, after)
        elif "SKILL.md" in held_files and "SKILL.md" not in recorded_files:
            after["installed_files"]["SKILL.md"] = held_files["SKILL.md"]["identity"]
            after_json = _set_prepared_after(manager, row[0], after_json, after)
        for relative in sorted(package, key=lambda value: (value == "SKILL.md", value)):
            if relative in held_files:
                continue
            if relative == "SKILL.md":
                _verify_held_tree(directories, held_files)
                _verify_prepared_inputs(manager, root, leaf, desired, context)
            path = PurePosixPath(relative)
            parent_name = "" if str(path.parent) == "." else str(path.parent)
            name = temporary if relative == "SKILL.md" else path.name
            held = files_stack.enter_context(create_file_guarded(directories[parent_name], name, package[relative]))
            if relative == "SKILL.md":
                after["entry_temporary_identity"] = held["identity"]
                after_json = _set_prepared_after(manager, row[0], after_json, after)
                rename_guarded_file_no_replace(directories[parent_name], held, path.name)
            held_files[relative] = held
            after["installed_files"][relative] = held["identity"]
            after_json = _set_prepared_after(manager, row[0], after_json, after)
        _verify_held_tree(directories, held_files)
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        after["phase"] = "recovery-published"
        after_json = _set_prepared_after(manager, row[0], after_json, after)
        _commit_created_copy(manager, row[0], root, leaf, desired, context, after_json)
    result["state"] = "completed"
    _cleanup_recovered_publication_stage(root, after, desired, result)
    _cleanup_recovered_verification_stage(manager, after, desired, result)
    return True


def recover_registration(manager: Manager, *, _operation_ids: set[str] | None = None) -> list[dict]:
    """Recover unchanged preparations and verified completed copy operations.

    Other interrupted phases remain pending for explicit review. Published
    copies require matching object identities. A resumed update requires every
    original backup and its ownership receipt to match.
    """
    with manager.lock():
        results = recover_unchanged_operations(manager, _operation_ids=_operation_ids,
                                               _inspect_only=_operation_ids is not None)
        for result in results:
            if result["state"] != "needs_review":
                continue
            with manager.connect() as db:
                row = db.execute("SELECT id, destination_key, action, before_state, after_state, backup "
                                 "FROM native_skill_operations WHERE id=? AND state='prepared'", (result["id"],)).fetchone()
                if not row:
                    continue
                if row[2] == "RETARGET_LINK":
                    root, leaf, old, context, after = _validate_pending_link_retarget(manager, db, row[:5])
                    _check_journaled_intent(db, context, row[0])
                    if after.get("phase") not in {"retargeting", "retargeted"}:
                        continue
                    observed = inspect_link_destination(root, leaf)
                    if (observed.get("kind") != "junction" or observed.get("identity") != old["identity"]
                            or not isinstance(after.get("root_identity"), list)
                            or not isinstance(after.get("object_identity"), list)):
                        continue
                    is_old = observed == old
                    is_new = (_link_target_key(root, observed["target"]) ==
                              _link_target_key(root, after["desired"]["target"]))
                    if not is_old and not is_new:
                        continue
                    if after["phase"] == "retargeted" and (not is_new or observed != after.get("new_identity")):
                        continue
                    _verify_link_creation_inputs(manager, root, context, after, row[0])
                    with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                        if list(parent["identity"]) != after["root_identity"]:
                            raise RigsmithError("Native root identity changed during retarget recovery")
                        with guard_owned_link(parent, leaf, observed, allow_retarget=is_old) as held:
                            if list(held["object_identity"]) != after["object_identity"]:
                                raise RigsmithError("Native link identity changed during retarget recovery")
                            db.execute("BEGIN IMMEDIATE")
                            _validate_pending_link_retarget(manager, db, row[:5])
                            _check_journaled_intent(db, context, row[0])
                            _verify_link_creation_inputs(manager, root, context, after, row[0])
                            held["verify"]()
                            identity = held["retarget"](Path(after["desired"]["target"])) if is_old else observed
                            if after["phase"] == "retargeting":
                                after["new_identity"] = identity
                                after["phase"] = "retargeted"
                                after_json = json.dumps(after, sort_keys=True)
                                changed = db.execute("UPDATE native_skill_operations SET after_state=? "
                                                     "WHERE id=? AND state='prepared' AND after_state=?",
                                                     (after_json, row[0], row[4]))
                                if changed.rowcount != 1:
                                    raise RigsmithError("Native retarget operation changed during recovery")
                            else:
                                after_json = row[4]
                            _verify_link_creation_inputs(manager, root, context, after, row[0])
                            held["verify"]()
                            _commit_retargeted_link(manager, row, identity, after_json, db=db)
                    result["state"] = "completed"
                    continue
                if row[2] == "CREATE_LINK":
                    root, leaf, context, desired = _validate_pending_link_creation(manager, db, row[:5])
                    _check_journaled_intent(db, context, row[0])
                    after = json.loads(row[4])
                    if after.get("phase") not in {"creating-link", "link-created"}:
                        continue
                    with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                        if list(parent["identity"]) != after.get("root_identity"):
                            raise RigsmithError("Native root identity changed during link recovery")
                        if after["phase"] == "creating-link":
                            if _recover_creating_link(manager, row, root, leaf, context, desired, after, parent) is None:
                                continue
                            result["state"] = "completed"
                            continue
                        identity = after.get("link_identity")
                        _validate_link_receipt(identity)
                        with guard_owned_link(parent, leaf, identity) as held:
                            try:
                                _verify_link_creation_inputs(manager, root, context, after, row[0])
                            except (OSError, RigsmithError):
                                held["delete"]()
                                raise
                            held["verify"]()
                            _commit_created_link(manager, row, root, leaf, context, identity, row[4], parent)
                    result["state"] = "completed"
                    continue
                if row[2] == "REMOVE_LINK":
                    root, leaf, owned, context = _validate_pending_link_removal(manager, db, row[:5])
                    _check_journaled_intent(db, context, row[0])
                    after = json.loads(row[4])
                    if after.get("phase") != "removing-link" or not isinstance(after.get("root_identity"), list):
                        continue
                    _check_exclusive_consumer(db, row[1], context)
                    _verify_prepared_inputs(manager, root, leaf, None, context)
                    with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                        if parent["identity"] != tuple(after["root_identity"]):
                            raise RigsmithError("Native root identity changed during link recovery")
                        if inspect_link_destination(root, leaf) != {"kind": "missing"}:
                            continue
                        _commit_removed_link(manager, row[:5], owned, context)
                    result["state"] = "completed"
                    continue
                if row[2] not in {"CREATE", "UPDATE", "REMOVE"}:
                    continue
                root, leaf, _, owned, desired, context = _validate_pending_copy_operation(manager, db, row[:5])
                _check_journaled_intent(db, context, row[0])
                before = json.loads(row[3])
                after = json.loads(row[4])
                if (row[2] == "CREATE" and not after.get("stage_identity")
                        and inspect_destination(root, leaf) == {"kind": "missing"}
                        and inspect_destination(root.parent, after["staging_leaf"]) == {"kind": "missing"}):
                    try:
                        cleaned = _cleanup_created_native_roots(root, before, after)
                    except (OSError, RigsmithError):
                        cleaned = False
                    if cleaned:
                        updated = db.execute("UPDATE native_skill_operations SET state='cancelled' "
                                             "WHERE id=? AND state='prepared' AND after_state=?", (row[0], row[4]))
                        if updated.rowcount != 1:
                            raise RigsmithError("Native operation changed during root cleanup")
                        result["state"] = "cancelled"
                    continue
                if row[2] == "REMOVE" and after.get("phase") in {"removing-files", "removing-directories"}:
                    _check_exclusive_consumer(db, row[1], context)
                    _validate_recovery_backups(manager, db, root, leaf, owned, row[5], "removal")
                    _verify_prepared_inputs(manager, root, leaf, desired, context)
                    if after["phase"] == "removing-files":
                        if "file_identities" not in after:
                            continue
                        with manager.connect() as mutation_db:
                            _lock_journaled_mutation(mutation_db, row[0], row[1], context, row[4])
                            if not _finish_interrupted_files(root, leaf, owned, after):
                                continue
                        after["phase"] = "removing-directories"
                        after_json = _set_prepared_after(manager, row[0], row[4], after)
                        row = (*row[:4], after_json, row[5])
                    with manager.connect() as mutation_db:
                        _lock_journaled_mutation(mutation_db, row[0], row[1], context, row[4])
                        if not _finish_interrupted_directories(root, leaf, owned, after):
                            continue
                    _commit_removed_copy(manager, row[1], row[0], owned, context, row[4])
                    result["state"] = "completed"
                    continue
                if row[2] == "REMOVE":
                    continue
                if after.get("phase") == "publishing":
                    _recover_partial_publication(manager, row, root, leaf, desired, context, after, result)
                    continue
                if after.get("phase") in {"cleaning-stage", "recovery-published"}:
                    _verify_prepared_inputs(manager, root, leaf, desired, context)
                    with _guard_owned_copy(root, leaf, desired) as held:
                        expected_directories = {"": after.get("installed_identity"),
                                                **after.get("installed_directories", {})}
                        expected_files = after.get("installed_files", {})
                        if (set(expected_directories) != set(held["directories"])
                                or set(expected_files) != set(held["files"])
                                or any(list(directory["identity"]) != expected_directories[name]
                                       for name, directory in held["directories"].items())
                                or any(list(file["identity"]) != expected_files[name]
                                       for name, file in held["files"].items())
                                or list(held["parent"]["identity"]) != after.get("root_identity")):
                            raise RigsmithError("Native published object identities require review")
                        _verify_held_tree(held["directories"], held["files"])
                        _verify_prepared_inputs(manager, root, leaf, desired, context)
                        _commit_created_copy(manager, row[0], root, leaf, desired, context, row[4])
                    result["state"] = "completed"
                    _cleanup_recovered_publication_stage(root, after, desired, result)
                    _cleanup_recovered_verification_stage(manager, after, desired, result)
                    continue
                if row[2] != "UPDATE":
                    continue
                if after.get("phase") not in {"update-removing-files", "update-removing-directories", "update-removed"}:
                    continue
                _check_exclusive_consumer(db, row[1], context)
                _validate_recovery_backups(manager, db, root, leaf, owned, row[5], "update")
            _verify_prepared_inputs(manager, root, leaf, desired, context)
            if inspect_destination(root.parent, after["staging_leaf"]) != {"kind": "missing"}:
                continue
            if after["phase"] == "update-removing-files":
                if "file_identities" not in after:
                    continue
                with manager.connect() as mutation_db:
                    _lock_journaled_mutation(mutation_db, row[0], row[1], context, row[4])
                    if not _finish_interrupted_files(root, leaf, owned, after):
                        continue
                after["phase"] = "update-removing-directories"
                after_json = _set_prepared_after(manager, row[0], row[4], after)
                row = (*row[:4], after_json, row[5])
            if after["phase"] == "update-removing-directories":
                with manager.connect() as mutation_db:
                    _lock_journaled_mutation(mutation_db, row[0], row[1], context, row[4])
                    if not _finish_interrupted_directories(root, leaf, owned, after):
                        continue
            if inspect_destination(root, leaf) != {"kind": "missing"}:
                continue
            verification_stage = after.get("verification_stage")
            stage_parent = manager.root / "native-staging"
            if verification_stage is not None:
                stage_path = Path(verification_stage)
                identity = after.get("verification_stage_identity")
                if (stage_path.parent != stage_parent or not re.fullmatch(r"stage-[0-9a-f]{32}", stage_path.name)
                        or not isinstance(identity, list) or len(identity) != 3
                        or not all(isinstance(value, int) for value in identity)):
                    raise RigsmithError("Invalid native verification stage record")
            if after["phase"] == "update-removing-directories":
                after["phase"] = "update-removed"
                after_json = _set_prepared_after(manager, row[0], row[4], after)
                row = (*row[:4], after_json, row[5])
            _publish_prepared_create(manager, row[0])
            result["state"] = "completed"
            _cleanup_recovered_verification_stage(manager, after, desired, result)
        return results


def verified_packages(manager: Manager, release_id: str) -> dict:
    """Return all direct manifest skills and their complete verified resources.

    Nested SKILL.md files are retained as resources and reported separately:
    callers must reject a discovery strategy that would expose them as skills.
    """
    manifest = manager.verify_release(release_id)
    release = manager.release(release_id)
    files = manifest["files"]
    inventory = sorted(match.group(1) for path in files
                       if (match := re.fullmatch(r"skills/([^/]+)/SKILL\.md", path)))
    if len({name.casefold() for name in inventory}) != len(inventory):
        raise RigsmithError("Case-colliding skill identifiers in release")
    packages = {}
    for name in inventory:
        if len(name) > 64 or not _SKILL_ID.fullmatch(name):
            raise RigsmithError(f"Invalid skill identifier: {name!r}")
        prefix = f"skills/{name}/"
        contents = {}
        seen = {}
        for relative, expected_hash in sorted(files.items()):
            if not relative.startswith(prefix):
                continue
            parts = _safe_parts(relative)
            package_path = "/".join(parts[2:])
            # Check each prefix as well as the whole name.  Foo/a and foo/b
            # otherwise alias the same directory on case-insensitive hosts.
            for length in range(1, len(parts) - 1):
                component_path = "/".join(parts[2:2 + length])
                folded = component_path.casefold()
                previous = seen.setdefault(folded, component_path)
                if previous != component_path:
                    raise RigsmithError(f"Case-colliding skill package path: {relative}")
            source = release.joinpath(*parts)
            check_path(release, source)
            if not source.is_file():
                raise RigsmithError(f"Missing skill package file: {relative}")
            data = source.read_bytes()
            if digest(data) != expected_hash:
                raise RigsmithError(f"Skill package changed after release verification: {relative}")
            contents[package_path] = data
        _check_skill_name(name, contents["SKILL.md"])
        packages[name] = contents
    nested = sorted(f"{name}/{path}" for name, contents in packages.items()
                    for path in contents if path != "SKILL.md" and path.casefold().endswith("/skill.md"))
    return {"release": release_id, "version": manifest["version"], "packages": packages,
            "nested_skills": nested}
