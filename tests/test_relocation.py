import os
from contextlib import closing
import json
import itertools
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from rigsmith.core import Manager, RigsmithError, SOURCE_ROOT


class RelocationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.manager = Manager(self.root / "home")
        manifest = self.manager.stage_release(SOURCE_ROOT)
        self.manager.activate_release(manifest["version_hash"])

    def install(self, *, original_router=False):
        if original_router:
            (self.project / ".rigsmith").mkdir()
            (self.project / ".rigsmith" / "RIGSMITH.md").write_text("original", encoding="utf-8")
        wanted = self.manager.project_files(self.project, "default")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        return wanted

    def legacy_database(self, name):
        home = self.root / name
        state = home / ".rigsmith"
        state.mkdir(parents=True)
        with closing(sqlite3.connect(state / "state.db")) as db:
            with db:
                db.execute("CREATE TABLE projects (path TEXT PRIMARY KEY, profile TEXT NOT NULL, policy TEXT NOT NULL, release TEXT)")
                db.execute("CREATE TABLE receipts (scope TEXT NOT NULL, path TEXT NOT NULL, hash TEXT NOT NULL, backup TEXT, PRIMARY KEY(scope, path))")
                db.execute("CREATE TABLE backups (id TEXT PRIMARY KEY, original TEXT NOT NULL, stored TEXT NOT NULL, hash TEXT NOT NULL, created TEXT NOT NULL)")
                db.execute("CREATE TABLE integrations (target TEXT PRIMARY KEY, original_backup TEXT, installed_hash TEXT NOT NULL, path TEXT)")
                db.execute("CREATE TABLE operations (id TEXT PRIMARY KEY, scope TEXT NOT NULL, path TEXT NOT NULL, action TEXT NOT NULL, before_hash TEXT, after_hash TEXT, original_backup TEXT, state TEXT NOT NULL)")
                db.execute("INSERT INTO projects VALUES (?, ?, ?, ?)", ("legacy-marker", "default", "follow", None))
        return home

    def test_feature_schema_migration_rolls_back_on_failure(self):
        home = self.legacy_database("migration-rollback")
        manager = Manager(home)
        real_connect = sqlite3.connect
        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql.startswith("CREATE TRIGGER IF NOT EXISTS relocation_invalidate_receipts_insert"):
                    raise sqlite3.OperationalError("injected migration failure")
                return super().execute(sql, parameters)
        def connect(*args, **kwargs):
            return real_connect(*args, **kwargs, factory=FailingConnection)
        with patch("rigsmith.core.sqlite3.connect", side_effect=connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected migration failure"):
                with manager.connect():
                    pass
        with closing(real_connect(manager.root / "state.db")) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='project_identities'").fetchone())
            self.assertEqual(db.execute("SELECT path FROM projects").fetchone()[0], "legacy-marker")
        with manager.connect() as db:
            self.assertEqual(db.execute("SELECT path FROM projects").fetchone()[0], "legacy-marker")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_feature_schema_migration_waits_for_operation_lock(self):
        home = self.legacy_database("migration-lock")
        manager = Manager(home)
        completed = threading.Event()
        failures = []
        def migrate():
            try:
                with Manager(home).connect():
                    pass
            except Exception as exc:
                failures.append(exc)
            finally:
                completed.set()
        with manager.lock():
            worker = threading.Thread(target=migrate, daemon=True)
            worker.start()
            self.assertFalse(completed.wait(0.3))
        worker.join(timeout=10)
        self.assertTrue(completed.is_set())
        self.assertFalse(failures)

    def test_schema_migration_reuses_lock_in_same_thread(self):
        home = self.legacy_database("migration-reentrant")
        completed = threading.Event()
        failures = []
        def migrate():
            try:
                with Manager(home).lock():
                    with Manager(home).connect():
                        pass
            except Exception as exc:
                failures.append(exc)
            finally:
                completed.set()
        worker = threading.Thread(target=migrate, daemon=True)
        worker.start()
        worker.join(timeout=10)
        self.assertTrue(completed.is_set())
        self.assertFalse(failures)

    def test_operation_lock_serializes_separate_processes(self):
        marker = self.root / "child-ready"
        script = ("import sys\nfrom pathlib import Path\nfrom rigsmith.core import Manager\n"
                  "Path(sys.argv[2]).touch()\nwith Manager(Path(sys.argv[1])).lock():\n print('acquired', flush=True)\n")
        with self.manager.lock():
            child = subprocess.Popen([sys.executable, "-c", script, str(self.manager.home), str(marker)],
                                     cwd=SOURCE_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(marker.exists(), "child process did not reach the lock")
                self.assertIsNone(child.poll(), "child acquired the lock while it was held")
            except Exception:
                child.kill()
                child.communicate(timeout=10)
                raise
        try:
            stdout, stderr = child.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=10)
            raise
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(stdout.strip(), "acquired")

    def test_move_preserves_receipts_and_original_backup(self):
        wanted = self.install(original_router=True)
        with self.manager.connect() as db:
            project_id = db.execute("SELECT id FROM project_identities WHERE path=? AND valid=1", (str(self.project),)).fetchone()[0]
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertTrue(preview["identity_match"])
        self.assertTrue(next(item for item in preview["backups"] if item["id"] == backup_id)["associated"])
        with self.manager.lock():
            result = self.manager.apply_relocation(preview, confirmed=True)
        self.assertEqual(project_id, result["project_id"])
        self.assertTrue(all(item["status"] == "KEEP" for item in self.manager.plan_project(moved, wanted)))
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(self.project),)).fetchone())
            self.assertEqual(db.execute("SELECT original FROM backups WHERE id=?", (backup_id,)).fetchone()[0],
                             str(moved / ".rigsmith" / "RIGSMITH.md"))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.manager.lock():
            self.assertTrue(self.manager.apply_relocation(preview, confirmed=True)["already_relocated"])
        plan = self.manager.plan_project(moved, None)
        self.manager.apply_project(moved, None, plan, set())
        self.assertEqual((moved / ".rigsmith" / "RIGSMITH.md").read_text(encoding="utf-8"), "original")

    def test_stale_preview_and_transaction_rollback(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        settings = moved / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        settings.write_bytes(original + b" ")
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "changed since"):
            self.manager.apply_relocation(preview, confirmed=True)
        settings.write_bytes(original)
        preview = self.manager.plan_relocation(self.project, moved)
        real_check = self.manager._old_path_state
        with patch.object(self.manager, "_old_path_state", side_effect=[real_check(self.project, moved), RigsmithError("injected")]):
            with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "injected"):
                self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT path FROM projects").fetchone()[0], str(self.project))
            self.assertTrue(db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(self.project),)).fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM relocation_history").fetchone())

    def test_copy_cannot_be_transferred_while_original_exists(self):
        self.install()
        copied = self.root / "copy"
        shutil.copytree(self.project, copied)
        with self.assertRaisesRegex(RigsmithError, "still exists"):
            self.manager.plan_relocation(self.project, copied)

    def test_archived_connection_invalidates_stale_identity(self):
        self.install()
        with closing(sqlite3.connect(self.manager.root / "state.db")) as db:
            with db:
                row = db.execute("SELECT * FROM projects WHERE path=?", (str(self.project),)).fetchone()
                db.execute("INSERT OR REPLACE INTO projects VALUES (?, ?, ?, ?)", row)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT valid FROM project_identities WHERE path=?", (str(self.project),)).fetchone()[0], 0)
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertEqual(preview["confidence"], "review")
        self.assertEqual(self.manager.relocation_hints(moved), [str(self.project)])
        self.assertEqual(self.manager.discover_relocations(candidate=moved)["candidates"][0]["confidence"], "review")

    def test_ambiguous_historical_backup_requires_review_and_restore_confirmation(self):
        self.install()
        extra = self.project / ".rigsmith" / "custom.txt"
        extra.write_text("history", encoding="utf-8")
        backup_id = self.manager.backup(extra)
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertFalse(next(item for item in preview["backups"] if item["id"] == backup_id)["associated"])
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "every ambiguous backup"):
            self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True, backup_decisions={backup_id: "retain"})
        with self.assertRaisesRegex(RigsmithError, "historical destination"):
            self.manager.restore_backup(backup_id)
        self.assertFalse(self.project.exists())
        self.manager.restore_backup(backup_id, confirm_historical=True)
        self.assertEqual((self.project / ".rigsmith" / "custom.txt").read_text(encoding="utf-8"), "history")

    def test_pending_operation_needs_review_and_cannot_be_forgotten(self):
        self.install()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        from rigsmith.core import digest
        current = digest(router.read_bytes())
        with self.manager.connect() as db:
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("pending", str(self.project), "RIGSMITH.md", "UPDATE", current, digest(b"different"), None, "prepared"))
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "interrupted operation"):
            self.manager.forget_missing_project(self.project)
        preview = self.manager.plan_relocation(self.project, moved)
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "explicitly confirm"):
            self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True, review_pending=True)
        self.assertEqual(self.manager.recover()[0]["state"], "cancelled")

    def test_known_move_blocks_install_before_registration_is_reconciled(self):
        wanted = self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "project relocation"):
            self.manager.plan_project(moved, wanted)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    def test_missing_legacy_identity_can_be_mapped_explicitly(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_identities")
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertFalse(preview["identity_match"])
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "unique verified match"):
            self.manager.apply_relocation(preview, automatic=True)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True)
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))

    def test_pinned_edited_settings_and_unrelated_project_survive(self):
        release = self.manager.active()["release"]
        wanted = self.manager.project_files(self.project, "default", "pinned", release)
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        settings = self.project / ".rigsmith" / "project.json"
        data = json.loads(settings.read_text(encoding="utf-8"))
        data["note"] = "local edit"
        settings.write_text(json.dumps(data), encoding="utf-8")
        notes = self.project / ".rigsmith" / "context.md"
        notes.write_text("private notes", encoding="utf-8")
        other = self.root / "other"
        other.mkdir()
        other_wanted = self.manager.project_files(other, "default")
        self.manager.apply_project(other, other_wanted, self.manager.plan_project(other, other_wanted), set())
        other_before = {path.name: path.read_bytes() for path in (other / ".rigsmith").iterdir()}
        with self.manager.connect() as db:
            other_registration = db.execute("SELECT * FROM projects WHERE path=?", (str(other),)).fetchone()
            other_receipts = db.execute("SELECT * FROM receipts WHERE scope=? ORDER BY path", (str(other),)).fetchall()
        settings_before = settings.read_bytes()
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertEqual(preview["registration"]["policy"], "pinned")
        self.assertEqual(next(item for item in preview["files"] if item["path"] == "project.json")["status"], "modified")
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True)
        self.assertEqual((moved / ".rigsmith" / "project.json").read_bytes(), settings_before)
        self.assertIn("private notes", self.manager.context(moved))
        self.assertEqual(self.manager.project_status(moved)["settings"]["profile_snapshot"], data["profile_snapshot"])
        self.assertEqual({path.name: path.read_bytes() for path in (other / ".rigsmith").iterdir()}, other_before)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT * FROM projects WHERE path=?", (str(other),)).fetchone(), other_registration)
            self.assertEqual(db.execute("SELECT * FROM receipts WHERE scope=? ORDER BY path", (str(other),)).fetchall(), other_receipts)
        plan = self.manager.plan_project(moved, self.manager.project_files(moved, "default", "pinned", release))
        self.assertEqual(next(item for item in plan if item["path"] == "project.json")["status"], "CONFLICT")

    def test_relocated_project_settings_guard_profile_deletion_and_release_activation(self):
        release = self.manager.active()["release"]
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom-follow"
        profile["skills"] = [skill for skill in profile["skills"] if skill != "harness-ai-plans"]
        self.manager.save_profile(profile)
        self.install()
        settings_path = self.project / ".rigsmith" / "project.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings.update({"profile": "custom-follow", "policy": "follow", "release": None, "profile_snapshot": None})
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        settings_before = settings_path.read_bytes()

        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True)

        with self.assertRaises(RigsmithError) as deletion_error:
            self.manager.delete_profile("custom-follow")
        self.assertIn(str(moved), str(deletion_error.exception))
        self.assertIn("custom-follow", self.manager.profiles())

        source = self.root / "updated-source"
        shutil.copytree(self.manager.release(release), source)
        agent_path = source / "agents" / "developer" / "agent.json"
        agent = json.loads(agent_path.read_text(encoding="utf-8"))
        agent["skills"].append("harness-ai-plans")
        agent_path.write_text(json.dumps(agent), encoding="utf-8")
        updated = self.manager.stage_release(source)
        with self.assertRaises(RigsmithError) as activation_error:
            self.manager.activate_release(updated["version_hash"], check_following_components=True)
        self.assertIn(str(moved), str(activation_error.exception))
        self.assertIn("harness-ai-plans", str(activation_error.exception))
        self.assertEqual(self.manager.active()["release"], release)
        self.assertEqual((moved / ".rigsmith" / "project.json").read_bytes(), settings_before)
        self.assertFalse(self.project.exists())

    def test_discovery_is_logically_read_only_and_bounded(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        tables = ("projects", "receipts", "backups", "operations", "project_identities", "project_backup_links",
                  "relocation_history", "relocation_preferences")
        def snapshot():
            with self.manager.connect() as db:
                return {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in tables}
        before = snapshot()
        self.manager.discover_relocations(candidate=moved)
        self.manager.plan_relocation(self.project, moved)
        self.assertFalse(self.manager.auto_relocate_enabled())
        self.assertEqual(snapshot(), before)
        with patch("rigsmith.core.time.monotonic", side_effect=itertools.chain([0.0], itertools.repeat(3.0))):
            result = self.manager.discover_relocations(candidate=moved)
        self.assertTrue(result["incomplete"])
        self.assertEqual(snapshot(), before)

    def test_bad_backup_cannot_be_automatically_retargeted(self):
        self.install(original_router=True)
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
            stored = Path(db.execute("SELECT stored FROM backups WHERE id=?", (backup_id,)).fetchone()[0])
        moved = self.root / "moved"
        self.project.rename(moved)
        stored.write_text("corrupt", encoding="utf-8")
        preview = self.manager.plan_relocation(self.project, moved)
        item = next(item for item in preview["backups"] if item["id"] == backup_id)
        self.assertTrue(item["integrity_error"])
        self.assertEqual(preview["confidence"], "review")
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "cannot be retargeted"):
            self.manager.apply_relocation(preview, confirmed=True, backup_decisions={backup_id: "retarget"})
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    def test_backup_owned_by_another_project_cannot_be_retargeted(self):
        self.install(original_router=True)
        other = self.root / "other"
        other.mkdir()
        wanted = self.manager.project_files(other, "default")
        self.manager.apply_project(other, wanted, self.manager.plan_project(other, wanted), set())
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
            db.execute("UPDATE receipts SET backup=? WHERE scope=? AND path='RIGSMITH.md'", (backup_id, str(other)))
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        item = next(item for item in preview["backups"] if item["id"] == backup_id)
        self.assertTrue(item["conflicting_owner"])
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "another owner"):
            self.manager.apply_relocation(preview, confirmed=True, backup_decisions={backup_id: "retarget"})
        self.assertEqual(self.manager.projects()[0]["path"], str(other))

    def test_retained_referenced_backup_is_reviewed_on_a_later_move(self):
        self.install(original_router=True)
        other = self.root / "other"
        other.mkdir()
        wanted = self.manager.project_files(other, "default")
        self.manager.apply_project(other, wanted, self.manager.plan_project(other, wanted), set())
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
            db.execute("UPDATE receipts SET backup=? WHERE scope=? AND path='RIGSMITH.md'", (backup_id, str(other)))
        moved = self.root / "moved"
        self.project.rename(moved)
        first = self.manager.plan_relocation(self.project, moved)
        with self.manager.lock():
            self.manager.apply_relocation(first, confirmed=True, backup_decisions={backup_id: "retain"})
        with self.manager.connect() as db:
            db.execute("UPDATE receipts SET backup=NULL WHERE scope=? AND path='RIGSMITH.md'", (str(other),))
        moved_again = self.root / "moved-again"
        moved.rename(moved_again)
        second = self.manager.plan_relocation(moved, moved_again)
        item = next(item for item in second["backups"] if item["id"] == backup_id)
        self.assertEqual(item["original"], str(self.project / ".rigsmith" / "RIGSMITH.md"))
        self.assertFalse(item["associated"])
        self.assertEqual(second["confidence"], "review")
        with self.manager.lock():
            self.manager.apply_relocation(second, confirmed=True, backup_decisions={backup_id: "retarget"})
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT original FROM backups WHERE id=?", (backup_id,)).fetchone()[0],
                             str(moved_again / ".rigsmith" / "RIGSMITH.md"))
            self.assertIsNone(db.execute("SELECT 1 FROM relocation_retained_backups WHERE backup_id=?", (backup_id,)).fetchone())

    def test_missing_referenced_backup_blocks_relocation(self):
        self.install(original_router=True)
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
            db.execute("DELETE FROM backups WHERE id=?", (backup_id,))
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "Referenced project backups are missing"):
            self.manager.plan_relocation(self.project, moved)

    def test_malformed_receipt_hash_never_proves_ownership(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("UPDATE receipts SET hash='not-a-sha256' WHERE scope=? AND path='project.json'", (str(self.project),))
        with self.manager.lock():
            baseline = self.manager.backfill_project_identities()
        self.assertEqual(baseline[0]["status"], "review")
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "Invalid receipt hash"):
            self.manager.plan_relocation(self.project, moved)

    def test_preference_backfill_and_disable(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_identities")
        self.assertFalse(self.manager.auto_relocate_enabled())
        with self.manager.lock():
            result = self.manager.set_auto_relocate(True)
        self.assertTrue(result["enabled"])
        self.assertEqual(result["baseline"][0]["status"], "recorded")
        self.assertTrue(self.manager.auto_relocate_enabled())
        with self.manager.lock():
            self.manager.set_auto_relocate(False)
        self.assertFalse(self.manager.auto_relocate_enabled())

    def test_enable_preference_and_baseline_roll_back_together(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_identities")
            db.execute("CREATE TRIGGER fail_preference BEFORE INSERT ON relocation_preferences "
                       "BEGIN SELECT RAISE(ABORT, 'injected preference failure'); END")
        with self.manager.lock(), self.assertRaisesRegex(sqlite3.IntegrityError, "injected preference failure"):
            self.manager.set_auto_relocate(True)
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM project_identities").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM relocation_preferences").fetchone())

    def test_pending_remove_with_original_backup_recovers_at_destination(self):
        from rigsmith.core import digest
        self.install(original_router=True)
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = digest(router.read_bytes())
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("remove-pending", str(self.project), "RIGSMITH.md", "REMOVE", before, None, backup_id, "prepared"))
        router.write_text("original", encoding="utf-8")
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertTrue(preview["pending"][0]["safe"])
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True, review_pending=True)
            recovered = self.manager.recover()
        self.assertEqual(recovered[0]["state"], "completed")
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(moved),)).fetchone())

    def test_malformed_journal_and_reused_source_cannot_be_recovered(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("bad", str(self.project), "RIGSMITH.md", "UNKNOWN", None, None, None, "prepared"))
        with self.assertRaisesRegex(RigsmithError, "Invalid action"):
            self.manager.recover()
        with self.manager.connect() as db:
            db.execute("DELETE FROM operations WHERE id='bad'")
            from rigsmith.core import digest
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("reused", str(self.project), "RIGSMITH.md", "CREATE", None, digest(b"new"), None, "prepared"))
        moved = self.root / "moved"
        self.project.rename(moved)
        shutil.copytree(moved, self.project)
        with self.assertRaisesRegex(RigsmithError, "identity changed"):
            self.manager.recover()
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM operations WHERE id='reused'").fetchone()[0], "prepared")

    def test_concurrent_reviewed_applications_serialize_and_replay(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        start = threading.Barrier(2)
        outcomes = []
        failures = []
        def apply():
            try:
                start.wait(timeout=10)
                with self.manager.lock():
                    outcomes.append(self.manager.apply_relocation(preview, confirmed=True))
            except Exception as exc:
                failures.append(exc)
        workers = [threading.Thread(target=apply, daemon=True) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
        self.assertFalse(any(worker.is_alive() for worker in workers))
        self.assertFalse(failures)
        self.assertEqual(sorted(item["already_relocated"] for item in outcomes), [False, True])
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM relocation_history").fetchone()[0], 1)

    def test_ambiguous_backup_can_be_reviewed_and_retargeted(self):
        self.install()
        extra = self.project / ".rigsmith" / "custom.txt"
        extra.write_text("history", encoding="utf-8")
        backup_id = self.manager.backup(extra)
        moved = self.root / "moved"
        self.project.rename(moved)
        (moved / ".rigsmith" / "custom.txt").write_text("newer", encoding="utf-8")
        preview = self.manager.plan_relocation(self.project, moved)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True, backup_decisions={backup_id: "retarget"})
            self.manager.restore_backup(backup_id)
        self.assertEqual((moved / ".rigsmith" / "custom.txt").read_text(encoding="utf-8"), "history")
        self.assertFalse(self.project.exists())
        records = self.manager.backups()
        self.assertEqual(next(row for row in records if row["id"] == backup_id)["origin"], str(extra))

    def test_orphaned_destination_receipt_and_reused_source_block_relocation(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.manager.connect() as db:
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (str(moved), "orphan", "hash", None))
        with self.assertRaisesRegex(RigsmithError, "existing receipts ownership"):
            self.manager.plan_relocation(self.project, moved)
        with self.manager.connect() as db:
            db.execute("DELETE FROM receipts WHERE scope=?", (str(moved),))
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("orphan-operation", str(moved), "project.json", "CREATE", None, "not-used", None, "prepared"))
        with self.assertRaisesRegex(RigsmithError, "existing operations ownership"):
            self.manager.plan_relocation(self.project, moved)
        with self.manager.connect() as db:
            db.execute("DELETE FROM operations WHERE id='orphan-operation'")
        self.project.mkdir()
        with self.assertRaisesRegex(RigsmithError, "still exists"):
            self.manager.plan_relocation(self.project, moved)

    def test_replacement_at_registered_path_cannot_inherit_identity(self):
        wanted = self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        shutil.copytree(moved, self.project)
        with self.assertRaisesRegex(RigsmithError, "identity changed"):
            self.manager.plan_project(self.project, wanted)
        self.assertIn("identity changed", self.manager.project_status(self.project)["identity_error"])
        with self.assertRaisesRegex(RigsmithError, "identity changed"):
            self.manager.context(self.project)
        with self.manager.lock():
            baseline = self.manager.backfill_project_identities()
        self.assertEqual(baseline[0]["status"], "review")
        self.assertIn("identity changed", baseline[0]["reason"])
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT valid FROM project_identities WHERE path=?", (str(self.project),)).fetchone()[0], 1)

    def test_replacement_during_apply_cannot_receive_registration(self):
        import rigsmith.core as core
        wanted = self.install()
        plan = self.manager.plan_project(self.project, wanted)
        with self.manager.connect() as db:
            original_id = db.execute("SELECT id FROM project_identities WHERE path=?", (str(self.project),)).fetchone()[0]
        original_read = core.read_json
        moved = self.root / "moved-during-apply"
        replaced = False
        def replace_then_read(path, default=None):
            nonlocal replaced
            if not replaced and path == self.project / ".rigsmith" / "project.json":
                replaced = True
                self.project.rename(moved)
                shutil.copytree(moved, self.project)
            return original_read(path, default)
        with patch("rigsmith.core.read_json", side_effect=replace_then_read):
            with self.assertRaisesRegex(RigsmithError, "identity changed during"):
                self.manager.apply_project(self.project, wanted, plan, set())
        self.assertTrue(replaced)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT id FROM project_identities WHERE path=?", (str(self.project),)).fetchone()[0], original_id)

    def test_relocation_supports_spaces_and_non_ascii_paths(self):
        wanted = self.install()
        moved = self.root / "Projet déplacé 项目"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True)
        self.assertTrue(all(item["status"] == "KEEP" for item in self.manager.plan_project(moved, wanted)))

    def test_unavailable_old_parent_and_unsafe_managed_paths_are_blocked(self):
        old_parent = self.root / "parent"
        old_parent.mkdir()
        project = old_parent / "project"
        project.mkdir()
        wanted = self.manager.project_files(project, "default")
        self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
        moved_parent = self.root / "parent-moved"
        self.assertTrue(old_parent.resolve().is_relative_to(self.root.resolve()))
        self.assertTrue(moved_parent.parent.resolve().is_relative_to(self.root.resolve()))
        old_parent.rename(moved_parent)
        moved = moved_parent / "project"
        with self.assertRaisesRegex(RigsmithError, "parent is unavailable"):
            self.manager.plan_relocation(project, moved)

    def test_unreadable_original_parent_never_counts_as_a_move_or_forget(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        with patch("rigsmith.core.os.scandir", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                self.manager.plan_relocation(self.project, moved)
            with self.assertRaises(PermissionError):
                self.manager.forget_missing_project(self.project)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM projects WHERE path=?", (str(self.project),)).fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(self.project),)).fetchone())

    def test_non_regular_destination_and_traversing_receipt_are_blocked(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        router = moved / ".rigsmith" / "RIGSMITH.md"
        router.unlink()
        router.mkdir()
        with self.assertRaisesRegex(RigsmithError, "not a regular file"):
            self.manager.plan_relocation(self.project, moved)
        router.rmdir()
        with self.manager.connect() as db:
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (str(self.project), "../escape", "hash", None))
        with self.assertRaisesRegex(RigsmithError, "Invalid managed path"):
            self.manager.plan_relocation(self.project, moved)

    @unittest.skipUnless(os.name == "nt", "case aliases depend on Windows path semantics")
    def test_case_alias_receipts_and_alternate_streams_are_rejected(self):
        self.install()
        with self.manager.connect() as db:
            row = db.execute("SELECT hash, backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (str(self.project), "rigsmith.md", *row))
        with self.manager.lock():
            baseline = self.manager.backfill_project_identities()
        self.assertEqual(baseline[0]["status"], "review")
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "Duplicate managed receipt path"):
            self.manager.plan_relocation(self.project, moved)
        with self.manager.connect() as db:
            db.execute("DELETE FROM receipts WHERE scope=? AND path='rigsmith.md'", (str(self.project),))
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (str(self.project), "file:stream", row[0], None))
        with self.assertRaisesRegex(RigsmithError, "Invalid managed path"):
            self.manager.plan_relocation(self.project, moved)

    def test_receipt_hardlinks_are_not_treated_as_distinct_owned_files(self):
        self.install()
        link = self.project / ".rigsmith" / "second-router"
        try:
            os.link(self.project / ".rigsmith" / "RIGSMITH.md", link)
        except OSError as exc:
            self.skipTest(f"Creating a hard link is unavailable: {exc}")
        with self.manager.connect() as db:
            row = db.execute("SELECT hash, backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", (str(self.project), link.name, *row))
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "same file"):
            self.manager.plan_relocation(self.project, moved)

    def test_symlink_candidate_is_rejected(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        alias = self.root / "alias"
        try:
            alias.symlink_to(moved, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Creating directory symlinks is unavailable: {exc}")
        with self.assertRaisesRegex(RigsmithError, "Links and reparse points"):
            self.manager.plan_relocation(self.project, alias)

    def test_duplicate_directory_evidence_never_automatically_reconciles(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.manager.connect() as db:
            identity = db.execute("SELECT root_dev, root_ino, config_dev, config_ino FROM project_identities WHERE path=?", (str(self.project),)).fetchone()
            db.execute("INSERT INTO project_identities VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("duplicate", str(self.root / "other"), *identity, 1))
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertEqual(preview["confidence"], "review")
        self.assertIn("Directory identity is not unique", preview["reasons"])
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "unique verified"):
            self.manager.apply_relocation(preview, automatic=True)

    def test_real_cross_volume_copy_delete_requires_manual_review(self):
        workspace = (SOURCE_ROOT / ".rigsmith").resolve()
        if os.stat(self.root).st_dev == os.stat(workspace).st_dev:
            self.skipTest("Test temp directory and workspace are on the same volume")
        self.install()
        with tempfile.TemporaryDirectory(prefix="relocation-test-", dir=workspace) as destination_dir:
            destination_parent = Path(destination_dir).resolve()
            self.assertTrue(destination_parent.is_relative_to(workspace))
            moved = destination_parent / "project"
            shutil.copytree(self.project, moved)
            original = self.project.resolve(strict=True)
            self.assertTrue(original.is_relative_to(self.root.resolve()))
            shutil.rmtree(original)
            preview = self.manager.plan_relocation(self.project, moved)
            self.assertFalse(preview["identity_match"])
            self.assertEqual(preview["confidence"], "review")
            with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "unique verified"):
                self.manager.apply_relocation(preview, automatic=True)
            with self.manager.lock():
                self.manager.apply_relocation(preview, confirmed=True)
            self.assertEqual(self.manager.projects()[0]["path"], str(moved))

    @unittest.skipUnless(os.name == "nt", "case-only rename test requires the tested Windows filesystem")
    def test_case_only_rename_preserves_single_owner(self):
        wanted = self.install()
        moved = self.root / "PROJECT"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "project relocation"):
            self.manager.plan_project(moved, wanted)
        view = self.manager.project_views()[0]
        self.assertEqual(view["path_state"], "case-changed")
        self.assertEqual(view["relocations"][0]["new"], str(moved.resolve()))
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertEqual(preview["old_state"], "case-only")
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True)
            self.assertTrue(self.manager.apply_relocation(preview, confirmed=True)["already_relocated"])
        self.assertEqual(self.manager.projects()[0]["path"], str(moved.resolve()))
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)

    @unittest.skipUnless(os.name == "nt", "case aliases depend on Windows path semantics")
    def test_replay_rejects_a_new_registration_using_old_path_alias(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        with self.manager.lock():
            self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.connect() as db:
            db.execute("INSERT INTO projects VALUES (?, ?, ?, ?)", (str(self.root / "PROJECT"), "default", "follow", None))
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "another spelling"):
            self.manager.apply_relocation(preview, confirmed=True)

    def test_corrupt_identity_state_is_not_trusted_for_automatic_matching(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("UPDATE project_identities SET valid=2 WHERE path=?", (str(self.project),))
        with self.assertRaisesRegex(RigsmithError, "invalid verification state"):
            self.manager.plan_project(self.project, self.manager.project_files(self.project, "default"))
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertFalse(preview["identity_match"])
        with self.manager.lock(), self.assertRaisesRegex(RigsmithError, "unique verified"):
            self.manager.apply_relocation(preview, automatic=True)

    @unittest.skipUnless(os.environ.get("RIGSMITH_LEGACY_RELEASE"), "set RIGSMITH_LEGACY_RELEASE to an archived pre-feature release")
    def test_actual_legacy_release_database_and_lifecycle(self):
        release = Path(os.environ["RIGSMITH_LEGACY_RELEASE"])
        home = self.root / "legacy-home"
        one, two, pinned = (self.root / name for name in ("legacy-one", "legacy-two", "legacy-pinned"))
        script = r'''
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from rigsmith.core import Manager, digest
manager = Manager(Path(sys.argv[2]))
paths = [Path(value) for value in sys.argv[4:]]
action = sys.argv[3]
if action == "seed":
    manifest = manager.stage_release(Path(sys.argv[1]))
    manager.activate_release(manifest["version_hash"])
    profile = manager.profiles()["default"].copy()
    profile["id"] = "custom-pinned"
    manager.save_profile(profile)
    for index, project in enumerate(paths):
        project.mkdir()
        if index == 0:
            (project / ".rigsmith").mkdir()
            (project / ".rigsmith" / "RIGSMITH.md").write_text("legacy original", encoding="utf-8")
        wanted = manager.project_files(project, "custom-pinned" if index == 2 else "default",
                                       "pinned" if index == 2 else "follow",
                                       manifest["version_hash"] if index == 2 else None)
        manager.apply_project(project, wanted, manager.plan_project(project, wanted), set())
    settings = paths[2] / ".rigsmith" / "project.json"
    value = json.loads(settings.read_text(encoding="utf-8"))
    value["local_note"] = "preserved"
    settings.write_text(json.dumps(value), encoding="utf-8")
    router = paths[2] / ".rigsmith" / "RIGSMITH.md"
    manager.backup(router)
    with manager.connect() as db:
        db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   ("legacy-pending", str(paths[2]), "RIGSMITH.md", "UPDATE", digest(router.read_bytes()),
                    digest(b"after"), None, "prepared"))
elif action == "reinstall":
    project = paths[0]
    wanted = manager.project_files(project, "default")
    manager.apply_project(project, wanted, manager.plan_project(project, wanted), set())
elif action == "restore":
    with manager.connect() as db:
        backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(paths[0]),)).fetchone()[0]
    manager.restore_backup(backup_id)
elif action == "forget":
    manager.forget_missing_project(paths[0])
elif action == "install":
    project = paths[0]
    project.mkdir()
    wanted = manager.project_files(project, "default")
    manager.apply_project(project, wanted, manager.plan_project(project, wanted), set())
'''
        def legacy(action, *paths):
            subprocess.run([sys.executable, "-c", script, str(release), str(home), action, *map(str, paths)],
                           check=True, capture_output=True, text=True, encoding="utf-8", timeout=45)
        legacy("seed", one, two, pinned)
        db_path = home / ".rigsmith" / "state.db"
        with closing(sqlite3.connect(db_path)) as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='project_identities'").fetchone())
            legacy_columns = {table: [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
                              for table in ("projects", "receipts", "backups", "operations")}
        moved = self.root / "legacy-moved"
        one.rename(moved)
        manager = Manager(home)
        with manager.lock():
            baseline = manager.backfill_project_identities()
        statuses = {item["project"]: item["status"] for item in baseline}
        self.assertEqual(statuses[str(one)], "review")
        self.assertEqual(statuses[str(two)], "recorded")
        self.assertEqual(statuses[str(pinned)], "review")
        with manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM project_identities WHERE path=?", (str(one),)).fetchone())
            for table, columns in legacy_columns.items():
                self.assertEqual([row[1] for row in db.execute(f"PRAGMA table_info({table})")], columns)
        preview = manager.plan_relocation(one, moved)
        with manager.lock():
            result = manager.apply_relocation(preview, confirmed=True)
        old_id = result["project_id"]
        legacy("restore", moved)
        self.assertEqual((moved / ".rigsmith" / "RIGSMITH.md").read_text(encoding="utf-8"), "legacy original")
        legacy("reinstall", moved)
        with manager.connect() as db:
            self.assertEqual(db.execute("SELECT valid FROM project_identities WHERE id=?", (old_id,)).fetchone()[0], 0)
        moved_again = self.root / "legacy-again"
        moved.rename(moved_again)
        legacy("forget", moved)
        legacy("install", moved)
        with manager.lock():
            manager.backfill_project_identities()
        with manager.connect() as db:
            new_id = db.execute("SELECT id FROM project_identities WHERE path=? AND valid=1", (str(moved),)).fetchone()[0]
            self.assertNotEqual(old_id, new_id)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT state FROM operations WHERE id='legacy-pending'").fetchone()[0], "prepared")
        self.assertEqual(json.loads((pinned / ".rigsmith" / "project.json").read_text(encoding="utf-8"))["local_note"], "preserved")

    @unittest.skipUnless(os.name == "nt", "automatic filesystem verification is currently implemented for Windows")
    def test_discovery_and_explicit_reconciliation(self):
        self.install()
        moved = self.root / "moved"
        self.project.rename(moved)
        before = self.manager.projects()
        discovery = self.manager.discover_relocations(candidate=moved)
        self.assertEqual(len(discovery["candidates"]), 1)
        self.assertEqual(discovery["candidates"][0]["confidence"], "verified")
        self.assertEqual(before, self.manager.projects())
        with self.manager.lock():
            result = self.manager.reconcile_relocations(candidate=moved, apply=True)
        self.assertEqual(result["results"][0]["status"], "relocated")
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))


if __name__ == "__main__":
    unittest.main()
