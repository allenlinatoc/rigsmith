import json
import os
import http.cookiejar
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import unittest
from pathlib import Path
from unittest.mock import patch

from rigsmith.cli import launcher
from rigsmith.core import Manager, RigsmithError, SOURCE_ROOT, digest, json_bytes, release_path
from rigsmith import native_lifecycle, native_skills
from rigsmith.native_skills import apply_registration, inspect_destination, plan_registration, verified_packages


@unittest.skipUnless(os.name == "nt", "Windows managed-copy lifecycle")
class NativeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Path(tempfile.mkdtemp(prefix="r3-")).resolve()
        self.fixture_parent = self.fixture.parent
        parent_info = self.fixture_parent.lstat()
        self.fixture_parent_identity = (parent_info.st_dev, parent_info.st_ino)
        info = self.fixture.lstat()
        self.fixture_identity = (info.st_dev, info.st_ino)
        self.addCleanup(self.cleanup_fixture)
        self.manager = Manager(self.fixture / "home")
        self.a_source = self.make_source("a", {"harness-change": b"A", "harness-remove": b"removed",
                                               "harness-keep": b"unchanged"})
        self.b_source = self.make_source("b", {"harness-change": b"B", "harness-add": b"added",
                                               "harness-keep": b"unchanged"})
        self.a = self.manager.stage_release(self.a_source)["version_hash"]
        self.b = self.manager.stage_release(self.b_source)["version_hash"]
        self.manager.activate_release(self.a)
        launcher(self.manager)

    def cleanup_fixture(self):
        # Task-owned disposable root, recorded before any files were created.
        # Stop on a changed identity or a link instead of traversing it.
        if self.fixture.parent != self.fixture_parent or self.fixture.resolve() != self.fixture:
            raise AssertionError(f"Unexpected fixture destination: {self.fixture}")
        parent_info = self.fixture_parent.lstat()
        if (parent_info.st_dev, parent_info.st_ino) != self.fixture_parent_identity:
            raise AssertionError(f"Fixture parent identity changed: {self.fixture_parent}")
        info = self.fixture.lstat()
        if (info.st_dev, info.st_ino) != self.fixture_identity:
            raise AssertionError(f"Fixture identity changed: {self.fixture}")
        for directory, folders, files in os.walk(release_path(self.fixture), followlinks=False):
            for name in folders + files:
                path = Path(directory) / name
                info = path.lstat()
                if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise AssertionError(f"Unexpected fixture link: {path}")
                if path.is_file() and not info.st_mode & stat.S_IWRITE:
                    path.chmod(stat.S_IREAD | stat.S_IWRITE)
        shutil.rmtree(release_path(self.fixture))
        self.assertNotIn(self.fixture.name, os.listdir(self.fixture_parent))
        self.assertFalse(self.fixture.exists())

    def make_source(self, name, packages):
        source = self.fixture / name
        files = {"harness.json": json_bytes({"version": name, "baseline": ["HARNESS.md"]}),
                 "HARNESS.md": b"# Test harness\n",
                 "profiles/default.json": json_bytes({"id": "default", "description": "Test profile",
                                                      "agents": [], "skills": sorted(packages),
                                                      "standards": [], "workflows": []})}
        for filename in ("webui/server.py", "webui/static/index.html", "scripts/legacy_installer.py"):
            files[filename] = (SOURCE_ROOT / filename).read_bytes()
        for path in (SOURCE_ROOT / "rigsmith").glob("*.py"):
            files[f"rigsmith/{path.name}"] = path.read_bytes()
        for package, resource in packages.items():
            files[f"skills/{package}/SKILL.md"] = f"---\nname: {package}\ndescription: Test skill\n---\n".encode()
            files[f"skills/{package}/references/resource.txt"] = resource
        for filename, data in files.items():
            path = source / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return source

    def publish(self, *, project=None, skills=None, cleanup=True):
        scope = "project" if project else "user"
        preview = plan_registration(self.manager, client="codex", scope=scope, project=project,
                                    skills=skills, strategy="copy", remove_stale=cleanup)
        return apply_registration(self.manager, preview)

    def project(self, name, *, policy="follow"):
        path = self.fixture / name
        path.mkdir()
        wanted = self.manager.project_files(path, "default", policy, self.a if policy == "pinned" else None)
        self.assertTrue(self.manager.apply_project(path, wanted, self.manager.plan_project(path, wanted), set())["complete"])
        return path

    def assert_packages(self, release, root, *, selection=None):
        packages = verified_packages(self.manager, release)["packages"]
        selected = sorted(packages) if selection is None else sorted(selection)
        self.assertEqual(sorted(name for name in os.listdir(root) if name.startswith("harness-")), selected)
        for name in selected:
            for relative, data in packages[name].items():
                self.assertEqual((root / name / relative).read_bytes(), data)
        with self.manager.connect() as db:
            rows = db.execute("SELECT leaf, release FROM native_skill_destinations WHERE parent=? ORDER BY leaf",
                              (str(root),)).fetchall()
        self.assertEqual(rows, [(name, release) for name in selected])

    def invoke(self, *args):
        result = subprocess.run([sys.executable, str(self.manager.root / "bin" / "rigsmith.py"), *args],
                                capture_output=True, text=True, cwd=self.fixture)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_initial_router_only_preview_preserves_unregistered_state(self):
        manager = Manager(self.fixture / "fresh-home")
        release = manager.stage_release(self.a_source)["version_hash"]
        preview = manager.plan_release_activation(release)
        self.assertFalse((manager.root / "state.db").exists())
        self.assertFalse((manager.root / "active.json").exists())
        manager.activate_release(release, native_preview=preview)
        self.assertEqual(manager.active()["release"], release)
        self.assertFalse(native_lifecycle.has_native_registrations(manager))
        self.assertIsNone(native_lifecycle.pending_transition(manager))
        self.assertFalse((manager.home / ".codex" / "skills").exists())
        preview = native_lifecycle.plan_release_transition(manager, release, deactivate=True)
        manager.deactivate(native_preview=preview)
        self.assertFalse((manager.root / "active.json").exists())
        self.assertIsNone(native_lifecycle.pending_transition(manager))

    def test_initial_activation_without_native_preview_does_not_create_database(self):
        manager = Manager(self.fixture / "unregistered-home")
        release = manager.stage_release(self.a_source)["version_hash"]
        manager.activate_release(release)
        self.assertEqual(manager.active()["release"], release)
        self.assertFalse((manager.root / "state.db").exists())

    def test_alternate_codex_root_change_preserves_existing_registration(self):
        first = self.fixture / "first-codex"
        second = self.fixture / "second-codex"
        with patch.object(Path, "home", return_value=self.manager.home):
            with patch.dict(os.environ, {"CODEX_HOME": str(first)}):
                self.publish(skills=["harness-change"])
                self.assert_packages(self.a, first / "skills", selection=["harness-change"])
            with patch.dict(os.environ, {"CODEX_HOME": str(second)}):
                status = native_lifecycle.registration_status(self.manager)
                self.assertEqual(status["state"], "out_of_sync")
                self.assertEqual(status["registrations"][0]["state"], "unavailable")
                for action in ("publish", "remove"):
                    with self.assertRaisesRegex(RigsmithError, "registration root changed"):
                        native_lifecycle.plan_native_action(self.manager, action)
                self.assertFalse(second.exists())
                self.assert_packages(self.a, first / "skills", selection=["harness-change"])
            with patch.dict(os.environ, {"CODEX_HOME": str(first)}):
                native_lifecycle.apply_native_action(self.manager, native_lifecycle.plan_native_action(self.manager, "remove"))
            with patch.dict(os.environ, {"CODEX_HOME": str(second)}):
                self.publish(skills=["harness-change"])
                self.assert_packages(self.a, second / "skills", selection=["harness-change"])
            self.assertFalse((first / "skills" / "harness-change").exists())

    def test_unrecognized_planning_bridge_conflicts_without_adoption(self):
        source = self.make_source("bridge-conflict", {"harness-ai-plans": b"complete package"})
        release = self.manager.stage_release(source)["version_hash"]
        self.manager.activate_release(release)
        project = self.project("bridge-project")
        package = project / ".agents" / "skills" / "harness-ai-plans"
        package.mkdir(parents=True)
        bridge = package / "SKILL.md"
        bridge.write_bytes(b"---\nname: harness-ai-plans\ndescription: Existing forwarding skill\n---\n")
        before = bridge.read_bytes()
        plan = native_lifecycle.plan_native_action(self.manager, "publish", scope="project", project=project)
        self.assertEqual(plan["conflicts"], ["harness-ai-plans"])
        with self.assertRaisesRegex(RigsmithError, "conflicts"):
            native_lifecycle.apply_native_action(self.manager, plan)
        removal = native_lifecycle.plan_native_action(self.manager, "remove", scope="project", project=project)
        native_lifecycle.apply_native_action(self.manager, removal)
        self.assertEqual(bridge.read_bytes(), before)
        self.assertFalse((package / "references").exists())
        self.assertFalse(native_lifecycle.has_native_registrations(self.manager))

    def test_inventory_update_rollback_and_active_pointer_backup(self):
        self.publish()
        root = self.manager.home / ".codex" / "skills"
        self.assert_packages(self.a, root)
        stable = (root / "harness-keep" / "SKILL.md").stat().st_ino
        database = self.manager.root / "state.db"
        before_db = database.read_bytes()
        before_pointer = (self.manager.root / "active.json").read_bytes()
        preview = self.manager.plan_release_activation(self.b)
        actions = {item["name"]: item["status"] for item in preview["entries"][0]["preview"]["preview"]["actions"]}
        self.assertEqual(actions, {"harness-add": "CREATE", "harness-change": "UPDATE",
                                   "harness-keep": "KEEP", "harness-remove": "REMOVE"})
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertEqual(database.read_bytes(), before_db)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), before_pointer)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assert_packages(self.a, root)
        self.manager.activate_release(self.b, native_preview=preview)
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assert_packages(self.b, root)
        self.assertEqual((root / "harness-keep" / "SKILL.md").stat().st_ino, stable)
        backups = self.manager.backups()
        active_backup = next(row for row in backups if row["original"] == str(self.manager.root / "active.json"))
        self.assertEqual(json.loads(Path(active_backup["stored"]).read_bytes())["release"], self.a)
        self.assertTrue(any(row["original"].endswith("resource.txt") and row["hash"] == digest(b"A") for row in backups))
        self.manager.restore_backup(active_backup["id"])
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assert_packages(self.a, root)
        self.invoke("rollback", self.b)
        self.assert_packages(self.b, root)
        self.invoke("rollback", self.a)
        self.assert_packages(self.a, root)
        self.assertEqual(native_lifecycle.registration_status(self.manager)["state"], "synchronized")

    def test_follow_and_pin_profile_changes_and_uninstall(self):
        following = self.project("following")
        pinned = self.project("pinned", policy="pinned")
        self.publish(project=following)
        self.publish(project=pinned)
        self.manager.activate_release(self.b)
        self.assert_packages(self.b, following / ".agents" / "skills")
        self.assert_packages(self.a, pinned / ".agents" / "skills")
        profile = self.manager.profiles()["default"]
        profile["skills"] = ["harness-change"]
        self.manager.save_profile(profile)
        self.assert_packages(self.b, following / ".agents" / "skills", selection=["harness-change"])
        self.assert_packages(self.a, pinned / ".agents" / "skills")
        wanted = self.manager.project_files(pinned, "default", "follow")
        self.assertTrue(self.manager.apply_project(pinned, wanted, self.manager.plan_project(pinned, wanted), set())["complete"])
        self.assert_packages(self.b, pinned / ".agents" / "skills", selection=["harness-change"])
        unrelated = following / ".agents" / "skills" / "personal.txt"
        unrelated.write_bytes(b"personal")
        self.assertTrue(self.manager.apply_project(following, None, self.manager.plan_project(following, None), set())["complete"])
        self.assertEqual(unrelated.read_bytes(), b"personal")
        self.assertFalse((following / ".agents" / "skills" / "harness-change").exists())
        self.assertTrue(self.manager.apply_project(following, None, self.manager.plan_project(following, None), set())["complete"])
        self.manager.deactivate()
        self.assertFalse((self.manager.root / "active.json").exists())
        self.assertFalse((pinned / ".agents" / "skills" / "harness-change").exists())
        self.assertTrue((pinned / ".rigsmith" / "project.json").exists())
        self.manager.verify_release(self.a)
        self.manager.verify_release(self.b)

    def test_relocated_native_ownership_uninstalls_at_verified_destination(self):
        project = self.project("original-project")
        self.publish(project=project, skills=["harness-change"])
        self.manager.activate_release(self.b)
        moved = self.fixture / "moved-project"
        project.rename(moved)
        relocation = self.manager.plan_relocation(project, moved)
        self.assertEqual(len(relocation["native"]["destinations"]), 1)
        self.assertEqual(len(relocation["native"]["backups"]), 2)
        with self.manager.lock():
            self.manager.apply_relocation(relocation, confirmed=True)
        resource = moved / ".agents" / "skills" / "harness-change" / "references" / "resource.txt"
        self.assertEqual(resource.read_bytes(), b"B")
        backups = [backup for backup in self.manager.backups() if backup["original"] == str(resource)]
        self.assertEqual(len(backups), 1)
        self.assertIn(str(project), backups[0]["origin"])
        self.assertFalse(backups[0]["historical_destination"])
        unrelated = project / ".agents" / "skills" / "harness-change" / "SKILL.md"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_bytes(b"unrelated")
        self.manager.apply_project(moved, None, self.manager.plan_project(moved, None), set())
        self.assertFalse((moved / ".rigsmith" / "project.json").exists())
        self.assertFalse(resource.exists())
        self.assertEqual(unrelated.read_bytes(), b"unrelated")
        with self.assertRaisesRegex(RigsmithError, "historical native backup"):
            self.manager.restore_backup(backups[0]["id"])
        self.manager.restore_backup(backups[0]["id"], confirm_historical=True)
        self.assertEqual(resource.read_bytes(), b"A")
        self.assertEqual(unrelated.read_bytes(), b"unrelated")

    def test_conflicts_stale_preview_and_retry(self):
        self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        resource = root / "harness-change" / "references" / "resource.txt"
        reviewed = self.manager.plan_release_activation(self.b)
        resource.write_bytes(b"local edit")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            self.manager.activate_release(self.b, native_preview=reviewed)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertEqual(resource.read_bytes(), b"local edit")
        preview = self.manager.plan_release_activation(self.b)
        self.assertTrue(preview["entries"][0]["conflicts"])
        with self.assertRaisesRegex(RigsmithError, "conflicts block"):
            self.manager.activate_release(self.b)
        result = self.manager.activate_release(self.b, native_preview=preview, accept_incomplete=True)
        self.assertTrue(result["native_sync"]["out_of_sync"])
        self.assertEqual(resource.read_bytes(), b"local edit")
        self.assertEqual(native_lifecycle.registration_status(self.manager)["state"], "out_of_sync")
        resource.write_bytes(b"A")
        self.manager.activate_release(self.b)
        self.assert_packages(self.b, root, selection=["harness-change"])

    def test_interruption_after_native_commit_before_pointer(self):
        self.publish()
        root = self.manager.home / ".codex" / "skills"
        original = native_lifecycle.apply_registration

        def interrupted(manager, reviewed):
            original(manager, reviewed)
            raise OSError("simulated interruption after copy receipts")

        with patch.object(native_lifecycle, "apply_registration", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                self.manager.activate_release(self.b)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assert_packages(self.b, root)
        self.assertEqual(native_lifecycle.registration_status(self.manager)["state"], "pending")
        self.invoke("rollback", self.b)
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assert_packages(self.b, root)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))

    def test_interrupted_backup_restore_rechecks_record_before_pointer(self):
        self.publish()
        backup_id = self.manager.backup(self.manager.root / "active.json")
        self.manager.activate_release(self.b)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        with patch.object(native_lifecycle, "_publish_reviewed_pointer", side_effect=OSError("interrupted before pointer")):
            with self.assertRaisesRegex(OSError, "interrupted before pointer"):
                self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        journal = native_lifecycle.pending_transition(self.manager)
        self.assertTrue(journal["ready"])
        self.assertEqual(journal["restore_backup"]["id"], backup_id)
        self.assertEqual(self.manager.active()["release"], self.b)
        journal_path = self.manager.root / "native-release-operation.json"
        original_journal = journal_path.read_bytes()
        journal["restore_backup"]["metadata_hash"] = "0" * 64
        journal_path.write_bytes(json_bytes(journal))
        with self.assertRaisesRegex(RigsmithError, "restore recovery record changed"):
            native_lifecycle.pending_transition(self.manager)
        journal_path.write_bytes(original_journal)
        with self.manager.connect() as db:
            db.execute("UPDATE backups SET hash=? WHERE id=?", ("0" * 64, backup_id))
        with self.assertRaisesRegex(RigsmithError, "backup record changed"):
            native_lifecycle.recover_release_transition(self.manager)
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        with self.manager.connect() as db:
            db.execute("UPDATE backups SET hash=? WHERE id=?", (reviewed["backup_hash"], backup_id))
        native_lifecycle.recover_release_transition(self.manager)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assert_packages(self.a, self.manager.home / ".codex" / "skills")

    def test_journaled_backup_restore_holds_sources_during_pointer_write(self):
        import sqlite3
        from contextlib import closing

        self.publish()
        backup_id = self.manager.backup(self.manager.root / "active.json")
        self.manager.activate_release(self.b)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        stored = Path(reviewed["backup_stored"])
        write = native_lifecycle.atomic_write
        attempts = []

        def check_guards(path, data):
            if path == self.manager.root / "active.json":
                for target in (stored, stored.parent / "backup.json"):
                    with self.assertRaises(PermissionError):
                        target.write_bytes(b"changed")
                with closing(sqlite3.connect(self.manager.root / "state.db", timeout=0.05)) as competing:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        competing.execute("UPDATE backups SET hash=? WHERE id=?", ("0" * 64, backup_id))
                attempts.append(True)
            return write(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=check_guards):
            self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(attempts, [True])
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))

    def test_backup_restore_recovers_after_pointer_publication(self):
        self.publish()
        backup_id = self.manager.backup(self.manager.root / "active.json")
        self.manager.activate_release(self.b)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        verify = native_lifecycle._verify_pointer_backup
        calls = []

        def interrupt_after_pointer(*args):
            verify(*args)
            calls.append(True)
            if len(calls) == 2:
                raise OSError("interrupted after pointer publication")

        with patch.object(native_lifecycle, "_verify_pointer_backup", side_effect=interrupt_after_pointer):
            with self.assertRaisesRegex(OSError, "interrupted after pointer publication"):
                self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        native_lifecycle.recover_release_transition(self.manager)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assert_packages(self.a, self.manager.home / ".codex" / "skills")

    def test_backup_restore_rejects_release_without_restore_journal_support(self):
        source = self.make_source("old-restore", {"harness-change": b"old"})
        lifecycle = source / "rigsmith" / "native_lifecycle.py"
        text = lifecycle.read_text(encoding="utf-8")
        marker = "_RESTORE_BACKUP_JOURNAL_VERSION = 1\n"
        self.assertIn(marker, text)
        lifecycle.write_text(text.replace(marker, "", 1), encoding="utf-8")
        old = self.manager.stage_release(source)["version_hash"]
        self.manager.activate_release(old)
        backup_id = self.manager.backup(self.manager.root / "active.json")
        self.manager.activate_release(self.b)
        self.publish()
        with self.assertRaisesRegex(RigsmithError, "cannot recover reviewed active pointer backups"):
            self.manager.plan_active_pointer_restore(backup_id)
        with self.assertRaisesRegex(RigsmithError, "cannot recover reviewed active pointer backups"):
            self.manager.restore_backup(backup_id)
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assert_packages(self.b, self.manager.home / ".codex" / "skills")

    def test_role_choice_or_pending_role_blocks_interrupted_skill_transition(self):
        from rigsmith.native_role_lifecycle import initialize_role_schema

        project = self.project("role-project")
        self.publish()
        original = native_lifecycle.apply_registration

        def interrupted(manager, reviewed):
            original(manager, reviewed)
            raise OSError("simulated interruption after copy receipts")

        with patch.object(native_lifecycle, "apply_registration", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                self.manager.activate_release(self.b)
        active = (self.manager.root / "active.json").read_bytes()
        with self.manager.connect() as db:
            project_id = self.manager._live_identity(db, project)
            db.execute("CREATE TABLE project_discovery_choices "
                       "(project_id TEXT PRIMARY KEY, project_path TEXT NOT NULL, clients TEXT NOT NULL, "
                       "agents_enabled INTEGER NOT NULL, skills_enabled INTEGER NOT NULL, router_only INTEGER NOT NULL, "
                       "review_revision TEXT NOT NULL)")
            db.execute("INSERT INTO project_discovery_choices VALUES (?, ?, ?, 1, 0, 0, ?)",
                       (project_id, str(project), json.dumps(["codex"]), "a" * 64))
        with self.assertRaisesRegex(RigsmithError, "role selection changed"):
            self.manager.activate_release(self.b)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_discovery_choices WHERE project_id=?", (project_id,))
        initialize_role_schema(self.manager)
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_role_operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("pending", project_id, str(project), "example", "CREATE", None, None, "prepared"))
        with self.assertRaisesRegex(RigsmithError, "role operation requires recovery"):
            self.manager.activate_release(self.b)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))

    def test_role_choice_before_journaled_deactivation_preserves_router(self):
        project = self.project("role-project")
        self.publish(skills=["harness-change"])
        router = self.manager.router_path("codex")
        self.manager.install_router("codex")
        original_router = router.read_bytes()
        active = (self.manager.root / "active.json").read_bytes()
        prepare = self.manager._prepare_deactivate_routers

        def add_role_choice():
            reviewed = prepare()
            with self.manager.connect() as db:
                project_id = self.manager._live_identity(db, project)
                db.execute("CREATE TABLE project_discovery_choices "
                           "(project_id TEXT PRIMARY KEY, project_path TEXT NOT NULL, clients TEXT NOT NULL, "
                           "agents_enabled INTEGER NOT NULL, skills_enabled INTEGER NOT NULL, router_only INTEGER NOT NULL, "
                           "review_revision TEXT NOT NULL)")
                db.execute("INSERT INTO project_discovery_choices VALUES (?, ?, ?, 1, 0, 0, ?)",
                           (project_id, str(project), json.dumps(["codex"]), "a" * 64))
            return reviewed

        with patch.object(self.manager, "_prepare_deactivate_routers", side_effect=add_role_choice):
            with self.assertRaisesRegex(RigsmithError, "role selection changed"):
                self.manager.deactivate()
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertEqual(router.read_bytes(), original_router)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))

    def test_changed_pointer_after_router_cleanup_requires_inspection(self):
        self.publish(skills=["harness-change"])
        self.manager.install_router("codex")
        active = self.manager.root / "active.json"
        original_pointer = active.read_bytes()
        write = native_lifecycle.atomic_write

        def interrupted(path, data):
            if path.name == "native-release-status.json":
                raise OSError("interrupted after router cleanup")
            return write(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after router cleanup"):
                self.manager.deactivate()
        self.assertFalse(active.exists())
        self.assertEqual(native_lifecycle.pending_transition(self.manager)["router_cleanup"]["state"], "completed")
        active.write_bytes(original_pointer)
        with self.assertRaisesRegex(RigsmithError, "pointer changed after router cleanup"):
            self.manager.deactivate()
        self.assertEqual(active.read_bytes(), original_pointer)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))

    def test_router_cleanup_commit_recovers_after_journal_update_interruption(self):
        self.publish(skills=["harness-change"])
        router = self.manager.router_path("codex")
        router.parent.mkdir(parents=True, exist_ok=True)
        router.write_bytes(b"Personal instructions\n")
        self.manager.install_router("codex")
        write = native_lifecycle.atomic_write

        def interrupted(path, data):
            if path.name == "native-release-operation.json":
                document = json.loads(data)
                if (document.get("router_cleanup") or {}).get("state") == "completed":
                    raise OSError("interrupted after router cleanup commit")
            return write(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after router cleanup commit"):
                self.manager.deactivate()
        self.assertFalse((self.manager.root / "active.json").exists())
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")
        journal_path = self.manager.root / "native-release-operation.json"
        saved = journal_path.read_bytes()
        journal = native_lifecycle.pending_transition(self.manager)
        self.assertEqual(journal["router_cleanup"]["state"], "started")
        journal["router_cleanup"]["items"][0]["path"] = str(self.fixture / "different-router")
        journal_path.write_text(json.dumps(journal), encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "receipt does not match"):
            self.manager.deactivate()
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")
        journal_path.write_bytes(saved)
        with self.manager.connect() as db:
            db.execute("ALTER TABLE native_router_cleanup_receipts RENAME TO retained_router_receipts")
            db.execute("CREATE TABLE native_router_cleanup_receipts "
                       "(transition_id TEXT, preview_revision TEXT NOT NULL, items_hash TEXT NOT NULL)")
            db.execute("INSERT INTO native_router_cleanup_receipts SELECT * FROM retained_router_receipts")
        with self.assertRaisesRegex(RigsmithError, "receipt schema is invalid"):
            self.manager.deactivate()
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")
        with self.manager.connect() as db:
            db.execute("DROP TABLE native_router_cleanup_receipts")
            db.execute("ALTER TABLE retained_router_receipts RENAME TO native_router_cleanup_receipts")
        result = self.manager.deactivate()
        self.assertEqual(result["state"], "completed")
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")

    def test_router_cleanup_receipt_changed_before_finalization_remains_pending(self):
        self.publish(skills=["harness-change"])
        router = self.manager.router_path("codex")
        router.parent.mkdir(parents=True, exist_ok=True)
        router.write_bytes(b"Personal instructions\n")
        self.manager.install_router("codex")
        publish = native_lifecycle._publish_reviewed_pointer

        def change_receipt(manager, journal):
            publish(manager, journal)
            with manager.connect() as db:
                db.execute("UPDATE native_router_cleanup_receipts SET items_hash=? WHERE transition_id=?",
                           ("0" * 64, journal["id"]))

        with patch.object(native_lifecycle, "_publish_reviewed_pointer", side_effect=change_receipt):
            with self.assertRaisesRegex(RigsmithError, "receipt does not match"):
                self.manager.deactivate()
        self.assertFalse((self.manager.root / "active.json").exists())
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")
        self.assertTrue((self.manager.root / "native-release-operation.json").is_file())

    def test_interruption_after_pointer_and_after_deactivation(self):
        self.publish(skills=["harness-change"])
        original = native_lifecycle.atomic_write
        active_path = self.manager.root / "active.json"

        def interrupted(path, data):
            original(path, data)
            if path == active_path:
                raise OSError("simulated interruption after active pointer")

        with patch.object(native_lifecycle, "atomic_write", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                self.manager.activate_release(self.b)
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        self.invoke("recover")
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))

        def deactivation_interrupted(path, data):
            if path.name == "native-release-status.json":
                raise OSError("simulated interruption after deactivation")
            original(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=deactivation_interrupted):
            with self.assertRaisesRegex(OSError, "simulated interruption"):
                self.manager.deactivate()
        self.assertFalse(active_path.exists())
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        self.invoke("recover")
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assertFalse(active_path.exists())

    def test_foreign_identical_copy_migration_and_legacy_release_gate(self):
        self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        shutil.copytree(self.manager.release(self.a) / "skills" / "harness-keep", root / "harness-keep")
        migration = native_lifecycle.plan_native_migration(self.manager, client="codex", scope="user",
                                                           skills=["harness-change", "harness-keep"], strategy="copy")
        self.assertTrue(migration["requires_review"])
        foreign = next(action for action in migration["registration"]["preview"]["actions"]
                       if action["name"] == "harness-keep")
        self.assertEqual(foreign["status"], "CONFLICT")
        self.assertIsNone(foreign["owned"])
        legacy = self.make_source("legacy", {"harness-change": b"legacy"})
        (legacy / "rigsmith" / "native_lifecycle.py").unlink()
        legacy_id = self.manager.stage_release(legacy)["version_hash"]
        preview = self.manager.plan_release_activation(legacy_id)
        self.assertTrue(preview["incompatible_archive"])
        with self.assertRaisesRegex(RigsmithError, "predates native lifecycle"):
            self.manager.activate_release(legacy_id, native_preview=preview, accept_incomplete=True)
        self.assertEqual(self.manager.active()["release"], self.a)
        removal = plan_registration(self.manager, client="codex", scope="user", skills=[], strategy="copy", remove_stale=True)
        native_lifecycle.disable_registration(self.manager, removal)
        self.assertEqual(inspect_destination(root, "harness-change"), {"kind": "missing"})
        self.assertEqual((root / "harness-keep" / "references" / "resource.txt").read_bytes(), b"unchanged")
        self.manager.activate_release(legacy_id)
        self.assertEqual(self.manager.active()["release"], legacy_id)

    def test_legacy_receipt_migration_reuses_reviewed_cleanup(self):
        from scripts import legacy_installer

        legacy_root = self.manager.home / ".agents" / "skills"
        old_package = legacy_root / "harness-change"
        manual = legacy_root / "harness-keep"
        shutil.copytree(self.manager.release(self.a) / "skills" / "harness-change", old_package)
        shutil.copytree(self.manager.release(self.a) / "skills" / "harness-keep", manual)
        relative = ".agents/skills/harness-change/SKILL.md"
        owned_file = self.manager.home / relative
        unrelated = self.manager.home / ".codex" / "AGENTS.md"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_bytes(b"legacy global instructions")
        legacy_installer.write_receipt(self.manager.home, "codex",
                                      {relative: digest(owned_file.read_bytes()),
                                       ".codex/AGENTS.md": digest(unrelated.read_bytes())}, "fixture")
        preview = native_lifecycle.plan_native_migration(self.manager, client="codex", scope="user",
                                                         skills=["harness-change", "harness-keep"], strategy="copy")
        self.assertTrue(preview["requires_review"])
        self.assertEqual([action["path"] for action in preview["legacy_cleanup"]], [relative])
        self.assertEqual(preview["legacy_preserve"], ["codex:.codex/AGENTS.md"])
        self.assertEqual({item["path"] for item in preview["legacy_observations"]}, {str(manual), str(old_package)})
        self.assertTrue(owned_file.exists())
        self.manager.apply_legacy(preview["legacy_plan"], set(preview["legacy_preserve"]))
        self.assertFalse(owned_file.exists())
        self.assertEqual(unrelated.read_bytes(), b"legacy global instructions")
        self.assertEqual((manual / "references" / "resource.txt").read_bytes(), b"unchanged")
        self.assertEqual((old_package / "references" / "resource.txt").read_bytes(), b"A")
        self.assertTrue(any(row["original"] == str(owned_file) for row in self.manager.backups()))

    def test_reviewed_legacy_migration_parity(self):
        from scripts import legacy_installer
        from webui.server import make_server

        dashboard = Manager(self.fixture / "dashboard-home")
        dashboard.stage_release(self.a_source)
        dashboard.activate_release(self.a)
        relative = ".agents/skills/harness-change/SKILL.md"
        for manager in (self.manager, dashboard):
            old = manager.home / relative
            old.parent.mkdir(parents=True)
            old.write_bytes(b"legacy skill")
            unrelated = manager.home / ".codex" / "AGENTS.md"
            unrelated.parent.mkdir(parents=True)
            unrelated.write_bytes(b"legacy router")
            legacy_installer.write_receipt(manager.home, "codex", {
                relative: digest(old.read_bytes()), ".codex/AGENTS.md": digest(unrelated.read_bytes())
            }, "fixture")
        server = make_server(dashboard, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            with opener.open(request, timeout=30) as response:
                return json.loads(response.read())

        try:
            with opener.open(base + "/", timeout=30) as response:
                response.read()
            cli = json.loads(self.invoke("native", "migrate", "--skill", "harness-change"))
            web = post("/api/native/plan", {"action": "migrate", "skills": ["harness-change"]})
            self.assertEqual(cli["preview"]["legacy_cleanup"], web["preview"]["legacy_cleanup"])
            self.assertEqual(cli["preview"]["legacy_preserve"], web["preview"]["legacy_preserve"])
            self.assertEqual([item["path"] for item in cli["preview"]["legacy_cleanup"]], [relative])
            for manager in (self.manager, dashboard):
                self.assertTrue((manager.home / relative).exists())
            self.invoke("native", "migrate", "--skill", "harness-change", "--apply", "--revision", cli["revision"])
            post("/api/native/apply", {"id": web["id"], "confirmed": True})
            for manager in (self.manager, dashboard):
                self.assertFalse((manager.home / relative).exists())
                self.assertEqual((manager.home / ".codex" / "AGENTS.md").read_bytes(), b"legacy router")
                self.assertFalse((manager.home / ".codex" / "skills").exists())
                self.assertTrue(any(row["original"] == str(manager.home / relative) for row in manager.backups()))
            cli = json.loads(self.invoke("native", "publish", "--skill", "harness-change"))
            web = post("/api/native/plan", {"action": "publish", "skills": ["harness-change"]})
            self.assertFalse(cli["conflicts"])
            self.assertFalse(web["conflicts"])
            self.invoke("native", "publish", "--skill", "harness-change", "--apply", "--revision", cli["revision"])
            post("/api/native/apply", {"id": web["id"], "confirmed": True})
            for manager in (self.manager, dashboard):
                self.assertEqual((manager.home / ".codex" / "skills" / "harness-change" / "references" / "resource.txt").read_bytes(), b"A")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=10)

    def test_candidate_integrity_and_retained_subset_cleanup(self):
        self.publish(skills=["harness-change", "harness-remove"], cleanup=False)
        root = self.manager.home / ".codex" / "skills"
        before = (self.manager.root / "active.json").read_bytes()
        candidate_file = self.manager.release(self.b) / "skills" / "harness-change" / "references" / "resource.txt"
        candidate_file.write_bytes(b"tampered")
        with self.assertRaisesRegex(RigsmithError, "integrity check failed"):
            self.manager.activate_release(self.b)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), before)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assert_packages(self.a, root, selection=["harness-change", "harness-remove"])
        candidate_file.write_bytes(b"B")
        outcome = self.manager.activate_release(self.b)["native_sync"]
        self.assertEqual([entry["skill"] for entry in outcome["retained"]], ["harness-remove"])
        self.assertEqual((root / "harness-remove" / "references" / "resource.txt").read_bytes(), b"removed")
        self.assertFalse((root / "harness-add").exists())
        self.assertEqual(native_lifecycle.registration_status(self.manager)["state"], "out_of_sync")
        # Explicit cleanup of the stale package updates only the selected copy.
        self.publish(skills=["harness-change"], cleanup=True)
        self.assert_packages(self.b, root, selection=["harness-change"])
        self.manager.activate_release(self.a)
        self.assert_packages(self.a, root, selection=["harness-change"])

    def test_mid_update_recovery_and_pointer_backup_retry(self):
        self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        with patch.object(native_skills, "_publish_prepared_create", side_effect=OSError("interrupted update publication")):
            with self.assertRaisesRegex(OSError, "interrupted update publication"):
                self.manager.activate_release(self.b)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertEqual(inspect_destination(root, "harness-change"), {"kind": "missing"})
        with self.manager.connect() as db:
            row = db.execute("SELECT backup, state FROM native_skill_operations WHERE action='UPDATE'").fetchone()
            self.assertEqual(row[1], "prepared")
            self.assertTrue(row[0])
        self.invoke("recover")
        self.assert_packages(self.b, root, selection=["harness-change"])
        self.assertEqual(self.manager.active()["release"], self.b)

        original = native_lifecycle.atomic_write

        def before_pointer(path, data):
            if path == self.manager.root / "active.json":
                raise OSError("interrupted before pointer")
            original(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=before_pointer):
            with self.assertRaisesRegex(OSError, "interrupted before pointer"):
                self.manager.activate_release(self.a)
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assert_packages(self.a, root, selection=["harness-change"])
        prepared = native_lifecycle.pending_transition(self.manager)
        self.assertTrue(prepared["ready"])
        pointer_backup = prepared["active_backup"]
        backup_count = len([row for row in self.manager.backups() if row["original"] == str(self.manager.root / "active.json")])
        self.invoke("recover")
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertEqual(len([row for row in self.manager.backups() if row["original"] == str(self.manager.root / "active.json")]),
                         backup_count)
        self.assertTrue(any(row["id"] == pointer_backup for row in self.manager.backups()))

    def test_concurrent_edit_after_journal_requires_review(self):
        self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        resource = root / "harness-change" / "references" / "resource.txt"
        original = native_lifecycle.apply_registration

        def edit_after_review(manager, reviewed):
            resource.write_bytes(b"concurrent edit")
            return original(manager, reviewed)

        with patch.object(native_lifecycle, "apply_registration", side_effect=edit_after_review):
            with self.assertRaisesRegex(RigsmithError, "changed since preview"):
                self.manager.activate_release(self.b)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertEqual(resource.read_bytes(), b"concurrent edit")
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        with self.assertRaises(RigsmithError):
            self.manager.recover()
        self.assertEqual(resource.read_bytes(), b"concurrent edit")
        resource.write_bytes(b"A")
        self.invoke("recover")
        self.assert_packages(self.b, root, selection=["harness-change"])

    def test_identical_replacement_after_copy_commit_blocks_pointer(self):
        self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        resource = root / "harness-change" / "references" / "resource.txt"
        original_file = self.fixture / "original-resource.txt"
        competing_file = self.fixture / "competing-resource.txt"
        original = native_lifecycle.apply_registration

        def replace_after_commit(manager, reviewed):
            result = original(manager, reviewed)
            resource.rename(original_file)
            resource.write_bytes(original_file.read_bytes())
            return result

        with patch.object(native_lifecycle, "apply_registration", side_effect=replace_after_commit):
            with self.assertRaisesRegex(RigsmithError, "published object identity changed"):
                self.manager.activate_release(self.b)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertEqual(resource.read_bytes(), b"B")
        self.assertTrue(native_lifecycle.pending_transition(self.manager)["ready"])
        with self.assertRaisesRegex(RigsmithError, "published object identity changed"):
            self.manager.recover()
        resource.rename(competing_file)
        original_file.rename(resource)
        self.invoke("recover")
        self.assertEqual(self.manager.active()["release"], self.b)
        self.assert_packages(self.b, root, selection=["harness-change"])
        self.assertEqual(competing_file.read_bytes(), b"B")

    def test_overlap_with_pin_blocks_seamless_update(self):
        self.publish(skills=["harness-change"])
        pinned = self.project("pinned", policy="pinned")
        self.publish(project=pinned, skills=["harness-change"])
        preview = self.manager.plan_release_activation(self.b)
        self.assertTrue(all(entry["conflicts"] for entry in preview["entries"]))
        with self.assertRaisesRegex(RigsmithError, "conflicts block"):
            self.manager.activate_release(self.b)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assert_packages(self.a, pinned / ".agents" / "skills", selection=["harness-change"])
        self.assert_packages(self.a, self.manager.home / ".codex" / "skills", selection=["harness-change"])
        removal = native_lifecycle.plan_native_action(self.manager, "remove")
        native_lifecycle.apply_native_action(self.manager, removal)
        self.manager.activate_release(self.b)
        disjoint = native_lifecycle.plan_native_action(self.manager, "publish", skills=["harness-add"])
        self.assertFalse(disjoint["conflicts"])
        self.assertFalse(disjoint["preview"]["scope_overlaps"])
        native_lifecycle.apply_native_action(self.manager, disjoint)
        self.assert_packages(self.b, self.manager.home / ".codex" / "skills", selection=["harness-add"])
        self.assert_packages(self.a, pinned / ".agents" / "skills", selection=["harness-change"])

    def test_following_scope_overlap_tracks_candidate_and_process_lock(self):
        self.publish(skills=["harness-change"])
        following = self.project("following")
        self.publish(project=following, skills=["harness-change"])
        original = native_lifecycle.apply_registration
        competitor = None

        def start_competitor(manager, reviewed):
            nonlocal competitor
            if competitor is None:
                code = ("from pathlib import Path; from rigsmith.core import Manager; import sys; "
                        "print('attempting', flush=True); Manager(Path(sys.argv[1])).activate_release(sys.argv[2]); "
                        "print('completed', flush=True)")
                competitor = subprocess.Popen([sys.executable, "-c", code, str(self.manager.home), self.a],
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=SOURCE_ROOT)
                self.assertEqual(competitor.stdout.readline().strip(), "attempting")
                time.sleep(0.2)
                self.assertIsNone(competitor.poll())
            return original(manager, reviewed)

        try:
            with patch.object(native_lifecycle, "apply_registration", side_effect=start_competitor):
                self.manager.activate_release(self.b)
            output, error = competitor.communicate(timeout=60)
            self.assertEqual(competitor.returncode, 0, error)
            self.assertIn("completed", output)
            self.assertEqual(self.manager.active()["release"], self.a)
            self.assert_packages(self.a, following / ".agents" / "skills", selection=["harness-change"])
            self.assert_packages(self.a, self.manager.home / ".codex" / "skills", selection=["harness-change"])
        finally:
            if competitor is not None and competitor.poll() is None:
                competitor.terminate()
                competitor.communicate(timeout=10)

    def test_missing_package_repair_preserves_provenance(self):
        registration = self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        self.manager.activate_release(self.b)
        moved = self.fixture / "moved-copy"
        (root / "harness-change").rename(moved)
        self.assertEqual(native_lifecycle.registration_status(self.manager)["state"], "out_of_sync")
        reviewed = native_lifecycle.plan_native_repair(self.manager, registration["intent_id"])
        self.assertEqual([item["name"] for item in reviewed["missing"]], ["harness-change"])
        with self.assertRaisesRegex(RigsmithError, "Explicitly approve"):
            native_lifecycle.apply_native_repair(self.manager, reviewed)
        result = native_lifecycle.apply_native_repair(self.manager, reviewed, confirm_missing=True)
        self.assertEqual(result["state"], "completed")
        self.assert_packages(self.b, root, selection=["harness-change"])
        self.assertEqual((moved / "references" / "resource.txt").read_bytes(), b"B")
        with self.manager.connect() as db:
            receipt = json.loads(db.execute("SELECT original_receipt FROM native_skill_repairs").fetchone()[0])
            self.assertTrue(receipt[10])
        self.assertTrue(any(row["hash"] == digest(b"A") for row in self.manager.backups()))

    def test_missing_pinned_archive_and_explicit_deactivation_preservation(self):
        pinned = self.project("pinned", policy="pinned")
        self.publish(project=pinned, skills=["harness-change"])
        self.manager.activate_release(self.b)
        archive = self.manager.release(self.a)
        offline = release_path(self.fixture / "offline-a")
        archive.rename(offline)
        try:
            preview = self.manager.plan_release_activation(self.b)
            self.assertTrue(preview["entries"][0]["conflicts"])
            with self.assertRaisesRegex(RigsmithError, "conflicts block"):
                self.manager.activate_release(self.b)
            resource = pinned / ".agents" / "skills" / "harness-change" / "references" / "resource.txt"
            self.assertEqual(resource.read_bytes(), b"A")
        finally:
            offline.rename(archive)
        self.publish(skills=["harness-keep"])
        resource.write_bytes(b"edited pinned copy")
        preview = native_lifecycle.plan_release_transition(self.manager, self.b, deactivate=True)
        with self.assertRaisesRegex(RigsmithError, "conflicts block"):
            self.manager.deactivate(native_preview=preview)
        report = self.manager.deactivate(native_preview=preview, accept_incomplete=True)
        self.assertTrue(report["out_of_sync"])
        self.assertEqual(resource.read_bytes(), b"edited pinned copy")
        self.assertFalse((self.manager.home / ".codex" / "skills" / "harness-keep").exists())
        self.assertFalse((self.manager.root / "active.json").exists())
        self.manager.deactivate()
        self.assertEqual(resource.read_bytes(), b"edited pinned copy")

    @unittest.skipUnless(shutil.which("git"), "Git required for local upstream update")
    def test_reviewed_local_upstream_update_and_installed_launcher(self):
        self.publish()
        (self.b_source / ".gitattributes").write_text("* -text\n", encoding="utf-8")
        for arguments in (("init", "-q"), ("add", "--all"),
                          ("-c", "user.name=Rigsmith Test", "-c", "user.email=fixture@example.invalid",
                           "commit", "-qm", "Synthetic B")):
            subprocess.run(["git", "-C", str(self.b_source), *arguments], check=True, capture_output=True)
        remote = str(self.b_source)
        reviewed = self.manager.plan_update(remote)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.manager.update(remote, native_preview=reviewed)
        updated = reviewed["release"]
        self.assertEqual(self.manager.active()["release"], updated)
        root = self.manager.home / ".codex" / "skills"
        self.assert_packages(updated, root)
        self.invoke("rollback", self.a)
        self.assert_packages(self.a, root)
        self.invoke("update", "--upstream", remote)
        self.assertEqual(self.manager.active()["release"], updated)
        self.assert_packages(updated, root)

    def test_reviewed_native_cli_dashboard_publication_parity(self):
        from webui.server import make_server

        dashboard = Manager(self.fixture / "dashboard-home")
        for source in (self.a_source, self.b_source):
            dashboard.stage_release(source)
        dashboard.activate_release(self.a)
        def start_server():
            server = make_server(dashboard, 0)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            base = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            with opener.open(base + "/", timeout=30) as response:
                response.read()
            return server, worker, base, opener

        def stop_server(server, worker):
            server.shutdown()
            server.server_close()
            worker.join(timeout=10)

        server, worker, base, opener = start_server()

        def request(path, body=None):
            req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                         headers={"Content-Type": "application/json", "Origin": base})
            with opener.open(req, timeout=30) as response:
                return json.loads(response.read())

        try:
            roots = [manager.home / ".codex" / "skills" for manager in (self.manager, dashboard)]
            self.assertTrue(all(not root.exists() for root in roots))
            rejected = subprocess.run([sys.executable, str(self.manager.root / "bin" / "rigsmith.py"),
                                       "native", "publish", "--strategy", "grouped-link"],
                                      cwd=self.fixture, capture_output=True, text=True)
            self.assertEqual(rejected.returncode, 2)
            with self.assertRaises(urllib.error.HTTPError) as error:
                request("/api/native/plan", {"action": "publish", "strategy": "grouped-link"})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(base + "/api/native/status", timeout=30)
            self.assertEqual(error.exception.code, 403)
            error.exception.close()
            cli_plan = json.loads(self.invoke("native", "publish"))
            web_plan = request("/api/native/plan", {"action": "publish"})
            self.assertEqual(cli_plan["conflicts"], web_plan["conflicts"])
            self.assertEqual(cli_plan["preview"]["preview"]["actions"], web_plan["preview"]["preview"]["actions"])
            self.assertTrue(all(not root.exists() for root in roots))
            self.invoke("native", "publish", "--apply", "--revision", cli_plan["revision"])
            request("/api/native/apply", {"id": web_plan["id"], "confirmed": True})
            for root in roots:
                self.assertEqual((root / "harness-change" / "references" / "resource.txt").read_bytes(), b"A")
            self.assertEqual(json.loads(self.invoke("native", "status"))["state"], request("/api/native/status")["state"])
            stale = subprocess.run([sys.executable, str(self.manager.root / "bin" / "rigsmith.py"), "native", "publish",
                                    "--apply", "--revision", cli_plan["revision"]],
                                   cwd=self.fixture, capture_output=True, text=True)
            self.assertEqual(stale.returncode, 2)
            with self.assertRaises(urllib.error.HTTPError) as error:
                request("/api/native/apply", {"id": web_plan["id"], "confirmed": True})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            moved_copies = [self.fixture / "cli-missing", self.fixture / "web-missing"]
            for root, moved in zip(roots, moved_copies):
                (root / "harness-change").rename(moved)
            cli_status = json.loads(self.invoke("native", "status"))
            web_status = request("/api/native/status")
            self.assertEqual(cli_status["state"], "out_of_sync")
            self.assertEqual(web_status["state"], cli_status["state"])
            cli_intent = cli_status["registrations"][0]["id"]
            web_intent = web_status["registrations"][0]["id"]
            cli_repair = json.loads(self.invoke("native", "repair", "--intent", cli_intent))
            web_repair = request("/api/native/plan", {"action": "repair", "intent_id": web_intent})
            self.assertEqual([item["name"] for item in cli_repair["preview"]["missing"]], ["harness-change"])
            self.assertEqual([item["name"] for item in web_repair["preview"]["missing"]], ["harness-change"])
            self.invoke("native", "repair", "--intent", cli_intent, "--apply", "--revision", cli_repair["revision"])
            request("/api/native/apply", {"id": web_repair["id"], "confirmed": True})
            for root, moved in zip(roots, moved_copies):
                self.assertEqual((root / "harness-change" / "references" / "resource.txt").read_bytes(), b"A")
                self.assertEqual((moved / "references" / "resource.txt").read_bytes(), b"A")
            cli_refresh = json.loads(self.invoke("native", "refresh"))
            web_refresh = request("/api/native/plan", {"action": "refresh"})
            self.assertEqual(cli_refresh["conflicts"], web_refresh["conflicts"])
            self.invoke("native", "refresh", "--apply", "--revision", cli_refresh["revision"])
            request("/api/native/apply", {"id": web_refresh["id"], "confirmed": True})
            for release, expected in ((self.b, b"B"), (self.a, b"A")):
                cli_transition = json.loads(self.invoke("rollback", release, "--preview-native"))
                web_transition = request("/api/native/release/plan", {"action": "rollback", "release": release})
                def actions(transition):
                    return {item["name"]: item["status"] for item in transition["entries"][0]["preview"]["preview"]["actions"]}
                self.assertEqual(actions(cli_transition), actions(web_transition["preview"]))
                self.invoke("rollback", release, "--native-revision", cli_transition["revision"])
                request("/api/native/release/apply", {"id": web_transition["id"], "confirmed": True})
                for manager, root in zip((self.manager, dashboard), roots):
                    self.assertEqual(manager.active()["release"], release)
                    self.assertEqual((root / "harness-change" / "references" / "resource.txt").read_bytes(), expected)
                    packages = verified_packages(manager, release)["packages"]
                    self.assertEqual(sorted(path.name for path in root.iterdir()), sorted(packages))
                    for name, contents in packages.items():
                        for relative, content in contents.items():
                            self.assertEqual((root / name / relative).read_bytes(), content)
                stop_server(server, worker)
                server, worker, base, opener = start_server()
            cli_remove = json.loads(self.invoke("native", "remove"))
            web_remove = request("/api/native/plan", {"action": "remove"})
            self.invoke("native", "remove", "--apply", "--revision", cli_remove["revision"])
            request("/api/native/apply", {"id": web_remove["id"], "confirmed": True})
            self.assertTrue(all(not (root / "harness-change").exists() for root in roots))
            self.assertFalse(native_lifecycle.has_native_registrations(self.manager))
            self.assertFalse(native_lifecycle.has_native_registrations(dashboard))

            projects = [self.fixture / "cli-project", self.fixture / "web-project"]
            for project in projects:
                project.mkdir()
                (project / ".gitignore").write_bytes(b"private/\n")
            self.invoke("install", "--project", str(projects[0]), "--pin", self.a, "--apply")
            install = request("/api/plan", {"project": str(projects[1]), "policy": "pinned", "release": self.a})
            request("/api/apply", {"id": install["id"]})
            project_roots = [project / ".agents" / "skills" for project in projects]
            self.assertTrue(all(not root.exists() for root in project_roots))
            cli_project_args = ["native", "publish", "--scope", "project", "--project", str(projects[0])]
            web_project_args = {"action": "publish", "scope": "project", "project": str(projects[1])}
            cli_plan = json.loads(self.invoke(*cli_project_args))
            web_plan = request("/api/native/plan", web_project_args)
            self.assertEqual(cli_plan["preview"]["skills"], web_plan["preview"]["skills"])
            self.assertEqual(cli_plan["preview"]["preview"]["actions"], web_plan["preview"]["preview"]["actions"])
            self.invoke(*cli_project_args, "--apply", "--revision", cli_plan["revision"])
            request("/api/native/apply", {"id": web_plan["id"], "confirmed": True})
            for root in project_roots:
                self.assertEqual((root / "harness-change" / "references" / "resource.txt").read_bytes(), b"A")

            cli_global = json.loads(self.invoke("native", "publish", "--skill", "harness-change"))
            web_global = request("/api/native/plan", {"action": "publish", "skills": ["harness-change"]})
            for plan in (cli_global, web_global):
                self.assertFalse(plan["conflicts"])
                self.assertEqual(len(plan["preview"]["scope_overlaps"]), 1)
            self.invoke("native", "publish", "--skill", "harness-change", "--apply", "--revision", cli_global["revision"])
            request("/api/native/apply", {"id": web_global["id"], "confirmed": True})
            cli_transition = json.loads(self.invoke("rollback", self.b, "--preview-native"))
            web_transition = request("/api/native/release/plan", {"action": "rollback", "release": self.b})
            self.assertTrue(any(entry["conflicts"] for entry in cli_transition["entries"]))
            self.assertTrue(web_transition["conflicts"])
            rejected = subprocess.run([sys.executable, str(self.manager.root / "bin" / "rigsmith.py"),
                                       "rollback", self.b, "--native-revision", cli_transition["revision"]],
                                      cwd=self.fixture, capture_output=True, text=True)
            self.assertEqual(rejected.returncode, 2)
            with self.assertRaises(urllib.error.HTTPError) as error:
                request("/api/native/release/apply", {"id": web_transition["id"], "confirmed": True})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

            cli_remove = json.loads(self.invoke("native", "remove"))
            web_remove = request("/api/native/plan", {"action": "remove"})
            self.invoke("native", "remove", "--apply", "--revision", cli_remove["revision"])
            request("/api/native/apply", {"id": web_remove["id"], "confirmed": True})
            self.invoke("rollback", self.b)
            request("/api/rollback", {"release": self.b})
            stop_server(server, worker)
            server, worker, base, opener = start_server()
            for root in project_roots:
                self.assertEqual((root / "harness-change" / "references" / "resource.txt").read_bytes(), b"A")
            self.invoke("unpin", "--project", str(projects[0]), "--overwrite-all")
            follow = request("/api/plan", {"project": str(projects[1]), "policy": "follow"})
            self.assertFalse(follow["native"]["conflicts"])
            self.assertTrue(follow["native"]["registrations"])
            request("/api/apply", {"id": follow["id"]})
            for root in project_roots:
                self.assertEqual((root / "harness-change" / "references" / "resource.txt").read_bytes(), b"B")
                self.assertFalse((root / "harness-remove").exists())
            self.invoke("uninstall", "--project", str(projects[0]), "--apply")
            uninstall = request("/api/plan", {"project": str(projects[1]), "operation": "uninstall"})
            request("/api/apply", {"id": uninstall["id"]})
            for project, root in zip(projects, project_roots):
                self.assertEqual((project / ".gitignore").read_bytes(), b"private/\n")
                self.assertFalse((root / "harness-change").exists())
                self.assertFalse((project / ".rigsmith" / "project.json").exists())
            self.assertFalse(native_lifecycle.has_native_registrations(self.manager))
            self.assertFalse(native_lifecycle.has_native_registrations(dashboard))
        finally:
            stop_server(server, worker)

    def test_dashboard_rollback_and_deactivation_use_native_lifecycle(self):
        from webui.server import make_server

        self.publish(skills=["harness-change"])
        root = self.manager.home / ".codex" / "skills"
        servers = []

        def start_server():
            server = make_server(self.manager, 0)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            servers.append((server, worker))
            base = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            with opener.open(base + "/", timeout=30) as response:
                response.read()
            return base, opener

        def stop_server():
            server, worker = servers.pop()
            server.shutdown()
            server.server_close()
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            with opener.open(request, timeout=30) as response:
                return json.loads(response.read())

        try:
            base, opener = start_server()
            self.assertEqual(post("/api/rollback", {"release": self.b})["native_sync"]["state"], "completed")
            self.assert_packages(self.b, root, selection=["harness-change"])
            stop_server()
            base, opener = start_server()
            self.assertEqual(post("/api/rollback", {"release": self.a})["native_sync"]["state"], "completed")
            self.assert_packages(self.a, root, selection=["harness-change"])
            stop_server()
            base, opener = start_server()
            result = post("/api/deactivate", {})
            self.assertTrue(result["deactivated"])
            self.assertEqual(result["native_sync"]["state"], "completed")
            self.assertFalse((root / "harness-change").exists())
        finally:
            if servers:
                stop_server()

    @unittest.skipUnless(os.environ.get("RIGSMITH_LEGACY_RELEASE"), "Archived pre-feature fixture required")
    def test_reviewed_transition_to_actual_archived_launcher(self):
        legacy = release_path(Path(os.environ["RIGSMITH_LEGACY_RELEASE"]).resolve())
        manifest = json.loads((legacy / "release.json").read_bytes())
        release_id = manifest["version_hash"]
        self.assertNotIn("rigsmith/native_lifecycle.py", manifest["files"])
        shutil.copytree(legacy, release_path(self.manager.root / "releases" / release_id))
        self.manager.verify_release(release_id)
        self.publish(skills=["harness-change"])
        with self.assertRaisesRegex(RigsmithError, "predates native lifecycle"):
            self.manager.activate_release(release_id)
        removal = plan_registration(self.manager, client="codex", scope="user", skills=[], strategy="copy", remove_stale=True)
        native_lifecycle.disable_registration(self.manager, removal)
        preview = self.manager.plan_release_activation(release_id)
        original = native_lifecycle.atomic_write

        def after_router_only_pointer(path, data):
            original(path, data)
            if path == self.manager.root / "active.json":
                raise OSError("interrupted router-only pointer publication")

        with patch.object(native_lifecycle, "atomic_write", side_effect=after_router_only_pointer):
            with self.assertRaisesRegex(OSError, "interrupted router-only"):
                self.manager.activate_release(release_id, native_preview=preview)
        self.assertEqual(self.manager.active()["release"], release_id)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        self.assertIn(release_id, self.invoke("instructions"))
        self.invoke("rollback", self.a)
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertFalse(native_lifecycle.has_native_registrations(self.manager))
        # Earlier engine-created copies with an old active launcher can be
        # recovered using the newly staged native-capable archive.
        self.invoke("rollback", release_id)
        earlier_skill = sorted(verified_packages(self.manager, release_id)["packages"])[0]
        self.publish(skills=[earlier_skill])
        original = native_lifecycle.atomic_write

        def interrupted(path, data):
            if path == self.manager.root / "active.json":
                raise OSError("interrupted legacy-to-native activation")
            original(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted legacy-to-native"):
                self.manager.activate_release(self.a)
        self.assertEqual(self.manager.active()["release"], release_id)
        self.invoke("recover")
        self.assertEqual(self.manager.active()["release"], self.a)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))


if __name__ == "__main__":
    unittest.main()
