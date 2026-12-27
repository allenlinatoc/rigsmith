import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from rigsmith.core import Manager, SOURCE_ROOT
from rigsmith.cli import launcher


class RelocationCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.manager = Manager(self.root / "home")
        release = self.manager.stage_release(SOURCE_ROOT)
        self.manager.activate_release(release["version_hash"])
        wanted = self.manager.project_files(self.project, "default")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        self.command = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]

    def cli(self, *args, cwd=None):
        environment = os.environ.copy()
        environment["PYTHONUTF8"] = "1"
        return subprocess.run([*self.command, *map(str, args)], cwd=cwd or self.root, env=environment,
                              capture_output=True, text=True, encoding="utf-8", timeout=30)

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_context_is_read_only_by_default_and_reconcile_applies(self):
        moved = self.root / "moved project"
        self.project.rename(moved)
        nested = moved / "nested"
        nested.mkdir()
        context = self.cli("context", cwd=nested)
        self.assertEqual(context.returncode, 0, context.stderr)
        self.assertIn("Shared AI operating guidance", context.stdout)
        self.assertIn("projects relocate", context.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        listed = self.cli("projects")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout)[0]["relocations"][0]["new"], str(moved))
        status = self.cli("status", cwd=nested)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["relocation_from"], [str(self.project)])
        preview = self.cli("projects", "reconcile", "--project", moved.name)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["results"][0]["status"], "verified")
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        applied = self.cli("projects", "reconcile", "--project", moved, "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(json.loads(applied.stdout)["results"][0]["status"], "relocated")
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_opted_in_nested_context_reconciles_and_can_be_disabled(self):
        enabled = self.cli("projects", "auto-relocate", "--enable")
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertTrue(json.loads(enabled.stdout)["enabled"])
        moved = self.root / "renamed"
        self.project.rename(moved)
        nested = moved / "deep"
        nested.mkdir()
        context = self.cli("context", cwd=nested)
        self.assertEqual(context.returncode, 0, context.stderr)
        self.assertIn("Relocated", context.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))
        disabled = self.cli("projects", "auto-relocate", "--disable")
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertFalse(self.manager.auto_relocate_enabled())

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_reconcile_searches_an_explicit_different_parent(self):
        destination_parent = self.root / "selected parent"
        destination_parent.mkdir()
        moved = destination_parent / "moved project"
        self.project.rename(moved)

        preview = self.cli("projects", "reconcile", "--search-root", destination_parent)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        results = json.loads(preview.stdout)["results"]
        self.assertEqual([(item["old"], item["new"], item["status"]) for item in results],
                         [(str(self.project), str(moved), "verified")])
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

        applied = self.cli("projects", "reconcile", "--search-root", destination_parent, "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(json.loads(applied.stdout)["results"][0]["status"], "relocated")
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_opted_in_install_reconciles_before_planning_files(self):
        self.assertEqual(self.cli("projects", "auto-relocate", "--enable").returncode, 0)
        moved = self.root / "renamed"
        self.project.rename(moved)
        before = (moved / ".rigsmith" / "project.json").read_bytes()
        result = self.cli("install", "--project", moved, "--apply")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Relocated", result.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))
        self.assertEqual((moved / ".rigsmith" / "project.json").read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_ambiguous_backup_disables_automatic_context_move(self):
        extra = self.project / ".rigsmith" / "unmanaged.txt"
        extra.write_text("unmanaged", encoding="utf-8")
        self.manager.backup(extra)
        self.assertEqual(self.cli("projects", "auto-relocate", "--enable").returncode, 0)
        moved = self.root / "moved"
        self.project.rename(moved)
        result = self.cli("context", cwd=moved)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Historical backup destinations require review", result.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    def test_default_mutations_refuse_a_known_unreconciled_move(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        before = {item.name: item.read_bytes() for item in (moved / ".rigsmith").iterdir()}
        for args in (("install", "--project", moved, "--apply", "--overwrite-all"),
                     ("uninstall", "--project", moved, "--apply", "--overwrite-all"),
                     ("pin", self.manager.active()["release"], "--project", moved, "--overwrite-all")):
            result = self.cli(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("relocation", result.stderr.lower())
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        self.assertEqual({item.name: item.read_bytes() for item in (moved / ".rigsmith").iterdir()}, before)

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_symlink_context_never_triggers_automatic_relocation(self):
        self.assertEqual(self.cli("projects", "auto-relocate", "--enable").returncode, 0)
        moved = self.root / "moved"
        self.project.rename(moved)
        alias = self.root / "alias"
        try:
            alias.symlink_to(moved, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Creating directory symlinks is unavailable: {exc}")
        context = self.cli("context", "--project", alias)
        self.assertEqual(context.returncode, 0, context.stderr)
        self.assertIn("needs review", context.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        install = self.cli("install", "--project", alias, "--apply", "--overwrite-all")
        self.assertNotEqual(install.returncode, 0)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        hidden_alias = alias / ".." / moved.name
        hidden = self.cli("install", "--project", hidden_alias, "--apply", "--overwrite-all")
        self.assertNotEqual(hidden.returncode, 0)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    def test_manual_legacy_mapping_and_exact_replay(self):
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_identities")
        moved = self.root / "legacy moved"
        self.project.rename(moved)
        context = self.cli("context", cwd=moved)
        self.assertEqual(context.returncode, 0, context.stderr)
        self.assertIn("unregistered", context.stderr)
        discovery = self.cli("projects", "reconcile", "--project", moved)
        self.assertEqual(discovery.returncode, 0, discovery.stderr)
        self.assertIn("No recorded identity", json.loads(discovery.stdout)["unmatched"][0]["reason"])
        args = ("projects", "relocate", "--from", self.project, "--to", moved)
        preview = self.cli(*args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["confidence"], "review")
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        applied = self.cli(*args, "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))
        replay = self.cli(*args, "--apply")
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertTrue(json.loads(replay.stdout)["already_relocated"])

    def test_reviewed_revision_rejects_changes_between_cli_invocations(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        args = ("projects", "relocate", "--from", self.project, "--to", moved)
        preview = self.cli(*args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        revision = json.loads(preview.stdout)["revision"]
        settings = moved / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        settings.write_bytes(original + b" ")
        stale = self.cli(*args, "--apply", "--revision", revision)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("changed since the reviewed revision", stale.stderr)
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        settings.write_bytes(original)
        applied = self.cli(*args, "--apply", "--revision", revision)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        replay = self.cli(*args, "--apply", "--revision", revision)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        wrong = self.cli(*args, "--apply", "--revision", "0" * 64)
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("does not match", wrong.stderr)

    def test_incompatible_options_are_rejected(self):
        result = self.cli("projects", "list", "--apply")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not valid", result.stderr)
        self.assertNotEqual(self.cli("projects", "auto-relocate", "--enable", "--disable").returncode, 0)
        self.assertNotEqual(self.cli("projects", "relocate", "--from", self.project).returncode, 0)

    def test_manual_backup_review_and_historical_restore_confirmation(self):
        extra = self.project / ".rigsmith" / "user-notes.txt"
        extra.write_text("prior", encoding="utf-8")
        backup_id = self.manager.backup(extra)
        moved = self.root / "moved"
        self.project.rename(moved)
        args = ("projects", "relocate", "--from", self.project, "--to", moved)
        preview = self.cli(*args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertFalse(next(item for item in json.loads(preview.stdout)["backups"] if item["id"] == backup_id)["associated"])
        self.assertNotEqual(self.cli(*args, "--apply").returncode, 0)
        applied = self.cli(*args, "--apply", "--retain-backup", backup_id)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        refused = self.cli("restore", backup_id)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("historical destination", refused.stderr)
        restored = self.cli("restore", backup_id, "--confirm-historical")
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(extra.read_text(encoding="utf-8"), "prior")

    def test_manual_move_preserves_pinned_snapshot_and_local_edits(self):
        release = self.manager.active()["release"]
        wanted = self.manager.project_files(self.project, "default", "pinned", release)
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        settings = self.project / ".rigsmith" / "project.json"
        value = json.loads(settings.read_text(encoding="utf-8"))
        value["local_note"] = "preserved"
        settings.write_text(json.dumps(value), encoding="utf-8")
        before = settings.read_bytes()
        moved = self.root / "pinned moved"
        self.project.rename(moved)
        args = ("projects", "relocate", "--from", self.project, "--to", moved)
        preview = self.cli(*args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["registration"]["policy"], "pinned")
        applied = self.cli(*args, "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual((moved / ".rigsmith" / "project.json").read_bytes(), before)
        status = self.cli("status", "--project", moved)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["settings"]["profile_snapshot"], value["profile_snapshot"])

    def test_search_errors_are_reported_and_homes_are_isolated(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        result = self.cli("projects", "reconcile", "--project", moved,
                          "--search-root", self.root / "missing-search-root", "--apply")
        self.assertEqual(result.returncode, 2)
        self.assertTrue(json.loads(result.stdout)["incomplete"])
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        other_home = self.root / "other-home"
        isolated = subprocess.run([sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(other_home),
                                   "projects", "list"], capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(isolated.returncode, 0, isolated.stderr)
        self.assertEqual(json.loads(isolated.stdout), [])

    def test_installed_python_launcher_accepts_relocation_commands(self):
        launcher(self.manager)
        moved = self.root / "moved"
        self.project.rename(moved)
        result = subprocess.run([sys.executable, str(self.manager.root / "bin" / "rigsmith.py"), "projects", "relocate",
                                 "--from", str(self.project), "--to", str(moved)],
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["new"], str(moved))


if __name__ == "__main__":
    unittest.main()
