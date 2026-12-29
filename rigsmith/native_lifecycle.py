"""Coordinate verified managed copies and the active release pointer."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from .core import Manager, RigsmithError, ROUTERS, atomic_write, check_path, digest, json_bytes, read_json
from .native_paths import guard_inspection_root, guard_or_create_directory
from .native_skills import (apply_registration, codex_user_skill_root, initialize_registration_schema, inspect_destination, plan_registration,
                            recover_registration, verified_packages, _guard_owned_copy, _validate_recovery_backups,
                            _verify_held_tree, _safe_parts, initialize_project_backup_schema)

_RESTORE_BACKUP_JOURNAL_VERSION = 1
_ROLE_RELEASE_JOURNAL_VERSION = 2
_ROLE_SCOPED_REMOVAL_VERSION = 2
_PROJECT_REMOVAL_FILE_HANDOFF_VERSION = 2


def require_restore_journal_support(manager: Manager, preview: dict) -> None:
    """Ensure the target archive can recover a journaled backup restore."""
    from .core import read_verified_release_file

    if not preview["entries"] and not preview.get("role_entries"):
        return
    if preview["incompatible_archive"]:
        raise RigsmithError("Candidate predates native lifecycle management. Remove native registrations before switching.")
    source = read_verified_release_file(manager.release(preview["release"]),
                                        manager.verify_release(preview["release"]),
                                        "rigsmith/native_lifecycle.py")
    if not re.search(rb"(?m)^_RESTORE_BACKUP_JOURNAL_VERSION = 1\r?$", source):
        raise RigsmithError("Candidate cannot recover reviewed active pointer backups; "
                            "use a release with restore journal support")


def _journal_path(manager: Manager) -> Path:
    path = manager.root / "native-release-operation.json"
    check_path(manager.root, path)
    return path


def _pointer_hash(manager: Manager) -> str | None:
    path = manager.root / "active.json"
    check_path(manager.root, path)
    return digest(path.read_bytes()) if path.exists() else None


def _state(manager: Manager) -> dict:
    """Read the additive tables without initializing them during preview."""
    database = manager.root / "state.db"
    result = {"intents": [], "destinations": [], "consumers": [], "policies": [], "pending": []}
    if not database.is_file():
        return result
    check_path(manager.root, database)
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"native_skill_intents", "native_skill_destinations", "native_skill_consumers",
                    "native_skill_operations"}
        if not required & tables and not any(name.startswith("native_skill_") for name in tables):
            return result
        if not required <= tables:
            raise RigsmithError("Native registration schema is incomplete")
        result["intents"] = db.execute("SELECT * FROM native_skill_intents ORDER BY id").fetchall()
        result["destinations"] = db.execute("SELECT * FROM native_skill_destinations ORDER BY destination_key").fetchall()
        result["consumers"] = db.execute("SELECT * FROM native_skill_consumers ORDER BY 1, 2").fetchall()
        result["pending"] = db.execute("SELECT id FROM native_skill_operations WHERE state='prepared' ORDER BY id").fetchall()
        if "native_skill_policies" in tables:
            result["policies"] = db.execute("SELECT * FROM native_skill_policies ORDER BY intent_id").fetchall()
    return result


def _discovery_choices(db) -> dict[str, list]:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_discovery_choices'").fetchone():
        return {}
    result = {}
    for row in db.execute("SELECT project_id, project_path, clients, agents_enabled, skills_enabled, router_only, "
                          "review_revision FROM project_discovery_choices"):
        try:
            ident, path, encoded, agents, skills, router_only, revision = row
            clients = json.loads(encoded)
            if (not isinstance(ident, str) or not ident or not isinstance(path, str) or not Path(path).is_absolute()
                    or not isinstance(clients, list) or not all(isinstance(item, str) and item in ROUTERS for item in clients)
                    or len(set(clients)) != len(clients) or agents not in (0, 1) or skills not in (0, 1)
                    or router_only not in (0, 1) or (router_only and (agents or skills))
                    or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)):
                raise ValueError("invalid project discovery choice")
            result[ident] = list(row)
        except (TypeError, ValueError) as exc:
            raise RigsmithError("Project discovery choices are invalid") from exc
    return result


def _role_registry(manager: Manager) -> dict:
    """Read role receipts and pending operations without creating their tables."""
    from .native_role_lifecycle import _check_schema, _receipt, _RECEIPT_COLUMNS

    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        return {"receipts": [], "pending": []}
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not _check_schema(db):
                return {"receipts": [], "pending": []}
            rows = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                              " FROM native_role_receipts ORDER BY destination, project_id, role_id").fetchall()
            pending = db.execute("SELECT id FROM native_role_operations WHERE COALESCE(state, '') NOT IN "
                                 "('completed', 'cancelled') ORDER BY id").fetchall()
        return {"receipts": [_receipt(row, row[0], Path(row[1])) for row in rows], "pending": pending}
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        raise RigsmithError("Cannot inspect native role ownership safely") from exc


def _role_transition_entries(manager: Manager, candidate: str, choices: dict, registry: dict, *,
                             deactivate: bool, project_ids: set | None,
                             settings_overrides: dict | None, profile_overrides: dict | None,
                             disabled_project_ids: set | None = None) -> list[dict]:
    """Include role-only projects and preserve unclaimed ownership as a conflict."""
    from .native_role_lifecycle import plan_candidate_roles

    entries = []
    for ident, choice in sorted(choices.items()):
        if choice[3] != 1 or (project_ids is not None and ident not in project_ids):
            continue
        path = choice[1]
        entry = {"project_id": ident, "project": path, "choice": choice, "conflicts": []}
        entries.append(entry)
        try:
            if "codex" not in json.loads(choice[2]):
                raise RigsmithError("Project role choice does not select Codex")
            settings = (settings_overrides or {}).get(path)
            selected = settings if settings is not None else manager.project_settings(Path(path))
            profile = (profile_overrides or {}).get(selected["profile"])
            preview = plan_candidate_roles(manager, Path(path), candidate, settings_override=settings,
                                           profile_override=profile,
                                           enabled=not deactivate and ident not in (disabled_project_ids or set()))
            if preview["project_id"] != ident:
                raise RigsmithError("Native role project identity changed")
            if settings is not None:
                # A scoped settings refresh will publish these two receipts before
                # the transition is re-planned against the installed selection.
                files = manager.project_files(Path(path), settings["profile"], settings["policy"], settings.get("release"))
                if json.loads(files["project.json"]) != settings:
                    raise RigsmithError("Projected role settings differ from the selected project files")
                preview["project_receipts"] = {name: digest(data) for name, data in files.items()}
                preview["revision"] = digest(json_bytes({key: value for key, value in preview.items() if key != "revision"}))
            entry["preview"] = preview
            entry["conflicts"].extend(message for action in preview["actions"]
                                      for message in action["conflicts"])
        except (RigsmithError, OSError, KeyError, TypeError, ValueError) as exc:
            entry["conflicts"].append(str(exc))
    enabled = {ident for ident, choice in choices.items() if choice[3] == 1}
    orphans = {(item["project_id"], item["project_path"]) for item in registry["receipts"]
               if item["project_id"] not in enabled
               and (project_ids is None or item["project_id"] in project_ids)}
    for ident, path in sorted(orphans):
        entries.append({"project_id": ident, "project": path, "choice": choices.get(ident),
                        "conflicts": ["Native role ownership has no enabled project choice; inspect recovery"]})
    return entries


def _review_project_user_skills(manager: Manager, selected: list[str]) -> tuple[dict, list[str]]:
    from .project_discovery import _observe_skills

    root = codex_user_skill_root(manager)
    with guard_inspection_root(root) as existing:
        observation = _observe_skills(root, "user", root_exists=existing == root)
    conflicts = []
    for entry in observation["entries"]:
        folder = Path(entry["path"]).parts[0]
        if entry["kind"] == "uninspectable" and selected:
            conflicts.append(f"Cannot inspect user skill entry: {entry['path']}")
        elif entry["kind"] == "skill" and any(
                entry["name"].casefold() == name.casefold() or folder.casefold() == name.casefold()
                for name in selected):
            conflicts.append(f"Skill name is already visible in user scope: {entry['path']}")
    return observation, conflicts


def _validate_router_cleanup_schema(db) -> None:
    columns = [(row[1], row[2].upper(), row[3], row[5])
               for row in db.execute("PRAGMA table_info(native_router_cleanup_receipts)")]
    if columns != [("transition_id", "TEXT", 0, 1), ("preview_revision", "TEXT", 1, 0),
                   ("items_hash", "TEXT", 1, 0)]:
        raise RigsmithError("Router cleanup receipt schema is invalid")


def _router_cleanup_receipt_in_db(db, journal: dict) -> bool:
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='native_router_cleanup_receipts'").fetchone()
    if not exists:
        return False
    _validate_router_cleanup_schema(db)
    row = db.execute("SELECT preview_revision, items_hash FROM native_router_cleanup_receipts "
                     "WHERE transition_id=?", (journal["id"],)).fetchone()
    expected = (journal["preview"]["revision"], digest(json_bytes(journal["router_cleanup"]["items"])))
    if row is not None and row != expected:
        raise RigsmithError("Router cleanup receipt does not match the recovery record")
    return row is not None


def _router_cleanup_receipt(manager: Manager, journal: dict) -> bool:
    """Verify a cleanup committed with the pointer and registry transaction."""
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        return False
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            return _router_cleanup_receipt_in_db(db, journal)
    except (sqlite3.Error, OSError) as exc:
        raise RigsmithError("Cannot inspect router cleanup receipt") from exc


def _validate_restore_backup(manager: Manager, preview: dict, binding: dict) -> None:
    if (not isinstance(binding, dict)
            or set(binding) != {"id", "original", "stored", "hash", "metadata_hash", "identities"}
            or not isinstance(binding["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", binding["id"])
            or any(not isinstance(binding[key], str) or not re.fullmatch(r"[0-9a-f]{64}", binding[key])
                   for key in ("hash", "metadata_hash"))
            or not isinstance(binding["original"], str) or not Path(binding["original"]).is_absolute()
            or not isinstance(binding["stored"], str) or not Path(binding["stored"]).is_absolute()
            or not isinstance(binding["identities"], list) or len(binding["identities"]) != 3
            or any(not isinstance(item, list) or len(item) != 2
                   or any(type(value) is not int or value <= 0 for value in item)
                   for item in binding["identities"])
            or preview.get("deactivate") or not isinstance(preview.get("pointer_text"), str)
            or digest(preview["pointer_text"].encode("utf-8")) != binding["hash"]
            or manager._path_key(binding["original"]) != manager._path_key(manager.root / "active.json")):
        raise RigsmithError("Invalid active pointer restore recovery record")
    stored = Path(binding["stored"])
    check_path(manager.root / "backups", stored)
    check_path(manager.root / "backups", stored.parent / "backup.json")


def _check_restore_backup(db, manager: Manager, preview: dict, binding: dict, verify_files) -> None:
    _validate_restore_backup(manager, preview, binding)
    row = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (binding["id"],)).fetchone()
    if row != (binding["original"], binding["stored"], binding["hash"]):
        raise RigsmithError("Active pointer backup record changed before publication")
    verify_files()


@contextmanager
def _guard_restore_backup(manager: Manager, preview: dict, binding: dict):
    """Hold the reviewed backup files while its database row and pointer are checked."""
    from .native_paths import guard_existing_directory, guard_owned_file

    _validate_restore_backup(manager, preview, binding)
    stored = Path(binding["stored"])
    metadata = stored.parent / "backup.json"
    with ExitStack() as guards:
        held = []
        if os.name == "nt":
            parent = guards.enter_context(guard_existing_directory(stored.parent, prevent_replacement=True))
            held = [guards.enter_context(guard_owned_file(parent, stored.name, binding["hash"],
                                                          allow_delete=False, prevent_replacement=True)),
                    guards.enter_context(guard_owned_file(parent, metadata.name, binding["metadata_hash"],
                                                          allow_delete=False, prevent_replacement=True))]

        def verify() -> None:
            observed = []
            for path in (stored.parent, stored, metadata):
                info = path.lstat()
                observed.append([info.st_dev, info.st_ino])
            if (observed != binding["identities"]
                    or manager._backup_integrity_error(str(stored), binding["hash"], binding["original"])
                    or digest(metadata.read_bytes()) != binding["metadata_hash"]):
                raise RigsmithError("Active pointer backup files changed before publication")
            for item in held:
                item["verify"]()

        verify()
        yield verify
        verify()


def pending_transition(manager: Manager) -> dict | None:
    path = _journal_path(manager)
    if not path.exists():
        return None
    journal = read_json(path)
    if (not isinstance(journal, dict) or journal.get("schema_version") != 1
            or not isinstance(journal.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", journal["id"])
            or not isinstance(journal.get("preview"), dict)
            or not isinstance(journal.get("completed"), list) or not isinstance(journal.get("attempted"), list)
            or type(journal.get("ready")) is not bool or type(journal.get("accept_incomplete")) is not bool):
        raise RigsmithError("Invalid native release journal; inspect it before recovery")
    preview = journal["preview"]
    cleanup = journal.get("router_cleanup")
    if "router_cleanup" in journal and (not isinstance(cleanup, dict) or not preview.get("deactivate")
            or not journal["ready"] or cleanup.get("state") not in {"started", "completed"}
            or not isinstance(cleanup.get("items"), list)
            or any(not isinstance(item, dict) or item.get("target") not in ROUTERS
                   or not isinstance(item.get("path"), str) or not Path(item["path"]).is_absolute()
                   or ".." in Path(item["path"]).parts or item.get("action") not in {"forget", "remove", "write"}
                   or any(value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value))
                          for value in (item.get("before"), item.get("after")))
                   or (item.get("backup") is not None and (not isinstance(item["backup"], str)
                       or not re.fullmatch(r"[0-9a-f]{32}", item["backup"])))
                   or (item.get("action") == "forget" and (item.get("backup") is not None
                       or item.get("before") != item.get("after")))
                   or (item.get("action") in {"remove", "write"} and
                       (item.get("before") is None or item.get("backup") is None))
                   or (item.get("action") == "remove" and item.get("after") is not None)
                   or (item.get("action") == "write" and item.get("after") is None)
                   for item in cleanup["items"])):
        raise RigsmithError("Invalid router deactivation recovery record; inspect it before continuing")
    if cleanup is not None and len({item["target"] for item in cleanup["items"]}) != len(cleanup["items"]):
        raise RigsmithError("Invalid router deactivation recovery record; inspect it before continuing")
    if preview.get("revision") != digest(json_bytes({key: value for key, value in preview.items() if key != "revision"})):
        raise RigsmithError("Native release journal preview integrity check failed")
    if "restore_backup" in journal:
        _validate_restore_backup(manager, preview, journal["restore_backup"])
        if journal.get("restore_revision") != digest(json_bytes({"preview": preview["revision"],
                                                                  "backup": journal["restore_backup"]})):
            raise RigsmithError("Active pointer restore recovery record changed")
    elif "restore_revision" in journal:
        raise RigsmithError("Invalid active pointer restore recovery record")
    if cleanup is not None and cleanup["state"] == "completed" and not _router_cleanup_receipt(manager, journal):
        raise RigsmithError("Completed router cleanup has no matching transaction receipt; inspect recovery")
    approved = {entry["id"] for entry in preview["entries"] if not entry["conflicts"]}
    if (not set(journal["completed"]) <= set(journal["attempted"]) <= approved
            or (journal["ready"] and set(journal["completed"]) != approved)
            or (len(approved) != len(preview["entries"]) and not journal["accept_incomplete"])):
        raise RigsmithError("Native release journal approval state is inconsistent")
    roles = preview.get("role_entries", [])
    if (not isinstance(roles, list) or any(not isinstance(entry, dict)
            or not isinstance(entry.get("project_id"), str) or not entry["project_id"]
            or not isinstance(entry.get("project"), str) or not Path(entry["project"]).is_absolute()
            or not isinstance(entry.get("conflicts"), list)
            or any(not isinstance(item, str) for item in entry["conflicts"])
            for entry in roles)):
        raise RigsmithError("Native role release review is invalid")
    ids = [entry["project_id"] for entry in roles]
    disabled = preview.get("role_disabled_ids", [])
    if (not isinstance(disabled, list) or any(not isinstance(item, str) for item in disabled)
            or len(disabled) != len(set(disabled)) or not set(disabled) <= set(ids)
            or (disabled and (len(disabled) != 1 or preview.get("deactivate") or preview.get("intent_ids") != []
                              or preview.get("role_project_ids") != disabled
                              or preview.get("incompatible_archive") is not False))):
        raise RigsmithError("Native role release disable selection is invalid")
    attempted = journal.get("role_attempted", [])
    completed = journal.get("role_completed", [])
    if (len(ids) != len(set(ids)) or not isinstance(attempted, list) or not isinstance(completed, list)
            or any(not isinstance(item, str) for item in attempted + completed)
            or len(attempted) != len(set(attempted)) or len(completed) != len(set(completed))
            or (roles and ("role_attempted" not in journal or "role_completed" not in journal))):
        raise RigsmithError("Native role release journal is invalid")
    approved_roles = {entry["project_id"] for entry in roles if not entry["conflicts"]}
    if (not set(completed) <= set(attempted) <= approved_roles
            or (journal["ready"] and set(completed) != approved_roles)
            or (len(approved_roles) != len(roles) and not journal["accept_incomplete"])):
        raise RigsmithError("Native role release journal approval state is inconsistent")
    for entry in roles:
        if entry["conflicts"]:
            continue
        role_plan = entry.get("preview")
        if (not isinstance(role_plan, dict) or role_plan.get("project_id") != entry["project_id"]
                or role_plan.get("project") != entry["project"] or not isinstance(role_plan.get("projection"), dict)
                or role_plan["projection"].get("candidate_release") != preview.get("release")
                or type(role_plan["projection"].get("enabled")) is not bool
                or role_plan["projection"]["enabled"] != (not preview.get("deactivate") and entry["project_id"] not in disabled)
                or not isinstance(role_plan["projection"].get("settings"), dict)
                or not isinstance(role_plan["projection"].get("profile_hash"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", role_plan["projection"]["profile_hash"])
                or not isinstance(role_plan.get("actions"), list)
                or role_plan.get("revision") != digest(json_bytes({key: value for key, value in role_plan.items()
                                                                  if key != "revision"}))):
            raise RigsmithError("Native role release review is invalid")
    if disabled:
        from .project_removal import pending_project_removal

        parent = pending_project_removal(manager)
        if (parent is None or parent["state"] not in {"roles_started", "roles_completed", "skills_completed", "files_started", "files_executing"}
                or journal.get("project_removal_id") != parent["id"] or journal["id"] != parent["child_id"]
                or journal.get("project_removal_revision") != parent["review"]["revision"]
                or preview != parent["review"]["native"]["role_transition"]):
            raise RigsmithError("Scoped role child is not bound to the pending project removal")
    elif "project_removal_id" in journal or "project_removal_revision" in journal:
        raise RigsmithError("Invalid project removal child journal")
    return journal


def verify_transition_release(manager: Manager, transition_id: str | None, candidate: str,
                              projected_releases: dict | None = None, registration: dict | None = None) -> None:
    """Authorize candidate inputs only inside the durable release transition."""
    journal = pending_transition(manager)
    if (journal is None or journal["id"] != transition_id or journal["preview"].get("release") != candidate
            or journal["ready"]
            or _pointer_hash(manager) != journal["preview"].get("before_hash")):
        raise RigsmithError("Native release transition changed; recover it before continuing")
    if projected_releases is not None and projected_releases != journal["preview"]["projected_releases"]:
        raise RigsmithError("Native release transition projection changed")
    if registration is not None:
        intent_id = registration.get("intent_id")
        entry = next((item for item in journal["preview"]["entries"] if item["id"] == intent_id), None)
        if not entry or entry["conflicts"] or intent_id not in journal["attempted"]:
            raise RigsmithError("Native registration was not approved for this release transition")
        reviewed = entry["preview"]
        for key in ("client", "scope", "project", "project_id", "release", "version", "project_profile_hash",
                    "skills", "requested_strategy", "actual_strategy"):
            if registration.get(key) != reviewed.get(key):
                raise RigsmithError("Native registration inputs differ from the approved release transition")


def verify_transition_role(manager: Manager, transition_id: str, reviewed: dict) -> dict:
    """Bind one role plan to an attempted, unchanged durable release review."""
    journal = pending_transition(manager)
    if (journal is None or journal["id"] != transition_id or journal["ready"]
            or _pointer_hash(manager) != journal["preview"].get("before_hash")):
        raise RigsmithError("Native role release transition changed; recover it before continuing")
    if not isinstance(reviewed, dict) or not isinstance(reviewed.get("project_id"), str):
        raise RigsmithError("Invalid reviewed native role plan")
    ident = reviewed["project_id"]
    entry = next((item for item in journal["preview"].get("role_entries", [])
                  if item["project_id"] == ident), None)
    if (entry is None or entry["conflicts"] or ident not in journal.get("role_attempted", [])
            or ident in journal.get("role_completed", []) or entry.get("preview") != reviewed):
        raise RigsmithError("Native role plan was not approved for this release transition")
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        raise RigsmithError("Project role selection is unavailable")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        choice = _discovery_choices(db).get(ident)
    if choice != entry.get("choice"):
        raise RigsmithError("Project role selection changed since release review")
    return journal


def reviewed_transition_role(manager: Manager, transition_id: str, project: Path, revision: str) -> dict:
    """Find the exact role review owned by an attempted release transition."""
    journal = pending_transition(manager)
    if journal is None or journal.get("id") != transition_id:
        raise RigsmithError("Native role release transition changed; recover it before continuing")
    matches = [entry.get("preview") for entry in journal["preview"].get("role_entries", [])
               if entry.get("project") == str(project) and isinstance(entry.get("preview"), dict)
               and entry["preview"].get("revision") == revision]
    if len(matches) != 1:
        raise RigsmithError("Native role review is unavailable in the release transition")
    verify_transition_role(manager, transition_id, matches[0])
    return matches[0]


def verify_completed_transition_role(manager: Manager, transition_id: str, reviewed: dict) -> dict:
    """Verify a completed role review while its release pointer is finalized."""
    journal = pending_transition(manager)
    if (journal is None or journal["id"] != transition_id or not journal["ready"]
            or _pointer_hash(manager) not in {journal["preview"].get("before_hash"),
                                             journal["preview"].get("after_hash")}):
        raise RigsmithError("Completed native role release transition changed")
    ident = reviewed.get("project_id") if isinstance(reviewed, dict) else None
    entry = next((item for item in journal["preview"].get("role_entries", [])
                  if item["project_id"] == ident), None)
    if (entry is None or entry["conflicts"] or ident not in journal.get("role_completed", [])
            or entry.get("preview") != reviewed):
        raise RigsmithError("Completed native role review differs from the release transition")
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        raise RigsmithError("Project role selection is unavailable")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if _discovery_choices(db).get(ident) != entry.get("choice"):
            raise RigsmithError("Project role selection changed since release review")
    return entry


def _policy(row: tuple, policies: dict) -> tuple[list[str] | None, bool]:
    if row[0] in policies:
        selection, cleanup = policies[row[0]]
    else:
        # Earlier registrations recorded a resolved set only. Preserve it as
        # a subset until the owner expressly reviews a different selection.
        selection, cleanup = row[5], 0
    value = json.loads(selection)
    if (value is not None and (not isinstance(value, list) or any(not isinstance(name, str) for name in value)
                               or len(value) != len(set(value)))) or cleanup not in {0, 1}:
        raise RigsmithError("Invalid native registration policy")
    return value, bool(cleanup)


def _plan_entry(manager: Manager, entry: dict, candidate: str, projection: dict,
                transition_id: str | None = None, settings_override: dict | None = None,
                profile_override: dict | None = None) -> dict:
    return plan_registration(manager, client=entry["client"], scope=entry["scope"],
                             project=Path(entry["project"]) if entry["project"] else None,
                             skills=entry["skills"], strategy=entry["strategy"],
                             remove_stale=entry["remove_stale"], _candidate_release=candidate,
                             _transition_id=transition_id, _projected_releases=projection,
                             _settings_override=settings_override, _profile_override=profile_override)


def _conflicts(preview: dict) -> list:
    conflicts = [action["name"] for action in preview["preview"]["actions"] if action["status"] == "CONFLICT"]
    if preview["cross_scope_conflicts"]:
        conflicts.append("overlapping skills at different releases")
    if preview["shared_mutation_conflicts"]:
        conflicts.append("incompatible shared destinations")
    if preview["link_transition_conflicts"] or preview["fallback_required"]:
        conflicts.append("native link transition requires separate review")
    if not preview["platform_mutation_available"]:
        conflicts.append("managed copy mutation is unavailable on this platform")
    return conflicts


def _projected_release_state(state: dict, entries: list[dict]) -> dict:
    by_id = {entry["id"]: entry for entry in entries}
    projection = {}
    for row in state["destinations"]:
        key, _, leaf, _, _, prior_release, _, _, strategy, _, _ = row
        consumers = [by_id.get(intent) for intent, destination in state["consumers"] if destination == key]
        if strategy != "copy" or not consumers or any(not entry or entry["conflicts"] for entry in consumers):
            continue
        future = {entry["effective_release"] if leaf in entry["skills"] else
                  None if entry["remove_stale"] else prior_release for entry in consumers}
        if len(future) == 1:
            projection[key] = future.pop()
    return projection


def plan_release_transition(manager: Manager, release_id: str, *, pointer: dict | None = None,
                            deactivate: bool = False, pointer_text: str | None = None,
                            intent_ids: list[str] | None = None, settings_overrides: dict | None = None,
                            profile_overrides: dict | None = None,
                            role_project_ids: list[str] | None = None,
                            role_disabled_ids: list[str] | None = None,
                            _project_removal_id: str | None = None) -> dict:
    """Preview activation, rollback, refresh or removal without writing state."""
    from .project_removal import pending_project_removal

    removal = pending_project_removal(manager)
    if removal is not None and removal["id"] != _project_removal_id:
        raise RigsmithError("A project removal requires recovery before native release planning")
    if pending_transition(manager):
        raise RigsmithError("A native release transition requires recovery before planning")
    manifest = manager.verify_release(release_id)
    state = _state(manager)
    if state["pending"]:
        raise RigsmithError("Interrupted native registration requires recovery before release transition")
    before = _pointer_hash(manager)
    old = read_json(manager.root / "active.json", {})
    if not isinstance(old, dict):
        raise RigsmithError("Active release configuration is invalid")
    if deactivate and old.get("release") != release_id:
        raise RigsmithError("Deactivation preview must identify the active release")
    if intent_ids is not None and (deactivate or old.get("release") != release_id):
        raise RigsmithError("Scoped native refresh requires the active release")
    if state["destinations"] and not state["intents"]:
        raise RigsmithError("Native ownership has no registration intents; review the registry")
    known_intents = {row[0] for row in state["intents"]}
    known_destinations = {row[0] for row in state["destinations"]}
    if (any(intent not in known_intents or key not in known_destinations for intent, key in state["consumers"])
            or known_destinations != {key for _, key in state["consumers"]}):
        raise RigsmithError("Native ownership has inconsistent consumers; review the registry")
    if pointer is None and not deactivate:
        pointer = {**old, "release": release_id}
    if intent_ids is not None and (pointer != old or len(set(intent_ids)) != len(intent_ids)
                                   or not set(intent_ids) <= {row[0] for row in state["intents"]}):
        raise RigsmithError("Scoped native refresh must identify existing registration intents")
    if not deactivate and pointer.get("release") != release_id:
        raise RigsmithError("Release preview pointer does not identify the candidate")
    if deactivate:
        if pointer is not None or pointer_text is not None:
            raise RigsmithError("Deactivation cannot publish an active pointer")
    else:
        if intent_ids is not None:
            existing_text = (manager.root / "active.json").read_bytes().decode("utf-8")
            if pointer_text is not None and pointer_text != existing_text:
                raise RigsmithError("Scoped native refresh must preserve the active pointer bytes")
            pointer_text = existing_text
        pointer_text = json_bytes(pointer).decode("utf-8") if pointer_text is None else pointer_text
        if json.loads(pointer_text) != pointer:
            raise RigsmithError("Active pointer bytes do not match the reviewed configuration")
    after = None if deactivate else digest(pointer_text.encode("utf-8"))
    policies = {row[0]: row[1:] for row in state["policies"]}
    database = manager.root / "state.db"
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            discovery_choices = _discovery_choices(db)
    else:
        discovery_choices = {}
    if role_project_ids is not None:
        if (intent_ids is None or not isinstance(role_project_ids, list)
                or any(not isinstance(ident, str) for ident in role_project_ids)
                or len(set(role_project_ids)) != len(role_project_ids)
                or any(ident not in discovery_choices or discovery_choices[ident][3] != 1
                       for ident in role_project_ids)):
            raise RigsmithError("Scoped native refresh must identify enabled role projects")
    if role_disabled_ids is not None:
        if (not isinstance(role_disabled_ids, list) or not role_disabled_ids
                or any(not isinstance(ident, str) for ident in role_disabled_ids)
                or len(set(role_disabled_ids)) != len(role_disabled_ids)
                or len(role_disabled_ids) != 1 or role_project_ids != role_disabled_ids
                or intent_ids != [] or deactivate):
            raise RigsmithError("Scoped role removal must identify enabled projects in the reviewed scope")
    role_registry = _role_registry(manager)
    if role_registry["pending"]:
        raise RigsmithError("Interrupted native role operation requires recovery before release transition")
    scoped_role_ids = ({row[3] for row in state["intents"] if row[0] in intent_ids and row[2] == "project"}
                       | set(role_project_ids or []) if intent_ids is not None else None)
    role_entries = _role_transition_entries(manager, release_id, discovery_choices, role_registry,
                                            deactivate=deactivate, project_ids=scoped_role_ids,
                                            settings_overrides=settings_overrides, profile_overrides=profile_overrides,
                                            disabled_project_ids=set(role_disabled_ids or []))
    entries = []
    release_inventory = {}
    for row in state["intents"]:
        intent_id, client, scope, project_id, project, _, strategy = row
        if intent_ids is not None and intent_id not in intent_ids:
            continue
        selection, cleanup = _policy(row, policies)
        entry = {"id": intent_id, "client": client, "scope": scope, "project_id": project_id,
                 "project": project, "strategy": strategy, "selection": selection,
                 "cleanup": cleanup, "remove_stale": cleanup or deactivate, "conflicts": []}
        if scope == "project":
            entry["discovery_choice"] = discovery_choices.get(project_id)
            if entry["discovery_choice"] is not None and entry["discovery_choice"][1] != project:
                raise RigsmithError("Project discovery choice does not match its registration")
        entries.append(entry)
        try:
            if strategy not in {"auto", "copy"}:
                raise RigsmithError("Remove or convert experimental link registrations before switching releases")
            effective = release_id
            profile = None
            if scope == "project":
                settings = ((settings_overrides or {}).get(project)
                            or manager.project_settings(manager._checked_project_path(Path(project))))
                if settings["policy"] == "pinned":
                    effective = settings["release"]
                profile = (settings.get("profile_snapshot") or (profile_overrides or {}).get(settings["profile"])
                           or manager.profiles(effective).get(settings["profile"]))
                if not isinstance(profile, dict):
                    raise RigsmithError("Project profile is unavailable")
            if effective not in release_inventory:
                release_inventory[effective] = set(verified_packages(manager, effective)["packages"])
            available = release_inventory[effective] if profile is None else set(profile["skills"])
            selected = available if selection is None else available & set(selection)
            entry["effective_release"] = effective
            entry["skills"] = [] if deactivate else sorted(selected)
            if (entry.get("discovery_choice") is not None and entry["discovery_choice"][4] == 1
                    and entry["skills"]):
                observation, conflicts = _review_project_user_skills(manager, entry["skills"])
                entry["user_skill_observation"] = observation
                entry["conflicts"].extend(conflicts)
        except (RigsmithError, OSError, KeyError, TypeError, ValueError) as exc:
            entry["conflicts"].append(str(exc))

    # A candidate archive without the lifecycle module cannot maintain native
    # opt-ins or recover the journal after the installed launcher switches.
    required_modules = {"rigsmith/native_lifecycle.py"} if entries else set()
    if role_entries:
        required_modules.update({"rigsmith/native_lifecycle.py", "rigsmith/native_role_lifecycle.py",
                                 "rigsmith/native_roles.py", "rigsmith/project_discovery.py", "rigsmith/core.py",
                                 "rigsmith/project_removal.py", "rigsmith/cli.py", "webui/server.py"})
    incompatible = bool((not deactivate or role_entries) and not required_modules <= set(manifest["files"]))
    if role_entries and not incompatible:
        from .core import read_verified_release_file

        markers = {"rigsmith/native_lifecycle.py": rb"(?m)^_ROLE_RELEASE_JOURNAL_VERSION = 2\r?$",
                   "rigsmith/native_role_lifecycle.py": rb"(?m)^_ROLE_RELEASE_JOURNAL_VERSION = 2\r?$",
                   "rigsmith/core.py": rb"(?m)^_ROLE_PROJECT_GUARD_VERSION = 2\r?$"}
        for path, marker in markers.items():
            source = read_verified_release_file(manager.release(release_id), manifest, path)
            if not re.search(marker, source):
                incompatible = True
                break
            if (role_disabled_ids and path != "rigsmith/core.py"
                    and not re.search(rb"(?m)^_ROLE_SCOPED_REMOVAL_VERSION = 2\r?$", source)):
                incompatible = True
                break
        if not incompatible:
            parent_markers = {"rigsmith/project_removal.py": rb"(?m)^_PROJECT_REMOVAL_PARENT_VERSION = 11\r?$",
                              "rigsmith/native_lifecycle.py": rb"(?m)^_PROJECT_REMOVAL_FILE_HANDOFF_VERSION = 2\r?$",
                              "rigsmith/native_skills.py": rb"(?m)^_PROJECT_REMOVAL_SKILL_GUARD_VERSION = 4\r?$",
                              "rigsmith/core.py": rb"(?m)^_PROJECT_REMOVAL_GUARD_VERSION = 1\r?$",
                              "rigsmith/cli.py": rb"(?m)^_PROJECT_REMOVAL_CLI_VERSION = 4\r?$",
                              "webui/server.py": rb"(?m)^_PROJECT_REMOVAL_WEB_VERSION = 2\r?$"}
            for path, marker in parent_markers.items():
                source = read_verified_release_file(manager.release(release_id), manifest, path)
                if not re.search(marker, source):
                    incompatible = True
                    break
    # Check overlaps among desired new packages as well as existing receipts.
    for index, entry in enumerate(entries):
        if "skills" not in entry:
            continue
        for other in entries[index + 1:]:
            if ("skills" in other and entry["scope"] != other["scope"]
                    and entry["effective_release"] != other["effective_release"]):
                overlap = sorted(set(entry["skills"]) & set(other["skills"]))
                if overlap:
                    message = "Overlapping skills at different releases: " + ", ".join(overlap)
                    entry["conflicts"].append(message)
                    other["conflicts"].append(message)
    archive_errors = {}
    for row in state["destinations"]:
        prior_release = row[5]
        if prior_release in release_inventory or prior_release in archive_errors:
            continue
        try:
            manager.verify_release(prior_release)
            release_inventory[prior_release] = None
        except (RigsmithError, OSError, ValueError, KeyError, TypeError) as exc:
            archive_errors[prior_release] = str(exc)
    for entry in entries:
        owned_keys = {key for intent, key in state["consumers"] if intent == entry["id"]}
        for row in state["destinations"]:
            if row[0] in owned_keys and row[5] in archive_errors:
                entry["conflicts"].append(archive_errors[row[5]])
    # Only project future releases for intents that can actually be applied.
    # Discovering a conflict can reveal another overlap with a retained copy.
    while True:
        projection = _projected_release_state(state, entries)
        prior_conflicts = sum(bool(entry["conflicts"]) for entry in entries)
        for entry in entries:
            if entry["conflicts"]:
                continue
            try:
                settings = (settings_overrides or {}).get(entry["project"])
                profile = None
                if entry["scope"] == "project" and profile_overrides:
                    effective_settings = settings or manager.project_settings(Path(entry["project"]))
                    if not effective_settings.get("profile_snapshot"):
                        profile = profile_overrides.get(effective_settings["profile"])
                registration = _plan_entry(manager, entry, release_id, projection,
                                           settings_override=settings, profile_override=profile)
                if registration["intent_id"] != entry["id"] or registration["project_id"] != entry["project_id"]:
                    raise RigsmithError("Native intent identity changed")
                entry["preview"] = registration
                entry["conflicts"].extend(_conflicts(registration))
            except (RigsmithError, OSError, KeyError, TypeError, ValueError) as exc:
                entry["conflicts"].append(str(exc))
        if sum(bool(entry["conflicts"]) for entry in entries) == prior_conflicts:
            break
    result = {"release": release_id, "before_hash": before, "after_hash": after,
              "pointer": pointer, "pointer_text": pointer_text, "deactivate": deactivate, "entries": entries,
              "role_entries": role_entries,
              "projected_releases": projection, "ownership": state,
              "incompatible_archive": incompatible, "intent_ids": intent_ids,
              "role_project_ids": role_project_ids}
    if role_disabled_ids is not None:
        result["role_disabled_ids"] = sorted(role_disabled_ids)
    return {**result, "revision": digest(json_bytes(result))}


def _completed_actions(manager: Manager, transition_id: str, intent_id: str) -> dict:
    completed = {}
    with manager.connect() as db:
        rows = db.execute("SELECT destination_key, action, before_state, after_state, backup FROM native_skill_operations "
                          "WHERE state='completed'").fetchall()
    for key, action, before_json, after_json, backup in rows:
        before, after = json.loads(before_json), json.loads(after_json)
        context = after.get("context", {})
        if context.get("transition_id") == transition_id and context.get("intent_id") == intent_id:
            completed[key] = ({"name": before["leaf"], "status": action, "observed": before["observed"],
                               "owned": before["owned"], "desired": after["desired"]}, backup, after)
    return completed


def _verify_completed_copy(manager: Manager, root: Path, action: dict, backup: str | None, after: dict) -> None:
    if action["status"] in {"UPDATE", "REMOVE"}:
        with manager.connect() as db:
            _validate_recovery_backups(manager, db, root, action["name"], action["owned"], backup, action["status"].lower())
    if action["status"] not in {"CREATE", "UPDATE"}:
        return
    with _guard_owned_copy(root, action["name"], action["desired"]) as held:
        _verify_published_identity(held, after, action["name"])
        _verify_held_tree(held["directories"], held["files"])


def _verify_published_identity(held: dict, after: dict, name: str) -> None:
    directories = {"": after.get("installed_identity"), **after.get("installed_directories", {})}
    files = after.get("installed_files", {})
    if (list(held["parent"]["identity"]) != after.get("root_identity")
            or set(directories) != set(held["directories"]) or set(files) != set(held["files"])
            or any(list(item["identity"]) != directories[relative] for relative, item in held["directories"].items())
            or any(list(item["identity"]) != files[relative] for relative, item in held["files"].items())):
        raise RigsmithError(f"Native published object identity changed during release reconciliation: {name}")


def _check_reviewed_entry(manager: Manager, entry: dict, fresh: dict, transition_id: str,
                          *, attempted: bool) -> None:
    """Permit already completed operations on retry, never new mutations."""
    expected = entry["preview"]
    for key in ("client", "scope", "project", "project_id", "release", "version",
                "project_profile_hash", "skills", "intent_id"):
        if expected[key] != fresh[key]:
            raise RigsmithError("Native registration inputs changed since release preview")
    if _conflicts(fresh):
        raise RigsmithError("Native registration conflicts changed since release preview")
    original = {action["name"]: action for action in expected["preview"]["actions"]}
    actual = {action["name"]: action for action in fresh["preview"]["actions"]}
    completed = _completed_actions(manager, transition_id, expected["intent_id"])
    previous_ownership, ownership = expected["ownership_state"], fresh["ownership_state"]
    policy = next((tuple(row[1:]) for row in ownership["policies"] if row[0] == entry["id"]), None)
    if policy != (json.dumps(entry["selection"], sort_keys=True), int(entry["cleanup"])):
        raise RigsmithError("Native registration policy changed during release reconciliation")
    previous_intent = next(tuple(row) for row in previous_ownership["intents"] if row[0] == entry["id"])
    current_intent = next(tuple(row) for row in ownership["intents"] if row[0] == entry["id"])
    expected_intent = (*previous_intent[:5], json.dumps(entry["skills"], sort_keys=True), previous_intent[6])
    if current_intent != previous_intent and (not attempted or current_intent != expected_intent):
        raise RigsmithError("Native registration intent changed during release reconciliation")
    previous_rows = {row[0]: tuple(row) for row in previous_ownership["destinations"]}
    current_rows = {row[0]: tuple(row) for row in ownership["destinations"]}
    previous_consumers = {tuple(row) for row in previous_ownership["consumers"]}
    current_consumers = {tuple(row) for row in ownership["consumers"]}
    root = Path(expected["preview"]["root"])
    if fresh["preview"]["root"] != str(root):
        raise RigsmithError("Native registration root changed since release preview")
    prior_root, current_root = expected["root_state"], fresh["root_state"]
    if prior_root != current_root:
        prefix = prior_root["existing"]
        if (current_root["existing"][:len(prefix)] != prefix or not prior_root["missing"]
                or not any(action["status"] == "CREATE" for action, _, _ in completed.values())):
            raise RigsmithError("Native root identity changed since release preview")
    for name, action in actual.items():
        prior = original.get(name)
        key = manager._path_key(root / name)
        row, previous_row = current_rows.get(key), previous_rows.get(key)
        users = {consumer for consumer, destination in current_consumers if destination == key}
        previous_users = {consumer for consumer, destination in previous_consumers if destination == key}
        if action == prior:
            if row == previous_row and users == previous_users:
                continue
            if (attempted and action["status"] == "KEEP" and row is not None and previous_row is not None
                    and row[:5] == previous_row[:5] and row[5:8] == (fresh["release"], fresh["version"],
                                                                    json.dumps(entry["skills"], sort_keys=True))
                    and row[8:] == previous_row[8:] and users == previous_users | {entry["id"]}):
                continue
            raise RigsmithError(f"Native ownership changed since release preview: {name}")
        recorded = completed.get(key)
        if (prior and prior["status"] in {"CREATE", "UPDATE"} and action["status"] == "KEEP"
                and action["observed"] == action["owned"] == action["desired"] == prior["desired"]
                and attempted and recorded and recorded[0] == prior and row is not None
                and row[5] == fresh["release"] and row[10] == recorded[1] and users == {entry["id"]}):
            _verify_completed_copy(manager, root, *recorded)
            continue
        raise RigsmithError(f"Native destination changed since release preview: {name}")
    for name, action in original.items():
        if name not in actual:
            key = manager._path_key(root / name)
            recorded = completed.get(key)
            if (not attempted or action["status"] not in {"REMOVE", "DETACH"} or not recorded
                    or recorded[0] != action or (entry["id"], key) in current_consumers):
                raise RigsmithError(f"Native destination disappeared since release preview: {name}")
            _verify_completed_copy(manager, root, *recorded)


def _verify_completed_entry(manager: Manager, entry: dict, fresh: dict, transition_id: str,
                            guards: ExitStack) -> list[dict]:
    _check_reviewed_entry(manager, entry, fresh, transition_id, attempted=True)
    if any(action["status"] not in {"KEEP", "STALE"} for action in fresh["preview"]["actions"]):
        raise RigsmithError("Native registration still requires reconciliation")
    ownership = fresh["ownership_state"]
    actual = {row[0]: row for row in ownership["destinations"]}
    root = Path(fresh["preview"]["root"])
    completed = _completed_actions(manager, transition_id, entry["id"])
    held = []
    for name in entry["skills"]:
        key = manager._path_key(root / name)
        row = actual.get(key)
        if (row is None or row[5] != entry["effective_release"]
                or (entry["id"], key) not in ownership["consumers"]):
            raise RigsmithError(f"Native registration receipt is out of sync: {name}")
        action = next(item for item in fresh["preview"]["actions"] if item["name"] == name)
        guard = guards.enter_context(_guard_owned_copy(root, name, action["desired"]))
        recorded = completed.get(key)
        if recorded and recorded[0]["status"] in {"CREATE", "UPDATE"}:
            _verify_published_identity(guard, recorded[2], name)
        held.append(guard)
    return held


def _verify_pointer_backup(manager: Manager, journal: dict) -> None:
    preview = journal["preview"]
    if preview["before_hash"] is None or preview["before_hash"] == preview["after_hash"]:
        return
    with manager.connect() as db:
        backup = db.execute("SELECT original, stored, hash FROM backups WHERE id=?",
                            (journal.get("active_backup"),)).fetchone()
    if (not backup or backup[0] != str(manager.root / "active.json") or backup[2] != preview["before_hash"]
            or manager._backup_integrity_error(backup[1], backup[2], backup[0])):
        raise RigsmithError("Active pointer backup is missing or changed")


def _require_no_unhandled_roles(db, preview: dict) -> None:
    """Fail closed until role operations share the durable release journal."""
    from .native_role_lifecycle import _check_schema

    if preview.get("role_entries"):
        raise RigsmithError("Native role release reconciliation requires review before pointer publication")
    intent_ids = preview.get("intent_ids")
    scoped = None
    if intent_ids is not None:
        scoped = ({row[3] for row in preview["ownership"]["intents"]
                   if row[0] in intent_ids and row[2] == "project"}
                  | set(preview.get("role_project_ids") or []))
    choices = _discovery_choices(db)
    if any(choice[3] == 1 and (scoped is None or ident in scoped) for ident, choice in choices.items()):
        raise RigsmithError("Native role selection changed during release reconciliation; review it before continuing")
    if _check_schema(db):
        if db.execute("SELECT 1 FROM native_role_operations WHERE COALESCE(state, '') NOT IN "
                      "('completed', 'cancelled') LIMIT 1").fetchone():
            raise RigsmithError("Interrupted native role operation requires recovery before release publication")
        owners = {row[0] for row in db.execute("SELECT DISTINCT project_id FROM native_role_receipts")}
        if (scoped is None and owners) or (scoped is not None and owners & scoped):
            raise RigsmithError("Native role ownership changed during release reconciliation; review it before continuing")


def _check_role_transition_registry(db, preview: dict, journal: dict) -> None:
    from .native_role_lifecycle import _check_schema, _check_transition_link_schema

    roles = preview.get("role_entries", [])
    if not roles:
        _require_no_unhandled_roles(db, preview)
        return
    if (journal.get("id") is None or any(entry["conflicts"] for entry in roles)
            or journal.get("preview", {}).get("revision") != preview.get("revision")):
        raise RigsmithError("Native role release review is not applicable")
    choices = _discovery_choices(db)
    reviewed = {entry["project_id"]: entry for entry in roles}
    if any(choices.get(ident) != entry.get("choice") for ident, entry in reviewed.items()):
        raise RigsmithError("Project role selection changed during release reconciliation")
    scoped = None if preview.get("intent_ids") is None else (
        {row[3] for row in preview["ownership"]["intents"]
         if row[0] in preview["intent_ids"] and row[2] == "project"}
        | set(preview.get("role_project_ids") or []))
    enabled = {ident for ident, choice in choices.items()
               if choice[3] == 1 and (scoped is None or ident in scoped)}
    if enabled != set(reviewed):
        raise RigsmithError("Native role project selection changed during release reconciliation")
    if not _check_schema(db):
        return
    owners = {row[0] for row in db.execute("SELECT DISTINCT project_id FROM native_role_receipts")}
    if (scoped is None and not owners <= enabled) or (scoped is not None and not (owners & scoped) <= enabled):
        raise RigsmithError("Native role ownership has no reviewed project selection")
    pending = db.execute("SELECT id, project_id, after_state FROM native_role_operations "
                         "WHERE COALESCE(state, '') NOT IN ('completed', 'cancelled')").fetchall()
    if pending and not _check_transition_link_schema(db):
        raise RigsmithError("Unlinked native role operations require inspection")
    for operation_id, project_id, encoded in pending:
        try:
            after = json.loads(encoded)
            link = db.execute("SELECT transition_id, review_revision FROM native_role_transition_links WHERE operation_id=?",
                              (operation_id,)).fetchone()
            role = reviewed[project_id]["preview"]
            if (project_id not in journal.get("role_attempted", []) or project_id in journal.get("role_completed", [])
                    or not isinstance(after, dict) or after.get("transition_id") != journal["id"]
                    or link != (journal["id"], role["revision"]) or after.get("review_revision") != role["revision"]):
                raise ValueError("unreviewed pending role operation")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RigsmithError("Pending native role operation differs from the release review") from exc


def _check_transition_registry(manager: Manager, preview: dict, state: dict, journal: dict | None = None) -> None:
    database = manager.root / "state.db"
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            choices = _discovery_choices(db)
            if journal is None:
                _require_no_unhandled_roles(db, preview)
            else:
                _check_role_transition_registry(db, preview, journal)
    else:
        choices = {}
    for entry in preview["entries"]:
        if "discovery_choice" in entry and choices.get(entry["project_id"]) != entry["discovery_choice"]:
            raise RigsmithError("Project discovery choices changed during release reconciliation")
    previous = {row[0]: tuple(row) for row in preview["ownership"]["intents"]}
    current = {row[0]: tuple(row) for row in state["intents"]}
    if preview["intent_ids"] is None:
        removed = ({entry["id"] for entry in preview["entries"] if not entry["conflicts"]}
                   if preview["deactivate"] and _pointer_hash(manager) is None else set())
        if set(current) - set(previous) or set(previous) - set(current) - removed:
            raise RigsmithError("Native registration set changed during release reconciliation")
    for entry in preview["entries"]:
        if entry["conflicts"] and previous.get(entry["id"]) != current.get(entry["id"]):
            raise RigsmithError("A retained native registration changed during release reconciliation")


@contextmanager
def _guard_release_journal(manager: Manager, journal: dict):
    """Hold the exact reviewed journal while the active pointer is changed."""
    from .native_paths import guard_existing_directory, guard_owned_file

    expected = digest(json_bytes(journal))
    with guard_existing_directory(manager.root, prevent_replacement=True) as parent:
        with guard_owned_file(parent, "native-release-operation.json", expected,
                              allow_delete=False, prevent_replacement=True) as held:
            def verify() -> None:
                held["verify"]()
                current = pending_transition(manager)
                if current is None or digest(json_bytes(current)) != expected:
                    raise RigsmithError("Native release journal changed during pointer publication")

            verify()
            yield verify
            verify()


def _publish_reviewed_pointer(manager: Manager, journal: dict) -> None:
    preview = journal["preview"]
    state = _state(manager)
    _check_transition_registry(manager, preview, state, journal)
    existing = {row[0] for row in state["intents"]}
    with ExitStack() as guards:
        held = []
        user_checks = []
        role_checks = []
        for entry in preview["entries"]:
            if entry["conflicts"]:
                continue
            if entry.get("user_skill_observation") is not None:
                from .project_discovery import guard_observed_user_skills

                observation = entry["user_skill_observation"]
                user_checks.append(guards.enter_context(guard_observed_user_skills(Path(observation["root"]), observation)))
            if (preview["deactivate"] and _pointer_hash(manager) is None and entry["id"] not in existing
                    and not any(intent == entry["id"] for intent, _ in state["consumers"])):
                # An interruption may occur after deactivation deleted intents.
                root = Path(entry["preview"]["preview"]["root"])
                for recorded in _completed_actions(manager, journal["id"], entry["id"]).values():
                    _verify_completed_copy(manager, root, *recorded)
                continue
            fresh = _plan_entry(manager, entry, preview["release"], preview["projected_releases"], journal["id"])
            held.extend(_verify_completed_entry(manager, entry, fresh, journal["id"], guards))
        if preview.get("role_entries"):
            from .native_role_lifecycle import guard_completed_transition_roles

            # A reservation under a missing profiles directory would deny writes
            # to the journal and pointer in its parent. Release the creation
            # handle before the role guards reserve the individual overrides.
            if any(entry["preview"]["projection"]["settings"].get("profile_snapshot") is None
                   for entry in preview["role_entries"]):
                with guard_or_create_directory(manager.root / "profiles"):
                    pass
            for entry in preview["role_entries"]:
                if entry["conflicts"] or entry["project_id"] not in journal.get("role_completed", []):
                    raise RigsmithError("Native role release reconciliation is incomplete")
                role_checks.append(guards.enter_context(
                    guard_completed_transition_roles(manager, journal["id"], entry["preview"])))
        current_hash = _pointer_hash(manager)
        switching = current_hash == preview["before_hash"] and preview["before_hash"] != preview["after_hash"]
        active = manager.root / "active.json"
        prepared_routers = None
        if switching:
            if active.exists():
                if not journal.get("active_backup"):
                    journal["active_backup"] = manager.backup(active)
                    atomic_write(_journal_path(manager), json_bytes(journal))
                _verify_pointer_backup(manager, journal)
            if preview["deactivate"]:
                _check_transition_registry(manager, preview, _state(manager), journal)
                prepared_routers = manager._prepare_deactivate_routers()
            else:
                manager._activation_inputs(preview["release"], None, None, None, check_following_components=None)
        restore_binding = journal.get("restore_backup")
        verify_restore = (guards.enter_context(_guard_restore_backup(manager, preview, restore_binding))
                          if restore_binding is not None else None)
        # Hold the verified package handles and the registry's write lock
        # while changing the active pointer. The durable journal remains the
        # recovery boundary if the filesystem write and SQLite commit diverge.
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if _state(manager) != state or _pointer_hash(manager) != current_hash:
                raise RigsmithError("Native ownership or active pointer changed before release publication")
            choices = _discovery_choices(db)
            _check_role_transition_registry(db, preview, journal)
            if restore_binding is not None:
                _check_restore_backup(db, manager, preview, restore_binding, verify_restore)
            if ((journal.get("router_cleanup") or {}).get("state") == "completed"
                    and not _router_cleanup_receipt_in_db(db, journal)):
                raise RigsmithError("Completed router cleanup has no matching transaction receipt; inspect recovery")
            for entry in preview["entries"]:
                if "discovery_choice" in entry and choices.get(entry["project_id"]) != entry["discovery_choice"]:
                    raise RigsmithError("Project discovery choices changed before release publication")
            for guard in held:
                _verify_held_tree(guard["directories"], guard["files"])
            for verify in user_checks:
                verify()
            if switching and preview["deactivate"]:
                db.execute("CREATE TABLE IF NOT EXISTS native_router_cleanup_receipts "
                           "(transition_id TEXT PRIMARY KEY, preview_revision TEXT NOT NULL, items_hash TEXT NOT NULL)")
                _validate_router_cleanup_schema(db)
                journal["router_cleanup"] = {"state": "started", "items": [
                    {"target": item["target"], "path": item["path"], "action": item["action"],
                     "before": item["before"], "after": digest(item["after"]) if item["after"] is not None else None,
                     "backup": item["backup"]} for item in prepared_routers]}
                atomic_write(_journal_path(manager), json_bytes(journal))
            with ExitStack() as pointer_guards:
                verify_journal = (pointer_guards.enter_context(_guard_release_journal(manager, journal))
                                  if role_checks or restore_binding is not None else None)
                for verify_role in role_checks:
                    verify_role(db)
                if restore_binding is not None:
                    _check_restore_backup(db, manager, preview, restore_binding, verify_restore)
                if switching:
                    if preview["deactivate"]:
                        manager._deactivate_routers(_db=db, _prepared=prepared_routers)
                        active.unlink()
                    else:
                        atomic_write(active, preview["pointer_text"].encode("utf-8"))
                if _pointer_hash(manager) != preview["after_hash"]:
                    raise RigsmithError("Active pointer publication is incomplete")
                for verify in user_checks:
                    verify()
                for verify_role in role_checks:
                    verify_role(db)
                if restore_binding is not None:
                    _check_restore_backup(db, manager, preview, restore_binding, verify_restore)
                if verify_journal:
                    verify_journal()
                if preview["deactivate"]:
                    for entry in preview["entries"]:
                        if entry["conflicts"]:
                            continue
                        if db.execute("SELECT 1 FROM native_skill_consumers WHERE intent_id=?", (entry["id"],)).fetchone():
                            raise RigsmithError("Native removal requires review")
                        if "discovery_choice" in entry and choices.get(entry["project_id"]) != entry["discovery_choice"]:
                            raise RigsmithError("Project discovery choices changed during deactivation")
                        choice = entry.get("discovery_choice")
                        if choice is not None and choice[4] == 1:
                            continue
                        db.execute("DELETE FROM native_skill_policies WHERE intent_id=?", (entry["id"],))
                        db.execute("DELETE FROM native_skill_intents WHERE id=?", (entry["id"],))
                if prepared_routers is not None:
                    db.execute("INSERT INTO native_router_cleanup_receipts VALUES (?, ?, ?)",
                               (journal["id"], preview["revision"], digest(json_bytes(journal["router_cleanup"]["items"]))))
        if prepared_routers is not None:
            journal["router_cleanup"]["state"] = "completed"
            atomic_write(_journal_path(manager), json_bytes(journal))
    _verify_pointer_backup(manager, journal)


def _settle_router_cleanup(manager: Manager, journal: dict) -> None:
    """Finish only a cleanup already committed with the reviewed pointer."""
    if (journal.get("router_cleanup") or {}).get("state") == "started":
        if not _router_cleanup_receipt(manager, journal):
            raise RigsmithError("Router deactivation was interrupted; inspect the recorded router paths, "
                                "backups, integration receipts and PATH registration before recovery")
        if _pointer_hash(manager) != journal["preview"]["after_hash"]:
            raise RigsmithError("The active pointer changed after router cleanup; inspect deactivation recovery")
        journal["router_cleanup"]["state"] = "completed"
        atomic_write(_journal_path(manager), json_bytes(journal))


def _finish_transition(manager: Manager, journal: dict, *, _retain_journal: bool = False) -> dict:
    preview = journal["preview"]
    if preview.get("role_disabled_ids") and not _retain_journal:
        raise RigsmithError("Scoped role removal must remain bound to its project removal operation")
    if _retain_journal and not preview.get("role_disabled_ids"):
        raise RigsmithError("Only a scoped project removal may retain its release journal")
    path = _journal_path(manager)
    _settle_router_cleanup(manager, journal)
    if ((journal.get("router_cleanup") or {}).get("state") == "completed"
            and _pointer_hash(manager) != preview["after_hash"]):
        raise RigsmithError("The active pointer changed after router cleanup; inspect deactivation recovery")
    if _pointer_hash(manager) not in {preview["before_hash"], preview["after_hash"]}:
        raise RigsmithError("Active release pointer changed during native reconciliation")
    manager.verify_release(preview["release"])
    _check_transition_registry(manager, preview, _state(manager), journal)
    # The pointer changes only after all approved copy operations complete.
    # Recovery after a switch checks the result and finalizes the journal.
    if not journal.get("ready"):
        if _pointer_hash(manager) != preview["before_hash"]:
            raise RigsmithError("Active release changed before native reconciliation completed")
        for entry in preview["entries"]:
            if entry["id"] in journal["completed"] or entry["conflicts"]:
                continue
            with ExitStack() as scopes:
                verify_user = None
                if entry.get("user_skill_observation") is not None:
                    from .project_discovery import guard_observed_user_skills

                    observation = entry["user_skill_observation"]
                    verify_user = scopes.enter_context(guard_observed_user_skills(Path(observation["root"]), observation))
                fresh = _plan_entry(manager, entry, preview["release"], preview["projected_releases"], journal["id"])
                _check_reviewed_entry(manager, entry, fresh, journal["id"], attempted=entry["id"] in journal["attempted"])
                if entry["id"] not in journal["attempted"]:
                    journal["attempted"].append(entry["id"])
                    atomic_write(path, json_bytes(journal))
                apply_registration(manager, fresh)
                if verify_user:
                    verify_user()
                journal["completed"].append(entry["id"])
                atomic_write(path, json_bytes(journal))
        if preview.get("role_entries"):
            from .native_role_lifecycle import resume_transition_role_batch

            for entry in preview["role_entries"]:
                ident = entry["project_id"]
                if ident in journal.get("role_completed", []):
                    continue
                if entry["conflicts"]:
                    raise RigsmithError("Native role conflicts block release reconciliation")
                if ident not in journal.setdefault("role_attempted", []):
                    journal["role_attempted"].append(ident)
                    atomic_write(path, json_bytes(journal))
                resume_transition_role_batch(manager, journal["id"], entry["preview"])
                journal.setdefault("role_completed", []).append(ident)
                atomic_write(path, json_bytes(journal))
        journal["ready"] = True
        atomic_write(path, json_bytes(journal))

    _publish_reviewed_pointer(manager, journal)
    report = {"id": journal["id"], "state": "completed", "release": preview["release"],
              "out_of_sync": [{"intent_id": entry["id"], "client": entry["client"], "scope": entry["scope"],
                               "project": entry["project"], "conflicts": entry["conflicts"]}
                              for entry in preview["entries"] if entry["conflicts"]],
              "retained": [{"intent_id": entry["id"], "skill": action["name"],
                            "root": entry["preview"]["preview"]["root"]}
                           for entry in preview["entries"] if "preview" in entry
                           for action in entry["preview"]["preview"]["actions"] if action["status"] == "STALE"]}
    if preview.get("role_entries"):
        with ExitStack() as guards:
            role_checks = []
            if preview.get("role_entries"):
                from .native_role_lifecycle import guard_completed_transition_roles

                role_checks = [guards.enter_context(guard_completed_transition_roles(
                    manager, journal["id"], entry["preview"])) for entry in preview["role_entries"]]
            verify_journal = (guards.enter_context(_guard_release_journal(manager, journal))
                              if role_checks else None)
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                _check_role_transition_registry(db, preview, journal)
                if ((journal.get("router_cleanup") or {}).get("state") == "completed"
                        and not _router_cleanup_receipt_in_db(db, journal)):
                    raise RigsmithError("Router cleanup receipt changed before finalization")
                if _pointer_hash(manager) != preview["after_hash"]:
                    raise RigsmithError("Active pointer changed before finalization")
                for verify_role in role_checks:
                    verify_role(db)
                if verify_journal:
                    verify_journal()
                if not _retain_journal:
                    atomic_write(manager.root / "native-release-status.json", json_bytes(report))
        if not _retain_journal:
            path.unlink()
    elif (journal.get("router_cleanup") or {}).get("state") == "completed":
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            _check_role_transition_registry(db, preview, journal)
            if not _router_cleanup_receipt_in_db(db, journal) or _pointer_hash(manager) != preview["after_hash"]:
                raise RigsmithError("Router cleanup receipt or active pointer changed before finalization")
            atomic_write(manager.root / "native-release-status.json", json_bytes(report))
            path.unlink()
    else:
        atomic_write(manager.root / "native-release-status.json", json_bytes(report))
        path.unlink()
    return report


def _apply_empty_transition(manager: Manager, preview: dict, restore_binding: dict | None = None) -> dict:
    """Preserve the ordinary pointer behavior when no registration opted in."""
    from contextlib import nullcontext
    from .native_paths import reserve_absent_file

    active = manager.root / "active.json"
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if preview["deactivate"]:
        raise RigsmithError("Deactivation requires a durable release journal")
    if preview["before_hash"] != preview["after_hash"]:
        if active.exists():
            manager.backup(active)
    if database.exists() and not database.is_file():
        raise RigsmithError("Native registration database is not a regular file")
    has_database = database.is_file()
    if has_database:
        guard = closing(sqlite3.connect(database, timeout=30))
    elif os.name == "nt":
        guard = reserve_absent_file(database, allow_sibling_writes=True)
    else:
        guard = nullcontext(None)
    with ExitStack() as guards:
        verify_restore = (guards.enter_context(_guard_restore_backup(manager, preview, restore_binding))
                          if restore_binding is not None else None)
        db = guards.enter_context(guard)
        if has_database:
            db.execute("BEGIN IMMEDIATE")
            _require_no_unhandled_roles(db, preview)
            if restore_binding is not None:
                _check_restore_backup(db, manager, preview, restore_binding, verify_restore)
        elif restore_binding is not None:
            raise RigsmithError("Active pointer backup registry is unavailable")
        elif db is not None:
            db()
        if _pointer_hash(manager) != preview["before_hash"]:
            raise RigsmithError("Active release changed since preview")
        if preview["before_hash"] != preview["after_hash"]:
            if preview["deactivate"]:
                active.unlink()
            else:
                atomic_write(active, preview["pointer_text"].encode("utf-8"))
        if _pointer_hash(manager) != preview["after_hash"]:
            raise RigsmithError("Active pointer publication is incomplete")
        if restore_binding is not None:
            _check_restore_backup(db, manager, preview, restore_binding, verify_restore)
        if db is not None and not has_database:
            db()
    return {"id": None, "state": "completed", "release": preview["release"], "out_of_sync": [], "retained": []}


def apply_release_transition(manager: Manager, reviewed: dict, *, accept_incomplete: bool = False,
                             _restore_backup: dict | None = None) -> dict:
    """Revalidate a reviewed transition and persist it before native writes."""
    with manager.lock():
        if type(accept_incomplete) is not bool:
            raise RigsmithError("Native incomplete synchronization acceptance must be explicit")
        if reviewed.get("role_disabled_ids"):
            raise RigsmithError("Scoped role removal requires a durable project removal operation")
        if _restore_backup is not None:
            _restore_backup = json.loads(json.dumps(_restore_backup))
            _validate_restore_backup(manager, reviewed, _restore_backup)
        if not reviewed["deactivate"] and reviewed["before_hash"] != reviewed["after_hash"]:
            manager._activation_inputs(reviewed["release"], None, None, None, check_following_components=None)
        fresh = plan_release_transition(manager, reviewed["release"], pointer=reviewed["pointer"],
                                        deactivate=reviewed["deactivate"], pointer_text=reviewed["pointer_text"],
                                        intent_ids=reviewed.get("intent_ids"),
                                        role_project_ids=reviewed.get("role_project_ids"))
        if fresh["revision"] != reviewed.get("revision"):
            raise RigsmithError("Native release transition changed since preview; review a new plan")
        if any(entry["conflicts"] for entry in fresh["role_entries"]):
            raise RigsmithError("Native role conflicts block release transition; review the role preview")
        if not fresh["entries"] and not fresh["role_entries"] and not fresh["deactivate"]:
            return _apply_empty_transition(manager, fresh, _restore_backup)
        if fresh["incompatible_archive"]:
            raise RigsmithError("Candidate predates native lifecycle management. Remove native registrations before switching.")
        if _restore_backup is not None:
            require_restore_journal_support(manager, fresh)
        if any(entry["conflicts"] for entry in fresh["entries"]):
            if fresh["role_entries"]:
                raise RigsmithError("Native skill conflicts block role reconciliation; resolve them before switching")
            if not accept_incomplete:
                details = " | ".join(f"{entry['client']} {entry['project'] or entry['scope']}: "
                                    + ", ".join(entry["conflicts"]) for entry in fresh["entries"] if entry["conflicts"])
                raise RigsmithError("Native registration conflicts block release transition. Review the native preview. " + details)
        if (fresh["entries"] or fresh["role_entries"]) and (manager.root / "bin" / "rigsmith.py").is_file():
            from .cli import launcher
            launcher(manager)
        initialize_registration_schema(manager)
        # Preserve the old explicit subset policy before any partial update
        # changes its resolved selection.
        with manager.connect() as db:
            for entry in fresh["entries"]:
                db.execute("INSERT OR IGNORE INTO native_skill_policies VALUES (?, ?, ?)",
                           (entry["id"], json.dumps(entry["selection"], sort_keys=True), int(entry["cleanup"])))
        journal = {"schema_version": 1, "id": uuid.uuid4().hex, "preview": fresh,
                   "completed": [], "attempted": [], "ready": False,
                   "role_attempted": [], "role_completed": [],
                   "accept_incomplete": bool(accept_incomplete)}
        if _restore_backup is not None:
            journal["restore_backup"] = _restore_backup
            journal["restore_revision"] = digest(json_bytes({"preview": fresh["revision"], "backup": _restore_backup}))
        atomic_write(_journal_path(manager), json_bytes(journal))
        return _finish_transition(manager, journal)


def recover_release_transition(manager: Manager) -> list[dict]:
    """Resume a prepared release transition after native operation recovery."""
    with manager.lock():
        journal = pending_transition(manager)
        if journal:
            _settle_router_cleanup(manager, journal)
        state = _state(manager)
        results = recover_registration(manager) if state["pending"] else []
        if _state(manager)["pending"]:
            if journal:
                results.append({"id": journal["id"], "state": "needs_review", "kind": "native-release"})
            return results
        if journal:
            results.append(_finish_transition(manager, journal))
        return results


def has_native_registrations(manager: Manager) -> bool:
    state = _state(manager)
    database = manager.root / "state.db"
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            choices = _discovery_choices(db)
    else:
        choices = {}
    roles = _role_registry(manager)
    return bool(state["intents"] or state["destinations"] or state["pending"] or pending_transition(manager)
                or any(choice[3] == 1 for choice in choices.values()) or roles["receipts"] or roles["pending"])


def disable_registration(manager: Manager, reviewed: dict) -> dict:
    """Remove a reviewed copy registration and its opt-in after owned cleanup."""
    if (reviewed.get("skills") != [] or reviewed.get("requested_strategy") not in {"auto", "copy"}
            or reviewed.get("preview", {}).get("remove_stale") is not True):
        raise RigsmithError("Review an empty copy selection with cleanup to disable the registration")
    with manager.lock():
        if reviewed.get("intent_id") is None:
            fresh = plan_registration(manager, client=reviewed["client"], scope=reviewed["scope"],
                                      project=Path(reviewed["project"]) if reviewed["project"] else None,
                                      skills=[], strategy=reviewed["requested_strategy"], remove_stale=True)
            if fresh["revision"] != reviewed.get("revision"):
                raise RigsmithError("Native removal changed since preview; review a new plan")
            return {"intent_id": None, "operations": []}
        result = apply_registration(manager, reviewed)
        intent_id = result["intent_id"]
        with manager.connect() as db:
            if db.execute("SELECT 1 FROM native_skill_consumers WHERE intent_id=?", (intent_id,)).fetchone():
                raise RigsmithError("Native registration still owns destinations; review cleanup")
            db.execute("DELETE FROM native_skill_policies WHERE intent_id=?", (intent_id,))
            db.execute("DELETE FROM native_skill_intents WHERE id=?", (intent_id,))
        return result


def _project_native_intents(manager: Manager, project: Path, state: dict) -> list[tuple]:
    project_rows = [row for row in state["intents"] if row[2] == "project"]
    if not project_rows:
        return []
    database = manager.root / "state.db"
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        project_id = manager._live_identity(db, project)
    key = manager._path_key(project)
    matches = [row for row in project_rows if manager._path_key(row[4]) == key]
    if any(row[3] == project_id and manager._path_key(row[4]) != key for row in project_rows) and project_id:
        raise RigsmithError("Native registration requires reviewed project relocation before changing or uninstalling the project")
    if any(row[3] != project_id for row in matches):
        raise RigsmithError("Native registration project identity changed; review the registered destination")
    return matches


def plan_project_removal(manager: Manager, project: Path) -> list[dict]:
    """Preview native ownership cleanup while the project identity is intact."""
    project = manager._checked_project_path(project)
    state = _state(manager)
    if pending_transition(manager) or state["pending"]:
        raise RigsmithError("Recover native operations before uninstalling the project")
    entries = _project_native_intents(manager, project, state)
    return [plan_registration(manager, client=row[1], scope="project", project=project,
                              skills=[], strategy=row[6], remove_stale=True) for row in entries]


def plan_project_role_removal(manager: Manager, project: Path, *, _project_removal_id: str | None = None) -> dict | None:
    """Expose owned role cleanup before project removal can release identity."""
    project = manager._checked_project_path(project)
    database = manager.root / "state.db"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        ident = manager._live_identity(db, project)
        choices = _discovery_choices(db)
    registry = _role_registry(manager)
    if registry["pending"]:
        raise RigsmithError("Recover native role operations before uninstalling the project")
    matching = [item for item in registry["receipts"] if item["project_id"] == ident
                or manager._path_key(item["project_path"]) == manager._path_key(project)]
    if not matching:
        return None
    choice = choices.get(ident)
    if (not ident or choice is None or choice[1] != str(project) or choice[3] != 1
            or any(item["project_id"] != ident or item["project_path"] != str(project) for item in matching)):
        raise RigsmithError("Native role ownership has no verified enabled project choice; inspect recovery")
    pointer = manager.active()
    transition = plan_release_transition(manager, pointer["release"], pointer=pointer, intent_ids=[],
                                         role_project_ids=[ident], role_disabled_ids=[ident],
                                         _project_removal_id=_project_removal_id)
    entry = transition["role_entries"][0]
    preview = entry.get("preview")
    conflicts = list(entry["conflicts"])
    if transition["incompatible_archive"]:
        conflicts.append("Active release cannot recover native role removal")
    conflicts.append("Native role project removal requires lifecycle integration before uninstall")
    return {"preview": preview, "transition": transition, "conflicts": conflicts}


def remove_project_registrations(manager: Manager, project: Path) -> list[dict]:
    with manager.lock():
        if plan_project_role_removal(manager, project) is not None:
            raise RigsmithError("Native role project removal requires lifecycle integration before uninstall")
        plans = plan_project_removal(manager, project)
        if any(_conflicts(plan) for plan in plans):
            raise RigsmithError("Native project cleanup has unresolved conflicts; review the native removal preview")
        return [disable_registration(manager, plan) for plan in plans]


def refresh_registrations(manager: Manager, reviewed: dict | None = None, *,
                          accept_incomplete: bool = False) -> dict:
    """Retry reconciliation for the active release, including profile drift."""
    with manager.lock():
        if accept_incomplete and reviewed is None:
            raise RigsmithError("Review the native refresh before accepting incomplete synchronization")
        pointer = manager.active()
        preview = reviewed or plan_release_transition(manager, pointer["release"], pointer=pointer,
                                                      pointer_text=(manager.root / "active.json").read_bytes().decode("utf-8"))
        if reviewed is None and preview.get("role_entries"):
            raise RigsmithError("Review the native role refresh preview before applying it")
        if preview.get("pointer") != pointer or preview.get("deactivate"):
            raise RigsmithError("Native refresh preview does not match the active release")
        return apply_release_transition(manager, preview, accept_incomplete=accept_incomplete)


def plan_profile_refresh(manager: Manager, *, project: Path | None = None,
                         settings: dict | None = None, profile: dict | None = None,
                         allow_conflicts: bool = False) -> dict | None:
    """Preflight a prospective project selection or custom profile change."""
    state = _state(manager)
    if pending_transition(manager) or state["pending"]:
        raise RigsmithError("Recover native operations before changing project profiles")
    intents = []
    settings_overrides = {}
    profile_overrides = {}
    rows = (_project_native_intents(manager, manager._checked_project_path(project), state)
            if project is not None else state["intents"])
    for row in rows:
        if row[2] != "project":
            continue
        path = Path(row[4])
        if project is not None:
            if manager._path_key(path) != manager._path_key(project):
                continue
            if settings is not None:
                settings_overrides[row[4]] = settings
        elif profile is not None:
            current = manager.project_settings(path)
            if current.get("profile_snapshot") or current["profile"] != profile["id"]:
                continue
            profile_overrides[profile["id"]] = profile
        intents.append(row[0])
    database = manager.root / "state.db"
    if database.is_file():
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            choices = _discovery_choices(db)
    else:
        choices = {}
    role_ids = []
    # Never let an orphaned receipt turn a scoped project edit into an
    # untracked profile change. Existing projects without receipts stay legacy.
    if project is not None or profile is not None:
        for receipt in _role_registry(manager)["receipts"]:
            path = Path(receipt["project_path"])
            if project is not None and manager._path_key(path) != manager._path_key(project):
                continue
            choice = choices.get(receipt["project_id"])
            if choice is None or choice[3] != 1 or choice[1] != str(path):
                if profile is not None:
                    current = manager.project_settings(path)
                    if current.get("profile_snapshot") or current["profile"] != profile["id"]:
                        continue
                raise RigsmithError("Role ownership has no verified project choice; inspect recovery before changing settings")
    for ident, choice in choices.items():
        if choice[3] != 1:
            continue
        path = Path(choice[1])
        if project is not None:
            if manager._path_key(path) != manager._path_key(project):
                continue
            if settings is not None:
                settings_overrides[choice[1]] = settings
        elif profile is not None:
            current = manager.project_settings(path)
            if current.get("profile_snapshot") or current["profile"] != profile["id"]:
                continue
            profile_overrides[profile["id"]] = profile
        role_ids.append(ident)
    if not intents and not role_ids:
        return None
    pointer = manager.active()
    preview = plan_release_transition(manager, pointer["release"], pointer=pointer, intent_ids=intents,
                                      settings_overrides=settings_overrides, profile_overrides=profile_overrides,
                                      role_project_ids=sorted(role_ids))
    if not allow_conflicts:
        if preview["incompatible_archive"]:
            raise RigsmithError("Active release cannot recover the reviewed registration changes")
        if any(entry["conflicts"] for entry in preview["role_entries"]):
            raise RigsmithError("Native role conflicts block the profile change; review project ownership")
        if any(entry["conflicts"] for entry in preview["entries"]):
            raise RigsmithError("Native skill conflicts block the profile change; review registration status")
    return preview


def plan_project_native_changes(manager: Manager, project: Path, wanted: dict | None, *,
                                _project_removal_id: str | None = None) -> dict | None:
    """Expose native changes alongside the ordinary project file preview."""
    from .project_removal import pending_project_removal

    removal = pending_project_removal(manager)
    if removal is not None and removal["id"] != _project_removal_id:
        raise RigsmithError("A project removal requires recovery before planning project changes")
    if wanted is None:
        plans = plan_project_removal(manager, project)
        roles = plan_project_role_removal(manager, project, _project_removal_id=_project_removal_id)
        if not plans and roles is None:
            return None
        return {"registrations": plans, "role_removal": roles["preview"] if roles else None,
                "role_transition": roles["transition"] if roles else None,
                "conflicts": ([conflict for plan in plans for conflict in _conflicts(plan)]
                              + (roles["conflicts"] if roles else []))}
    if "project.json" in wanted:
        preview = plan_profile_refresh(manager, project=project, settings=json.loads(wanted["project.json"]), allow_conflicts=True)
        if preview:
            return {"transition": preview, "registrations": [entry["preview"] for entry in preview["entries"] if entry.get("preview")],
                    "conflicts": ([conflict for entry in preview["entries"] + preview["role_entries"]
                                   for conflict in entry["conflicts"]]
                                  + (["Active release cannot recover the native transition"] if preview["incompatible_archive"] else []))}
    return None


def registration_status(manager: Manager) -> dict:
    """Report current drift, retained artifacts or a pending release operation."""
    from .project_discovery import inspect_fresh_installs

    first_installs = inspect_fresh_installs(manager)
    from .project_removal import pending_project_removal, project_removal_next_action

    removal = pending_project_removal(manager)
    if removal:
        return {"state": "pending", "project_removals": [{"id": removal["id"],
                "project": removal["review"]["project"], "state": removal["state"],
                "next_action": project_removal_next_action(removal)}],
                "first_installs": first_installs}
    journal = pending_transition(manager)
    if journal:
        return {"state": "pending", "id": journal["id"], "release": journal["preview"]["release"],
                "completed": journal["completed"], "preview": journal["preview"], "first_installs": first_installs,
                "router_cleanup": journal.get("router_cleanup")}
    state = _state(manager)
    if state["pending"]:
        return {"state": "pending", "operations": state["pending"], "first_installs": first_installs}
    if first_installs:
        return {"state": "pending", "first_installs": first_installs}
    if _pointer_hash(manager) is None:
        return {"state": "inactive", "ownership": state,
                "last_transition": read_json(manager.root / "native-release-status.json")}
    pointer = manager.active()
    try:
        preview = plan_release_transition(manager, pointer["release"], pointer=pointer)
    except (RigsmithError, OSError, ValueError, KeyError, TypeError) as exc:
        return {"state": "out_of_sync", "error": str(exc), "ownership": state}
    rows = {row[0]: row for row in preview["ownership"]["destinations"]}
    drift = []
    registrations = []
    for entry in preview["entries"]:
        state = "synchronized"
        if entry["conflicts"]:
            drift.append(entry)
            state = "conflict" if entry.get("preview") else "unavailable"
        else:
            registration = entry["preview"]["preview"]
            root = Path(registration["root"])
            for action in registration["actions"]:
                key = manager._path_key(root / action["name"])
                row = rows.get(key)
                if (action["status"] != "KEEP" or not row or row[5] != entry["effective_release"]
                        or (entry["id"], key) not in preview["ownership"]["consumers"]):
                    drift.append(entry)
                    state = "stale"
                    break
        registrations.append({"id": entry["id"], "client": entry["client"], "scope": entry["scope"],
                              "project": entry["project"], "state": state, "strategy": entry["strategy"],
                              "release": entry.get("effective_release"), "selection": entry["selection"],
                              "destinations": [row[0] for row in rows.values() if (entry["id"], row[0]) in preview["ownership"]["consumers"]]})
    role_registrations = []
    for entry in preview["role_entries"]:
        role_plan = entry.get("preview")
        if entry["conflicts"] or role_plan is None:
            role_state = "conflict" if role_plan is not None else "unavailable"
        elif (preview["incompatible_archive"] or any(action["action"] != "KEEP"
                or action["receipt"]["release"] != role_plan["release"] for action in role_plan["actions"])):
            role_state = "stale"
        else:
            role_state = "synchronized"
        if role_state != "synchronized":
            drift.append(entry)
        role_registrations.append({"project_id": entry["project_id"], "project": entry["project"],
                                   "state": role_state, "release": role_plan["release"] if role_plan else None,
                                   "conflicts": entry["conflicts"]})
    return {"state": "out_of_sync" if drift else "synchronized", "preview": preview,
            "registrations": registrations, "role_registrations": role_registrations,
            "last_transition": read_json(manager.root / "native-release-status.json")}


def plan_native_repair(manager: Manager, intent_id: str) -> dict:
    """Identify missing owned packages that can be explicitly republished."""
    pointer = manager.active()
    preview = plan_release_transition(manager, pointer["release"], pointer=pointer, intent_ids=[intent_id])
    entry = preview["entries"][0]
    registration = entry.get("preview", {}).get("preview", {})
    root = Path(registration["root"]) if registration else None
    missing = []
    for action in registration.get("actions", []):
        if action["owned"] is None or action["observed"] != {"kind": "missing"}:
            continue
        key = manager._path_key(root / action["name"])
        consumers = [intent for intent, destination in preview["ownership"]["consumers"] if destination == key]
        if consumers == [intent_id]:
            missing.append({"name": action["name"], "destination": key})
    return {"preview": preview, "missing": missing}


def apply_native_repair(manager: Manager, reviewed: dict, *, confirm_missing: bool = False) -> dict:
    """Preserve edited/foreign artifacts; forget only reviewed absent copies."""
    with manager.lock():
        intent_id = reviewed["preview"]["intent_ids"][0]
        fresh = plan_native_repair(manager, intent_id)
        if (fresh["preview"]["revision"] != reviewed["preview"].get("revision")
                or fresh["missing"] != reviewed["missing"]):
            raise RigsmithError("Native repair changed since preview; review a new plan")
        if fresh["missing"] and confirm_missing is not True:
            raise RigsmithError("Explicitly approve republishing the missing owned packages")
        entry = fresh["preview"]["entries"][0]
        if set(entry["conflicts"]) - {item["name"] for item in fresh["missing"]}:
            raise RigsmithError("Resolve the other native registration conflicts before repairing missing packages")
        if fresh["missing"]:
            initialize_registration_schema(manager)
            expected = {row[0]: tuple(row) for row in fresh["preview"]["ownership"]["destinations"]}
            root = Path(entry["preview"]["preview"]["root"])
            with manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                for item in fresh["missing"]:
                    key, name = item["destination"], item["name"]
                    prior = db.execute("SELECT * FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()
                    consumers = db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?",
                                           (key,)).fetchall()
                    if prior != expected[key] or consumers != [(intent_id,)] or inspect_destination(root, name) != {"kind": "missing"}:
                        raise RigsmithError(f"Missing native copy changed during repair: {name}")
                    db.execute("INSERT INTO native_skill_repairs VALUES (?, ?, ?, ?, ?)",
                               (uuid.uuid4().hex, intent_id, key, json.dumps(prior, sort_keys=True), fresh["preview"]["revision"]))
                    db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?", (intent_id, key))
                    db.execute("DELETE FROM native_skill_destinations WHERE destination_key=?", (key,))
        # The original desired selection and policy survive forgetting the
        # missing receipt. A failure here is retryable as an ordinary refresh.
        pointer = manager.active()
        return refresh_registrations(manager, plan_release_transition(manager, pointer["release"], pointer=pointer,
                                                                      intent_ids=[intent_id]))


def plan_native_migration(manager: Manager, **selection) -> dict:
    """Correlate legacy receipts with a normal non-adopting registration preview."""
    from scripts import legacy_installer

    registration = plan_registration(manager, **selection)
    root = Path(registration["preview"]["root"])
    selected = set(registration["skills"])
    legacy_roots = [root]
    if registration["scope"] == "user":
        legacy_root = manager.home / legacy_installer.TARGETS[registration["client"]]["skills"]
        if manager._path_key(legacy_root) != manager._path_key(root):
            legacy_roots.append(legacy_root)
    observations = []
    for prior_root in legacy_roots[1:]:
        for name in sorted(selected):
            try:
                observed = inspect_destination(prior_root, name)
            except (RigsmithError, OSError) as exc:
                observed = {"kind": "unsafe", "reason": str(exc)}
            if observed != {"kind": "missing"}:
                observations.append({"path": str(prior_root / name), "observed": observed})
    legacy_error = None
    try:
        legacy_plan = manager.legacy_plan()
    except (legacy_installer.HarnessError, RigsmithError, OSError, ValueError) as exc:
        legacy_plan = []
        legacy_error = str(exc)
    legacy = []
    if registration["scope"] == "user":
        for action in legacy_plan:
            path = manager.home / action["path"]
            if action["target"] == registration["client"] and any(path.is_relative_to(prior_root)
                    and path.relative_to(prior_root).parts[0] in selected for prior_root in legacy_roots):
                legacy.append(action)
    return {"registration": registration, "legacy_cleanup": legacy, "legacy_plan": legacy_plan,
            "legacy_observations": observations, "legacy_error": legacy_error,
            "legacy_preserve": sorted(f"{action['target']}:{action['path']}" for action in legacy_plan
                                     if action not in legacy or action["status"] == "CONFLICT_REMOVE"),
            "requires_review": bool(legacy or observations or legacy_error or _conflicts(registration))}


def plan_native_action(manager: Manager, action: str, *, client: str = "codex", scope: str = "user",
                       project: Path | None = None, skills: list[str] | None = None,
                       strategy: str = "copy", intent_id: str | None = None) -> dict:
    """Common reviewed managed-copy operations for the CLI and dashboard."""
    from .project_removal import pending_project_removal

    if pending_project_removal(manager):
        raise RigsmithError("A project removal requires recovery before planning native changes")
    if strategy != "copy":
        raise RigsmithError("Only the managed-copy native strategy is supported")
    if pending_transition(manager):
        raise RigsmithError("Recover the native release transition before planning")
    if action in {"publish", "remove", "migrate"}:
        if intent_id is not None or (scope == "project" and skills is not None) or (action == "remove" and skills is not None):
            raise RigsmithError("Only user publication accepts an explicit skill subset")
        selection = {"client": client, "scope": scope, "project": project,
                     "skills": [] if action == "remove" else skills, "strategy": strategy, "remove_stale": True}
        if action == "migrate":
            migration = plan_native_migration(manager, **selection)
            conflicts = [migration["legacy_error"]] if migration["legacy_error"] else []
            registration = migration["registration"]
            owned = [Path(registration["preview"]["root"]) / item["name"] for item in registration["preview"]["actions"] if item["owned"]]
            if any((manager.home / item["path"]).is_relative_to(root) for item in migration["legacy_cleanup"] for root in owned):
                conflicts.append("Legacy receipts overlap existing native ownership; review the ownership conflict")
            return {"action": action, "revision": digest(json_bytes(migration)), "preview": migration,
                    "conflicts": conflicts}
        preview = plan_registration(manager, **selection)
        return {"action": action, "revision": preview["revision"], "preview": preview,
                "conflicts": _conflicts(preview)}
    if action not in {"refresh", "repair"} or project is not None or skills is not None or client != "codex" or scope != "user":
        raise RigsmithError("Invalid native action or selection")
    if intent_id is not None and (not isinstance(intent_id, str) or not any(
            row[0] == intent_id for row in _state(manager)["intents"])):
        raise RigsmithError("Unknown native registration intent")
    if action == "repair":
        if intent_id is None:
            raise RigsmithError("Repair requires a registration intent")
        repair = plan_native_repair(manager, intent_id)
        conflicts = repair["preview"]["entries"][0]["conflicts"]
        return {"action": action, "revision": repair["preview"]["revision"], "preview": repair,
                "conflicts": sorted(set(conflicts) - {item["name"] for item in repair["missing"]})}
    pointer = manager.active()
    preview = plan_release_transition(manager, pointer["release"], pointer=pointer,
                                      pointer_text=(manager.root / "active.json").read_bytes().decode("utf-8"),
                                      intent_ids=[intent_id] if intent_id else None)
    return {"action": action, "revision": preview["revision"], "preview": preview,
            "conflicts": [conflict for entry in preview["entries"] + preview.get("role_entries", [])
                          for conflict in entry["conflicts"]]}


def apply_native_action(manager: Manager, reviewed: dict) -> dict:
    """Apply a reviewed operation via the existing guarded lifecycle engine."""
    from .project_discovery import inspect_fresh_installs
    from .project_removal import pending_project_removal

    with manager.lock():
        if pending_project_removal(manager):
            raise RigsmithError("A project removal requires recovery before changing native registrations")
        if inspect_fresh_installs(manager):
            raise RigsmithError("A first-install operation needs recovery before changing native registrations")
        if pending_transition(manager):
            raise RigsmithError("Recover the native release transition before applying")
        if reviewed["conflicts"]:
            raise RigsmithError("Resolve native registration conflicts and review a new preview")
        action, preview = reviewed["action"], reviewed["preview"]
        if action == "publish":
            return apply_registration(manager, preview)
        if action == "remove":
            return disable_registration(manager, preview)
        if action == "repair":
            return apply_native_repair(manager, preview, confirm_missing=True)
        if action == "refresh":
            return refresh_registrations(manager, preview)
        if action == "migrate":
            registration = preview["registration"]
            fresh = plan_native_action(manager, "migrate", client=registration["client"], scope=registration["scope"],
                                       project=Path(registration["project"]) if registration["project"] else None,
                                       skills=registration["selection_request"])
            if fresh["revision"] != reviewed["revision"]:
                raise RigsmithError("Legacy migration changed since preview; review a new plan")
            manager.apply_legacy(preview["legacy_plan"], set(preview["legacy_preserve"]))
            return {"cleaned": preview["legacy_cleanup"], "next": "Review native publication after migration"}
        raise RigsmithError("Unknown native action")


def project_native_backups(db) -> dict:
    """Read stable backup provenance, including earlier lifecycle journals."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    result = {}
    if "native_skill_project_backups" in tables:
        result.update({row[0]: row[1:] for row in db.execute("SELECT * FROM native_skill_project_backups")})
    if "native_skill_operations" in tables:
        for before_json, after_json, backup in db.execute("SELECT before_state, after_state, backup FROM native_skill_operations "
                                                          "WHERE backup IS NOT NULL AND action IN ('UPDATE','REMOVE')"):
            before, after = json.loads(before_json), json.loads(after_json)
            context = after.get("context", {})
            if context.get("scope") != "project" or context.get("actual_strategy") != "copy":
                continue
            for relative, backup_id in json.loads(backup).items():
                name = f"{before['leaf']}/{relative}"
                origin = str(Path(before["parent"]).joinpath(*_safe_parts(name)))
                evidence = (context["project_id"], name, origin)
                if result.setdefault(backup_id, evidence) != evidence:
                    raise RigsmithError(f"Conflicting native backup provenance: {backup_id}")
    return result


def plan_project_role_relocation(manager: Manager, db, old: Path, new: Path,
                                 project_id: str | None, identity_match: bool, role_enabled: bool) -> dict | None:
    """Review role receipt paths while the moved files retain their identities."""
    from .native_role_lifecycle import _check_schema, _matches_held_receipt, _receipt, _RECEIPT_COLUMNS
    from .native_paths import guard_existing_directory, guard_owned_file

    if not _check_schema(db):
        return None
    rows = db.execute("SELECT " + ", ".join(_RECEIPT_COLUMNS) +
                      " FROM native_role_receipts ORDER BY destination, project_id, role_id").fetchall()
    selected = [row for row in rows if row[0] == project_id or manager._path_key(row[1]) == manager._path_key(old)]
    if not selected and not role_enabled:
        return None
    if selected and not role_enabled:
        raise RigsmithError("Native role ownership has no enabled project choice; inspect recovery")
    if (not identity_match or not project_id or any(row[0] != project_id or row[1] != str(old) for row in selected)):
        raise RigsmithError("Native role relocation requires verified project identity continuity")
    if pending_transition(manager) or db.execute("SELECT 1 FROM native_role_operations WHERE COALESCE(state, '') "
                                               "NOT IN ('completed', 'cancelled') LIMIT 1").fetchone():
        raise RigsmithError("Recover native role operations before relocating a project")
    receipts = dict(db.execute("SELECT path, hash FROM receipts WHERE scope=?", (str(old),)))
    project_receipts = {name: receipts.get(name) for name in ("project.json", "RIGSMITH.md")}
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
           for value in project_receipts.values()):
        raise RigsmithError("Native role relocation requires intact project ownership receipts")
    with ExitStack() as guards:
        config = guards.enter_context(guard_existing_directory(new / ".rigsmith", prevent_replacement=True))
        for name, expected in project_receipts.items():
            guards.enter_context(guard_owned_file(config, name, expected, allow_delete=False, prevent_replacement=True))
    roles = []
    new_root = new / ".codex" / "agents"
    for row in selected:
        receipt = _receipt(row, project_id, old)
        name = receipt["role_id"]
        target = new_root / f"{name}.toml"
        key = manager._path_key(target)
        if any(other[0] != project_id and manager._path_key(other[3]) == key for other in rows):
            raise RigsmithError("Native role relocation destination already has ownership")
        if not _matches_held_receipt(new_root, target.name, receipt):
            raise RigsmithError(f"Native role changed or is unavailable during relocation: {name}")
        roles.append({"receipt": receipt, "target": str(target)})
    return {"project_id": project_id, "old": str(old), "new": str(new),
            "project_receipts": project_receipts, "roles": roles}


def apply_project_role_relocation(manager: Manager, db, native: dict, guards: ExitStack) -> None:
    """Retarget role receipts under the relocation registry transaction."""
    from .native_paths import guard_existing_directory, guard_owned_file

    config = guards.enter_context(guard_existing_directory(Path(native["new"]) / ".rigsmith", prevent_replacement=True))
    current = dict(db.execute("SELECT path, hash FROM receipts WHERE scope=?", (native["new"],)))
    for name, expected in native["project_receipts"].items():
        if current.get(name) != expected:
            raise RigsmithError("Project ownership changed during native role relocation")
        guards.enter_context(guard_owned_file(config, name, expected, allow_delete=False, prevent_replacement=True))
    parent = None
    if native["roles"]:
        parent = guards.enter_context(guard_existing_directory(Path(native["new"]) / ".codex" / "agents",
                                                               prevent_replacement=True))
    for item in native["roles"]:
        receipt, target = item["receipt"], Path(item["target"])
        held = guards.enter_context(guard_owned_file(parent, target.name, receipt["hash"], allow_delete=False,
                                                     prevent_replacement=True))
        info = target.lstat()
        if ([str(info.st_dev), str(info.st_ino)] != receipt["identity"]
                or list(held["identity"]) != receipt["handle_identity"]):
            raise RigsmithError("Native role identity changed during relocation")
        changed = db.execute("UPDATE native_role_receipts SET project_path=?, destination=? "
                             "WHERE project_id=? AND role_id=? AND project_path=? AND destination=? "
                             "AND release_id=? AND content_hash=? AND file_dev=? AND file_ino=?",
                             (native["new"], str(target), receipt["project_id"], receipt["role_id"], native["old"],
                              receipt["destination"], receipt["release"], receipt["hash"], *receipt["identity"]) ).rowcount
        if changed != 1:
            raise RigsmithError("Native role ownership changed during relocation")
        held["verify"]()


def plan_project_native_relocation(manager: Manager, db, old: Path, new: Path,
                                   project_id: str | None, identity_match: bool) -> dict | None:
    """Review native ownership within the existing relocation transaction."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_skill_intents'").fetchone():
        return None
    intents = db.execute("SELECT * FROM native_skill_intents WHERE scope='project' ORDER BY id").fetchall()
    selected = [row for row in intents if row[3] == project_id or manager._path_key(row[4]) == manager._path_key(old)]
    linked_backups = {backup_id: link for backup_id, link in project_native_backups(db).items() if link[0] == project_id}
    if not selected and not linked_backups:
        return None
    if not identity_match or any(row[3] != project_id or manager._path_key(row[4]) != manager._path_key(old) for row in selected):
        raise RigsmithError("Native relocation requires verified continuity of the registered project identity")
    if pending_transition(manager) or db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone():
        raise RigsmithError("Recover native operations before relocating a project")
    old_root, new_root = old / ".agents" / "skills", new / ".agents" / "skills"
    ids = {row[0] for row in selected}
    destinations = []
    rows = db.execute("SELECT * FROM native_skill_destinations ORDER BY destination_key").fetchall()
    operations = db.execute("SELECT action,before_state,after_state,backup FROM native_skill_operations "
                            "WHERE state='completed' ORDER BY rowid DESC").fetchall()
    publications = {}
    backups = []
    for action, before_json, after_json, _ in operations:
        before, after = json.loads(before_json), json.loads(after_json)
        context = after.get("context", {})
        if context.get("project_id") != project_id or context.get("scope") != "project":
            continue
        leaf = before["leaf"]
        if action in {"CREATE", "UPDATE"}:
            publications.setdefault(leaf, after)
    for backup_id, (_, relative, origin) in sorted(linked_backups.items()):
        original = old_root.joinpath(*_safe_parts(relative))
        target = new_root.joinpath(*_safe_parts(relative))
        record = db.execute("SELECT original,stored,hash FROM backups WHERE id=?", (backup_id,)).fetchone()
        if (not record or manager._path_key(record[0]) != manager._path_key(original)
                or manager._backup_integrity_error(record[1], record[2], origin)):
            raise RigsmithError(f"Native project backup requires review: {backup_id}")
        backups.append({"id": backup_id, "original": record[0], "target": str(target), "project_id": project_id,
                        "relative": relative, "origin": origin, "stored": record[1], "hash": record[2]})
    for row in rows:
        key, parent, leaf, scope, owner, _, _, _, strategy, identity, _ = row
        consumers = {item[0] for item in db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))}
        if owner != project_id and not consumers & ids:
            continue
        if (scope != "project" or owner != project_id or not consumers or not consumers <= ids or strategy != "copy"
                or manager._path_key(parent) != manager._path_key(old_root) or key != manager._path_key(old_root / leaf)):
            raise RigsmithError("Native project ownership is inconsistent; review before relocation")
        target_key = manager._path_key(new_root / leaf)
        if any(other[0] == target_key and other[0] != key for other in rows):
            raise RigsmithError("Native relocation destination already has ownership")
        owned = json.loads(identity)
        published = publications.get(leaf)
        if not published:
            raise RigsmithError(f"Native copy lacks verified publication evidence: {leaf}")
        with _guard_owned_copy(new_root, leaf, owned) as held:
            _verify_published_identity(held, published, leaf)
        destinations.append({"key": key, "target_key": target_key, "parent": str(new_root),
                             "leaf": leaf, "identity": owned, "publication": published,
                             "consumers": sorted(consumers)})
    return {"intents": sorted(ids), "destinations": destinations, "backups": backups}


def apply_project_native_relocation(manager: Manager, db, native: dict, new: Path, guards: ExitStack) -> None:
    """Rekey native receipts while the verified moved objects remain held."""
    for item in native["destinations"]:
        held = guards.enter_context(_guard_owned_copy(Path(item["parent"]), item["leaf"], item["identity"]))
        _verify_published_identity(held, item["publication"], item["leaf"])
        db.execute("UPDATE native_skill_consumers SET destination_key=? WHERE destination_key=?",
                   (item["target_key"], item["key"]))
        db.execute("UPDATE native_skill_destinations SET destination_key=?, parent=? WHERE destination_key=?",
                   (item["target_key"], item["parent"], item["key"]))
    for intent in native["intents"]:
        db.execute("UPDATE native_skill_intents SET project_path=? WHERE id=?", (str(new), intent))
    for backup in native["backups"]:
        if manager._backup_integrity_error(backup["stored"], backup["hash"], backup["origin"]):
            raise RigsmithError(f"Native backup changed during relocation: {backup['id']}")
        initialize_project_backup_schema(db)
        db.execute("UPDATE backups SET original=? WHERE id=?", (backup["target"], backup["id"]))
        db.execute("INSERT OR IGNORE INTO native_skill_project_backups VALUES (?, ?, ?, ?)",
                   (backup["id"], backup["project_id"], backup["relative"], backup["origin"]))
