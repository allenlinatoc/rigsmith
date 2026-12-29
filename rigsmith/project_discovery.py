"""Read-only discovery previews for a first project installation."""

import json
import os
import re
import sqlite3
import stat
import uuid
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from .core import ROUTERS, RigsmithError, check_path, digest, json_bytes
from .native_paths import (guard_existing_directory, guard_inspection_root, guard_owned_file,
                           watch_directory_changes)
from .native_roles import _paths_overlap, preview_project_roles
from .native_skills import (_native_root_state, _read_checked_file, _safe_parts, codex_user_skill_root,
                            plan_copy_destinations, plan_registration, verified_packages)


def _skill_name(data: bytes) -> str | None:
    try:
        lines = data.decode("utf-8").splitlines()
        if not lines or lines[0] != "---":
            return None
        end = lines.index("---", 1)
    except (UnicodeError, ValueError):
        return None
    names = [line.partition(":")[2].strip() for line in lines[1:end] if re.match(r"^name\s*:", line)]
    if len(names) != 1:
        return None
    name = names[0]
    if name.startswith(("'", '"')):
        if len(name) < 2 or name[-1] != name[0]:
            return None
        name = name[1:-1]
    return name if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) else None


def _observe_skills(root: Path, scope: str, *, root_exists: bool) -> dict:
    """Inspect skill names without following links or writing native roots."""
    check_path(Path(root.anchor), root)
    state = _native_root_state(root)
    records = []
    if not root_exists:
        return {"scope": scope, "root": str(root), "state": state, "entries": records}
    if not root.is_dir():
        raise RigsmithError(f"Native skill root is not a directory: {root}")
    def visit(directory: Path, expected: os.stat_result) -> None:
        if len(records) >= 10000:
            raise RigsmithError(f"Native skill discovery exceeds the inspection limit: {root}")
        with guard_existing_directory(directory, prevent_replacement=True) as held:
            observed = directory.lstat()
            if (observed.st_dev, observed.st_ino) != (expected.st_dev, expected.st_ino):
                raise RigsmithError(f"Native directory changed during inspection: {directory}")
            scan(directory)
            held["verify"]()

    def scan(directory: Path) -> None:
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))
        if len({entry.name.casefold() for entry in children}) != len(children):
            raise RigsmithError(f"Case-colliding native skill entries: {directory}")
        for entry in children:
            path = Path(entry.path)
            info = path.lstat()
            relative = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                records.append({"path": relative, "kind": "uninspectable", "name": None,
                                "identity": [str(info.st_dev), str(info.st_ino)]})
            elif stat.S_ISDIR(info.st_mode):
                records.append({"path": relative, "kind": "directory" if info.st_ino else "uninspectable", "name": None,
                                "identity": [str(info.st_dev), str(info.st_ino)]})
                if info.st_ino:
                    visit(path, info)
            elif entry.name.casefold() == "skill.md":
                record = {"path": relative, "kind": "uninspectable", "name": None,
                          "identity": [str(info.st_dev), str(info.st_ino)]}
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1024 * 1024:
                    data = _read_checked_file(path, info)
                    name = _skill_name(data)
                    record.update(kind="skill" if name else "uninspectable", name=name, hash=digest(data))
                records.append(record)
            if len(records) >= 10000:
                raise RigsmithError(f"Native skill discovery exceeds the inspection limit: {root}")
    visit(root, root.lstat())
    return {"scope": scope, "root": str(root), "state": state, "entries": records}


@contextmanager
def guard_observed_user_skills(root: Path, observed: dict):
    """Hold observed skill files and detect name changes during a reviewed operation.

    This is an internal observation guard, not approval or a publication
    transaction. Name notifications detect changes; they do not block them.
    """
    if (not isinstance(observed, dict) or observed.get("scope") != "user"
            or observed.get("root") != str(root) or not isinstance(observed.get("entries"), list)):
        raise RigsmithError("Invalid observed user skill scope")
    with ExitStack() as stack:
        existing = stack.enter_context(guard_inspection_root(root))
        root_exists = existing == root
        watch = stack.enter_context(watch_directory_changes(existing, names_only=True, subtree=root_exists))
        directories = {}
        files = []
        if root_exists:
            directories[root] = stack.enter_context(guard_existing_directory(root, prevent_replacement=True))
        for entry in observed["entries"]:
            if not isinstance(entry, dict) or entry.get("kind") not in {"directory", "skill"}:
                raise RigsmithError("Cannot guard an uninspectable user skill entry")
            try:
                parts = _safe_parts(entry["path"])
                path = root.joinpath(*parts)
                info = path.lstat()
                if [str(info.st_dev), str(info.st_ino)] != entry["identity"]:
                    raise RigsmithError(f"User skill entry changed: {path}")
                if entry["kind"] == "directory":
                    directories[path] = stack.enter_context(guard_existing_directory(path, prevent_replacement=True))
                else:
                    parent = directories[path.parent]
                    held = stack.enter_context(guard_owned_file(parent, path.name, entry["hash"],
                                                               allow_delete=False, prevent_replacement=True))
                    files.append(held)
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise RigsmithError("Cannot guard the observed user skill scope") from exc

        def verify() -> None:
            watch()
            for directory in directories.values():
                directory["verify"]()
            for held in files:
                held["verify"]()
            if _observe_skills(root, "user", root_exists=root_exists) != observed:
                raise RigsmithError("User skill scope changed since review")
            watch()

        verify()
        yield verify
        verify()


def preview_fresh_project(manager, project: Path, profile_name: str, *, clients: list[str],
                          policy: str = "follow", release_id: str | None = None,
                          agents: bool | None = None, skills: bool | None = None,
                          router_only: bool = False) -> dict:
    """Review explicit first-install choices; this does not authorize or apply them."""
    return _preview_project(manager, project, profile_name, clients=clients, policy=policy,
                            release_id=release_id, agents=agents, skills=skills,
                            router_only=router_only, registered=False)


def preview_legacy_enrollment(manager, project: Path, profile_name: str, *, clients: list[str],
                              policy: str = "follow", release_id: str | None = None,
                              agents: bool | None = None, skills: bool | None = None,
                              router_only: bool = False) -> dict:
    """Review publication against an existing router without rewriting it."""
    project = manager._checked_project_path(project)
    if "codex" not in clients or router_only or (agents is False and skills is False):
        raise RigsmithError("Enrollment requires Codex and at least one publication category")
    if registered_discovery_choices(manager, project) is not None:
        raise RigsmithError("Project discovery choices already exist; inspect the current registration")
    reviewed = _preview_project(manager, project, profile_name, clients=clients, policy=policy,
                                release_id=release_id, agents=agents, skills=skills,
                                router_only=router_only, registered=True)
    binding = bind_registered_preview(manager, reviewed)
    payload = {key: value for key, value in reviewed.items() if key != "revision"}
    payload["legacy_project_id"] = binding["project_id"]
    return {**payload, "revision": digest(json_bytes(payload))}


def prepare_fresh_install(manager, reviewed: dict) -> dict:
    """Persist an unchanged first-install review before any project publication.

    Preparation does not install files or authorize an independently changed
    preview. The caller must retain this pending record until every stage has
    either been verified or explicitly recovered.
    """
    if not isinstance(reviewed, dict):
        raise RigsmithError("Invalid reviewed project discovery preview")
    try:
        payload = {key: value for key, value in reviewed.items() if key != "revision"}
        if digest(json_bytes(payload)) != reviewed["revision"]:
            raise RigsmithError("Invalid reviewed project discovery revision")
        project = manager._checked_project_path(Path(reviewed["project"]))
        installation = reviewed["installation"]
        policy = reviewed["policy"]
        release_id = installation["release"] if policy == "pinned" else None
        selection = {"clients": reviewed["clients"], "policy": policy, "release_id": release_id,
                     "agents": reviewed["agents_enabled"], "skills": reviewed["skills_enabled"],
                     "router_only": reviewed["router_only"]}
        profile = installation["profile"]
    except (KeyError, TypeError, ValueError) as exc:
        raise RigsmithError("Invalid reviewed project discovery preview") from exc

    enrollment = "legacy_project_id" in reviewed

    def verify_review() -> None:
        preview = preview_legacy_enrollment if enrollment else preview_fresh_project
        fresh = preview(manager, project, profile, **selection)
        if fresh != reviewed:
            raise RigsmithError("Project discovery changed since preview; review a new installation")
        if any(action["action"] != "CREATE" for action in (fresh["roles"] or {}).get("actions", [])):
            raise RigsmithError("Reviewed role destinations have conflicts")
        if any(action["status"] != "CREATE" for action in (fresh["skills"] or {}).get("actions", [])):
            raise RigsmithError("Reviewed skill destinations have conflicts")

    with manager.lock():
        from .project_removal import pending_project_removal

        if pending_project_removal(manager):
            raise RigsmithError("A project removal requires recovery before preparing an installation")
        verify_review()
        with manager.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS fresh_install_operations "
                       "(id TEXT PRIMARY KEY, project_key TEXT NOT NULL, project_path TEXT NOT NULL, "
                       "review_revision TEXT NOT NULL, review_json TEXT NOT NULL, state TEXT NOT NULL)")
        verify_review()
        operation_id = uuid.uuid4().hex
        key = manager._path_key(project)
        with manager.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            pending = db.execute("SELECT id FROM fresh_install_operations WHERE project_key=? AND "
                                 "state NOT IN ('completed', 'cancelled')", (key,)).fetchone()
            if pending:
                raise RigsmithError("A first-install operation already needs recovery for this project")
            state = "router_bound" if enrollment else "prepared"
            db.execute("INSERT INTO fresh_install_operations VALUES (?, ?, ?, ?, ?, ?)",
                       (operation_id, key, str(project), reviewed["revision"],
                        json.dumps(reviewed, sort_keys=True, ensure_ascii=False), state))
        return {"operation_id": operation_id, "project": str(project),
                "reviewed_revision": reviewed["revision"], "state": state}


def inspect_fresh_installs(manager) -> list[dict]:
    """Report pending first-install reviews without creating state or publishing."""
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.exists():
        return []
    if not database.is_file():
        raise RigsmithError("Project registration database is not a regular file")
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_install_operations'").fetchone():
                return []
            rows = db.execute("SELECT id, project_key, project_path, review_revision, review_json, state "
                              "FROM fresh_install_operations WHERE state NOT IN ('completed', 'cancelled') "
                              "ORDER BY id").fetchall()
        next_actions = {
            "prepared": "Install the reviewed router or cancel this unstarted preparation.",
            "installing_router": "Inspect and recover the interrupted router stage.",
            "router_bound": "Publish the reviewed skill selection.",
            "publishing_skills": "Inspect native skill recovery, then reconcile the skill stage.",
            "skills_published": "Publish the reviewed role selection.",
            "publishing_roles": "Inspect native role recovery, then reconcile the role stage.",
            "roles_published": "Verify reviewed receipts and finalize the first installation.",
        }
        result = []
        for operation_id, key, path, revision, encoded, state in rows:
            review = json.loads(encoded)
            if (not isinstance(review, dict) or review.get("project") != path
                    or manager._path_key(Path(path)) != key or review.get("revision") != revision
                    or digest(json_bytes({k: v for k, v in review.items() if k != "revision"})) != revision
                    or not re.fullmatch(r"[0-9a-f]{32}", operation_id)
                    or state not in {"prepared", "installing_router", "router_bound", "publishing_skills",
                                     "skills_published", "publishing_roles", "roles_published"}):
                raise RigsmithError("First-install recovery record is invalid; inspect it before continuing")
            result.append({"operation_id": operation_id, "project": path, "reviewed_revision": revision,
                           "state": state, "can_resume": True, "next_action": next_actions[state]})
        return result
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        raise RigsmithError("Cannot inspect first-install recovery records") from exc


def registered_discovery_choices(manager, project: Path) -> dict | None:
    """Read choices only for a currently verified project identity."""
    project = manager._checked_project_path(project)
    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        return None
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_discovery_choices'").fetchone():
                return None
            project_id = manager._live_identity(db, project)
            if not project_id:
                return None
            row = db.execute("SELECT project_path, clients, agents_enabled, skills_enabled, router_only, review_revision "
                             "FROM project_discovery_choices WHERE project_id=?", (project_id,)).fetchone()
        if row is None:
            return None
        path, encoded, agents, skills, router_only, revision = row
        clients = json.loads(encoded)
        if (manager._path_key(path) != manager._path_key(project) or not isinstance(clients, list)
                or not all(isinstance(item, str) and item in ROUTERS for item in clients)
                or len(set(clients)) != len(clients) or agents not in (0, 1) or skills not in (0, 1)
                or router_only not in (0, 1) or (router_only and (agents or skills))
                or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)):
            raise RigsmithError("Project discovery choices are invalid")
        return {"clients": clients, "agents_enabled": bool(agents), "skills_enabled": bool(skills),
                "router_only": bool(router_only), "reviewed_revision": revision}
    except (sqlite3.Error, OSError, TypeError, ValueError) as exc:
        raise RigsmithError("Cannot inspect project discovery choices") from exc


def _guard_fresh_user_scopes(stack: ExitStack, reviewed: dict) -> list:
    verify_scopes = []
    if reviewed["skills"] is not None:
        user = next(item for item in reviewed["skills"]["observed"] if item["scope"] == "user")
        verify_scopes.append(stack.enter_context(guard_observed_user_skills(Path(user["root"]), user)))
    if reviewed["roles"] is not None:
        root = Path(reviewed["roles"]["user_role_root"])
        existing = stack.enter_context(guard_inspection_root(root))
        verify_scopes.append(stack.enter_context(watch_directory_changes(existing, names_only=existing != root)))
    return verify_scopes


def cancel_unstarted_fresh_install(manager, operation_id: str) -> dict:
    """Cancel only a preparation that has not entered the router stage."""
    with manager.lock():
        matches = [item for item in inspect_fresh_installs(manager) if item["operation_id"] == operation_id]
        if len(matches) != 1 or matches[0]["state"] != "prepared":
            raise RigsmithError("First-install operation has started and requires recovery")
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state='cancelled' "
                                 "WHERE id=? AND state='prepared' AND review_revision=? AND project_path=?",
                                 (operation_id, matches[0]["reviewed_revision"], matches[0]["project"]))
            if changed.rowcount != 1:
                raise RigsmithError("First-install recovery record changed")
        return {"operation_id": operation_id, "state": "cancelled"}


def install_reviewed_router(manager, operation_id: str) -> dict:
    """Install and bind the router for a prepared first-install operation.

    Any interruption after the durable intent remains pending for inspection;
    this step does not publish roles or skills or complete the installation.
    """
    with manager.lock():
        matches = [item for item in inspect_fresh_installs(manager) if item["operation_id"] == operation_id]
        if len(matches) != 1 or matches[0]["state"] != "prepared":
            raise RigsmithError("First-install operation is not ready for router installation; inspect recovery")
        with manager.connect() as db:
            row = db.execute("SELECT review_json FROM fresh_install_operations WHERE id=? AND state='prepared'",
                             (operation_id,)).fetchone()
        if not row:
            raise RigsmithError("First-install operation changed before router installation")
        try:
            reviewed = json.loads(row[0])
            if (not isinstance(reviewed, dict) or reviewed.get("project") != matches[0]["project"]
                    or reviewed.get("revision") != matches[0]["reviewed_revision"]
                    or digest(json_bytes({k: v for k, v in reviewed.items() if k != "revision"})) != reviewed["revision"]):
                raise RigsmithError("First-install recovery record changed before router installation")
        except (TypeError, ValueError, KeyError) as exc:
            raise RigsmithError("First-install recovery record changed before router installation") from exc
        project = manager._checked_project_path(Path(reviewed["project"]))
        installation = reviewed["installation"]
        release_id = installation["release"] if reviewed["policy"] == "pinned" else None
        options = {"clients": reviewed["clients"], "policy": reviewed["policy"], "release_id": release_id,
                   "agents": reviewed["agents_enabled"], "skills": reviewed["skills_enabled"],
                   "router_only": reviewed["router_only"]}

        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            if preview_fresh_project(manager, project, installation["profile"], **options) != reviewed:
                raise RigsmithError("Project discovery changed since preview; review a new installation")
            wanted, identity = manager.installation_inputs(project, installation["profile"], reviewed["policy"], release_id)
            if identity != installation or {name: digest(data) for name, data in wanted.items()} != reviewed["router_files"]:
                raise RigsmithError("Project installation inputs changed since review")
            plan = manager.plan_project(project, wanted)
            if any(action["status"] != "CREATE" for action in plan):
                raise RigsmithError("Fresh project router destinations changed since review")
            for verify in verify_scopes:
                verify()
            with manager.connect() as db:
                changed = db.execute("UPDATE fresh_install_operations SET state='installing_router' "
                                     "WHERE id=? AND state='prepared' AND review_json=?",
                                     (operation_id, row[0]))
                if changed.rowcount != 1:
                    raise RigsmithError("First-install operation changed before router installation")
            result = manager._apply_project(project, wanted, plan, set(), _fresh_install_id=operation_id)
            if not result["complete"]:
                raise RigsmithError("First-install router is incomplete; inspect recovery")
            bound = bind_registered_preview(manager, reviewed)
            for verify in verify_scopes:
                verify()
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state='router_bound' "
                                 "WHERE id=? AND state='installing_router' AND review_json=?",
                                 (operation_id, row[0]))
            if changed.rowcount != 1:
                raise RigsmithError("First-install operation changed after router installation")
        return {"operation_id": operation_id, "project_id": bound["project_id"],
                "state": "router_bound", "reviewed_revision": reviewed["revision"]}


def recover_fresh_install_router(manager, operation_id: str) -> dict:
    """Reconcile an interrupted router stage without adopting partial files."""
    with manager.lock():
        matches = [item for item in inspect_fresh_installs(manager) if item["operation_id"] == operation_id]
        if len(matches) != 1 or matches[0]["state"] != "installing_router":
            raise RigsmithError("First-install router does not have an interrupted stage to recover")
        with manager.connect() as db:
            row = db.execute("SELECT review_json FROM fresh_install_operations WHERE id=? AND state='installing_router'",
                             (operation_id,)).fetchone()
        if not row:
            raise RigsmithError("First-install recovery record changed")
        try:
            reviewed = json.loads(row[0])
            if (not isinstance(reviewed, dict) or reviewed.get("project") != matches[0]["project"]
                    or reviewed.get("revision") != matches[0]["reviewed_revision"]
                    or digest(json_bytes({k: v for k, v in reviewed.items() if k != "revision"})) != reviewed["revision"]):
                raise RigsmithError("First-install recovery record changed")
            project = manager._checked_project_path(Path(reviewed["project"]))
        except (TypeError, ValueError, KeyError) as exc:
            raise RigsmithError("First-install recovery record changed") from exc

        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            if (project / ".rigsmith").exists():
                bound = bind_registered_preview(manager, reviewed)
                next_state = "router_bound"
                project_id = bound["project_id"]
            else:
                with manager.connect() as db:
                    pending = db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (str(project),)).fetchone()
                    receipts = db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(project),)).fetchone()
                if pending or receipts:
                    raise RigsmithError("Project router has pending operations or receipts; inspect recovery")
                installation = reviewed["installation"]
                release_id = installation["release"] if reviewed["policy"] == "pinned" else None
                fresh = preview_fresh_project(manager, project, installation["profile"], clients=reviewed["clients"],
                                              policy=reviewed["policy"], release_id=release_id,
                                              agents=reviewed["agents_enabled"], skills=reviewed["skills_enabled"],
                                              router_only=reviewed["router_only"])
                if fresh != reviewed:
                    raise RigsmithError("Project discovery changed; inspect first-install recovery")
                next_state = "prepared"
                project_id = None
            for verify in verify_scopes:
                verify()
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state=? "
                                 "WHERE id=? AND state='installing_router' AND review_json=?",
                                 (next_state, operation_id, row[0]))
            if changed.rowcount != 1:
                raise RigsmithError("First-install recovery record changed")
        return {"operation_id": operation_id, "project_id": project_id, "state": next_state}


def _first_install_review(manager, operation_id: str, state: str) -> tuple[dict, str]:
    matches = [item for item in inspect_fresh_installs(manager) if item["operation_id"] == operation_id]
    if len(matches) != 1 or matches[0]["state"] != state:
        raise RigsmithError("First-install operation is not ready for this stage; inspect recovery")
    with manager.connect() as db:
        row = db.execute("SELECT review_json FROM fresh_install_operations WHERE id=? AND state=?",
                         (operation_id, state)).fetchone()
    if not row:
        raise RigsmithError("First-install recovery record changed")
    try:
        review = json.loads(row[0])
        if (not isinstance(review, dict) or review.get("project") != matches[0]["project"]
                or review.get("revision") != matches[0]["reviewed_revision"]
                or digest(json_bytes({key: value for key, value in review.items() if key != "revision"})) != review["revision"]):
            raise RigsmithError("First-install recovery record changed")
    except (TypeError, ValueError, KeyError) as exc:
        raise RigsmithError("First-install recovery record changed") from exc
    return review, row[0]


def _verify_first_install_skills(manager, reviewed: dict, project_id: str) -> dict:
    project = manager._checked_project_path(Path(reviewed["project"]))
    fresh = plan_registration(manager, client="codex", scope="project", project=project, strategy="copy")
    expected = {action["name"]: action["desired"] for action in reviewed["skills"]["actions"]}
    actions = fresh["preview"]["actions"]
    if (fresh["project_id"] != project_id or fresh["release"] != reviewed["installation"]["release"]
            or not fresh["intent_id"] or fresh["requested_strategy"] != "copy"
            or fresh["cross_scope_conflicts"] or fresh["scope_overlaps"] or fresh["shared_mutation_conflicts"]
            or fresh["link_transition_conflicts"] or len(actions) != len(expected)
            or any(action["status"] != "KEEP" or expected.get(action["name"]) != action["desired"]
                   for action in actions)):
        raise RigsmithError("First-install skill publication is incomplete or changed; inspect recovery")
    return fresh


def _guard_reviewed_registration(stack: ExitStack, manager, reviewed: dict) -> tuple[str, object]:
    project = manager._checked_project_path(Path(reviewed["project"]))
    parent = stack.enter_context(guard_existing_directory(project / ".rigsmith", prevent_replacement=True))
    held = [stack.enter_context(guard_owned_file(parent, name, expected, allow_delete=False,
                                                  prevent_replacement=True))
            for name, expected in reviewed["router_files"].items()]

    def verify() -> str:
        info = project.lstat()
        if [str(info.st_dev), str(info.st_ino)] != reviewed["project_identity"]:
            raise RigsmithError("First-install project identity changed")
        for file in held:
            file["verify"]()
        with manager.connect() as db:
            project_id = manager._live_identity(db, project)
            pending = db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (str(project),)).fetchone()
            receipts = dict(db.execute("SELECT path, hash FROM receipts WHERE scope=?", (str(project),)))
        if (not project_id or pending or any(receipts.get(name) != expected
                                             for name, expected in reviewed["router_files"].items())):
            raise RigsmithError("First-install router identity or receipts changed")
        return project_id

    return verify(), verify


def _verify_unpublished_role_review(manager, reviewed: dict) -> None:
    if reviewed["roles"] is None:
        return
    installation = reviewed["installation"]
    release = installation["release"] if reviewed["policy"] == "pinned" else None
    fresh = preview_project_roles(manager, Path(reviewed["project"]), installation["profile"],
                                  reviewed["policy"], release)
    if fresh != reviewed["roles"]:
        raise RigsmithError("First-install role discovery changed; inspect recovery")


def publish_first_install_skills(manager, operation_id: str) -> dict:
    """Publish the reviewed complete skill packages, retaining a pending batch on failure."""
    from .native_skills import apply_registration

    with manager.lock():
        reviewed, encoded = _first_install_review(manager, operation_id, "router_bound")
        project = manager._checked_project_path(Path(reviewed["project"]))
        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            project_id, verify_registration = _guard_reviewed_registration(stack, manager, reviewed)
            bound = bind_registered_preview(manager, reviewed)
            if bound["project_id"] != project_id:
                raise RigsmithError("First-install project identity changed before skill publication")
            for verify in verify_scopes:
                verify()
            with manager.connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS fresh_install_skill_reviews "
                           "(operation_id TEXT PRIMARY KEY, skill_review_json TEXT NOT NULL)")
                db.execute("INSERT OR REPLACE INTO fresh_install_skill_reviews VALUES (?, ?)",
                           (operation_id, json.dumps(bound["skills_registration"], sort_keys=True, ensure_ascii=False)))
                changed = db.execute("UPDATE fresh_install_operations SET state='publishing_skills' "
                                     "WHERE id=? AND state='router_bound' AND review_json=?", (operation_id, encoded))
                if changed.rowcount != 1:
                    raise RigsmithError("First-install operation changed before skill publication")
            intent_id = None
            if reviewed["skills_enabled"]:
                result = apply_registration(manager, bound["skills_registration"])
                verified = _verify_first_install_skills(manager, reviewed, bound["project_id"])
                if result["intent_id"] != verified["intent_id"]:
                    raise RigsmithError("First-install skill intent changed during publication")
                intent_id = result["intent_id"]
            if verify_registration() != project_id:
                raise RigsmithError("First-install project identity changed during skill publication")
            _verify_unpublished_role_review(manager, reviewed)
            for verify in verify_scopes:
                verify()
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state='skills_published' "
                                 "WHERE id=? AND state='publishing_skills' AND review_json=?", (operation_id, encoded))
            if changed.rowcount != 1:
                raise RigsmithError("First-install operation changed after skill publication")
        return {"operation_id": operation_id, "state": "skills_published", "intent_id": intent_id}


def recover_first_install_skills(manager, operation_id: str) -> dict:
    """Resume unchanged operations from the exact reviewed skill batch."""
    from .native_skills import _commit_kept_copies, _publish_prepared_create, _replan_copy, recover_registration

    with manager.lock():
        reviewed, encoded = _first_install_review(manager, operation_id, "publishing_skills")
        project = manager._checked_project_path(Path(reviewed["project"]))
        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            project_id, verify_registration = _guard_reviewed_registration(stack, manager, reviewed)
            if not reviewed["skills_enabled"]:
                bind_registered_preview(manager, reviewed)
                next_state, intent_id = "skills_published", None
            else:
                with manager.connect() as db:
                    record = db.execute("SELECT skill_review_json FROM fresh_install_skill_reviews WHERE operation_id=?",
                                        (operation_id,)).fetchone()
                    rows = db.execute("SELECT id, action, before_state, after_state, state FROM native_skill_operations "
                                      "WHERE state IN ('prepared', 'completed')").fetchall() if db.execute(
                                          "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_skill_operations'").fetchone() else []
                if not record:
                    raise RigsmithError("First-install skill review is unavailable; inspect recovery")
                try:
                    skill_review = json.loads(record[0])
                    compact = json.dumps({key: value for key, value in skill_review.items() if key != "revision"},
                                         sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                    if (digest(compact) != skill_review["revision"] or skill_review["project_id"] != project_id
                            or skill_review["project"] != str(project) or skill_review["release"] != reviewed["installation"]["release"]
                            or skill_review["requested_strategy"] != "copy"):
                        raise ValueError("invalid skill review")
                    actions = {action["name"]: action for action in skill_review["preview"]["actions"]}
                    expected = {action["name"]: action["desired"] for action in reviewed["skills"]["actions"]}
                    if (len(actions) != len(expected) or any(action["status"] != "CREATE"
                            or expected.get(name) != action["desired"] for name, action in actions.items())):
                        raise ValueError("skill actions differ from review")
                    batch = []
                    for ident, action, before_json, after_json, state in rows:
                        before, after = json.loads(before_json), json.loads(after_json)
                        context = after["context"]
                        if context.get("revision") != skill_review["revision"]:
                            if state == "prepared":
                                raise ValueError("unrelated pending native operation")
                            continue
                        name = before["leaf"]
                        original = actions.get(name)
                        if (action != "CREATE" or original is None or before["parent"] != skill_review["preview"]["root"]
                                or before["observed"] != original["observed"] or before["owned"] != original["owned"]
                                or after["desired"] != original["desired"] or context.get("project") != str(project)
                                or context.get("project_id") != project_id or context.get("release") != skill_review["release"]
                                or context.get("skills") != skill_review["skills"] or context.get("requested_strategy") != "copy"):
                            raise ValueError("skill operation differs from review")
                        batch.append((ident, name, after, state))
                    if batch and (len(batch) != len(actions) or {item[1] for item in batch} != set(actions)
                                  or len({item[2]["context"]["intent_id"] for item in batch}) != 1):
                        raise ValueError("skill batch differs from review")
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    raise RigsmithError("First-install skill batch differs from the recorded review") from exc
                _verify_unpublished_role_review(manager, reviewed)
                for verify in verify_scopes:
                    verify()
                staged = [(ident, after) for ident, _, after, state in batch if state == "prepared"
                          and ("stage_identity" in after or after.get("phase"))]
                if (len(staged) > 1 or any(after.get("phase") not in {"publishing", "cleaning-stage", "recovery-published"}
                                            for _, after in staged)):
                    raise RigsmithError("First-install skill stage requires native recovery before resuming")
                if staged:
                    recovered = recover_registration(manager, _operation_ids={staged[0][0]})
                    if len(recovered) != 1 or recovered[0]["state"] != "completed":
                        raise RigsmithError("First-install skill stage requires native recovery before resuming")
                for ident, _, after, state in batch:
                    if state == "completed" or (staged and ident == staged[0][0]):
                        continue
                    _publish_prepared_create(manager, ident)
                if batch:
                    fresh = _replan_copy(manager, skill_review)
                    if any(action["status"] != "KEEP" for action in fresh["preview"]["actions"]):
                        raise RigsmithError("First-install skill publication is incomplete; inspect recovery")
                    _commit_kept_copies(manager, fresh)
                try:
                    bound = bind_registered_preview(manager, reviewed)
                except RigsmithError:
                    verified = _verify_first_install_skills(manager, reviewed, project_id)
                    next_state, intent_id = "skills_published", verified["intent_id"]
                else:
                    if bound["project_id"] != project_id:
                        raise RigsmithError("First-install project identity changed during recovery")
                    next_state, intent_id = "router_bound", None
            if verify_registration() != project_id:
                raise RigsmithError("First-install project identity changed during recovery")
            _verify_unpublished_role_review(manager, reviewed)
            for verify in verify_scopes:
                verify()
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state=? "
                                 "WHERE id=? AND state='publishing_skills' AND review_json=?",
                                 (next_state, operation_id, encoded))
            if changed.rowcount != 1:
                raise RigsmithError("First-install operation changed during skill recovery")
        return {"operation_id": operation_id, "state": next_state, "intent_id": intent_id}


def _verify_first_install_roles(manager, reviewed: dict, project_id: str) -> dict:
    from .native_role_lifecycle import plan_registered_roles

    plan = plan_registered_roles(manager, Path(reviewed["project"]))
    expected = {action["name"]: action["after"] for action in reviewed["roles"]["actions"]}
    observed = plan["observation"]
    original = reviewed["roles"]
    user = lambda items: [item for item in items if item["scope"] == "user"]
    if (plan["project_id"] != project_id or plan["release"] != reviewed["installation"]["release"]
            or observed["profile_hash"] != original["profile_hash"]
            or any(observed[key] != original[key] for key in ("user_role_root", "client_home_identity", "user_root_identity"))
            or user(observed["observed"]) != user(original["observed"])
            or len(plan["actions"]) != len(expected)
            or any(action["action"] != "KEEP" or expected.get(action["name"]) != action["after"]
                   for action in plan["actions"])):
        raise RigsmithError("First-install role publication is incomplete or changed; inspect recovery")
    return plan


def publish_first_install_roles(manager, operation_id: str) -> dict:
    """Publish the reviewed role batch and leave uncertain work pending."""
    from .native_role_lifecycle import (plan_registered_roles, prepare_role_operations,
                                        publish_staged_role_create, stage_prepared_role_create)

    with manager.lock():
        reviewed, encoded = _first_install_review(manager, operation_id, "skills_published")
        project = manager._checked_project_path(Path(reviewed["project"]))
        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            project_id, verify_registration = _guard_reviewed_registration(stack, manager, reviewed)
            if reviewed["skills_enabled"]:
                _verify_first_install_skills(manager, reviewed, project_id)
            role_plan = None
            if reviewed["agents_enabled"]:
                role_plan = plan_registered_roles(manager, project)
                if (role_plan["project_id"] != project_id or role_plan["observation"] != reviewed["roles"]
                        or any(action["action"] != "CREATE" for action in role_plan["actions"])):
                    raise RigsmithError("First-install roles changed since review")
            for verify in verify_scopes:
                verify()
            with manager.connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS fresh_install_role_reviews "
                           "(operation_id TEXT PRIMARY KEY, role_review_json TEXT NOT NULL)")
                db.execute("INSERT OR REPLACE INTO fresh_install_role_reviews VALUES (?, ?)",
                           (operation_id, json.dumps(role_plan, sort_keys=True, ensure_ascii=False)))
                changed = db.execute("UPDATE fresh_install_operations SET state='publishing_roles' "
                                     "WHERE id=? AND state='skills_published' AND review_json=?", (operation_id, encoded))
                if changed.rowcount != 1:
                    raise RigsmithError("First-install operation changed before role publication")
            operations = prepare_role_operations(manager, role_plan) if role_plan is not None else []
            for role_operation in operations:
                stage_prepared_role_create(manager, role_operation)
                publish_staged_role_create(manager, role_operation)
            if role_plan is not None:
                _verify_first_install_roles(manager, reviewed, project_id)
            if reviewed["skills_enabled"]:
                _verify_first_install_skills(manager, reviewed, project_id)
            if verify_registration() != project_id:
                raise RigsmithError("First-install project identity changed during role publication")
            for verify in verify_scopes:
                verify()
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state='roles_published' "
                                 "WHERE id=? AND state='publishing_roles' AND review_json=?", (operation_id, encoded))
            if changed.rowcount != 1:
                raise RigsmithError("First-install operation changed after role publication")
        return {"operation_id": operation_id, "state": "roles_published", "role_operations": operations}


def recover_first_install_roles(manager, operation_id: str) -> dict:
    """Resume a role batch only when its journal matches the recorded review."""
    from .native_role_lifecycle import (plan_registered_roles, publish_staged_role_create,
                                        stage_prepared_role_create)

    with manager.lock():
        reviewed, encoded = _first_install_review(manager, operation_id, "publishing_roles")
        project = manager._checked_project_path(Path(reviewed["project"]))
        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            project_id, verify_registration = _guard_reviewed_registration(stack, manager, reviewed)
            if reviewed["skills_enabled"]:
                _verify_first_install_skills(manager, reviewed, project_id)
            if not reviewed["agents_enabled"]:
                next_state = "roles_published"
            else:
                with manager.connect() as db:
                    record = db.execute("SELECT role_review_json FROM fresh_install_role_reviews WHERE operation_id=?",
                                        (operation_id,)).fetchone()
                    rows = db.execute("SELECT id, role_id, action, before_state, after_state, state "
                                      "FROM native_role_operations WHERE project_id=? AND state IN ('prepared', 'completed')",
                                      (project_id,)).fetchall() if db.execute(
                                          "SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_role_operations'").fetchone() else []
                if not record:
                    raise RigsmithError("First-install role review is unavailable; inspect recovery")
                try:
                    role_review = json.loads(record[0])
                    if (not isinstance(role_review, dict) or role_review.get("project_id") != project_id
                            or role_review.get("observation") != reviewed["roles"]
                            or digest(json_bytes({key: value for key, value in role_review.items() if key != "revision"})) != role_review["revision"]):
                        raise ValueError("invalid role review")
                    actions = {action["name"]: action for action in role_review["actions"]}
                    batch = []
                    for ident, name, action, before_json, after_json, state in rows:
                        before, after = json.loads(before_json), json.loads(after_json)
                        if after.get("review_revision") == role_review["revision"]:
                            if action != "CREATE" or before != actions.get(name) or after.get("hash") != before["after"]:
                                raise ValueError("role operation differs from review")
                            batch.append((ident, name, after, state))
                    pending_other = [row for row in rows if row[5] == "prepared" and
                                     json.loads(row[4]).get("review_revision") != role_review["revision"]]
                    if pending_other or (batch and (len(batch) != len(actions)
                            or {item[1] for item in batch} != set(actions)
                            or len({item[2].get("batch_id") for item in batch}) != 1)):
                        raise ValueError("role batch differs from review")
                except (KeyError, TypeError, ValueError) as exc:
                    raise RigsmithError("First-install role batch differs from the recorded review") from exc
                if any(state == "prepared" and not (
                        after.get("phase") in {"staged", "publishing"}
                        or (after.get("phase") == "prepared" and after.get("root_phase") in {"initial", "ready"}))
                       for _, _, after, state in batch):
                    raise RigsmithError("First-install role stage has an unrecorded identity; inspect recovery")
                for ident, _, after, state in batch:
                    if state == "completed":
                        continue
                    phase = after.get("phase")
                    if phase == "prepared" and after.get("root_phase") in {"initial", "ready"}:
                        stage_prepared_role_create(manager, ident)
                    publish_staged_role_create(manager, ident)
                plan = plan_registered_roles(manager, project)
                if not plan["actions"]:
                    _verify_first_install_roles(manager, reviewed, project_id)
                    next_state = "roles_published"
                elif (plan["project_id"] == project_id and plan["observation"] == reviewed["roles"]
                      and all(action["action"] == "CREATE" for action in plan["actions"])):
                    next_state = "skills_published"
                else:
                    _verify_first_install_roles(manager, reviewed, project_id)
                    next_state = "roles_published"
            if verify_registration() != project_id:
                raise RigsmithError("First-install project identity changed during role recovery")
            for verify in verify_scopes:
                verify()
        with manager.connect() as db:
            changed = db.execute("UPDATE fresh_install_operations SET state=? "
                                 "WHERE id=? AND state='publishing_roles' AND review_json=?",
                                 (next_state, operation_id, encoded))
            if changed.rowcount != 1:
                raise RigsmithError("First-install operation changed during role recovery")
        return {"operation_id": operation_id, "state": next_state}


def resume_first_install(manager, operation_id: str) -> dict:
    """Advance one recorded stage, retaining the pending operation until finalized."""
    with manager.lock():
        pending = [item for item in inspect_fresh_installs(manager) if item["operation_id"] == operation_id]
        if len(pending) != 1:
            raise RigsmithError("Pending first-install operation not found")
        stages = {"prepared": install_reviewed_router, "installing_router": recover_fresh_install_router,
                  "router_bound": publish_first_install_skills, "publishing_skills": recover_first_install_skills,
                  "skills_published": publish_first_install_roles, "publishing_roles": recover_first_install_roles,
                  "roles_published": finalize_first_install}
        stage = pending[0]["state"]
        if stage not in stages:
            raise RigsmithError(pending[0]["next_action"])
        return stages[stage](manager, operation_id)


def _hold_published_roles(stack, manager, reviewed: dict, project_id: str):
    from .native_role_lifecycle import _guard_profile_source

    project = Path(reviewed["project"])
    installation = reviewed["installation"]
    release = manager.release(installation["release"])
    sources = []
    if reviewed["policy"] == "follow":
        for path, reserve in ((manager.root / "active.json", False),
                              (release / "profiles" / (installation["profile"] + ".json"), False),
                              (manager.root / "profiles" / (installation["profile"] + ".json"), True)):
            sources.append(stack.enter_context(_guard_profile_source(path, reserve_absent=reserve)))
    plan = _verify_first_install_roles(manager, reviewed, project_id)
    held = []
    if plan["actions"]:
        directory = stack.enter_context(guard_existing_directory(project / ".codex" / "agents", prevent_replacement=True))
        sources.append(stack.enter_context(watch_directory_changes(directory["path"], names_only=True)))
        for action in plan["actions"]:
            name = action["name"] + ".toml"
            item = stack.enter_context(guard_owned_file(directory, name, action["after"], allow_delete=False,
                                                       prevent_replacement=True))
            info = (directory["path"] / name).lstat()
            receipt = action["receipt"]
            if ([str(info.st_dev), str(info.st_ino)] != receipt["identity"]
                    or list(item["identity"]) != receipt["handle_identity"]):
                raise RigsmithError("First-install role identity changed before finalization")
            held.append(item)

    def verify():
        for item in held:
            item["verify"]()
        for check in sources:
            check()
        if _verify_first_install_roles(manager, reviewed, project_id) != plan:
            raise RigsmithError("First-install role receipts changed before finalization")

    return verify


def finalize_first_install(manager, operation_id: str, *, replay: dict | None = None) -> dict:
    """Commit the reviewed choices and registration while both native scopes are held."""
    from .native_lifecycle import _state
    from .native_skills import _guard_owned_copy, _verify_held_tree

    with manager.lock():
        if replay is None:
            reviewed, encoded = _first_install_review(manager, operation_id, "roles_published")
        else:
            reviewed = replay
            encoded = json.dumps(reviewed, sort_keys=True, ensure_ascii=False)
        project = manager._checked_project_path(Path(reviewed["project"]))
        with ExitStack() as stack:
            stack.enter_context(guard_existing_directory(project, prevent_replacement=True))
            verify_scopes = _guard_fresh_user_scopes(stack, reviewed)
            project_id, verify_registration = _guard_reviewed_registration(stack, manager, reviewed)
            ownership = _state(manager) if reviewed["skills_enabled"] else None
            skills = _verify_first_install_skills(manager, reviewed, project_id) if reviewed["skills_enabled"] else None
            if reviewed["agents_enabled"]:
                verify_scopes.append(_hold_published_roles(stack, manager, reviewed, project_id))
            held = []
            if skills is not None:
                root = Path(skills["preview"]["root"])
                held = [stack.enter_context(_guard_owned_copy(root, action["name"], action["owned"]))
                        for action in skills["preview"]["actions"]]
            for verify in verify_scopes:
                verify()
            with manager.connect() as db:
                db.execute("CREATE TABLE IF NOT EXISTS project_discovery_choices "
                           "(project_id TEXT PRIMARY KEY, project_path TEXT NOT NULL, clients TEXT NOT NULL, "
                           "agents_enabled INTEGER NOT NULL, skills_enabled INTEGER NOT NULL, router_only INTEGER NOT NULL, "
                           "review_revision TEXT NOT NULL)")
                db.execute("BEGIN IMMEDIATE")
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if not reviewed["agents_enabled"] and "native_role_receipts" in tables and db.execute(
                        "SELECT 1 FROM native_role_receipts WHERE project_id=?", (project_id,)).fetchone():
                    raise RigsmithError("Native role ownership appeared during first installation; inspect recovery")
                intents = (db.execute("SELECT id FROM native_skill_intents WHERE project_id=?", (project_id,)).fetchall()
                           if "native_skill_intents" in tables else [])
                if intents != ([(skills["intent_id"],)] if skills is not None else []):
                    raise RigsmithError("Native skill ownership changed during first installation; inspect recovery")
                if skills is not None and _state(manager) != ownership:
                    raise RigsmithError("First-install skill receipts changed before completion")
                for tree in held:
                    _verify_held_tree(tree["directories"], tree["files"])
                for verify in verify_scopes:
                    verify()
                expected = (project_id, str(project), json.dumps(reviewed["clients"], sort_keys=True),
                            int(reviewed["agents_enabled"]), int(reviewed["skills_enabled"]),
                            int(reviewed["router_only"]), reviewed["revision"])
                if replay is None:
                    db.execute("INSERT INTO project_discovery_choices VALUES (?, ?, ?, ?, ?, ?, ?)", expected)
                    changed = db.execute("UPDATE fresh_install_operations SET state='completed' "
                                         "WHERE id=? AND state='roles_published' AND review_json=?", (operation_id, encoded))
                    if changed.rowcount != 1:
                        raise RigsmithError("First-install operation changed during finalization")
                if (verify_registration() != project_id or db.execute(
                        "SELECT * FROM project_discovery_choices WHERE project_id=?", (project_id,)).fetchone() != expected
                        or not db.execute("SELECT 1 FROM fresh_install_operations WHERE id=? AND state='completed' "
                                          "AND review_json=? AND review_revision=? AND project_path=?",
                                          (operation_id, encoded, reviewed["revision"], str(project))).fetchone()):
                    raise RigsmithError("First-install operation changed during finalization")
                for tree in held:
                    _verify_held_tree(tree["directories"], tree["files"])
                for verify in verify_scopes:
                    verify()
        return {"complete": True, "operation_id": operation_id, "project_id": project_id, "state": "completed"}


def apply_reviewed_first_install(manager, reviewed: dict) -> dict:
    """Replay an exact committed request read-only, or journal the reviewed installation."""
    with manager.lock():
        if isinstance(reviewed, dict) and isinstance(reviewed.get("revision"), str):
            project = manager._checked_project_path(Path(reviewed["project"]))
            choices = registered_discovery_choices(manager, project)
            if choices and choices["reviewed_revision"] == reviewed["revision"]:
                if (inspect_fresh_installs(manager)
                        or digest(json_bytes({key: value for key, value in reviewed.items() if key != "revision"})) != reviewed["revision"]):
                    raise RigsmithError("First-install review changed or recovery is pending")
                with manager.connect() as db:
                    matches = db.execute("SELECT id FROM fresh_install_operations WHERE project_path=? "
                                         "AND review_revision=? AND state='completed'",
                                         (str(project), reviewed["revision"])).fetchall()
                if len(matches) != 1:
                    raise RigsmithError("First-install completion record is ambiguous; inspect recovery")
                return finalize_first_install(manager, matches[0][0], replay=reviewed)
        prepared = prepare_fresh_install(manager, reviewed)
        operation_id = prepared["operation_id"]
        if prepared["state"] == "prepared":
            install_reviewed_router(manager, operation_id)
        publish_first_install_skills(manager, operation_id)
        publish_first_install_roles(manager, operation_id)
        return finalize_first_install(manager, operation_id)


def _preview_project(manager, project: Path, profile_name: str, *, clients: list[str],
                     policy: str, release_id: str | None, agents: bool | None,
                     skills: bool | None, router_only: bool, registered: bool) -> dict:
    project = manager._checked_project_path(project)
    if not project.is_dir():
        raise RigsmithError(f"Project directory does not exist: {project}")
    if (not isinstance(clients, list) or not all(isinstance(client, str) and client in ROUTERS for client in clients)
            or len(set(clients)) != len(clients)):
        raise RigsmithError("Invalid project client selection")
    if not isinstance(router_only, bool) or any(value is not None and not isinstance(value, bool)
                                                for value in (agents, skills)):
        raise RigsmithError("Invalid project publication choice")
    check_path(project, project / ".rigsmith")
    if not registered:
        if (project / ".rigsmith").exists():
            raise RigsmithError("Existing project state requires a reviewed project action")
        key = manager._path_key(project)
        if any(manager._path_key(Path(item["path"])) == key for item in manager._configured_projects(read_only=True)):
            raise RigsmithError("Existing project registration requires review before enrollment")
    selected_codex = "codex" in clients and not router_only
    if not selected_codex and (agents is True or skills is True):
        raise RigsmithError("Codex publication requires an explicitly selected project client")
    enable_agents = selected_codex and agents is not False
    enable_skills = selected_codex and skills is not False
    wanted, identity = manager.installation_inputs(project, profile_name, policy, release_id)
    settings = json.loads(wanted["project.json"])
    profile = settings.get("profile_snapshot")
    if profile is None:
        profile = manager.profiles(identity["release"]).get(profile_name)
    if not isinstance(profile, dict) or digest(json_bytes(profile)) != identity["profile_hash"]:
        raise RigsmithError("Project profile changed while preparing installation; review a new preview")

    roles = None
    if enable_agents:
        roles = preview_project_roles(manager, project, profile_name, policy, release_id)
        if roles["release"] != identity["release"] or roles["profile_hash"] != identity["profile_hash"]:
            raise RigsmithError("Project selection changed while preparing roles; review a new preview")
    skill_preview = None
    if enable_skills:
        source = verified_packages(manager, identity["release"])
        packages = {name: source["packages"][name] for name in profile["skills"]}
        root = project / ".agents" / "skills"
        user_root = codex_user_skill_root(manager)
        if _paths_overlap(root, user_root):
            raise RigsmithError("Project and user skill roots overlap; review the shared destination")
        with guard_inspection_root(root) as project_existing, guard_inspection_root(user_root) as user_existing:
            observed = [_observe_skills(root, "project", root_exists=project_existing == root),
                        _observe_skills(user_root, "user", root_exists=user_existing == user_root)]
            copy = plan_copy_destinations(root, packages, {}, nested_as_conflict=True,
                                          _guarded_inspection=True, _root_missing=project_existing != root)
        actions = []
        for action in copy["actions"]:
            name = action["name"]
            conflicts = []
            for scope in observed:
                for entry in scope["entries"]:
                    folder = Path(entry["path"]).parts[0]
                    if entry["kind"] == "uninspectable":
                        conflicts.append(f"Cannot inspect {scope['scope']} skill entry: {entry['path']}")
                    elif (entry["kind"] == "skill" and
                          (entry["name"].casefold() == name.casefold() or folder.casefold() == name.casefold())):
                        conflicts.append(f"Skill name is already visible in {scope['scope']}: {entry['path']}")
            actions.append({**action, "status": "CONFLICT" if conflicts else action["status"],
                            "discovery_conflicts": conflicts})
        skill_preview = {"root": str(root), "actions": actions, "observed": observed,
                         "warning": "The project skill directory may also be read by other clients; preserve other consumers."}
    project_info = project.stat()
    if not project_info.st_ino:
        raise RigsmithError(f"Project directory identity is unavailable: {project}")
    preview = {"project": str(project), "project_identity": [str(project_info.st_dev), str(project_info.st_ino)],
               "installation": identity, "router_files": {name: digest(data) for name, data in wanted.items()},
               "clients": sorted(clients), "policy": policy,
               "router_only": router_only, "agents_enabled": enable_agents, "skills_enabled": enable_skills,
               "publication_notice": None,
               "roles": roles, "skills": skill_preview}
    return {**preview, "revision": digest(json_bytes(preview))}


def bind_registered_preview(manager, reviewed: dict) -> dict:
    """Reconcile a first-install review with an already verified registration.

    This is a read-only intermediate check, not an authorization or a publish
    operation. Callers must revalidate under their publication transaction.
    """
    if not isinstance(reviewed, dict):
        raise RigsmithError("Invalid reviewed project discovery preview")
    try:
        revision = reviewed["revision"]
        payload = {key: value for key, value in reviewed.items() if key != "revision"}
        if not isinstance(revision, str) or digest(json_bytes(payload)) != revision:
            raise RigsmithError("Invalid reviewed project discovery revision")
        project = manager._checked_project_path(Path(reviewed["project"]))
        identity = reviewed["installation"]
        profile_name = identity["profile"]
        policy = reviewed["policy"]
        release_id = identity["release"] if policy == "pinned" else None
        clients = reviewed["clients"]
        agents = reviewed["agents_enabled"]
        skills = reviewed["skills_enabled"]
        router_only = reviewed["router_only"]
        if (not isinstance(identity, dict) or not isinstance(profile_name, str)
                or policy not in {"follow", "pinned"} or not isinstance(agents, bool)
                or not isinstance(skills, bool) or not isinstance(router_only, bool)
                or not isinstance(reviewed["router_files"], dict)):
            raise RigsmithError("Invalid reviewed project discovery preview")
    except (KeyError, TypeError, ValueError) as exc:
        raise RigsmithError("Invalid reviewed project discovery preview") from exc

    database = manager.root / "state.db"
    check_path(manager.root, database)
    if not database.is_file():
        raise RigsmithError("Project registration identity is unavailable")
    config = project / ".rigsmith"
    with guard_inspection_root(config) as existing:
        if existing != config:
            raise RigsmithError("Project registration identity is unavailable")

        def verify_registration() -> str:
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                project_id = manager._live_identity(db, project)
                if not project_id:
                    raise RigsmithError("Project registration identity must be verified before publication")
                pending = db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (str(project),)).fetchone()
                receipts = dict(db.execute("SELECT path, hash FROM receipts WHERE scope=?", (str(project),)))
            if pending:
                raise RigsmithError("An interrupted project operation needs recovery before publication")
            for name, expected in reviewed["router_files"].items():
                if name not in {"project.json", "RIGSMITH.md"} or receipts.get(name) != expected:
                    raise RigsmithError("Project registration receipts do not match the reviewed installation")
                path = config / name
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                        or info.st_nlink != 1 or digest(_read_checked_file(path, info)) != expected):
                    raise RigsmithError("Project files do not match the reviewed installation")
            if set(reviewed["router_files"]) != {"project.json", "RIGSMITH.md"}:
                raise RigsmithError("Invalid reviewed project router files")
            return project_id

        try:
            project_id = verify_registration()
            if "legacy_project_id" in reviewed:
                if (reviewed["legacy_project_id"] != project_id
                        or registered_discovery_choices(manager, project) is not None):
                    raise RigsmithError("Legacy registration changed during enrollment")
                reviewed = {k: v for k, v in reviewed.items() if k not in {"revision", "legacy_project_id"}}
                reviewed["revision"] = digest(json_bytes(reviewed))
            fresh = _preview_project(manager, project, profile_name, clients=clients, policy=policy,
                                     release_id=release_id, agents=agents, skills=skills,
                                     router_only=router_only, registered=True)
            if fresh != reviewed:
                raise RigsmithError("Project discovery changed since preview; review a new installation")
            if any(action["action"] != "CREATE" for action in (fresh["roles"] or {}).get("actions", [])):
                raise RigsmithError("Reviewed role destinations have conflicts")
            reviewed_skills = (fresh["skills"] or {}).get("actions", [])
            if any(action["status"] != "CREATE" for action in reviewed_skills):
                raise RigsmithError("Reviewed skill destinations have conflicts")
            registration = None
            if skills:
                registration = plan_registration(manager, client="codex", scope="project", project=project,
                                                 strategy="copy", _guarded_inspection=True)
                if (registration["project_id"] != project_id or registration["release"] != identity["release"]
                        or registration["intent_id"] is not None or registration["cross_scope_conflicts"]
                        or registration["scope_overlaps"] or registration["shared_mutation_conflicts"]
                        or registration["link_transition_conflicts"]):
                    raise RigsmithError("Native registration does not match the reviewed installation")
                projected = [{key: action[key] for key in ("name", "status", "observed", "owned", "desired")}
                             for action in reviewed_skills]
                if projected != registration["preview"]["actions"]:
                    raise RigsmithError("Native skill payloads changed since the project preview")
            final = _preview_project(manager, project, profile_name, clients=clients, policy=policy,
                                     release_id=release_id, agents=agents, skills=skills,
                                     router_only=router_only, registered=True)
            if final != reviewed:
                raise RigsmithError("Project discovery changed during registration binding")
            if registration is not None:
                final_registration = plan_registration(manager, client="codex", scope="project", project=project,
                                                       strategy="copy", _guarded_inspection=True)
                if final_registration != registration:
                    raise RigsmithError("Native registration changed during project discovery binding")
            if verify_registration() != project_id:
                raise RigsmithError("Project registration changed during discovery binding")
        except (KeyError, TypeError, ValueError, sqlite3.Error, OSError) as exc:
            raise RigsmithError("Cannot verify the reviewed project registration") from exc
    return {"project_id": project_id, "reviewed_revision": revision, "skills_registration": registration}
