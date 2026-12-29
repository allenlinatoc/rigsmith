"""Loopback-only HTTP interface for the Rigsmith management engine."""

from __future__ import annotations

import json
import os
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import secrets
import sqlite3
import subprocess
import sys
import threading
import webbrowser

from rigsmith.core import Manager, RigsmithError, ROUTERS, json_bytes, requires_review
from rigsmith.native_lifecycle import (apply_native_action, plan_native_action, plan_project_native_changes,
                                       plan_release_transition, registration_status)


STATIC = Path(__file__).parent / "static"
_PROJECT_REMOVAL_WEB_VERSION = 2


def make_server(manager: Manager, port: int = 8765, *, restartable: bool = False) -> ThreadingHTTPServer:
    token = secrets.token_urlsafe(32)
    operation_lock = threading.Lock()
    plans = {}

    def save_plan(record):
        if len(plans) >= 128:
            plans.pop(next(iter(plans)))
        plan_id = secrets.token_urlsafe(24)
        plans[plan_id] = record
        return plan_id

    def take_plan(plan_id, kinds):
        if not isinstance(plan_id, str) or plan_id not in plans or plans[plan_id][0] not in kinds:
            raise RigsmithError("Preview is missing, expired or belongs to a different operation")
        return plans.pop(plan_id)
    try:
        server_release = manager.active()["release"]
    except RigsmithError:
        server_release = None

    def runtime_state():
        try:
            active_release = manager.active()["release"]
        except RigsmithError:
            active_release = None
        return {"server_release": server_release, "active_release": active_release, "pid": os.getpid(),
                "restart_required": active_release != server_release}

    def integration_states():
        states = []
        for target in ROUTERS:
            try:
                states.append({"target": target, **manager.router_state(target)})
            except (RigsmithError, OSError) as exc:
                states.append({"target": target, "error": str(exc)})
        return states

    def requested_project(body):
        value = body.get("project")
        if not isinstance(value, str) or not value.strip():
            raise RigsmithError("Enter an absolute project directory")
        project = Path(value).expanduser()
        if not project.is_absolute():
            raise RigsmithError("Enter an absolute project directory")
        return project

    def optional_path(body, name):
        value = body.get(name)
        if value is None or value == "":
            return None
        if not isinstance(value, str) or not value.strip():
            raise RigsmithError(f"Enter an absolute {name} path")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise RigsmithError(f"Enter an absolute {name} path")
        return path

    def relocation_inputs(body):
        old = optional_path(body, "old")
        candidate = optional_path(body, "candidate")
        roots = body.get("search_roots", [])
        if not isinstance(roots, list) or len(roots) > 32:
            raise RigsmithError("Provide at most 32 search directories")
        paths = []
        for value in roots:
            path = optional_path({"search directory": value}, "search directory")
            if path is None:
                raise RigsmithError("Enter an absolute search directory")
            paths.append(path)
        return old, candidate, paths

    class Handler(BaseHTTPRequestHandler):
        def send_data(self, status, data, content_type="application/json; charset=utf-8", cookie=False):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
            if cookie:
                self.send_header("Set-Cookie", f"rigsmith={token}; HttpOnly; SameSite=Strict; Path=/")
            self.end_headers()
            self.wfile.write(data)

        def authorized(self):
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
                found = cookies.get("rigsmith")
                return bool(found and secrets.compare_digest(found.value, token))
            except (ValueError, KeyError):
                return False

        def do_GET(self):
            host = self.headers.get("Host", "")
            if host != f"127.0.0.1:{self.server.server_port}":
                self.send_error(403)
                return
            files = {"/": ("index.html", "text/html; charset=utf-8"),
                     "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                     "/styles.css": ("styles.css", "text/css; charset=utf-8")}
            if self.path in files:
                name, content_type = files[self.path]
                self.send_data(200, (STATIC / name).read_bytes(), content_type, self.path == "/")
                return
            if not self.authorized():
                self.send_error(403)
                return
            try:
                url = urlsplit(self.path)
                if url.path == "/api/release-profiles":
                    query = parse_qs(url.query, keep_blank_values=True)
                    if set(query) != {"release"} or len(query["release"]) != 1:
                        raise RigsmithError("Provide one release hash")
                    release_id = query["release"][0]
                    manager.verify_release(release_id)
                    self.send_data(200, json_bytes(manager.profiles(release_id)))
                    return
                endpoints = {"/api/projects": manager.project_views, "/api/profiles": manager.profiles,
                             "/api/backups": manager.backups,
                             "/api/project/relocation/preference": lambda: {"enabled": manager.auto_relocate_enabled()},
                             "/api/status": lambda: manager.verify_release(manager.active()["release"]),
                             "/api/validate": lambda: manager.validate_release(manager.active()["release"]),
                             "/api/runtime": runtime_state,
                             "/api/integrations": integration_states,
                             "/api/native/status": lambda: registration_status(manager),
                             "/api/releases": manager.releases}
                if self.path not in endpoints:
                    self.send_error(404)
                    return
                self.send_data(200, json_bytes(endpoints[self.path]()))
            except (RigsmithError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
                self.send_data(400, json_bytes({"error": str(exc)}))

        def do_POST(self):
            origin = self.headers.get("Origin", "")
            expected = f"http://127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}" or origin != expected or not self.authorized():
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 1048576:
                    raise RigsmithError("Invalid request size")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise RigsmithError("Request body must be a JSON object")
                with operation_lock:
                    with manager.lock():
                        if self.path != "/api/restart" and runtime_state()["restart_required"]:
                            raise RigsmithError("The active release changed. Restart the dashboard before continuing.")
                        result = self.dispatch(body)
                self.send_data(200, json_bytes(result))
                if self.path == "/api/restart":
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
            except (RigsmithError, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
                self.send_data(400, json_bytes({"error": str(exc)}))

        def dispatch(self, body):
            if self.path == "/api/native/release/plan":
                action = body["action"]
                if action == "rollback":
                    inputs = {"release": body["release"]}
                    preview = manager.plan_release_activation(inputs["release"])
                elif action == "update":
                    inputs = {"upstream": body.get("upstream"), "branch": body.get("branch")}
                    preview = manager.plan_update(**inputs)
                elif action == "deactivate":
                    inputs = {}
                    preview = plan_release_transition(manager, manager.active()["release"], deactivate=True)
                elif action == "restore":
                    inputs = {"backup_id": body["backup_id"]}
                    reviewed_restore = manager.plan_active_pointer_restore(inputs["backup_id"])
                    preview = reviewed_restore["transition"]
                else:
                    raise RigsmithError("Unknown native release operation")
                conflicts = [conflict for entry in preview["entries"] + preview.get("role_entries", [])
                             for conflict in entry["conflicts"]]
                saved = reviewed_restore if action == "restore" else preview
                return {"id": save_plan(("native-release", action, inputs, saved)), "action": action,
                        "preview": preview, "conflicts": conflicts, "revision": saved["revision"]}
            if self.path == "/api/native/release/apply":
                if body.get("confirmed") is not True or not isinstance(body.get("accept_incomplete", False), bool):
                    raise RigsmithError("Confirm the reviewed native release operation")
                _, action, inputs, preview = take_plan(body.get("id"), {"native-release"})
                accept = body.get("accept_incomplete", False)
                if action == "rollback":
                    return manager.activate_release(inputs["release"], native_preview=preview, accept_incomplete=accept)
                if action == "update":
                    return manager.update(**inputs, native_preview=preview, accept_incomplete=accept)
                if action == "restore":
                    if accept:
                        raise RigsmithError("Incomplete native synchronization is not supported for backup restore")
                    manager.restore_backup(inputs["backup_id"], reviewed_restore=preview)
                    return {"restored": True}
                return {"deactivated": True, "native_sync": manager.deactivate(native_preview=preview, accept_incomplete=accept)}
            if self.path == "/api/native/plan":
                selection = {key: body[key] for key in ("client", "scope", "skills", "strategy", "intent_id") if key in body}
                if body.get("project") is not None:
                    selection["project"] = requested_project(body)
                preview = plan_native_action(manager, body["action"], **selection)
                return {"id": save_plan(("native", preview)), **preview}
            if self.path in {"/api/first-install/resume", "/api/first-install/cancel"}:
                from rigsmith.project_discovery import cancel_unstarted_fresh_install, resume_first_install

                if body.get("confirmed") is not True or not isinstance(body.get("id"), str):
                    raise RigsmithError("Confirm the reviewed first-install operation")
                action = resume_first_install if self.path.endswith("/resume") else cancel_unstarted_fresh_install
                return action(manager, body["id"])
            if self.path in {"/api/project-removal/resume", "/api/project-removal/cancel"}:
                from rigsmith.project_removal import cancel_unstarted_project_removal, resume_project_removal

                if body.get("confirmed") is not True or not isinstance(body.get("id"), str):
                    raise RigsmithError("Confirm the reviewed project removal operation")
                action = resume_project_removal if self.path.endswith("/resume") else cancel_unstarted_project_removal
                return action(manager, body["id"])
            if self.path == "/api/native/apply":
                if body.get("confirmed") is not True:
                    raise RigsmithError("Confirm the reviewed native skill operation")
                _, preview = take_plan(body.get("id"), {"native"})
                return apply_native_action(manager, preview)
            if self.path == "/api/restart":
                if not restartable:
                    raise RigsmithError("This dashboard cannot restart itself")
                manager.verify_release(manager.active()["release"])
                launcher = manager.root / "bin" / "rigsmith.py"
                if not launcher.is_file():
                    raise RigsmithError("The Rigsmith launcher is missing; reactivate from a trusted checkout")
                command = [sys.executable, str(launcher), "--home", str(manager.home), "serve", "--help"]
                result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
                if result.returncode:
                    raise RigsmithError("The active release cannot start its dashboard")
                self.server.restart_without_browser = "--no-browser" in result.stdout
                self.server.restart_requested = True
                return {"restarting": True}
            if self.path == "/api/plan":
                project = requested_project(body)
                selection = None
                identity = None
                wanted = None
                discovery = None
                if body.get("operation") != "uninstall":
                    selection = (body.get("profile", "default"), body.get("policy", "follow"), body.get("release"))
                    wanted, identity = manager.installation_inputs(project, *selection)
                    if "clients" in body or "enroll" in body:
                        from rigsmith.project_discovery import preview_fresh_project, preview_legacy_enrollment

                        if not isinstance(body.get("enroll", False), bool):
                            raise RigsmithError("Invalid enrollment selection")
                        review = preview_legacy_enrollment if body.get("enroll") else preview_fresh_project
                        discovery = review(manager, project, selection[0], clients=body.get("clients", []),
                                           policy=selection[1], release_id=selection[2],
                                           agents=body.get("agents"), skills=body.get("skills"),
                                           router_only=body.get("router_only", False))
                actions = manager.plan_project(project, wanted)
                from rigsmith.project_removal import review_project_changes

                native, removal = review_project_changes(manager, project, wanted, actions)
                plan_id = save_plan(("first-install", discovery) if discovery is not None else
                                    ("project", project, wanted, actions, selection, identity, native, removal))
                return {"id": plan_id, "actions": [{**action, "review": requires_review(action["status"])} for action in actions],
                        "installation": identity, "native": native, "first_install": discovery}
            if self.path == "/api/project/lookup":
                project = manager._checked_project_path(requested_project(body))
                key = os.path.normcase(os.path.normpath(str(project)))
                matches = [item for item in manager.project_views()
                           if os.path.normcase(os.path.normpath(item["path"])) == key]
                if len(matches) > 1:
                    raise RigsmithError("Multiple registered projects match this path")
                hints = manager.relocation_hints(project)
                return {"project": matches[0] if matches and not hints else None, "relocation_from": hints}
            if self.path == "/api/project/relocation/discover":
                old, candidate, roots = relocation_inputs(body)
                return manager.discover_relocations(candidate=candidate, search_roots=roots, old_path=old)
            if self.path == "/api/project/relocation/plan":
                old = optional_path(body, "old")
                new = optional_path(body, "new")
                if old is None or new is None:
                    raise RigsmithError("Enter both original and destination project paths")
                preview = manager.plan_relocation(old, new)
                return {"id": save_plan(("relocation", preview)), "preview": preview}
            if self.path == "/api/project/relocation/apply":
                if body.get("confirmed") is not True:
                    raise RigsmithError("Confirm the reviewed relocation")
                review_pending = body.get("review_pending", False)
                decisions = body.get("backup_decisions", {})
                if not isinstance(review_pending, bool) or not isinstance(decisions, dict):
                    raise RigsmithError("Invalid relocation review choices")
                _, preview = take_plan(body.get("id"), {"relocation"})
                with manager.connect() as db:
                    if not db.execute("SELECT 1 FROM projects WHERE path=?", (preview["old"],)).fetchone():
                        raise RigsmithError("Relocation state changed since the preview. Refresh and review it again.")
                return manager.apply_relocation(preview, confirmed=True, backup_decisions=decisions,
                                                review_pending=review_pending)
            if self.path == "/api/project/relocation/reconcile":
                automatic = body.get("automatic", False)
                if not isinstance(automatic, bool):
                    raise RigsmithError("Automatic mode must be true or false")
                old, candidate, roots = relocation_inputs(body)
                if old is not None:
                    raise RigsmithError("Reconciliation accepts candidates, not a manual original mapping")
                return manager.reconcile_relocations(candidate=candidate, search_roots=roots, apply=True,
                                                     require_enabled=automatic, backfill=not automatic)
            if self.path == "/api/project/relocation/preference":
                enabled = body.get("enabled")
                if not isinstance(enabled, bool):
                    raise RigsmithError("Preference must be true or false")
                return manager.set_auto_relocate(enabled)
            if self.path == "/api/legacy/plan":
                actions = manager.legacy_plan()
                plan_id = save_plan(("legacy", None, None, actions, None, None, None))
                return {"id": plan_id, "actions": [dict(item, path=f"{item['target']}:{item['path']}",
                                                        review=requires_review(item["status"])) for item in actions]}
            if self.path == "/api/apply":
                record = take_plan(body.get("id"), {"project", "legacy", "first-install"})
                if record[0] == "first-install":
                    from rigsmith.project_discovery import apply_reviewed_first_install

                    if body.get("preserve", []) != []:
                        raise RigsmithError("A first installation cannot preserve unreviewed router conflicts")
                    return apply_reviewed_first_install(manager, record[1])
                kind, project, wanted, actions, selection, identity, native = record[:7]
                conflicts = {(f"{a['target']}:{a['path']}" if kind == "legacy" else a["path"])
                             for a in actions if requires_review(a["status"])}
                preserve = set(body.get("preserve", []))
                if not preserve <= conflicts:
                    raise RigsmithError("Invalid conflict selection")
                if kind == "legacy":
                    manager.apply_legacy(actions, preserve)
                    return {"complete": not preserve, "preserved": sorted(preserve)}
                if record[7]:
                    from rigsmith.project_removal import start_reviewed_uninstall

                    return start_reviewed_uninstall(manager, record[7], preserve)
                if selection is not None:
                    current_wanted, current_identity = manager.installation_inputs(project, *selection)
                    if current_wanted != wanted or current_identity != identity:
                        raise RigsmithError("Release or profile changed since the preview. Generate a new plan.")
                if native != plan_project_native_changes(manager, project, wanted):
                    raise RigsmithError("Native project state changed since preview; review a new plan")
                transition = (native or {}).get("transition")
                revision = transition["revision"] if transition and transition["role_entries"] else None
                return manager.apply_project(project, wanted, actions, preserve, native_revision=revision)
            if self.path == "/api/update":
                return manager.update(body.get("upstream"), body.get("branch"))
            if self.path == "/api/check-update":
                return manager.check_update(body.get("upstream"), body.get("branch"))
            if self.path == "/api/rollback":
                return manager.activate_release(body["release"])
            if self.path == "/api/router":
                target = body["target"]
                if target not in ROUTERS:
                    raise RigsmithError("Unknown client")
                if body.get("enabled"):
                    if "before" not in body or "path" not in body:
                        raise RigsmithError("Review the client instruction path before enabling it")
                    return manager.install_router(target, {"path": body["path"], "hash": body["before"]})
                manager.remove_router(target)
                return {"target": target}
            if self.path == "/api/restore":
                confirm = body.get("confirm_historical", False)
                if not isinstance(confirm, bool):
                    raise RigsmithError("Historical destination confirmation must be true or false")
                manager.restore_backup(body["id"], confirm_historical=confirm)
                return {"restored": True}
            if self.path == "/api/recover":
                return {"operations": manager.recover()}
            if self.path == "/api/deactivate":
                native_sync = manager.deactivate()
                return {"deactivated": True, **({"native_sync": native_sync} if native_sync is not None else {})}
            if self.path == "/api/profile/save":
                from rigsmith.native_lifecycle import plan_profile_refresh

                profile = body["profile"]
                if not isinstance(profile, dict) or not isinstance(profile.get("id"), str):
                    raise RigsmithError("A profile ID is required")
                review = plan_profile_refresh(manager, profile=profile)
                if review and review["role_entries"] and body.get("native_revision") is None:
                    return {"saved": False, "review": review}
                manager.save_profile(profile, native_revision=body.get("native_revision"))
                return {"saved": True}
            if self.path == "/api/profile/delete":
                manager.delete_profile(body["name"])
                return {"deleted": True}
            if self.path == "/api/context":
                if body.get("workflow"):
                    return manager.workflow_details(requested_project(body), body["workflow"])
                return {"context": manager.context(requested_project(body))}
            if self.path == "/api/instructions":
                return {"context": manager.instructions(body.get("profile", "default"), body.get("release"))}
            if self.path == "/api/project/status":
                return manager.project_status(requested_project(body))
            if self.path == "/api/project/forget":
                manager.forget_missing_project(requested_project(body))
                return {"forgotten": True}
            raise RigsmithError("Unknown operation")

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(manager: Manager, port: int = 8765, *, open_browser: bool = True) -> None:
    server = make_server(manager, port, restartable=True)
    address = f"http://127.0.0.1:{server.server_port}/"
    print(f"Rigsmith is available at {address}", flush=True)
    if open_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    if getattr(server, "restart_requested", False):
        launcher = manager.root / "bin" / "rigsmith.py"
        arguments = [sys.executable, str(launcher), "--home", str(manager.home),
                     "serve", "--port", str(server.server_port)]
        if server.restart_without_browser:
            arguments.append("--no-browser")
        if os.name == "nt":
            arguments = [subprocess.list2cmdline([argument]) for argument in arguments]
        os.execv(sys.executable, arguments)
