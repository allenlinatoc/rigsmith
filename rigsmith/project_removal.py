"""Durable parent for reviewed project removal stages.

Role, skill and file cleanup remain bound to the reviewed parent through retirement.
"""

import os
import re
import sqlite3
import uuid
import json
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .core import RigsmithError, check_path, digest, exclusive_write, json_bytes, read_json


_ROLE_REMOVAL_PENDING = "Native role project removal requires lifecycle integration before uninstall"
_PROJECT_REMOVAL_PARENT_VERSION = 11


def _path(manager) -> Path:
    path = manager.root / "native-project-removal.json"
    check_path(manager.root, path)
    return path


def _check_state_schema(db) -> bool:
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_project_removal_state'").fetchone()
    if not exists:
        return False
    columns = [(row[1], row[2].upper(), row[3], row[5]) for row in db.execute("PRAGMA table_info(native_project_removal_state)")]
    if columns != [("id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0), ("state", "TEXT", 1, 0)]:
        raise RigsmithError("Project removal state schema is invalid")
    return True


def _completion_revision(db, operation_id: str) -> str | None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
                      ("table", "native_project_removal_completions")).fetchone():
        return None
    row = db.execute("SELECT review_revision FROM native_project_removal_completions WHERE parent_id=?",
                     (operation_id,)).fetchone()
    return row[0] if row else None


def pending_project_removal(manager) -> dict | None:
    """Read and validate the parent without creating state."""
    path = _path(manager)
    database = manager.root / "state.db"
    check_path(manager.root, database)
    rows = []
    if database.exists() and not database.is_file():
        raise RigsmithError("Project removal state database is not a regular file")
    if database.is_file():
        try:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                if _check_state_schema(db):
                    rows = db.execute("SELECT id, review_revision, state FROM native_project_removal_state "
                                      "WHERE state<>'cancelled' ORDER BY id").fetchall()
        except (sqlite3.Error, OSError) as exc:
            raise RigsmithError("Cannot inspect project removal state") from exc
    if not path.exists() and not rows:
        return None
    parent = read_json(path) if path.exists() else None
    if not rows and isinstance(parent, dict) and database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            revision = _completion_revision(db, parent.get("id"))
            if revision:
                rows = [(parent["id"], revision, "committed")]
    if not path.exists() or len(rows) != 1:
        raise RigsmithError("Project removal journal or state is missing; inspect the journal, state row and "
                            "role-operation links before recovery")
    if (not isinstance(parent, dict) or set(parent) != {"schema_version", "id", "child_id", "review"}
            or parent.get("schema_version") != 1
            or any(not isinstance(parent.get(key), str) or not re.fullmatch(r"[0-9a-f]{32}", parent[key])
                   for key in ("id", "child_id"))
            or parent["id"] == parent["child_id"] or rows[0][0] != parent["id"]
            or rows[0][2] not in {"prepared", "roles_started", "roles_completed", "skills_completed", "files_started", "files_executing", "committed"}
            or not isinstance(parent.get("review"), dict)):
        raise RigsmithError("Invalid project removal journal; inspect it before recovery")
    review = parent["review"]
    if (not isinstance(review.get("project"), str) or not Path(review["project"]).is_absolute()
            or ".." in Path(review["project"]).parts or not isinstance(review.get("project_id"), str)
            or not review["project_id"] or not isinstance(review.get("actions"), list)
            or not isinstance(review.get("preserve"), list)
            or any(not isinstance(item, str) for item in review["preserve"])
            or review["preserve"] != sorted(set(review["preserve"]))
            or not isinstance(review.get("native"), dict)
            or review.get("revision") != digest(json_bytes({key: value for key, value in review.items() if key != "revision"}))):
        raise RigsmithError("Invalid project removal review; inspect it before recovery")
    paths = []
    for action in review["actions"]:
        if (not isinstance(action, dict) or set(action) != {"path", "status", "before", "after"}
                or not isinstance(action["path"], str)
                or action["status"] not in {"FORGET", "REMOVE", "CONFLICT_REMOVE"}
                or action["after"] is not None
                or (action["before"] is not None and (not isinstance(action["before"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", action["before"])))
                or ((action["status"] == "FORGET") != (action["before"] is None))):
            raise RigsmithError("Invalid project removal file action; inspect recovery")
        manager._relative_managed_path(action["path"])
        paths.append(action["path"])
    if (paths != sorted(paths) or len({manager._path_key(path) for path in paths}) != len(paths)
            or not set(review["preserve"]) <= set(paths)):
        raise RigsmithError("Invalid project removal file selection; inspect recovery")
    receipts = review.get("file_receipts")
    if not isinstance(receipts, list) or len(receipts) != len(paths):
        raise RigsmithError("Invalid project removal file receipts; inspect recovery")
    for action, receipt in zip(review["actions"], receipts):
        if (not isinstance(receipt, dict) or set(receipt) != {"path", "hash", "backup_id", "original"}
                or receipt["path"] != action["path"] or not isinstance(receipt["hash"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt["hash"])
                or (receipt["backup_id"] is not None and (not isinstance(receipt["backup_id"], str)
                    or not re.fullmatch(r"[0-9a-f]{32}", receipt["backup_id"])))
                or (action["status"] == "REMOVE" and action["before"] != receipt["hash"])
                or (action["status"] == "CONFLICT_REMOVE" and action["before"] == receipt["hash"])):
            raise RigsmithError("Invalid project removal file receipt; inspect recovery")
        original = receipt["original"]
        if ((receipt["path"] in review["preserve"] and original is not None)
                or (receipt["path"] not in review["preserve"] and ((original is None) != (receipt["backup_id"] is None)))):
            raise RigsmithError("Invalid project removal original backup selection; inspect recovery")
        if original is not None:
            if (not isinstance(original, dict) or set(original) != {"id", "original", "stored", "hash", "metadata_hash", "link"}
                    or not isinstance(original["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", original["id"])
                    or original["id"] != receipt["backup_id"]
                    or original["original"] != str(Path(review["project"]) / ".rigsmith" / manager._relative_managed_path(action["path"]))
                    or original["stored"] != str(manager.root / "backups" / original["id"] / "content")
                    or any(not isinstance(original[key], str) or not re.fullmatch(r"[0-9a-f]{64}", original[key])
                           for key in ("hash", "metadata_hash"))
                    or (original["link"] is not None and (not isinstance(original["link"], list)
                        or len(original["link"]) != 3 or original["link"][:2] != [review["project_id"], action["path"]]
                        or not isinstance(original["link"][2], str)))):
                raise RigsmithError("Invalid project removal original backup; inspect recovery")
    native = review["native"]
    transition = native.get("role_transition")
    role = native.get("role_removal")
    if (not isinstance(transition, dict) or not isinstance(role, dict)
            or transition.get("revision") != digest(json_bytes({key: value for key, value in transition.items() if key != "revision"}))
            or transition.get("role_disabled_ids") != [review["project_id"]]
            or transition.get("role_project_ids") != [review["project_id"]]
            or transition.get("intent_ids") != [] or transition.get("deactivate") is not False
            or transition.get("before_hash") != transition.get("after_hash")
            or transition.get("incompatible_archive") is not False
            or not isinstance(transition.get("role_entries"), list) or len(transition["role_entries"]) != 1
            or not isinstance(transition["role_entries"][0], dict)
            or transition["role_entries"][0].get("preview") != role
            or transition["role_entries"][0].get("conflicts") != []
            or role.get("project") != review["project"] or role.get("project_id") != review["project_id"]
            or not isinstance(role.get("projection"), dict) or role["projection"].get("enabled") is not False
            or not isinstance(role.get("actions"), list) or not role["actions"]
            or any(not isinstance(action, dict) or action.get("action") != "REMOVE"
                   or action.get("after") is not None or action.get("conflicts") != []
                   or not isinstance(action.get("receipt"), dict)
                   or action["receipt"].get("project_id") != review["project_id"]
                   or action["receipt"].get("project_path") != review["project"]
                   for action in role["actions"])
            or not isinstance(native.get("registrations"), list)
            or native.get("conflicts") != [_ROLE_REMOVAL_PENDING]):
        raise RigsmithError("Invalid project removal authorization; inspect it before recovery")
    if rows[0][1] != review["revision"]:
        raise RigsmithError("Project removal state differs from the reviewed journal")
    if rows[0][2] in {"roles_completed", "skills_completed", "files_started", "files_executing"}:
        child_path = manager.root / "native-release-operation.json"
        check_path(manager.root, child_path)
        if not child_path.is_file():
            raise RigsmithError("Completed role child is missing; inspect the parent state, role-operation links "
                                "and owned files before recovery")
        child = read_json(child_path)
        if (not isinstance(child, dict) or child.get("id") != parent["child_id"]
                or child.get("project_removal_id") != parent["id"]
                or child.get("project_removal_revision") != review["revision"]
                or child.get("preview") != transition or child.get("ready") is not True
                or child.get("role_completed") != [review["project_id"]]):
            raise RigsmithError("Completed role child differs from project removal; inspect recovery")
    result = {**parent, "state": rows[0][2]}
    if result["state"] in {"skills_completed", "files_started", "files_executing"}:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            _verify_skill_completion_receipt(db, result)
            if result["state"] in {"files_started", "files_executing"}:
                _verify_file_handoff(db, manager, result)
            if result["state"] == "files_executing":
                _verify_file_execution(db, manager, result)
    return result


def project_removal_next_action(parent: dict) -> str:
    if parent["state"] == "prepared":
        return (f"Run rigsmith project-removal resume {parent['id']} or "
                f"rigsmith project-removal cancel {parent['id']} before cleanup.")
    if parent["state"] == "roles_started":
        return f"Run rigsmith project-removal resume {parent['id']} to continue the recorded role cleanup."
    if parent["state"] == "roles_completed":
        return f"Run rigsmith project-removal resume {parent['id']} to continue reviewed skill cleanup."
    if parent["state"] == "committed":
        return f"Run rigsmith project-removal resume {parent['id']} to finish journal cleanup."
    return f"Run rigsmith project-removal resume {parent['id']} to continue reviewed project-file cleanup."


def _project_file_receipts(manager, project: Path, project_id: str, actions: list[dict], preserve: set[str]) -> list[dict]:
    """Bind the managed receipts and original restoration evidence to a review."""
    result = []
    with manager.connect() as db:
        if manager._live_identity(db, project) != project_id:
            raise RigsmithError("Project identity changed while reviewing removal")
        rows = db.execute("SELECT path, hash, backup FROM receipts WHERE scope=? ORDER BY path", (str(project),)).fetchall()
        if [row[0] for row in rows] != [action["path"] for action in actions]:
            raise RigsmithError("Project receipts changed while reviewing removal")
        for name, checksum, backup_id in rows:
            relative = manager._relative_managed_path(name)
            manager._validate_receipt(name, checksum, backup_id)
            original = None
            if backup_id is not None and name not in preserve:
                row = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
                link = db.execute("SELECT project_id, relative_path, origin FROM project_backup_links WHERE backup_id=?",
                                  (backup_id,)).fetchone()
                target = project / ".rigsmith" / relative
                expected_stored = manager.root / "backups" / backup_id / "content"
                if (not row or row[0] != str(target) or row[1] != str(expected_stored)
                        or (link is not None and link[:2] != (project_id, name))):
                    raise RigsmithError("Project original backup ownership requires review")
                origin = link[2] if link else row[0]
                error = manager._backup_integrity_error(row[1], row[2], origin)
                if error:
                    raise RigsmithError(f"Project original backup requires review: {error}")
                metadata = expected_stored.parent / "backup.json"
                original = {"id": backup_id, "original": row[0], "stored": row[1], "hash": row[2],
                            "metadata_hash": digest(metadata.read_bytes()), "link": list(link) if link else None}
            result.append({"path": name, "hash": checksum, "backup_id": backup_id, "original": original})
    return result


def plan_project_removal_operation(manager, project: Path, preserve, *, _project_removal_id: str | None = None) -> dict:
    """Bind project files, preservation choices and native cleanup to one review."""
    from .native_lifecycle import plan_project_native_changes

    parent = pending_project_removal(manager)
    if parent is not None and parent["id"] != _project_removal_id:
        raise RigsmithError("A project removal requires recovery before another review")
    project = manager._checked_project_path(project)
    if not isinstance(preserve, (set, list, tuple)) or any(not isinstance(item, str) for item in preserve):
        raise RigsmithError("Invalid project removal preservation choices")
    selected = sorted(set(preserve))
    actions = manager.plan_project(project, None)
    if not set(selected) <= {item["path"] for item in actions}:
        raise RigsmithError("Project removal preservation choice is not in the preview")
    native = plan_project_native_changes(manager, project, None, _project_removal_id=_project_removal_id)
    if not native or not isinstance(native.get("role_removal"), dict):
        raise RigsmithError("No verified owned roles require this project removal operation")
    project_id = native["role_removal"]["project_id"]
    receipts = _project_file_receipts(manager, project, project_id, actions, set(selected))
    result = {"project": str(project), "project_id": project_id, "actions": actions,
              "file_receipts": receipts, "preserve": selected, "native": native}
    return {**result, "revision": digest(json_bytes(result))}


def review_project_changes(manager, project: Path, wanted, actions: list[dict]) -> tuple[dict | None, dict | None]:
    """Offer the durable removal path only for a verified, conflict-free role batch."""
    from .native_lifecycle import plan_project_native_changes

    native = plan_project_native_changes(manager, project, wanted)
    if wanted is not None or not native or not native.get("role_removal") or native["conflicts"] != [_ROLE_REMOVAL_PENDING]:
        return native, None
    review = plan_project_removal_operation(manager, project, set())
    if review["actions"] != actions or review["native"] != native:
        raise RigsmithError("Project removal changed during preview; review a new plan")
    return {**native, "conflicts": [], "removal_revision": review["revision"]}, review


def start_reviewed_uninstall(manager, reviewed: dict, preserve: set[str]) -> dict:
    """Bind the selected conflict choices to the same router, backups and native review."""
    from .core import requires_review

    conflicts = {action["path"] for action in reviewed["actions"] if requires_review(action["status"])}
    if not preserve <= conflicts:
        raise RigsmithError("Invalid project removal preservation choices")
    selected = {**reviewed, "preserve": sorted(preserve),
                "file_receipts": [{**item, "original": None} if item["path"] in preserve else item
                                  for item in reviewed["file_receipts"]]}
    selected["revision"] = digest(json_bytes({key: value for key, value in selected.items() if key != "revision"}))
    parent = prepare_project_removal(manager, selected)
    return {"id": parent["id"], "state": parent["state"], "complete": False,
            "next_action": project_removal_next_action(parent), "message": project_removal_next_action(parent)}



def prepare_project_removal(manager, reviewed: dict) -> dict:
    """Persist an unchanged, conflict-free review before any cleanup."""
    from .native_lifecycle import pending_transition
    from .project_discovery import inspect_fresh_installs

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        if pending_project_removal(manager) or pending_transition(manager) or inspect_fresh_installs(manager):
            raise RigsmithError("Recover pending operations before preparing project removal")
        if not isinstance(reviewed, dict):
            raise RigsmithError("Invalid project removal review")
        fresh = plan_project_removal_operation(manager, Path(reviewed.get("project", "")), reviewed.get("preserve"))
        if json_bytes(fresh) != json_bytes(reviewed):
            raise RigsmithError("Project removal changed since preview; review a new plan")
        if fresh["native"]["conflicts"] != [_ROLE_REMOVAL_PENDING]:
            raise RigsmithError("Resolve native project removal conflicts before preparing")
        if (manager.root / "bin" / "rigsmith.py").is_file():
            from .cli import launcher

            launcher(manager)
        parent = {"schema_version": 1, "id": uuid.uuid4().hex, "child_id": uuid.uuid4().hex, "review": fresh}
        with manager.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_state "
                       "(id TEXT PRIMARY KEY, review_revision TEXT NOT NULL, state TEXT NOT NULL)")
            _check_state_schema(db)
        exclusive_write(_path(manager), json_bytes(parent))
        from .native_paths import guard_existing_directory, guard_owned_file

        with guard_existing_directory(manager.root, prevent_replacement=True) as root:
            with guard_owned_file(root, _path(manager).name, digest(json_bytes(parent)), allow_delete=False,
                                  prevent_replacement=True) as held:
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if not _check_state_schema(db) or db.execute("SELECT 1 FROM native_project_removal_state "
                                                                 "WHERE state<>'cancelled' LIMIT 1").fetchone():
                        raise RigsmithError("Another project removal requires recovery")
                    held["verify"]()
                    db.execute("INSERT INTO native_project_removal_state VALUES (?, ?, 'prepared')",
                               (parent["id"], fresh["revision"]))
        return pending_project_removal(manager)


def cancel_unstarted_project_removal(manager, operation_id: str) -> dict:
    """Cancel only a parent that has not entered role cleanup."""
    from .native_lifecycle import pending_transition
    from .native_paths import guard_existing_directory, guard_owned_file

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id or parent["state"] != "prepared" or pending_transition(manager):
            raise RigsmithError("Project removal has started or is unavailable; inspect recovery")
        content = {key: value for key, value in parent.items() if key != "state"}
        with guard_existing_directory(manager.root, prevent_replacement=True) as root:
            with guard_owned_file(root, _path(manager).name, digest(json_bytes(content)), allow_delete=True) as held:
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    changed = db.execute("UPDATE native_project_removal_state SET state='cancelled' "
                                         "WHERE id=? AND review_revision=? AND state='prepared'",
                                         (parent["id"], parent["review"]["revision"]))
                    if changed.rowcount != 1:
                        raise RigsmithError("Project removal state changed before cancellation")
                    held["verify"]()
                    held["delete"]()
        if _path(manager).exists():
            raise RigsmithError("Project removal journal remains after cancellation")
        return {"id": operation_id, "state": "cancelled"}


@contextmanager
def _guard_parent(manager, parent: dict):
    from .native_paths import guard_existing_directory, guard_owned_file

    content = {key: value for key, value in parent.items() if key != "state"}
    expected = digest(json_bytes(content))
    with guard_existing_directory(manager.root, prevent_replacement=True) as root:
        with guard_owned_file(root, _path(manager).name, expected, allow_delete=False, prevent_replacement=True) as held:
            def verify() -> None:
                held["verify"]()

            verify()
            yield verify
            verify()


def _advance_parent_state(manager, parent: dict, expected: str, target: str) -> dict:
    if (expected, target) not in {("prepared", "roles_started"), ("roles_started", "roles_completed")}:
        raise RigsmithError("Invalid project removal stage transition")
    with _guard_parent(manager, parent) as verify:
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not _check_state_schema(db):
                raise RigsmithError("Project removal state is unavailable")
            changed = db.execute("UPDATE native_project_removal_state SET state=? "
                                 "WHERE id=? AND review_revision=? AND state=?",
                                 (target, parent["id"], parent["review"]["revision"], expected))
            if changed.rowcount != 1:
                raise RigsmithError("Project removal state changed during recovery")
            verify()
    return pending_project_removal(manager)


def _check_skill_batch_schema(db) -> bool:
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_project_removal_skill_batches'").fetchone()
    if not exists:
        return False
    columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
               db.execute("PRAGMA table_info(native_project_removal_skill_batches)")]
    if columns != [("parent_id", "TEXT", 1, 1), ("intent_id", "TEXT", 1, 2),
                   ("review_revision", "TEXT", 1, 0), ("operation_ids", "TEXT", 1, 0)]:
        raise RigsmithError("Project removal skill batch schema is invalid")
    return True


def _validated_skill_batches(db, parent: dict) -> dict[str, list[str]]:
    """Bind every prepared skill operation to one action in the saved review."""
    if not _check_skill_batch_schema(db):
        raise RigsmithError("Project removal skill batches are missing; inspect recovery")
    columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
               db.execute("PRAGMA table_info(native_project_removal_skill_preparations)")]
    if (columns != [("parent_id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0)]
            or db.execute("SELECT review_revision FROM native_project_removal_skill_preparations WHERE parent_id=?",
                          (parent["id"],)).fetchone() != (parent["review"]["revision"],)):
        raise RigsmithError("Project removal skill preparation differs from the review")
    plans = parent["review"]["native"]["registrations"]
    expected = {plan.get("intent_id"): plan for plan in plans if isinstance(plan, dict)}
    if (len(expected) != len(plans) or None in expected
            or any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key) for key in expected)):
        raise RigsmithError("Invalid project removal skill reviews")
    rows = db.execute("SELECT intent_id, review_revision, operation_ids FROM native_project_removal_skill_batches "
                      "WHERE parent_id=? ORDER BY intent_id", (parent["id"],)).fetchall()
    if {row[0] for row in rows} != set(expected):
        raise RigsmithError("Project removal skill batches differ from the review")
    batches = {}
    all_ids = set()
    prepared_ids = set()
    for intent_id, revision, encoded in rows:
        plan = expected[intent_id]
        try:
            ids = json.loads(encoded)
            actions = [action for action in plan["preview"]["actions"] if action["status"] in {"REMOVE", "DETACH"}]
            if (revision != plan["revision"] or not isinstance(ids, list) or len(ids) != len(actions)
                    or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{32}", item) for item in ids)
                    or len(set(ids)) != len(ids) or all_ids.intersection(ids)):
                raise ValueError("invalid operation IDs")
            all_ids.update(ids)
            for operation_id, action in zip(ids, actions):
                operation = db.execute("SELECT destination_key, action, before_state, after_state, state "
                                       "FROM native_skill_operations WHERE id=?", (operation_id,)).fetchone()
                if operation is None:
                    raise ValueError("missing operation")
                key, kind, before_json, after_json, state = operation
                if state == "prepared":
                    prepared_ids.add(operation_id)
                before, after = json.loads(before_json), json.loads(after_json)
                context = after["context"]
                root = Path(plan["preview"]["root"])
                expected_context = {field: plan[field] for field in ("client", "scope", "project", "project_id",
                                    "release", "version", "project_profile_hash", "skills", "requested_strategy",
                                    "actual_strategy", "intent_id", "revision", "selection_request")}
                expected_context.update({"remove_stale": True, "project_removal_id": parent["id"],
                                         "project_removal_revision": parent["review"]["revision"],
                                         "expected_policy": next((list(row[1:]) for row in plan["ownership_state"]["policies"]
                                                                  if row[0] == intent_id), None),
                                         "expected_intent": next((list(row) for row in plan["ownership_state"]["intents"]
                                                                  if row[0] == intent_id), None)})
                batch_id = context.get("intent_batch")
                phase = after.get("phase")
                progress_fields = {"phase", "directory_identities", "file_identities"}
                expected_fields = {"desired", "context", "staging_leaf"}
                if kind == "REMOVE" and ("backup_identities" in after or (phase and action["owned"]["files"])):
                    expected_fields.add("backup_identities")
                if phase is not None:
                    expected_fields |= progress_fields
                if kind == "DETACH" and state == "completed":
                    expected_fields.add("detached_identity")
                if (key != os.path.normcase(os.path.normpath(str(root / action["name"])))
                        or kind != action["status"] or state not in {"prepared", "completed"}
                        or before != {"parent": str(root), "leaf": action["name"],
                                      "observed": action["observed"], "owned": action["owned"],
                                      "root_state": plan["root_state"]}
                        or set(after) != expected_fields
                        or (phase is not None and (kind != "REMOVE" or phase not in {"removing-files", "removing-directories"}
                            or not isinstance(after.get("directory_identities"), dict)
                            or not isinstance(after.get("file_identities"), dict)))
                        or (state == "completed" and kind == "REMOVE" and phase != "removing-directories")
                        or (kind == "DETACH" and state == "completed" and not isinstance(after.get("detached_identity"), dict))
                        or after.get("desired") is not None
                        or after.get("staging_leaf") != f".rigsmith-stage-{operation_id}"
                        or not isinstance(batch_id, str) or not re.fullmatch(r"[0-9a-f]{32}", batch_id)
                        or {key: value for key, value in context.items() if key != "intent_batch"} != expected_context):
                    raise ValueError("operation differs from review")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RigsmithError("Invalid project removal skill batch; inspect recovery") from exc
        batches[intent_id] = ids
    actual_prepared = {row[0] for row in db.execute("SELECT id FROM native_skill_operations WHERE state='prepared'")}
    if actual_prepared != prepared_ids:
        raise RigsmithError("Unrelated or missing native skill operations require inspection")
    return batches


def _prepare_project_removal_skills(manager, operation_id: str) -> dict:
    """Atomically journal reviewed skill removals without changing native files."""
    from .native_role_lifecycle import guard_completed_transition_roles
    from .native_skills import _journal_intent_context, plan_registration

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id or parent["state"] != "roles_completed":
            raise RigsmithError("Complete the reviewed role stage before preparing skill removal")
        with closing(sqlite3.connect((manager.root / "state.db").resolve().as_uri() + "?mode=ro", uri=True)) as db:
            has_preparations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                          "AND name='native_project_removal_skill_preparations'").fetchone()
            has_batches = _check_skill_batch_schema(db)
            recorded = (has_preparations and db.execute(
                "SELECT 1 FROM native_project_removal_skill_preparations WHERE parent_id=?", (operation_id,)).fetchone())
            partial = (has_batches and db.execute(
                "SELECT 1 FROM native_project_removal_skill_batches WHERE parent_id=?", (operation_id,)).fetchone())
            if recorded or partial:
                _validated_skill_batches(db, parent)
                with _guard_parent(manager, parent) as verify_parent:
                    with guard_completed_transition_roles(manager, parent["child_id"], parent["review"]["native"]["role_removal"]) as verify_roles:
                        verify_roles(db)
                        verify_parent()
                        batches = _validated_skill_batches(db, parent)
                        return {"id": operation_id, "state": "skills_prepared", "complete": False, "batches": batches}
        plans = parent["review"]["native"]["registrations"]
        fresh_plans = []
        for reviewed in plans:
            try:
                fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"],
                                          project=Path(reviewed["project"]), skills=[],
                                          strategy=reviewed["requested_strategy"], remove_stale=True)
                if (json_bytes(fresh) != json_bytes(reviewed) or fresh["scope"] != "project"
                        or fresh["project"] != parent["review"]["project"]
                        or fresh["project_id"] != parent["review"]["project_id"]
                        or fresh["requested_strategy"] not in {"auto", "copy"}
                        or fresh["actual_strategy"] != "copy" or not fresh["intent_id"]
                        or fresh["skills"] != [] or fresh["fallback_required"]
                        or fresh["cross_scope_conflicts"] or fresh["shared_mutation_conflicts"]
                        or fresh["link_transition_conflicts"]
                        or any(action["status"] not in {"REMOVE", "DETACH", "STALE"}
                               for action in fresh["preview"]["actions"])):
                    raise RigsmithError("Native skill removal changed since review")
            except (KeyError, TypeError, ValueError) as exc:
                raise RigsmithError("Invalid project removal skill review") from exc
            fresh_plans.append(fresh)
        if len({plan["intent_id"] for plan in fresh_plans}) != len(fresh_plans):
            raise RigsmithError("Duplicate project removal skill intent")
        with _guard_parent(manager, parent) as verify_parent:
            with guard_completed_transition_roles(manager, parent["child_id"], parent["review"]["native"]["role_removal"]) as verify_roles:
                with manager.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT state, review_revision FROM native_project_removal_state WHERE id=?",
                                  (operation_id,)).fetchone() != ("roles_completed", parent["review"]["revision"]):
                        raise RigsmithError("Project removal state changed before skill preparation")
                    db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_skill_batches "
                               "(parent_id TEXT NOT NULL, intent_id TEXT NOT NULL, review_revision TEXT NOT NULL, "
                               "operation_ids TEXT NOT NULL, PRIMARY KEY (parent_id, intent_id))")
                    db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_skill_preparations "
                               "(parent_id TEXT PRIMARY KEY, review_revision TEXT NOT NULL)")
                    _check_skill_batch_schema(db)
                    if (db.execute("SELECT 1 FROM native_project_removal_skill_preparations WHERE parent_id=?", (operation_id,)).fetchone()
                            or db.execute("SELECT 1 FROM native_project_removal_skill_batches WHERE parent_id=?", (operation_id,)).fetchone()):
                        raise RigsmithError("Project removal skill batches already exist; inspect recovery")
                    db.execute("INSERT INTO native_project_removal_skill_preparations VALUES (?, ?)",
                               (operation_id, parent["review"]["revision"]))
                    for plan in fresh_plans:
                        state = plan["ownership_state"]
                        for key, query in (("destinations", "SELECT * FROM native_skill_destinations ORDER BY destination_key"),
                                           ("consumers", "SELECT * FROM native_skill_consumers ORDER BY 1, 2"),
                                           ("intents", "SELECT * FROM native_skill_intents ORDER BY id"),
                                           ("policies", "SELECT * FROM native_skill_policies ORDER BY intent_id")):
                            if json_bytes(db.execute(query).fetchall()) != json_bytes(state[key]):
                                raise RigsmithError("Native skill ownership changed before preparation")
                        context = {key: plan[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                               "project_profile_hash", "skills", "requested_strategy",
                                                               "actual_strategy", "intent_id", "revision")}
                        context.update({"selection_request": plan["selection_request"], "remove_stale": True,
                                        "project_removal_id": operation_id,
                                        "project_removal_revision": parent["review"]["revision"]})
                        context["expected_policy"] = next((list(row[1:]) for row in state["policies"]
                                                           if row[0] == plan["intent_id"]), None)
                        _journal_intent_context(context, plan)
                        root = Path(plan["preview"]["root"])
                        ids = []
                        for action in plan["preview"]["actions"]:
                            if action["status"] not in {"REMOVE", "DETACH"}:
                                continue
                            item_id = uuid.uuid4().hex
                            key = os.path.normcase(os.path.normpath(str(root / action["name"])))
                            before = {"parent": str(root), "leaf": action["name"], "observed": action["observed"],
                                      "owned": action["owned"], "root_state": plan["root_state"]}
                            after = {"desired": None, "context": context, "staging_leaf": f".rigsmith-stage-{item_id}"}
                            db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                                       (item_id, key, action["status"], json.dumps(before, sort_keys=True),
                                        json.dumps(after, sort_keys=True), None, "prepared"))
                            ids.append(item_id)
                        db.execute("INSERT INTO native_project_removal_skill_batches VALUES (?, ?, ?, ?)",
                                   (operation_id, plan["intent_id"], plan["revision"], json.dumps(ids)))
                    batches = _validated_skill_batches(db, parent)
                    verify_roles(db)
                    verify_parent()
        return {"id": operation_id, "state": "skills_prepared", "complete": False, "batches": batches}


def _skill_completion_hash(db, parent: dict) -> str:
    batches = _validated_skill_batches(db, parent)
    operations = []
    for intent_id in sorted(batches):
        for operation_id in batches[intent_id]:
            row = db.execute("SELECT id, destination_key, action, before_state, after_state, backup, state "
                             "FROM native_skill_operations WHERE id=?", (operation_id,)).fetchone()
            if row is None or row[-1] != "completed":
                raise RigsmithError("Project removal skill operations remain incomplete")
            operations.append(row)
    return digest(json_bytes({"parent": parent["id"], "review": parent["review"]["revision"],
                              "batches": batches, "operations": operations}))


def _verify_skill_completion_receipt(db, parent: dict) -> list:
    columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
               db.execute("PRAGMA table_info(native_project_removal_skill_completions)")]
    if columns != [("parent_id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0),
                   ("operations_hash", "TEXT", 1, 0), ("identities_json", "TEXT", 1, 0)]:
        raise RigsmithError("Project removal skill completion receipt is unavailable")
    record = db.execute("SELECT review_revision, operations_hash, identities_json FROM native_project_removal_skill_completions "
                        "WHERE parent_id=?", (parent["id"],)).fetchone()
    try:
        identities = json.loads(record[2]) if record else None
        if not isinstance(identities, list) or record[2] != json.dumps(identities, sort_keys=True):
            raise ValueError("invalid identity evidence")
        expected_hash = digest(json_bytes({"operations": _skill_completion_hash(db, parent), "identities": identities}))
    except (TypeError, ValueError) as exc:
        raise RigsmithError("Project removal skill completion receipt changed") from exc
    if record[:2] != (parent["review"]["revision"], expected_hash):
        raise RigsmithError("Project removal skill completion receipt changed")
    project_id = parent["review"]["project_id"]
    project_key = os.path.normcase(os.path.normpath(parent["review"]["project"]))
    intents = db.execute("SELECT id, project_id, project_path FROM native_skill_intents WHERE scope='project'").fetchall()
    if any(ident == project_id or (path and os.path.normcase(os.path.normpath(path)) == project_key)
           for _, ident, path in intents):
        raise RigsmithError("Project skill registration appeared after completion")
    for plan in parent["review"]["native"]["registrations"]:
        if db.execute("SELECT 1 FROM native_skill_consumers WHERE intent_id=?", (plan["intent_id"],)).fetchone():
            raise RigsmithError("Project skill consumer appeared after completion")
    return identities


def _resume_project_removal_skill_operation(manager, operation_id: str) -> None:
    """Resume one authorized copy removal without inferring missing evidence."""
    from .native_skills import (_check_exclusive_consumer, _check_journaled_intent, _commit_removed_copy,
                                _detach_prepared_copy, _finish_interrupted_directories, _finish_interrupted_files,
                                _lock_journaled_mutation, _remove_prepared_copy, _set_prepared_after,
                                _validate_pending_copy_operation, _validate_recovery_backups, _verify_prepared_inputs)

    with manager.connect() as db:
        row = db.execute("SELECT id, destination_key, action, before_state, after_state, backup, state "
                         "FROM native_skill_operations WHERE id=?", (operation_id,)).fetchone()
        if row is None or row[6] not in {"prepared", "completed"}:
            raise RigsmithError("Project removal skill operation is unavailable")
        if row[6] == "completed":
            return
        root, leaf, _, owned, desired, context = _validate_pending_copy_operation(manager, db, row[:5])
        _check_journaled_intent(db, context, operation_id)
        after = json.loads(row[4])
        phase = after.get("phase")
        if phase is not None:
            if row[2] != "REMOVE" or phase not in {"removing-files", "removing-directories"}:
                raise RigsmithError("Project removal skill operation requires inspection")
            _check_exclusive_consumer(db, row[1], context)
            _validate_recovery_backups(manager, db, root, leaf, owned, row[5], "removal")
    if phase is None:
        if row[2] == "REMOVE":
            _remove_prepared_copy(manager, operation_id)
        elif row[2] == "DETACH":
            _detach_prepared_copy(manager, operation_id)
        else:
            raise RigsmithError("Unsupported project removal skill operation")
        return
    from .native_skills import _guard_removal_backups

    with _guard_removal_backups(manager, operation_id, owned, row[4]):
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        if phase == "removing-files":
            with manager.connect() as db:
                _lock_journaled_mutation(db, operation_id, row[1], context, row[4])
                if not _finish_interrupted_files(root, leaf, owned, after):
                    raise RigsmithError("Interrupted skill files changed; inspect project removal")
            after["phase"] = "removing-directories"
            after_json = _set_prepared_after(manager, operation_id, row[4], after)
        else:
            after_json = row[4]
        with manager.connect() as db:
            _lock_journaled_mutation(db, operation_id, row[1], context, after_json)
            if not _finish_interrupted_directories(root, leaf, owned, after):
                raise RigsmithError("Interrupted skill directories changed; inspect project removal")
        _verify_prepared_inputs(manager, root, leaf, desired, context)
        _commit_removed_copy(manager, row[1], operation_id, owned, context, after_json)


@contextmanager
def _guard_completed_skill_results(manager, parent: dict):
    """Hold removed names, retained trees and backups while checking skill receipts."""
    from .native_paths import guard_existing_directory, guard_owned_file, reserve_absent_file
    from .native_skills import _guard_owned_copy, _safe_parts, _validate_recovery_backups, _verify_held_tree

    with manager.connect() as db:
        batches = _validated_skill_batches(db, parent)
        _skill_completion_hash(db, parent)
        expected_identities = (_verify_skill_completion_receipt(db, parent)
                               if parent["state"] in {"skills_completed", "files_started", "files_executing"} else None)
        plans = {plan["intent_id"]: plan for plan in parent["review"]["native"]["registrations"]}
        items = []
        for intent_id, ids in batches.items():
            plan = plans[intent_id]
            actions = [action for action in plan["preview"]["actions"] if action["status"] in {"REMOVE", "DETACH"}]
            root = Path(plan["preview"]["root"])
            for operation_id, action in zip(ids, actions):
                row = db.execute("SELECT backup, after_state FROM native_skill_operations WHERE id=? AND state='completed'",
                                 (operation_id,)).fetchone()
                if row is None:
                    raise RigsmithError("Project removal skill operation is incomplete")
                backups = None
                if action["status"] == "REMOVE":
                    _validate_recovery_backups(manager, db, root, action["name"], action["owned"], row[0], "removal")
                    backups = json.loads(row[0])
                    for relative, backup_id in backups.items():
                        link = db.execute("SELECT project_id, relative_path, origin FROM native_skill_project_backups "
                                          "WHERE backup_id=?", (backup_id,)).fetchone()
                        if (not link or link[:2] != (parent["review"]["project_id"], f"{action['name']}/{relative}")
                                or manager._backup_integrity_error(str(manager.root / "backups" / backup_id / "content"),
                                                                   action["owned"]["files"][relative], link[2])):
                            raise RigsmithError("Project skill backup metadata requires review")
                items.append((operation_id, intent_id, plan, root, action, row[0], backups, json.loads(row[1])))
    with ExitStack() as stack:
        reservations = []
        held = []
        backups_held = []
        identities = []
        for operation_id, _, _, root, action, _, backups, after in items:
            if action["status"] == "REMOVE":
                root_guard = stack.enter_context(guard_existing_directory(root, prevent_replacement=True))
                reservations.append(stack.enter_context(reserve_absent_file(root / action["name"], allow_sibling_writes=True)))
                entry = {"operation": operation_id, "kind": "REMOVE", "root": list(root_guard["identity"]), "backups": []}
                for relative, backup_id in sorted(backups.items()):
                    _safe_parts(relative)
                    directory = stack.enter_context(guard_existing_directory(manager.root / "backups" / backup_id,
                                                                             prevent_replacement=True))
                    content = stack.enter_context(guard_owned_file(
                        directory, "content", action["owned"]["files"][relative], allow_delete=False,
                        prevent_replacement=True))
                    metadata = directory["path"] / "backup.json"
                    metadata_file = stack.enter_context(guard_owned_file(
                        directory, "backup.json", digest(metadata.read_bytes()), allow_delete=False,
                        prevent_replacement=True))
                    backups_held.extend((content, metadata_file))
                    entry["backups"].append({"relative": relative, "id": backup_id,
                                             "directory": list(directory["identity"]),
                                             "content": list(content["identity"]),
                                             "metadata": list(metadata_file["identity"])})
                captured = {item["id"]: {key: item[key] for key in ("directory", "content", "metadata")}
                            for item in entry["backups"]}
                if captured != after.get("backup_identities", {}):
                    raise RigsmithError("Project skill object identity changed since backup creation")
            else:
                guard = stack.enter_context(_guard_owned_copy(root, action["name"], action["owned"]))
                _verify_held_tree(guard["directories"], guard["files"])
                held.append(guard)
                detached = {"root": list(guard["parent"]["identity"]),
                            "directories": {name: list(item["identity"]) for name, item in guard["directories"].items()},
                            "files": {name: list(item["identity"]) for name, item in guard["files"].items()}}
                if after.get("detached_identity") != detached:
                    raise RigsmithError("Retained skill object identity changed after detach")
                entry = {"operation": operation_id, "kind": "DETACH", "objects": detached}
            identities.append(entry)
        if expected_identities is not None and identities != expected_identities:
            raise RigsmithError("Completed skill object identity changed; inspect recovery")

        def verify(db) -> None:
            if db.execute("SELECT state, review_revision FROM native_project_removal_state WHERE id=?", (parent["id"],)).fetchone() != (
                    parent["state"], parent["review"]["revision"]):
                raise RigsmithError("Project removal state changed during skill verification")
            if _validated_skill_batches(db, parent) != batches:
                raise RigsmithError("Project removal skill batches changed during verification")
            _skill_completion_hash(db, parent)
            if parent["state"] in {"skills_completed", "files_started", "files_executing"} and _verify_skill_completion_receipt(db, parent) != identities:
                raise RigsmithError("Completed skill identity receipt changed")
            for _, intent_id, plan, root, action, backup, _, _ in items:
                key = manager._path_key(root / action["name"])
                consumers = {row[0] for row in db.execute(
                    "SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))}
                destination = db.execute("SELECT * FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
                if action["status"] == "REMOVE":
                    if destination is not None or consumers:
                        raise RigsmithError("Completed native skill removal changed; inspect recovery")
                    _validate_recovery_backups(manager, db, root, action["name"], action["owned"], backup, "removal")
                    for relative, backup_id in json.loads(backup).items():
                        link = db.execute("SELECT project_id, relative_path, origin FROM native_skill_project_backups "
                                          "WHERE backup_id=?", (backup_id,)).fetchone()
                        if (not link or link[:2] != (parent["review"]["project_id"], f"{action['name']}/{relative}")
                                or manager._backup_integrity_error(str(manager.root / "backups" / backup_id / "content"),
                                                                   action["owned"]["files"][relative], link[2])):
                            raise RigsmithError("Project skill backup metadata requires review")
                else:
                    original = next((tuple(row) for row in plan["ownership_state"]["destinations"] if row[0] == key), None)
                    prior = {row[0] for row in plan["ownership_state"]["consumers"] if row[1] == key}
                    if destination != original or consumers != prior - {intent_id} or not consumers:
                        raise RigsmithError("Native shared skill consumers changed; inspect recovery")
            for reservation in reservations:
                reservation()
            for item in backups_held:
                item["verify"]()
            for guard in held:
                _verify_held_tree(guard["directories"], guard["files"])

        verify.identities = identities
        yield verify


def _check_project_file_receipts(db, manager, parent: dict) -> None:
    project = Path(parent["review"]["project"])
    if manager._live_identity(db, project) != parent["review"]["project_id"]:
        raise RigsmithError("Project identity changed before file removal")
    receipts = parent["review"]["file_receipts"]
    expected = [(item["path"], item["hash"], item["backup_id"])
                for item in receipts]
    if db.execute("SELECT path, hash, backup FROM receipts WHERE scope=? ORDER BY path", (str(project),)).fetchall() != expected:
        raise RigsmithError("Project file receipts changed since review")
    for item in receipts:
        original = item["original"]
        if original is None:
            continue
        row = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (original["id"],)).fetchone()
        link = db.execute("SELECT project_id, relative_path, origin FROM project_backup_links WHERE backup_id=?",
                          (original["id"],)).fetchone()
        if row != (original["original"], original["stored"], original["hash"]) or (list(link) if link else None) != original["link"]:
            raise RigsmithError("Project original backup record changed since review")
        origin = link[2] if link else row[0]
        metadata = Path(original["stored"]).parent / "backup.json"
        if (manager._backup_integrity_error(row[1], row[2], origin)
                or digest(metadata.read_bytes()) != original["metadata_hash"]):
            raise RigsmithError("Project original backup changed since review")


def _verify_file_handoff(db, manager, parent: dict) -> dict:
    """Validate the immutable preparation and the complete ordered file batch."""
    schemas = {
        "native_project_removal_file_preparations": [("parent_id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0),
                                                     ("actions_json", "TEXT", 1, 0)],
        "native_project_removal_file_handoffs": [("parent_id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0),
                                                 ("project_identity", "TEXT", 1, 0), ("batch_hash", "TEXT", 1, 0)],
        "native_project_removal_file_operations": [("id", "TEXT", 0, 1), ("parent_id", "TEXT", 1, 0),
                                                   ("position", "INTEGER", 1, 0), ("action_json", "TEXT", 1, 0),
                                                   ("state", "TEXT", 1, 0)],
    }
    for table, expected in schemas.items():
        columns = [(row[1], row[2].upper(), row[3], row[5]) for row in db.execute(f"PRAGMA table_info({table})")]
        if columns != expected:
            raise RigsmithError("Project file hand-off schema is invalid")
    preparation = db.execute("SELECT review_revision, actions_json FROM native_project_removal_file_preparations "
                             "WHERE parent_id=?", (parent["id"],)).fetchone()
    handoff = db.execute("SELECT review_revision, project_identity, batch_hash FROM native_project_removal_file_handoffs "
                         "WHERE parent_id=?", (parent["id"],)).fetchone()
    operations = db.execute("SELECT id, position, action_json, state FROM native_project_removal_file_operations "
                            "WHERE parent_id=? ORDER BY position", (parent["id"],)).fetchall()
    try:
        if not preparation or not handoff or preparation[0] != parent["review"]["revision"] or handoff[0] != preparation[0]:
            raise ValueError("missing hand-off")
        actions = json.loads(preparation[1])
        identity = json.loads(handoff[1])
        if (not isinstance(actions, list) or len(actions) != len(parent["review"]["actions"])
                or preparation[1] != json.dumps(actions, sort_keys=True)
                or not isinstance(identity, list) or len(identity) != 4
                or any(not isinstance(item, str) or not item.isdigit() or item == "0" for item in identity)
                or handoff[1] != json.dumps(identity) or len(operations) != len(actions)):
            raise ValueError("invalid preparation")
        ids = set()
        for index, (action, reviewed, receipt, operation) in enumerate(zip(
                actions, parent["review"]["actions"], parent["review"]["file_receipts"], operations)):
            if (not isinstance(action, dict) or set(action) != {"path", "status", "before", "after", "preserve", "identity", "original_identity"}
                    or any(action[key] != reviewed[key] for key in ("path", "status", "before"))
                    or type(action["preserve"]) is not bool
                    or action["preserve"] != (reviewed["path"] in parent["review"]["preserve"])):
                raise ValueError("invalid file action")
            original = receipt["original"]
            after = reviewed["before"] if action["preserve"] else original["hash"] if original else None
            if action["after"] != after:
                raise ValueError("invalid restoration")
            def valid_identity(value):
                return isinstance(value, list) and len(value) == 3 and all(type(part) is int and part >= 0 for part in value)
            if ((reviewed["before"] is None and action["identity"] is not None)
                    or (reviewed["before"] is not None and not valid_identity(action["identity"]))):
                raise ValueError("invalid file identity")
            original_identity = action["original_identity"]
            if ((original is None and original_identity is not None)
                    or (original is not None and (not isinstance(original_identity, dict)
                        or set(original_identity) != {"directory", "content", "backup.json"}
                        or not all(valid_identity(value) for value in original_identity.values())))):
                raise ValueError("invalid backup identity")
            item_id, position, encoded, state = operation
            allowed_states = ({"prepared", "moving", "moved", "staging", "staged", "publishing", "ready"}
                              if parent["state"] == "files_executing" else {"prepared"})
            if parent["state"] == "committed":
                allowed_states = {"ready"}
            if (not isinstance(item_id, str) or not re.fullmatch(r"[0-9a-f]{32}", item_id) or item_id in ids
                    or position != index or encoded != json.dumps(action, sort_keys=True) or state not in allowed_states
                    or (state in {"moving", "moved"} and (action["preserve"] or action["before"] is None))
                    or (state in {"staging", "staged", "publishing"} and (action["preserve"] or action["after"] is None))):
                raise ValueError("invalid file operation")
            ids.add(item_id)
        if parent["state"] in {"files_executing", "committed"}:
            columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
                       db.execute("PRAGMA table_info(native_project_removal_file_moves)")]
            if columns != [("operation_id", "TEXT", 0, 1), ("parent_id", "TEXT", 1, 0), ("tombstone", "TEXT", 1, 0)]:
                raise ValueError("invalid file move schema")
            moves = db.execute("SELECT operation_id, tombstone FROM native_project_removal_file_moves WHERE parent_id=?",
                               (parent["id"],)).fetchall()
            expected_moves = {row[0]: f".rigsmith-rm-{row[0]}" for row, action in zip(operations, actions)
                              if row[3] in {"moving", "moved", "staging", "staged", "publishing", "ready"}
                              and not action["preserve"] and action["before"] is not None}
            if dict(moves) != expected_moves or len(moves) != len(expected_moves):
                raise ValueError("file move evidence changed")
            columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
                       db.execute("PRAGMA table_info(native_project_removal_file_restores)")]
            if columns != [("operation_id", "TEXT", 0, 1), ("parent_id", "TEXT", 1, 0),
                           ("stage", "TEXT", 1, 0), ("identity_json", "TEXT", 0, 0)]:
                raise ValueError("invalid file restore schema")
            restores = db.execute("SELECT operation_id, stage, identity_json FROM native_project_removal_file_restores "
                                  "WHERE parent_id=?", (parent["id"],)).fetchall()
            expected_restores = {row[0]: row[3] for row, action in zip(operations, actions)
                                 if row[3] in {"staging", "staged", "publishing", "ready"}
                                 and not action["preserve"] and action["after"] is not None}
            restore_identities = {}
            for item_id, stage, encoded in restores:
                if item_id not in expected_restores or stage != f".rigsmith-restore-{item_id}":
                    raise ValueError("invalid file restore")
                if expected_restores[item_id] == "staging":
                    if encoded is not None:
                        raise ValueError("uncommitted restore identity")
                else:
                    restored = json.loads(encoded)
                    if not valid_identity(restored) or encoded != json.dumps(restored):
                        raise ValueError("invalid restore identity")
                    restore_identities[item_id] = restored
            if len(restores) != len(expected_restores):
                raise ValueError("file restore evidence is incomplete")
        else:
            restore_identities = {}
        expected_hash = digest(json_bytes({"review": preparation[0], "project_identity": identity,
                                          "actions": actions, "operation_ids": [row[0] for row in operations]}))
        if handoff[2] != expected_hash:
            raise ValueError("hand-off hash changed")
        if parent["state"] != "committed":
            registered = db.execute("SELECT id, root_dev, root_ino, config_dev, config_ino, valid "
                                    "FROM project_identities WHERE path=?", (parent["review"]["project"],)).fetchone()
            if registered != (parent["review"]["project_id"], *identity, 1):
                raise ValueError("project identity changed")
            from .native_lifecycle import _discovery_choices, _pointer_hash
            from .native_role_lifecycle import _check_completed_transition_role_records, _check_schema

            role_entry = parent["review"]["native"]["role_transition"]["role_entries"][0]
            if (_discovery_choices(db).get(parent["review"]["project_id"]) != role_entry["choice"]
                    or _pointer_hash(manager) != parent["review"]["native"]["role_transition"]["before_hash"]):
                raise ValueError("role selection or release changed")
            if not _check_schema(db):
                raise ValueError("role ownership is unavailable")
            for owner, path in db.execute("SELECT project_id, project_path FROM native_role_receipts"):
                if (owner == parent["review"]["project_id"]
                        or manager._path_key(path) == manager._path_key(parent["review"]["project"])):
                    raise ValueError("project role ownership reappeared")
            _check_completed_transition_role_records(db, parent["child_id"], parent["review"]["native"]["role_removal"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RigsmithError("Project file hand-off changed; inspect recovery") from exc
    return {"actions": actions, "project_identity": identity, "operation_ids": [row[0] for row in operations],
            "operation_states": [row[3] for row in operations], "restore_identities": restore_identities}


def _prepare_project_removal_files(manager, operation_id: str, *, _begin: bool = False) -> dict:
    """Journal reviewed project-file inputs without mutating project files."""
    from .native_paths import guard_existing_directory, guard_owned_file, reserve_absent_file
    from .native_role_lifecycle import guard_completed_transition_roles

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id:
            raise RigsmithError("Project removal operation is unavailable")
        if _begin and parent["state"] == "files_started":
            with manager.connect() as db:
                handoff = _verify_file_handoff(db, manager, parent)
            return {"id": operation_id, "state": "files_started", "complete": False, **handoff}
        if parent["state"] != "skills_completed":
            raise RigsmithError("Complete reviewed native cleanup before preparing project files")
        review = parent["review"]
        project = Path(review["project"])
        if json_bytes(manager.plan_project(project, None)) != json_bytes(review["actions"]):
            raise RigsmithError("Project files changed since removal review")
        with _guard_parent(manager, parent) as verify_parent:
            with guard_completed_transition_roles(manager, parent["child_id"], review["native"]["role_removal"]) as verify_roles:
                with _guard_completed_skill_results(manager, parent) as verify_skills:
                    with ExitStack() as guards:
                        prepared = []
                        checks = []
                        for action, receipt in zip(review["actions"], review["file_receipts"]):
                            relative = manager._relative_managed_path(action["path"])
                            path = project / ".rigsmith" / relative
                            check_path(project, path)
                            if action["before"] is None:
                                checks.append(guards.enter_context(reserve_absent_file(
                                    path, allow_sibling_writes=path.parent.is_dir())))
                                identity = None
                            else:
                                directory = guards.enter_context(guard_existing_directory(path.parent, prevent_replacement=True))
                                held = guards.enter_context(guard_owned_file(directory, path.name, action["before"],
                                                                            allow_delete=False, prevent_replacement=True))
                                checks.append(held["verify"])
                                identity = list(held["identity"])
                            original = receipt["original"]
                            original_identity = None
                            if original is not None:
                                directory = guards.enter_context(guard_existing_directory(Path(original["stored"]).parent,
                                                                                           prevent_replacement=True))
                                original_identity = {"directory": list(directory["identity"])}
                                for name, expected in (("content", original["hash"]), ("backup.json", original["metadata_hash"])):
                                    held = guards.enter_context(guard_owned_file(directory, name, expected, allow_delete=False,
                                                                                prevent_replacement=True))
                                    checks.append(held["verify"])
                                    original_identity[name] = list(held["identity"])
                            preserve = action["path"] in review["preserve"]
                            prepared.append({"path": action["path"], "status": action["status"], "before": action["before"],
                                             "after": action["before"] if preserve else original["hash"] if original else None,
                                             "preserve": preserve, "identity": identity, "original_identity": original_identity})
                        with manager.connect() as db:
                            db.execute("BEGIN IMMEDIATE")
                            _check_project_file_receipts(db, manager, parent)
                            verify_roles(db)
                            verify_skills(db)
                            verify_parent()
                            for check in checks:
                                check()
                            db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_preparations "
                                       "(parent_id TEXT PRIMARY KEY, review_revision TEXT NOT NULL, actions_json TEXT NOT NULL)")
                            columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
                                       db.execute("PRAGMA table_info(native_project_removal_file_preparations)")]
                            if columns != [("parent_id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0),
                                           ("actions_json", "TEXT", 1, 0)]:
                                raise RigsmithError("Project file preparation schema is invalid")
                            existing = db.execute("SELECT review_revision, actions_json FROM native_project_removal_file_preparations "
                                                  "WHERE parent_id=?", (operation_id,)).fetchone()
                            if existing:
                                if existing != (review["revision"], json.dumps(prepared, sort_keys=True)):
                                    raise RigsmithError("Prepared project file identities changed; inspect recovery")
                            else:
                                db.execute("INSERT INTO native_project_removal_file_preparations VALUES (?, ?, ?)",
                                           (operation_id, review["revision"], json.dumps(prepared, sort_keys=True)))
                            if _begin:
                                db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_handoffs "
                                           "(parent_id TEXT PRIMARY KEY, review_revision TEXT NOT NULL, "
                                           "project_identity TEXT NOT NULL, batch_hash TEXT NOT NULL)")
                                db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_operations "
                                           "(id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, position INTEGER NOT NULL, "
                                           "action_json TEXT NOT NULL, state TEXT NOT NULL, UNIQUE(parent_id, position))")
                                if (db.execute("SELECT 1 FROM native_project_removal_file_handoffs WHERE parent_id=?", (operation_id,)).fetchone()
                                        or db.execute("SELECT 1 FROM native_project_removal_file_operations WHERE parent_id=?", (operation_id,)).fetchone()):
                                    raise RigsmithError("Project file hand-off already exists; inspect recovery")
                                identity = list(manager._directory_identity(project))
                                ids = [uuid.uuid4().hex for _ in prepared]
                                for position, (item_id, action) in enumerate(zip(ids, prepared)):
                                    db.execute("INSERT INTO native_project_removal_file_operations VALUES (?, ?, ?, ?, 'prepared')",
                                               (item_id, operation_id, position, json.dumps(action, sort_keys=True)))
                                batch_hash = digest(json_bytes({"review": review["revision"], "project_identity": identity,
                                                               "actions": prepared, "operation_ids": ids}))
                                db.execute("INSERT INTO native_project_removal_file_handoffs VALUES (?, ?, ?, ?)",
                                           (operation_id, review["revision"], json.dumps(identity), batch_hash))
                                changed = db.execute("UPDATE native_project_removal_state SET state='files_started' "
                                                     "WHERE id=? AND review_revision=? AND state='skills_completed'",
                                                     (operation_id, review["revision"]))
                                if changed.rowcount != 1:
                                    raise RigsmithError("Project removal state changed during file hand-off")
                                _verify_file_handoff(db, manager, {**parent, "state": "files_started"})
                            verify_parent()
                            for check in checks:
                                check()
        if _begin:
            with manager.connect() as db:
                handoff = _verify_file_handoff(db, manager, {**parent, "state": "files_started"})
            return {"id": operation_id, "state": "files_started", "complete": False, **handoff}
        return {"id": operation_id, "state": "files_prepared", "complete": False, "actions": prepared}


def _check_file_backup_schema(db) -> None:
    columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
               db.execute("PRAGMA table_info(native_project_removal_file_backups)")]
    if columns != [("operation_id", "TEXT", 0, 1), ("parent_id", "TEXT", 1, 0),
                   ("backup_id", "TEXT", 1, 0), ("created", "TEXT", 1, 0),
                   ("record_json", "TEXT", 0, 0), ("state", "TEXT", 1, 0)]:
        raise RigsmithError("Project file backup journal schema is invalid")


def _validate_file_backup_rows(db, parent: dict, handoff: dict, *, require_complete: bool = False) -> None:
    _check_file_backup_schema(db)
    eligible = {item_id for item_id, action in zip(handoff["operation_ids"], handoff["actions"])
                if not action["preserve"] and action["before"] is not None}
    rows = db.execute("SELECT operation_id, parent_id, backup_id, created, record_json, state "
                      "FROM native_project_removal_file_backups WHERE parent_id=?", (parent["id"],)).fetchall()
    seen = set()
    for item_id, owner, backup_id, created, encoded, state in rows:
        if (item_id not in eligible or owner != parent["id"] or not isinstance(backup_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", backup_id) or backup_id in seen
                or not isinstance(created, str) or not created or state not in {"allocated", "completed"}
                or (state == "allocated" and encoded is not None)):
            raise RigsmithError("Project file backup journal changed; inspect recovery")
        seen.add(backup_id)
        if state == "completed":
            try:
                record = json.loads(encoded)
                if (not isinstance(record, dict) or set(record) != {"directory", "content", "metadata"}
                        or encoded != json.dumps(record, sort_keys=True)
                        or any(not isinstance(value, list) or len(value) != 3
                               or any(type(part) is not int or part < 0 for part in value)
                               for value in record.values())):
                    raise ValueError("invalid backup identity")
            except (TypeError, ValueError) as exc:
                raise RigsmithError("Project file backup journal is invalid") from exc
        elif require_complete:
            raise RigsmithError("Project file backup requires recovery")
    if require_complete and {row[0] for row in rows} != eligible:
        raise RigsmithError("Project file backups are incomplete")
    if seen:
        all_rows = db.execute("SELECT backup_id FROM native_project_removal_file_backups").fetchall()
        if any(sum(row[0] == backup_id for row in all_rows) != 1 for backup_id in seen):
            raise RigsmithError("Project file backup identity is shared")


@contextmanager
def _guard_prepared_project_file_backups(manager, parent: dict, handoff: dict, *, hold_sources: bool = True):
    """Hold recorded backup objects and their reviewed source files."""
    from .native_paths import guard_existing_directory, guard_owned_file

    project = Path(parent["review"]["project"])
    with manager.connect() as db:
        _validate_file_backup_rows(db, parent, handoff, require_complete=True)
        rows = {row[0]: row[1:] for row in db.execute(
            "SELECT operation_id, backup_id, created, record_json FROM native_project_removal_file_backups WHERE parent_id=?",
            (parent["id"],))}
    with ExitStack() as stack:
        items = []
        for item_id, action in zip(handoff["operation_ids"], handoff["actions"]):
            if action["preserve"] or action["before"] is None:
                continue
            backup_id, created, encoded = rows[item_id]
            record = json.loads(encoded)
            path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
            source = None
            if hold_sources:
                source_dir = stack.enter_context(guard_existing_directory(path.parent, prevent_replacement=True))
                source = stack.enter_context(guard_owned_file(source_dir, path.name, action["before"], allow_delete=False,
                                                              prevent_replacement=True))
                if list(source["identity"]) != action["identity"]:
                    raise RigsmithError("Project file identity changed before backup finalization")
            backup_path = manager.root / "backups" / backup_id
            directory = stack.enter_context(guard_existing_directory(backup_path, prevent_replacement=True))
            metadata = json_bytes({"original": str(path), "hash": action["before"], "created": created})
            content = stack.enter_context(guard_owned_file(directory, "content", action["before"], allow_delete=False,
                                                           prevent_replacement=True))
            info = stack.enter_context(guard_owned_file(directory, "backup.json", digest(metadata), allow_delete=False,
                                                        prevent_replacement=True))
            if record != {"directory": list(directory["identity"]), "content": list(content["identity"]),
                          "metadata": list(info["identity"])}:
                raise RigsmithError("Project file backup identity changed; inspect recovery")
            items.append((item_id, action, backup_id, created, encoded, path, backup_path, source, content, info))

        def verify(db) -> None:
            _validate_file_backup_rows(db, parent, handoff, require_complete=True)
            for item_id, action, backup_id, created, encoded, path, backup_path, source, content, info in items:
                row = db.execute("SELECT backup_id, created, record_json, state FROM native_project_removal_file_backups "
                                 "WHERE operation_id=? AND parent_id=?", (item_id, parent["id"])).fetchone()
                backup = db.execute("SELECT original, stored, hash, created FROM backups WHERE id=?", (backup_id,)).fetchone()
                link = db.execute("SELECT project_id, relative_path, origin FROM project_backup_links WHERE backup_id=?", (backup_id,)).fetchone()
                if (row != (backup_id, created, encoded, "completed")
                        or backup != (str(path), str(backup_path / "content"), action["before"], created)
                        or link != (parent["review"]["project_id"], action["path"], str(path))):
                    raise RigsmithError("Project file backup record changed; inspect recovery")
                if source is not None:
                    source["verify"]()
                content["verify"]()
                info["verify"]()

        yield verify


@contextmanager
def _guard_original_project_backups(manager, parent: dict, handoff: dict):
    """Hold original restoration objects at the identities recorded in the hand-off."""
    from .native_paths import guard_existing_directory, guard_owned_file

    with ExitStack() as stack:
        held = []
        for action, receipt in zip(handoff["actions"], parent["review"]["file_receipts"]):
            original = receipt["original"]
            if original is None:
                continue
            directory = stack.enter_context(guard_existing_directory(Path(original["stored"]).parent,
                                                                       prevent_replacement=True))
            content = stack.enter_context(guard_owned_file(directory, "content", original["hash"], allow_delete=False,
                                                            prevent_replacement=True))
            metadata = stack.enter_context(guard_owned_file(directory, "backup.json", original["metadata_hash"],
                                                             allow_delete=False, prevent_replacement=True))
            identity = {"directory": list(directory["identity"]), "content": list(content["identity"]),
                        "backup.json": list(metadata["identity"])}
            if identity != action["original_identity"]:
                raise RigsmithError("Project original backup identity changed; inspect recovery")
            held.extend((content, metadata))

        def verify(db) -> None:
            _check_project_file_receipts(db, manager, parent)
            for item in held:
                item["verify"]()

        yield verify


def _prepare_project_removal_file_backups(manager, operation_id: str) -> dict:
    """Back up reviewed current files without changing project contents."""
    from .native_paths import (create_directory_exclusive, create_file_guarded, guard_existing_directory,
                               guard_or_create_directory, guard_owned_file)
    from .native_role_lifecycle import guard_completed_transition_roles

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id or parent["state"] != "files_started":
            raise RigsmithError("Start the reviewed project-file hand-off before backing up files")
        project = Path(parent["review"]["project"])
        with manager.connect() as db:
            handoff = _verify_file_handoff(db, manager, parent)
        with _guard_parent(manager, parent) as verify_parent:
            with guard_completed_transition_roles(manager, parent["child_id"], parent["review"]["native"]["role_removal"]) as verify_roles:
                with (_guard_completed_skill_results(manager, parent) as verify_skills,
                      _guard_original_project_backups(manager, parent, handoff) as verify_originals):
                    prepared = []
                    for item_id, action in zip(handoff["operation_ids"], handoff["actions"]):
                        if action["preserve"] or action["before"] is None:
                            continue
                        path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
                        with guard_existing_directory(path.parent, prevent_replacement=True) as source_dir:
                            with guard_owned_file(source_dir, path.name, action["before"], allow_delete=False,
                                                  prevent_replacement=True) as source:
                                if list(source["identity"]) != action["identity"]:
                                    raise RigsmithError("Project file identity changed before backup")
                                data = path.read_bytes()
                                source["verify"]()
                                if digest(data) != action["before"]:
                                    raise RigsmithError("Project file changed before backup")
                                with manager.connect() as db:
                                    db.execute("BEGIN IMMEDIATE")
                                    _verify_file_handoff(db, manager, parent)
                                    _check_project_file_receipts(db, manager, parent)
                                    verify_roles(db)
                                    verify_skills(db)
                                    verify_originals(db)
                                    verify_parent()
                                    source["verify"]()
                                    db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_backups "
                                               "(operation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, backup_id TEXT NOT NULL, "
                                               "created TEXT NOT NULL, record_json TEXT, state TEXT NOT NULL)")
                                    _check_file_backup_schema(db)
                                    _validate_file_backup_rows(db, parent, handoff)
                                    row = db.execute("SELECT parent_id, backup_id, created, record_json, state "
                                                     "FROM native_project_removal_file_backups WHERE operation_id=?", (item_id,)).fetchone()
                                    if row is None:
                                        backup_id = uuid.uuid4().hex
                                        created = datetime.now(timezone.utc).isoformat()
                                        db.execute("INSERT INTO native_project_removal_file_backups VALUES (?, ?, ?, ?, NULL, 'allocated')",
                                                   (item_id, operation_id, backup_id, created))
                                        row = (operation_id, backup_id, created, None, "allocated")
                                    if (row[0] != operation_id or not isinstance(row[1], str)
                                            or not re.fullmatch(r"[0-9a-f]{32}", row[1])
                                            or not isinstance(row[2], str) or not row[2]
                                            or row[4] not in {"allocated", "completed"}
                                            or (row[4] == "allocated" and row[3] is not None)):
                                        raise RigsmithError("Project file backup journal changed; inspect recovery")
                                backup_id, created = row[1], row[2]
                                metadata = json_bytes({"original": str(path), "hash": action["before"], "created": created})
                                with guard_or_create_directory(manager.root / "backups") as backups_root:
                                    backup_path = manager.root / "backups" / backup_id
                                    if row[4] == "allocated":
                                        if backup_path.exists():
                                            raise RigsmithError("Incomplete project file backup requires inspection")
                                        with create_directory_exclusive(backups_root, backup_id) as directory:
                                            with create_file_guarded(directory, "content", data) as content:
                                                with create_file_guarded(directory, "backup.json", metadata) as info:
                                                    record = {"directory": list(directory["identity"]),
                                                              "content": list(content["identity"]), "metadata": list(info["identity"])}
                                                    with manager.connect() as db:
                                                        db.execute("BEGIN IMMEDIATE")
                                                        _verify_file_handoff(db, manager, parent)
                                                        _check_project_file_receipts(db, manager, parent)
                                                        verify_roles(db)
                                                        verify_skills(db)
                                                        verify_originals(db)
                                                        verify_parent()
                                                        source["verify"]()
                                                        content["verify"]()
                                                        info["verify"]()
                                                        db.execute("INSERT INTO backups VALUES (?, ?, ?, ?, ?)",
                                                                   (backup_id, str(path), str(backup_path / "content"), action["before"], created))
                                                        manager._link_project_backup(db, backup_id, parent["review"]["project_id"], project, action["path"])
                                                        changed = db.execute("UPDATE native_project_removal_file_backups SET record_json=?, state='completed' "
                                                                             "WHERE operation_id=? AND parent_id=? AND backup_id=? "
                                                                             "AND state='allocated' AND record_json IS NULL",
                                                                             (json.dumps(record, sort_keys=True), item_id, operation_id, backup_id))
                                                        if changed.rowcount != 1:
                                                            raise RigsmithError("Project file backup changed during completion")
                                        row = (operation_id, backup_id, created, json.dumps(record, sort_keys=True), "completed")
                                try:
                                    record = json.loads(row[3])
                                    if not isinstance(record, dict) or set(record) != {"directory", "content", "metadata"}:
                                        raise ValueError("invalid identities")
                                    with guard_existing_directory(backup_path, prevent_replacement=True) as directory:
                                        with guard_owned_file(directory, "content", action["before"], allow_delete=False,
                                                              prevent_replacement=True) as content:
                                            with guard_owned_file(directory, "backup.json", digest(metadata), allow_delete=False,
                                                                  prevent_replacement=True) as info:
                                                if record != {"directory": list(directory["identity"]),
                                                              "content": list(content["identity"]), "metadata": list(info["identity"])}:
                                                    raise RigsmithError("Project file backup identity changed; inspect recovery")
                                                with manager.connect() as db:
                                                    backup = db.execute("SELECT original, stored, hash, created FROM backups WHERE id=?", (backup_id,)).fetchone()
                                                    link = db.execute("SELECT project_id, relative_path, origin FROM project_backup_links WHERE backup_id=?", (backup_id,)).fetchone()
                                                    if (backup != (str(path), str(backup_path / "content"), action["before"], created)
                                                            or link != (parent["review"]["project_id"], action["path"], str(path))):
                                                        raise RigsmithError("Project file backup record changed; inspect recovery")
                                                    verify_parent()
                                                    source["verify"]()
                                                    content["verify"]()
                                                    info["verify"]()
                                except (TypeError, ValueError, KeyError) as exc:
                                    raise RigsmithError("Project file backup journal is invalid") from exc
                                prepared.append({"operation_id": item_id, "backup_id": backup_id, "path": action["path"]})
                    with manager.connect() as db:
                        # The table is needed even if all actions are preserved or missing.
                        db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_backups "
                                   "(operation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, backup_id TEXT NOT NULL, "
                                   "created TEXT NOT NULL, record_json TEXT, state TEXT NOT NULL)")
                    with _guard_prepared_project_file_backups(manager, parent, handoff) as verify_backups:
                        with manager.connect() as db:
                            db.execute("BEGIN IMMEDIATE")
                            _verify_file_handoff(db, manager, parent)
                            _check_project_file_receipts(db, manager, parent)
                            verify_roles(db)
                            verify_skills(db)
                            verify_originals(db)
                            verify_backups(db)
                            verify_parent()
        return {"id": operation_id, "state": "file_backups_prepared", "complete": False, "backups": prepared}


def _file_backup_evidence(db, manager, parent: dict, handoff: dict) -> str:
    _validate_file_backup_rows(db, parent, handoff, require_complete=True)
    project = Path(parent["review"]["project"])
    rows = []
    for item_id, action in zip(handoff["operation_ids"], handoff["actions"]):
        if action["preserve"] or action["before"] is None:
            continue
        request = db.execute("SELECT backup_id, created, record_json, state FROM native_project_removal_file_backups "
                             "WHERE operation_id=? AND parent_id=?", (item_id, parent["id"])).fetchone()
        if request is None or request[3] != "completed":
            raise RigsmithError("Project file backup evidence is incomplete")
        backup_id, created = request[:2]
        path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
        stored = manager.root / "backups" / backup_id / "content"
        backup = db.execute("SELECT original, stored, hash, created FROM backups WHERE id=?", (backup_id,)).fetchone()
        link = db.execute("SELECT project_id, relative_path, origin FROM project_backup_links WHERE backup_id=?", (backup_id,)).fetchone()
        if (backup != (str(path), str(stored), action["before"], created)
                or link != (parent["review"]["project_id"], action["path"], str(path))):
            raise RigsmithError("Project file backup evidence changed")
        rows.append({"operation_id": item_id, "request": request, "backup": backup, "link": link})
    return digest(json_bytes({"parent": parent["id"], "revision": parent["review"]["revision"], "backups": rows}))


def _verify_file_execution(db, manager, parent: dict) -> None:
    columns = [(row[1], row[2].upper(), row[3], row[5]) for row in
               db.execute("PRAGMA table_info(native_project_removal_file_execution)")]
    if columns != [("parent_id", "TEXT", 0, 1), ("review_revision", "TEXT", 1, 0), ("backups_hash", "TEXT", 1, 0)]:
        raise RigsmithError("Project file execution receipt is unavailable")
    record = db.execute("SELECT review_revision, backups_hash FROM native_project_removal_file_execution WHERE parent_id=?",
                        (parent["id"],)).fetchone()
    handoff = _verify_file_handoff(db, manager, parent)
    if record != (parent["review"]["revision"], _file_backup_evidence(db, manager, parent, handoff)):
        raise RigsmithError("Project file execution receipt changed; inspect recovery")


def _seal_project_removal_file_execution(manager, operation_id: str) -> dict:
    """Bind complete backups and a guarded role hand-off before any file move."""
    from .native_role_lifecycle import guard_completed_transition_roles

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id:
            raise RigsmithError("Project removal operation is unavailable")
        if parent["state"] == "files_executing":
            return {"id": operation_id, "state": "files_executing", "complete": False}
        if parent["state"] != "files_started":
            raise RigsmithError("Start the project-file hand-off before execution")
        _prepare_project_removal_file_backups(manager, operation_id)
        with manager.connect() as db:
            handoff = _verify_file_handoff(db, manager, parent)
        with _guard_parent(manager, parent) as verify_parent:
            with guard_completed_transition_roles(manager, parent["child_id"], parent["review"]["native"]["role_removal"]) as verify_roles:
                with (_guard_completed_skill_results(manager, parent) as verify_skills,
                      _guard_original_project_backups(manager, parent, handoff) as verify_originals,
                      _guard_prepared_project_file_backups(manager, parent, handoff) as verify_backups):
                    with manager.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        _verify_file_handoff(db, manager, parent)
                        _check_project_file_receipts(db, manager, parent)
                        verify_roles(db)
                        verify_skills(db)
                        verify_originals(db)
                        verify_backups(db)
                        verify_parent()
                        evidence_hash = _file_backup_evidence(db, manager, parent, handoff)
                        db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_execution "
                                   "(parent_id TEXT PRIMARY KEY, review_revision TEXT NOT NULL, backups_hash TEXT NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_moves "
                                   "(operation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, tombstone TEXT NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_file_restores "
                                   "(operation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL, stage TEXT NOT NULL, identity_json TEXT)")
                        db.execute("INSERT INTO native_project_removal_file_execution VALUES (?, ?, ?)",
                                   (operation_id, parent["review"]["revision"], evidence_hash))
                        changed = db.execute("UPDATE native_project_removal_state SET state='files_executing' "
                                             "WHERE id=? AND review_revision=? AND state='files_started'",
                                             (operation_id, parent["review"]["revision"]))
                        if changed.rowcount != 1:
                            raise RigsmithError("Project removal changed before file execution")
                        _verify_file_execution(db, manager, {**parent, "state": "files_executing"})
                        verify_parent()
    return {"id": operation_id, "state": "files_executing", "complete": False}


@contextmanager
def _guard_unmoved_project_files(manager, parent: dict, handoff: dict, excluded_id: str | None):
    """Hold the other reviewed paths and verified moved objects during a move."""
    from .native_paths import guard_existing_directory, guard_owned_file, reserve_absent_file

    project = Path(parent["review"]["project"])
    states = {item_id: state for item_id, state in zip(handoff["operation_ids"], handoff["operation_states"])
              if item_id != excluded_id}
    with ExitStack() as stack:
        checks = []
        for item_id, state, action in zip(handoff["operation_ids"], handoff["operation_states"], handoff["actions"]):
            if item_id == excluded_id:
                continue
            if state in {"moving", "staging", "staged", "publishing"}:
                raise RigsmithError("Recover the other interrupted project file operation first")
            path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
            check_path(project, path)
            if state in {"moved", "ready"} and not action["preserve"] and action["before"] is not None:
                tombstone = f".rigsmith-rm-{item_id}"
                directory = stack.enter_context(guard_existing_directory(path.parent, prevent_replacement=True))
                item = stack.enter_context(guard_owned_file(directory, tombstone, action["before"], allow_delete=False,
                                                            prevent_replacement=True))
                if list(item["identity"]) != action["identity"]:
                    raise RigsmithError("Another moved project file identity changed; inspect recovery")
                checks.append(item["verify"])
            if state == "moved" or (state == "ready" and action["after"] is None):
                checks.append(stack.enter_context(reserve_absent_file(path, allow_sibling_writes=True)))
            elif state == "ready":
                directory = stack.enter_context(guard_existing_directory(path.parent, prevent_replacement=True))
                item = stack.enter_context(guard_owned_file(directory, path.name, action["after"], allow_delete=False,
                                                            prevent_replacement=True))
                expected = action["identity"] if action["preserve"] else handoff["restore_identities"].get(item_id)
                if list(item["identity"]) != expected:
                    raise RigsmithError("Another completed project file identity changed; inspect recovery")
                checks.append(item["verify"])
            elif action["before"] is None:
                checks.append(stack.enter_context(reserve_absent_file(path, allow_sibling_writes=path.parent.is_dir())))
            else:
                directory = stack.enter_context(guard_existing_directory(path.parent, prevent_replacement=True))
                item = stack.enter_context(guard_owned_file(directory, path.name, action["before"], allow_delete=False,
                                                            prevent_replacement=True))
                if list(item["identity"]) != action["identity"]:
                    raise RigsmithError("Another reviewed project file identity changed; inspect recovery")
                checks.append(item["verify"])

        def verify(db) -> None:
            current = _verify_file_handoff(db, manager, parent)
            if {item_id: state for item_id, state in zip(current["operation_ids"], current["operation_states"])
                    if item_id != excluded_id} != states:
                raise RigsmithError("Another project file operation changed during removal")
            for check in checks:
                check()

        yield verify


def _move_project_removal_file(manager, operation_id: str, item_id: str) -> dict:
    """Move one reviewed file to a recoverable sibling without replacing anything."""
    from .native_paths import guard_existing_directory, guard_owned_file, rename_guarded_file_no_replace, reserve_absent_file

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id or parent["state"] != "files_executing":
            raise RigsmithError("Seal project-file execution before moving a file")
        with manager.connect() as db:
            handoff = _verify_file_handoff(db, manager, parent)
            _verify_file_execution(db, manager, parent)
        if item_id not in handoff["operation_ids"]:
            raise RigsmithError("Project file operation is unavailable")
        index = handoff["operation_ids"].index(item_id)
        action = handoff["actions"][index]
        if action["preserve"] or action["before"] is None:
            raise RigsmithError("This project file does not authorize a file move")
        project = Path(parent["review"]["project"])
        path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
        tombstone = f".rigsmith-rm-{item_id}"
        tomb_path = path.parent / tombstone
        check_path(project, path)
        check_path(project, tomb_path)

        def present(target: Path) -> bool:
            try:
                target.lstat()
                return True
            except FileNotFoundError:
                return False

        with _hold_removal_authority(manager, parent) as verify_parent:
            with (_guard_completed_skill_results(manager, parent) as verify_skills,
                  _guard_original_project_backups(manager, parent, handoff) as verify_originals,
                  _guard_prepared_project_file_backups(manager, parent, handoff, hold_sources=False) as verify_backups,
                  _guard_unmoved_project_files(manager, parent, handoff, item_id) as verify_others):
                with guard_existing_directory(path.parent, allow_create=True, prevent_replacement=True) as directory:
                    if list(manager._directory_identity(project)) != handoff["project_identity"]:
                        raise RigsmithError("Project directory identity changed before file removal")

                    def verify(db) -> None:
                        _verify_file_execution(db, manager, parent)
                        _check_project_file_receipts(db, manager, parent)
                        verify_skills(db)
                        verify_originals(db)
                        verify_backups(db)
                        verify_others(db)
                        verify_parent()
                        directory["verify"]()
                        if list(manager._directory_identity(project)) != handoff["project_identity"]:
                            raise RigsmithError("Project directory identity changed during file removal")

                    with manager.connect() as db:
                        current = _verify_file_handoff(db, manager, parent)
                        state = current["operation_states"][index]
                    source_exists, tomb_exists = present(path), present(tomb_path)
                    if state == "prepared":
                        if not source_exists or tomb_exists:
                            raise RigsmithError("Reviewed project file or move destination changed; inspect recovery")
                        with guard_owned_file(directory, path.name, action["before"], allow_delete=True) as source:
                            if list(source["identity"]) != action["identity"]:
                                raise RigsmithError("Project file identity changed before move")
                            with reserve_absent_file(tomb_path, allow_sibling_writes=True) as verify_absent:
                                with manager.connect() as db:
                                    db.execute("BEGIN IMMEDIATE")
                                    verify(db)
                                    source["verify"]()
                                    verify_absent()
                                    db.execute("INSERT INTO native_project_removal_file_moves VALUES (?, ?, ?)",
                                               (item_id, operation_id, tombstone))
                                    changed = db.execute("UPDATE native_project_removal_file_operations SET state='moving' "
                                                         "WHERE id=? AND parent_id=? AND state='prepared'",
                                                         (item_id, operation_id))
                                    if changed.rowcount != 1:
                                        raise RigsmithError("Project file operation changed before move")
                                    _verify_file_execution(db, manager, parent)
                            with manager.connect() as db:
                                db.execute("BEGIN IMMEDIATE")
                                verify(db)
                                source["verify"]()
                                rename_guarded_file_no_replace(directory, source, tombstone)
                                changed = db.execute("UPDATE native_project_removal_file_operations SET state='moved' "
                                                     "WHERE id=? AND parent_id=? AND state='moving'", (item_id, operation_id))
                                if changed.rowcount != 1:
                                    raise RigsmithError("Project file operation changed after move")
                                _verify_file_execution(db, manager, parent)
                        return {"id": operation_id, "operation_id": item_id, "state": "moved", "complete": False}
                    if state == "moving" and source_exists and not tomb_exists:
                        with guard_owned_file(directory, path.name, action["before"], allow_delete=True) as source:
                            if list(source["identity"]) != action["identity"]:
                                raise RigsmithError("Project file identity changed before recovery")
                            with manager.connect() as db:
                                db.execute("BEGIN IMMEDIATE")
                                verify(db)
                                source["verify"]()
                                rename_guarded_file_no_replace(directory, source, tombstone)
                                changed = db.execute("UPDATE native_project_removal_file_operations SET state='moved' "
                                                     "WHERE id=? AND parent_id=? AND state='moving'", (item_id, operation_id))
                                if changed.rowcount != 1:
                                    raise RigsmithError("Project file operation changed during recovery")
                                _verify_file_execution(db, manager, parent)
                        return {"id": operation_id, "operation_id": item_id, "state": "moved", "complete": False}
                    if state in {"moving", "moved"} and not source_exists and tomb_exists:
                        with guard_owned_file(directory, tombstone, action["before"], allow_delete=False,
                                              prevent_replacement=True) as saved:
                            if list(saved["identity"]) != action["identity"]:
                                raise RigsmithError("Moved project file identity changed; inspect recovery")
                            with reserve_absent_file(path, allow_sibling_writes=True) as verify_absent:
                                with manager.connect() as db:
                                    db.execute("BEGIN IMMEDIATE")
                                    verify(db)
                                    saved["verify"]()
                                    verify_absent()
                                    if state == "moving":
                                        changed = db.execute("UPDATE native_project_removal_file_operations SET state='moved' "
                                                             "WHERE id=? AND parent_id=? AND state='moving'", (item_id, operation_id))
                                        if changed.rowcount != 1:
                                            raise RigsmithError("Project file operation changed during recovery")
                                        _verify_file_execution(db, manager, parent)
                        return {"id": operation_id, "operation_id": item_id, "state": "moved", "complete": False}
                    raise RigsmithError("Project file move is ambiguous; preserve both paths and inspect recovery")


def _restore_project_removal_file(manager, operation_id: str, item_id: str) -> dict:
    """Restore one original, or verify absence/preservation, while retaining moved data."""
    from .native_paths import (create_file_guarded, guard_existing_directory, guard_owned_file,
                               rename_guarded_file_no_replace, reserve_absent_file)

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id or parent["state"] != "files_executing":
            raise RigsmithError("Seal project-file execution before restoring a file")
        with manager.connect() as db:
            handoff = _verify_file_handoff(db, manager, parent)
            _verify_file_execution(db, manager, parent)
        if item_id not in handoff["operation_ids"]:
            raise RigsmithError("Project file operation is unavailable")
        index = handoff["operation_ids"].index(item_id)
        action = handoff["actions"][index]
        receipt = parent["review"]["file_receipts"][index]
        project = Path(parent["review"]["project"])
        path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
        stage = f".rigsmith-restore-{item_id}"
        tombstone = f".rigsmith-rm-{item_id}"
        stage_path = path.parent / stage
        check_path(project, path)
        check_path(project, stage_path)

        def present(target: Path) -> bool:
            try:
                target.lstat()
                return True
            except FileNotFoundError:
                return False

        with _hold_removal_authority(manager, parent) as verify_parent:
            with (_guard_completed_skill_results(manager, parent) as verify_skills,
                  _guard_original_project_backups(manager, parent, handoff) as verify_originals,
                  _guard_prepared_project_file_backups(manager, parent, handoff, hold_sources=False) as verify_backups,
                  _guard_unmoved_project_files(manager, parent, handoff, item_id) as verify_others):
                with guard_existing_directory(path.parent, allow_create=True, prevent_replacement=True) as directory:
                    if list(manager._directory_identity(project)) != handoff["project_identity"]:
                        raise RigsmithError("Project directory identity changed before file restoration")

                    def verify(db) -> None:
                        _verify_file_execution(db, manager, parent)
                        _check_project_file_receipts(db, manager, parent)
                        verify_skills(db)
                        verify_originals(db)
                        verify_backups(db)
                        verify_others(db)
                        verify_parent()
                        directory["verify"]()
                        if list(manager._directory_identity(project)) != handoff["project_identity"]:
                            raise RigsmithError("Project directory identity changed during file restoration")

                    with manager.connect() as db:
                        current = _verify_file_handoff(db, manager, parent)
                    state = current["operation_states"][index]
                    if state in {"moving"} or (state == "prepared" and not action["preserve"] and action["before"] is not None):
                        raise RigsmithError("Move the reviewed project file before restoration")
                    with ExitStack() as guards:
                        if not action["preserve"] and action["before"] is not None:
                            saved = guards.enter_context(guard_owned_file(directory, tombstone, action["before"],
                                                                          allow_delete=False, prevent_replacement=True))
                            if list(saved["identity"]) != action["identity"]:
                                raise RigsmithError("Moved project file identity changed; inspect recovery")
                        if state == "prepared" and action["preserve"]:
                            if action["before"] is None:
                                check = guards.enter_context(reserve_absent_file(path, allow_sibling_writes=True))
                            else:
                                preserved = guards.enter_context(guard_owned_file(directory, path.name, action["before"],
                                                                                  allow_delete=False, prevent_replacement=True))
                                if list(preserved["identity"]) != action["identity"]:
                                    raise RigsmithError("Preserved project file identity changed")
                                check = preserved["verify"]
                            with manager.connect() as db:
                                db.execute("BEGIN IMMEDIATE")
                                verify(db)
                                check()
                                changed = db.execute("UPDATE native_project_removal_file_operations SET state='ready' "
                                                     "WHERE id=? AND parent_id=? AND state='prepared'", (item_id, operation_id))
                                if changed.rowcount != 1:
                                    raise RigsmithError("Project file preservation changed during verification")
                                _verify_file_execution(db, manager, parent)
                            return {"id": operation_id, "operation_id": item_id, "state": "ready", "complete": False}
                        if state in {"prepared", "moved"}:
                            with reserve_absent_file(path, allow_sibling_writes=True) as verify_absent:
                                with manager.connect() as db:
                                    db.execute("BEGIN IMMEDIATE")
                                    verify(db)
                                    verify_absent()
                                    next_state = "staging" if action["after"] is not None else "ready"
                                    if next_state == "staging":
                                        db.execute("INSERT INTO native_project_removal_file_restores VALUES (?, ?, ?, NULL)",
                                                   (item_id, operation_id, stage))
                                    changed = db.execute("UPDATE native_project_removal_file_operations SET state=? "
                                                         "WHERE id=? AND parent_id=? AND state=?",
                                                         (next_state, item_id, operation_id, state))
                                    if changed.rowcount != 1:
                                        raise RigsmithError("Project file operation changed before restoration")
                                    _verify_file_execution(db, manager, parent)
                            state = next_state
                        if state == "staging":
                            if present(stage_path):
                                raise RigsmithError("Unrecorded project restore stage requires inspection")
                            original = receipt["original"]
                            if original is None:
                                raise RigsmithError("Original project backup is unavailable")
                            data = Path(original["stored"]).read_bytes()
                            if digest(data) != action["after"]:
                                raise RigsmithError("Original project backup changed during restoration")
                            with reserve_absent_file(path, allow_sibling_writes=True) as verify_absent:
                                with create_file_guarded(directory, stage, data) as staged:
                                    with manager.connect() as db:
                                        db.execute("BEGIN IMMEDIATE")
                                        verify(db)
                                        verify_absent()
                                        staged["verify"]()
                                        changed = db.execute("UPDATE native_project_removal_file_restores SET identity_json=? "
                                                             "WHERE operation_id=? AND parent_id=? AND identity_json IS NULL",
                                                             (json.dumps(list(staged["identity"])), item_id, operation_id))
                                        changed_state = db.execute("UPDATE native_project_removal_file_operations SET state='staged' "
                                                                   "WHERE id=? AND parent_id=? AND state='staging'", (item_id, operation_id))
                                        if changed.rowcount != 1 or changed_state.rowcount != 1:
                                            raise RigsmithError("Project restore stage changed during preparation")
                                        _verify_file_execution(db, manager, parent)
                            state = "staged"
                        if state == "staged":
                            with manager.connect() as db:
                                current = _verify_file_handoff(db, manager, parent)
                            identity = current["restore_identities"][item_id]
                            with guard_owned_file(directory, stage, action["after"], allow_delete=True) as staged:
                                if list(staged["identity"]) != identity:
                                    raise RigsmithError("Project restore stage identity changed")
                                with reserve_absent_file(path, allow_sibling_writes=True) as verify_absent:
                                    with manager.connect() as db:
                                        db.execute("BEGIN IMMEDIATE")
                                        verify(db)
                                        staged["verify"]()
                                        verify_absent()
                                        changed = db.execute("UPDATE native_project_removal_file_operations SET state='publishing' "
                                                             "WHERE id=? AND parent_id=? AND state='staged'", (item_id, operation_id))
                                        if changed.rowcount != 1:
                                            raise RigsmithError("Project restore stage changed before publication")
                                        _verify_file_execution(db, manager, parent)
                                with manager.connect() as db:
                                    db.execute("BEGIN IMMEDIATE")
                                    verify(db)
                                    staged["verify"]()
                                    rename_guarded_file_no_replace(directory, staged, path.name)
                                    changed = db.execute("UPDATE native_project_removal_file_operations SET state='ready' "
                                                         "WHERE id=? AND parent_id=? AND state='publishing'", (item_id, operation_id))
                                    if changed.rowcount != 1:
                                        raise RigsmithError("Project restore changed during publication")
                                    _verify_file_execution(db, manager, parent)
                            state = "ready"
                        elif state == "publishing":
                            with manager.connect() as db:
                                current = _verify_file_handoff(db, manager, parent)
                            identity = current["restore_identities"][item_id]
                            stage_exists, target_exists = present(stage_path), present(path)
                            if stage_exists and not target_exists:
                                with guard_owned_file(directory, stage, action["after"], allow_delete=True) as staged:
                                    if list(staged["identity"]) != identity:
                                        raise RigsmithError("Project restore stage identity changed")
                                    with manager.connect() as db:
                                        db.execute("BEGIN IMMEDIATE")
                                        verify(db)
                                        staged["verify"]()
                                        rename_guarded_file_no_replace(directory, staged, path.name)
                                        changed = db.execute("UPDATE native_project_removal_file_operations SET state='ready' "
                                                             "WHERE id=? AND parent_id=? AND state='publishing'", (item_id, operation_id))
                                        if changed.rowcount != 1:
                                            raise RigsmithError("Project restore changed during recovery")
                                        _verify_file_execution(db, manager, parent)
                            elif target_exists and not stage_exists:
                                with guard_owned_file(directory, path.name, action["after"], allow_delete=False,
                                                      prevent_replacement=True) as restored:
                                    if list(restored["identity"]) != identity:
                                        raise RigsmithError("Restored project file identity changed")
                                    with reserve_absent_file(stage_path, allow_sibling_writes=True) as verify_stage_absent:
                                        with manager.connect() as db:
                                            db.execute("BEGIN IMMEDIATE")
                                            verify(db)
                                            restored["verify"]()
                                            verify_stage_absent()
                                            changed = db.execute("UPDATE native_project_removal_file_operations SET state='ready' "
                                                                 "WHERE id=? AND parent_id=? AND state='publishing'", (item_id, operation_id))
                                            if changed.rowcount != 1:
                                                raise RigsmithError("Project restore changed during recovery")
                                            _verify_file_execution(db, manager, parent)
                            else:
                                raise RigsmithError("Project restore is ambiguous; preserve both paths and inspect recovery")
                            state = "ready"
                        if state != "ready":
                            raise RigsmithError("Project file restoration state requires inspection")
                        if action["after"] is None:
                            with reserve_absent_file(path, allow_sibling_writes=True) as verify_absent:
                                with manager.connect() as db:
                                    verify(db)
                                    verify_absent()
                        else:
                            with manager.connect() as db:
                                current = _verify_file_handoff(db, manager, parent)
                            expected = action["identity"] if action["preserve"] else current["restore_identities"][item_id]
                            with guard_owned_file(directory, path.name, action["after"], allow_delete=False,
                                                  prevent_replacement=True) as restored:
                                if list(restored["identity"]) != expected:
                                    raise RigsmithError("Restored project file identity changed")
                                with manager.connect() as db:
                                    verify(db)
                                    restored["verify"]()
        return {"id": operation_id, "operation_id": item_id, "state": "ready", "complete": False}


def _finish_project_removal_skills(manager, parent: dict, verify_parent, verify_roles) -> None:
    """Commit intent removal only after checking every recorded skill result."""
    with _guard_completed_skill_results(manager, parent) as verify_skills, manager.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT state, review_revision FROM native_project_removal_state WHERE id=?", (parent["id"],)).fetchone() != (
                "roles_completed", parent["review"]["revision"]):
            raise RigsmithError("Project removal state changed before skill completion")
        batches = _validated_skill_batches(db, parent)
        operation_hash = _skill_completion_hash(db, parent)
        plans = {plan["intent_id"]: plan for plan in parent["review"]["native"]["registrations"]}
        project_key = manager._path_key(parent["review"]["project"])
        project_intents = {row[0] for row in db.execute(
            "SELECT id, project_id, project_path FROM native_skill_intents WHERE scope='project'")
                           if row[1] == parent["review"]["project_id"] or (row[2] and manager._path_key(row[2]) == project_key)}
        if project_intents != set(batches):
            raise RigsmithError("Project skill registrations changed before completion")
        for intent_id, ids in batches.items():
            plan = plans[intent_id]
            if db.execute("SELECT 1 FROM native_skill_consumers WHERE intent_id=?", (intent_id,)).fetchone():
                raise RigsmithError("Project skill registration still owns destinations")
            original_intent = next((list(row) for row in plan["ownership_state"]["intents"] if row[0] == intent_id), None)
            current = db.execute("SELECT * FROM native_skill_intents WHERE id=?", (intent_id,)).fetchone()
            if original_intent is None:
                raise RigsmithError("Project skill intent evidence is unavailable")
            if ids:
                original_intent[5:] = [json.dumps([], sort_keys=True), plan["requested_strategy"]]
            if current != tuple(original_intent):
                raise RigsmithError("Project skill intent changed before completion")
            policy = db.execute("SELECT selection, remove_stale FROM native_skill_policies WHERE intent_id=?", (intent_id,)).fetchone()
            expected_policy = (json.dumps([], sort_keys=True), 1) if ids else next(
                (tuple(row[1:]) for row in plan["ownership_state"]["policies"] if row[0] == intent_id), None)
            if policy != expected_policy:
                raise RigsmithError("Project skill policy changed before completion")
        verify_roles(db)
        verify_parent()
        verify_skills(db)
        db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_skill_completions "
                   "(parent_id TEXT PRIMARY KEY, review_revision TEXT NOT NULL, operations_hash TEXT NOT NULL, "
                   "identities_json TEXT NOT NULL)")
        for intent_id in batches:
            db.execute("DELETE FROM native_skill_policies WHERE intent_id=?", (intent_id,))
            db.execute("DELETE FROM native_skill_intents WHERE id=?", (intent_id,))
        identity_json = json.dumps(verify_skills.identities, sort_keys=True)
        receipt_hash = digest(json_bytes({"operations": operation_hash, "identities": verify_skills.identities}))
        db.execute("INSERT INTO native_project_removal_skill_completions VALUES (?, ?, ?, ?)",
                   (parent["id"], parent["review"]["revision"], receipt_hash, identity_json))
        updated = db.execute("UPDATE native_project_removal_state SET state='skills_completed' "
                             "WHERE id=? AND review_revision=? AND state='roles_completed'",
                             (parent["id"], parent["review"]["revision"]))
        if updated.rowcount != 1:
            raise RigsmithError("Project removal state changed before skill completion")
        verify_parent()
        for_check = {**parent, "state": "skills_completed"}
        _verify_skill_completion_receipt(db, for_check)


def resume_project_removal_skills(manager, operation_id: str) -> dict:
    """Run the reviewed skill batch and retain the parent for project-file cleanup."""
    from .native_role_lifecycle import guard_completed_transition_roles
    from .native_skills import _authorize_project_removal_skill

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id or parent["state"] not in {"roles_completed", "skills_completed"}:
            raise RigsmithError("Complete the reviewed role stage before skill cleanup")
        if parent["state"] == "skills_completed":
            return {"id": operation_id, "state": parent["state"], "complete": False,
                    "next_action": project_removal_next_action(parent)}
        prepared = _prepare_project_removal_skills(manager, operation_id)
        with _guard_parent(manager, parent) as verify_parent:
            with guard_completed_transition_roles(manager, parent["child_id"], parent["review"]["native"]["role_removal"]) as verify_roles:
                for ids in prepared["batches"].values():
                    for item in ids:
                        with _authorize_project_removal_skill(parent, item, verify_parent, verify_roles):
                            _resume_project_removal_skill_operation(manager, item)
                _finish_project_removal_skills(manager, parent, verify_parent, verify_roles)
        parent = pending_project_removal(manager)
        return {"id": operation_id, "state": parent["state"], "complete": False,
                "next_action": project_removal_next_action(parent)}


@contextmanager
def _hold_removal_authority(manager, parent: dict):
    from .native_paths import guard_existing_directory, guard_owned_file, reserve_absent_file

    review = parent["review"]
    project = Path(review["project"])
    transition = review["native"]["role_transition"]
    child_path = manager.root / "native-release-operation.json"
    child_hash = digest(child_path.read_bytes())
    with ExitStack() as stack:
        verify_parent = stack.enter_context(_guard_parent(manager, parent))
        root = stack.enter_context(guard_existing_directory(manager.root, prevent_replacement=True))
        child = stack.enter_context(guard_owned_file(root, child_path.name, child_hash, allow_delete=False,
                                                     prevent_replacement=True))
        if pending_project_removal(manager) != parent:
            raise RigsmithError("Removal journal changed before completion")
        if transition["before_hash"] is None:
            stack.enter_context(reserve_absent_file(manager.root / "active.json", allow_sibling_writes=True))
        else:
            stack.enter_context(guard_owned_file(root, "active.json", transition["before_hash"],
                                                 allow_delete=False, prevent_replacement=True))
        for role in review["native"]["role_removal"]["actions"]:
            stack.enter_context(reserve_absent_file(project / ".codex" / "agents" / (role["name"] + ".toml"),
                                                    allow_sibling_writes=True))

        def verify() -> str:
            verify_parent()
            child["verify"]()
            return child_hash

        yield verify
        verify()


def _execute_reviewed_files(manager, parent: dict) -> dict:
    """Replay the sealed batch in review order, including already verified outcomes."""
    operation_id = parent["id"]
    if parent["state"] == "files_started":
        _seal_project_removal_file_execution(manager, operation_id)
        parent = pending_project_removal(manager)
        if not parent or parent["id"] != operation_id or parent["state"] != "files_executing":
            raise RigsmithError("Project file execution changed after sealing")
    with manager.connect() as db:
        _verify_file_execution(db, manager, parent)
        handoff = _verify_file_handoff(db, manager, parent)
    for item_id, state, action in zip(handoff["operation_ids"], handoff["operation_states"], handoff["actions"]):
        if state == "ready":
            continue
        if state in {"prepared", "moving"} and not action["preserve"] and action["before"] is not None:
            _move_project_removal_file(manager, operation_id, item_id)
        _restore_project_removal_file(manager, operation_id, item_id)
    return _commit_project_removal(manager, parent)


def _commit_project_removal(manager, parent: dict) -> dict:
    """Retire ownership and record exact cleanup targets in one guarded transaction."""
    review = parent["review"]
    project = Path(review["project"])
    project_id = review["project_id"]
    with manager.connect() as db:
        handoff = _verify_file_handoff(db, manager, parent)
    if list(manager._directory_identity(project)) != handoff["project_identity"]:
        raise RigsmithError("Project directory changed before retirement")
    if any(state != "ready" for state in handoff["operation_states"]):
        raise RigsmithError("Project files still require recovery before completion")
    transition = review["native"]["role_transition"]
    with ExitStack() as stack:
        verify_parent = stack.enter_context(_hold_removal_authority(manager, parent))
        verify_skills = stack.enter_context(_guard_completed_skill_results(manager, parent))
        verify_originals = stack.enter_context(_guard_original_project_backups(manager, parent, handoff))
        verify_backups = stack.enter_context(_guard_prepared_project_file_backups(manager, parent, handoff, hold_sources=False))
        verify_files = stack.enter_context(_guard_unmoved_project_files(manager, parent, handoff, None))
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _verify_file_execution(db, manager, parent)
            _check_project_file_receipts(db, manager, parent)
            verify_skills(db)
            verify_originals(db)
            verify_backups(db)
            verify_files(db)
            child_hash = verify_parent()
            db.execute("CREATE TABLE IF NOT EXISTS native_project_removal_completions "
                       "(parent_id TEXT PRIMARY KEY, review_revision TEXT NOT NULL, child_hash TEXT NOT NULL, "
                       "handoff_hash TEXT NOT NULL)")
            db.execute("INSERT INTO native_project_removal_completions VALUES (?, ?, ?, ?)",
                       (parent["id"], review["revision"], child_hash, digest(json_bytes(handoff))))
            db.execute("DELETE FROM receipts WHERE scope=?", (str(project),))
            if transition["role_entries"][0]["choice"] is not None:
                removed = db.execute("DELETE FROM project_discovery_choices WHERE project_id=? AND project_path=?",
                                     (project_id, str(project)))
                if removed.rowcount != 1:
                    raise RigsmithError("Project discovery ownership changed before retirement")
            db.execute("DELETE FROM projects WHERE path=?", (str(project),))
            db.execute("DELETE FROM project_identities WHERE path=? AND id=?", (str(project), project_id))
            changed = db.execute("DELETE FROM native_project_removal_state WHERE id=? AND review_revision=? "
                                 "AND state='files_executing'", (parent["id"], review["revision"]))
            if changed.rowcount != 1:
                raise RigsmithError("Project removal changed before retirement")
    return _retire_removal_journals(manager, parent)



def _retire_removal_journals(manager, parent: dict) -> dict:
    """After commit only, retire the exact moved files, child and finally parent."""
    from .native_paths import guard_existing_directory, guard_owned_file

    review = parent["review"]
    project = Path(review["project"])
    with manager.connect() as db:
        record = db.execute("SELECT review_revision, child_hash, handoff_hash FROM native_project_removal_completions "
                            "WHERE parent_id=?", (parent["id"],)).fetchone()
        if not record or record[0] != review["revision"]:
            raise RigsmithError("Project removal completion evidence changed")
        handoff = _verify_file_handoff(db, manager, {**parent, "state": "committed"})
        if digest(json_bytes(handoff)) != record[2]:
            raise RigsmithError("Project removal cleanup evidence changed")
    content = {key: value for key, value in parent.items() if key != "state"}
    with (guard_existing_directory(manager.root, prevent_replacement=True) as root,
          guard_owned_file(root, _path(manager).name, digest(json_bytes(content))) as journal,
          guard_existing_directory(project / ".rigsmith", prevent_replacement=True)):
        if list(manager._directory_identity(project)) != handoff["project_identity"]:
            raise RigsmithError("Project directory changed after retirement; inspect cleanup")
        for item_id, action in zip(handoff["operation_ids"], handoff["actions"]):
            if action["preserve"] or action["before"] is None:
                continue
            path = project / ".rigsmith" / manager._relative_managed_path(action["path"])
            name = f".rigsmith-rm-{item_id}"
            with guard_existing_directory(path.parent, prevent_replacement=True) as directory:
                try:
                    (path.parent / name).lstat()
                except FileNotFoundError:
                    continue
                with guard_owned_file(directory, name, action["before"]) as moved:
                    if list(moved["identity"]) != action["identity"]:
                        raise RigsmithError("Moved project file identity changed after retirement")
                    moved["delete"]()
        child = manager.root / "native-release-operation.json"
        try:
            child.lstat()
        except FileNotFoundError:
            pass
        else:
            with guard_owned_file(root, child.name, record[1]) as held:
                held["delete"]()
        journal["delete"]()
    return {"id": parent["id"], "state": "completed", "complete": True}



def resume_project_removal(manager, operation_id: str) -> dict:
    """Advance one reviewed removal stage, retaining the parent until complete."""
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None:
            with manager.connect() as db:
                if _completion_revision(db, operation_id):
                    return {"id": operation_id, "state": "completed", "complete": True}
        if parent is None or parent["id"] != operation_id:
            raise RigsmithError("Project removal operation is unavailable")
        if parent["state"] == "committed":
            return _retire_removal_journals(manager, parent)
        if parent["state"] in {"prepared", "roles_started"}:
            return resume_project_removal_roles(manager, operation_id)
        if parent["state"] == "skills_completed":
            _prepare_project_removal_files(manager, operation_id, _begin=True)
            return {"id": operation_id, "state": "files_started", "complete": False,
                    "next_action": project_removal_next_action(parent)}
        if parent["state"] in {"files_started", "files_executing"}:
            return _execute_reviewed_files(manager, parent)
        return resume_project_removal_skills(manager, operation_id)


def resume_project_removal_roles(manager, operation_id: str) -> dict:
    """Resume the reviewed role child and leave the parent pending."""
    from .native_lifecycle import (_finish_transition, _journal_path, _state, initialize_registration_schema,
                                   pending_transition)
    from .native_role_lifecycle import _check_transition_link_schema

    if os.name != "nt":
        raise RigsmithError("Guarded project removal is available only on Windows")
    with manager.lock():
        parent = pending_project_removal(manager)
        if parent is None or parent["id"] != operation_id:
            raise RigsmithError("Project removal operation is unavailable")
        review = parent["review"]
        if parent["state"] == "prepared":
            fresh = plan_project_removal_operation(manager, Path(review["project"]), review["preserve"],
                                                   _project_removal_id=operation_id)
            if json_bytes(fresh) != json_bytes(review) or _state(manager)["pending"]:
                raise RigsmithError("Project removal changed since preparation; inspect the pending operation")
            parent = _advance_parent_state(manager, parent, "prepared", "roles_started")
        child = pending_transition(manager)
        if child is None:
            if parent["state"] != "roles_started":
                raise RigsmithError("Completed role child is missing; inspect project removal recovery")
            database = manager.root / "state.db"
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                links = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_role_transition_links'").fetchone()
                if links:
                    _check_transition_link_schema(db)
                if links and db.execute("SELECT 1 FROM native_role_transition_links WHERE transition_id=? LIMIT 1",
                                        (parent["child_id"],)).fetchone():
                    raise RigsmithError("Role child journal is missing after operations began; inspect role-operation "
                                        "links and owned files before recovery")
            initialize_registration_schema(manager)
            child = {"schema_version": 1, "id": parent["child_id"], "preview": review["native"]["role_transition"],
                     "completed": [], "attempted": [], "role_completed": [], "role_attempted": [],
                     "ready": False, "accept_incomplete": False, "project_removal_id": operation_id,
                     "project_removal_revision": review["revision"]}
            exclusive_write(_journal_path(manager), json_bytes(child))
            child = pending_transition(manager)
        if (child["id"] != parent["child_id"] or child.get("project_removal_id") != operation_id
                or child["preview"] != review["native"]["role_transition"]):
            raise RigsmithError("Native role child differs from the project removal review")
        with _guard_parent(manager, parent) as verify:
            _finish_transition(manager, child, _retain_journal=True)
            verify()
        if parent["state"] == "roles_started":
            parent = _advance_parent_state(manager, parent, "roles_started", "roles_completed")
        return {"id": operation_id, "project": review["project"], "state": parent["state"], "complete": False,
                "next_action": project_removal_next_action(parent)}
