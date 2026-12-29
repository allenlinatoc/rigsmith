import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sqlite3
import os
import json
import shutil
import subprocess

from rigsmith.core import Manager, RigsmithError, SOURCE_ROOT, atomic_write, digest, json_bytes
from rigsmith.native_skills import (classify_destination, initialize_registration_schema, inspect_destination,
                                    inspect_link_destination, plan_link_destinations, plan_copy_destinations,
                                    plan_registration, stage_verified_copy, verified_packages,
                                    recover_unchanged_operations, _backup_prepared_copy, _prepare_copy_operations,
                                    _publish_prepared_create, _guard_owned_copy, _remove_prepared_copy,
                                    _commit_kept_copies, _detach_prepared_copy, apply_registration, recover_registration,
                                    remove_registration_links, windows_readonly_archive_evidence, _prepare_link_creations,
                                    _publish_prepared_link, _apply_link_registration)


class NativePackageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.manager = Manager(Path(self.temporary.name) / "home")
        self.release = self.manager.stage_release(SOURCE_ROOT)["version_hash"]

    def select_experimental_link_release(self, release_id):
        # R26 excludes links from lifecycle integration. Keep the historical
        # engine retarget tests isolated from the public activation boundary.
        with self.assertRaisesRegex(RigsmithError, "conflicts block"):
            self.manager.activate_release(release_id)
        self.manager.verify_release(release_id)
        pointer = self.manager.active()
        pointer["release"] = release_id
        atomic_write(self.manager.root / "active.json", json_bytes(pointer))

    def test_inventory_includes_complete_verified_packages(self):
        result = verified_packages(self.manager, self.release)
        manifest = self.manager.verify_release(self.release)
        self.assertEqual(result["release"], self.release)
        self.assertEqual(result["version"], manifest["version"])
        self.assertIn("harness-ai-plans", result["packages"])
        for name, contents in result["packages"].items():
            expected = {key[len(f"skills/{name}/"):] for key in manifest["files"]
                        if key.startswith(f"skills/{name}/")}
            self.assertEqual(set(contents), expected)
            for path, data in contents.items():
                self.assertEqual(data, (self.manager.release(self.release) / "skills" / name / path).read_bytes())
        self.assertIn("references/defaults.json", result["packages"]["harness-ai-plans"])
        scanner = result["packages"]["harness-skill-scanner"]
        self.assertTrue({"SKILL.md", "scripts/scan.py", "references/security-checklist.md"} <= scanner.keys())

    def test_changed_archive_is_not_published(self):
        path = self.manager.release(self.release) / "skills" / "harness-ai-plans" / "SKILL.md"
        path.write_bytes(path.read_bytes() + b"changed")
        with self.assertRaises(RigsmithError):
            verified_packages(self.manager, self.release)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_mirror_replacement_requires_review_and_no_owned_links(self):
        from rigsmith.native_skills import (forget_readonly_skill_mirror, plan_readonly_skill_mirror, record_readonly_skill_mirror,
                                            recorded_readonly_skill_mirror)
        self.manager.activate_release(self.release)
        first = Path(self.temporary.name) / "mirror-a"
        second = Path(self.temporary.name) / "mirror-b"
        for mirror in (first, second):
            mirror.mkdir()
            shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            previous = plan_readonly_skill_mirror(self.manager, self.release, first)
            record_readonly_skill_mirror(self.manager, previous)
            self.assertEqual(recorded_readonly_skill_mirror(self.manager, self.release), previous)
            selection = ["harness-ai-plans"]
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            apply_registration(self.manager, preview)
            replacement = plan_readonly_skill_mirror(self.manager, self.release, second)
            with self.assertRaisesRegex(RigsmithError, "Remove owned links"):
                record_readonly_skill_mirror(self.manager, replacement, replace=previous)
            with self.assertRaisesRegex(RigsmithError, "Remove owned links"):
                forget_readonly_skill_mirror(self.manager, previous)
            self.assertEqual(recorded_readonly_skill_mirror(self.manager, self.release), previous)
            remove = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                       strategy="individual-links", remove_stale=True)
            apply_registration(self.manager, remove)
            record_readonly_skill_mirror(self.manager, replacement, replace=previous)
            self.assertEqual(recorded_readonly_skill_mirror(self.manager, self.release), replacement)
            with self.assertRaisesRegex(RigsmithError, "record changed since review"):
                record_readonly_skill_mirror(self.manager, previous, replace=previous)
            with self.assertRaisesRegex(RigsmithError, "record changed since review"):
                forget_readonly_skill_mirror(self.manager, previous)
            with patch("rigsmith.native_skills.volume_is_read_only", return_value=False):
                forget_readonly_skill_mirror(self.manager, replacement)
            self.assertIsNone(recorded_readonly_skill_mirror(self.manager, self.release))
            self.assertTrue((second / "skills" / "harness-ai-plans" / "SKILL.md").is_file())
        self.manager.verify_release(self.release)

    def test_reading_mirror_record_is_read_only_and_rejects_corrupt_identity(self):
        from rigsmith.native_skills import recorded_readonly_skill_mirror
        empty = Manager(Path(self.temporary.name) / "empty-home")
        self.assertIsNone(recorded_readonly_skill_mirror(empty, self.release))
        self.assertFalse(empty.root.exists())
        initialize_registration_schema(self.manager)
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_mirrors VALUES (?, ?, ?)",
                       (self.release, str(Path(self.temporary.name) / "mirror"), json.dumps([True, 2, 3])))
        with self.assertRaisesRegex(RigsmithError, "Invalid protected skill mirror record"):
            recorded_readonly_skill_mirror(self.manager, self.release)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT root_identity FROM native_skill_mirrors WHERE release=?", (self.release,)).fetchone()[0],
                             json.dumps([True, 2, 3]))

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_owned_mirror_link_can_be_removed_after_protection_is_lost(self):
        from rigsmith.native_skills import plan_readonly_skill_mirror, record_readonly_skill_mirror
        self.manager.activate_release(self.release)
        mirror = Path(self.temporary.name) / "mirror"
        mirror.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            record_readonly_skill_mirror(self.manager, plan_readonly_skill_mirror(self.manager, self.release, mirror))
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            apply_registration(self.manager, preview)
        resource = mirror / "skills" / selected[0] / "SKILL.md"
        original = resource.read_bytes()
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=False):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                        strategy="individual-links", remove_stale=True)
            self.assertTrue(preview["fallback_required"])
            self.assertTrue(preview["link_candidate"]["removal_available_without_archive_protection"])
            owned_link = root / selected[0]
            moved_link = root / "saved-owned-link"
            owned_link.rename(moved_link)
            owned_link.mkdir()
            foreign = owned_link / "user-file"
            foreign.write_bytes(b"preserve")
            with self.assertRaisesRegex(RigsmithError, "changed since preview"):
                apply_registration(self.manager, preview)
            self.assertEqual(foreign.read_bytes(), b"preserve")
            foreign.unlink()
            owned_link.rmdir()
            moved_link.rename(owned_link)
            preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                        strategy="individual-links", remove_stale=True)
            self.assertEqual(len(apply_registration(self.manager, preview)["operations"]), 1)
        self.assertFalse(os.path.lexists(root / selected[0]))
        self.assertEqual(resource.read_bytes(), original)
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            apply_registration(self.manager, preview)
        moved = mirror.with_name("mirror-unavailable")
        mirror.rename(moved)
        try:
            preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                        strategy="individual-links", remove_stale=True)
            self.assertTrue(preview["link_candidate"]["removal_available_without_archive_protection"])
            self.assertEqual(len(apply_registration(self.manager, preview)["operations"]), 1)
            self.assertFalse(os.path.lexists(root / selected[0]))
            self.assertEqual((moved / "skills" / selected[0] / "SKILL.md").read_bytes(), original)
        finally:
            moved.rename(mirror)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_mirror_receipt_rejects_mapping_changed_after_publication(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        mirror = Path(self.temporary.name) / "mirror"
        mirror.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        selected = ["harness-ai-plans"]
        replacement = str(Path(self.temporary.name) / "other-mirror")
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            native_skills.record_readonly_skill_mirror(
                self.manager, native_skills.plan_readonly_skill_mirror(self.manager, self.release, mirror))
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            commit = native_skills._commit_created_link
            def change_mapping(*args, **kwargs):
                with self.manager.connect() as db:
                    db.execute("UPDATE native_skill_mirrors SET path=? WHERE release=?", (replacement, self.release))
                return commit(*args, **kwargs)
            with patch("rigsmith.native_skills._commit_created_link", side_effect=change_mapping):
                with self.assertRaisesRegex(RigsmithError, "mirror record changed since review"):
                    _publish_prepared_link(self.manager, operation)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT path FROM native_skill_mirrors WHERE release=?", (self.release,)).fetchone()[0], replacement)
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_grouped_mirror_link_retargets_between_verified_release_mirrors(self):
        from rigsmith.native_skills import plan_readonly_skill_mirror, record_readonly_skill_mirror
        self.manager.activate_release(self.release)
        first = Path(self.temporary.name) / "mirror-a"
        first.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", first / "skills")
        candidate = Path(self.temporary.name) / "candidate-mirror"
        shutil.copytree(self.manager.release(self.release), candidate)
        entry = candidate / "skills" / "harness-ai-plans" / "SKILL.md"
        entry.write_bytes(entry.read_bytes() + b"\nMirror revision.\n")
        release_b = self.manager.stage_release(candidate)["version_hash"]
        second = Path(self.temporary.name) / "mirror-b"
        second.mkdir()
        shutil.copytree(self.manager.release(release_b) / "skills", second / "skills")
        root = self.manager.home / ".codex" / "skills"
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            for release, mirror in ((self.release, first), (release_b, second)):
                record_readonly_skill_mirror(self.manager, plan_readonly_skill_mirror(self.manager, release, mirror))
            before = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
            self.assertFalse(before["fallback_required"])
            apply_registration(self.manager, before)
            original = inspect_link_destination(root, "rigsmith")
            self.select_experimental_link_release(release_b)
            after = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
            self.assertEqual(after["link_candidate"]["preview"]["actions"][0]["status"], "RETARGET")
            apply_registration(self.manager, after)
            updated = inspect_link_destination(root, "rigsmith")
            self.assertEqual(updated["identity"], original["identity"])
            self.assertEqual((root / "rigsmith" / "harness-ai-plans" / "SKILL.md").read_bytes(),
                             (second / "skills" / "harness-ai-plans" / "SKILL.md").read_bytes())
        self.manager.verify_release(self.release)
        self.manager.verify_release(release_b)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_mirror_link_publication_rejects_changed_mirror_and_preserves_mapping(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        mirror = Path(self.temporary.name) / "mirror"
        mirror.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        resource = mirror / "skills" / selected[0] / "references" / "defaults.json"
        original = resource.read_bytes()
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            evidence = native_skills.plan_readonly_skill_mirror(self.manager, self.release, mirror)
            native_skills.record_readonly_skill_mirror(self.manager, evidence)
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            verify = native_skills._verify_link_creation_inputs
            calls = 0
            def change_mirror(*args):
                nonlocal calls
                verify(*args)
                calls += 1
                if calls == 2:
                    resource.write_bytes(original + b"changed")
            with patch("rigsmith.native_skills._verify_link_creation_inputs", side_effect=change_mirror):
                with self.assertRaisesRegex(RigsmithError, "archive protection changed"):
                    _publish_prepared_link(self.manager, operation)
            self.assertGreaterEqual(calls, 2)
            self.assertFalse(os.path.lexists(root / selected[0]))
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT path FROM native_skill_mirrors WHERE release=?", (self.release,)).fetchone()[0], str(mirror))
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
            resource.write_bytes(original)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_recorded_mirror_link_creation_recovery_and_removal(self):
        from rigsmith.native_skills import plan_readonly_skill_mirror, record_readonly_skill_mirror
        self.manager.activate_release(self.release)
        mirror = Path(self.temporary.name) / "mirror"
        mirror.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            record_readonly_skill_mirror(self.manager, plan_readonly_skill_mirror(self.manager, self.release, mirror))
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            self.assertFalse(preview["fallback_required"])
            self.assertTrue(preview["link_candidate"]["mirror"]["publication_supported"])
            self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["desired"]["target"],
                             str(mirror / "skills" / selected[0]))
            with patch("rigsmith.native_skills._commit_created_link", side_effect=OSError("receipt interrupted")):
                with self.assertRaisesRegex(RigsmithError, "inspect and recover"):
                    apply_registration(self.manager, preview)
            with self.manager.connect() as db:
                recorded_identity = db.execute("SELECT root_identity FROM native_skill_mirrors WHERE release=?", (self.release,)).fetchone()[0]
                db.execute("UPDATE native_skill_mirrors SET root_identity=? WHERE release=?", (json.dumps([1, 2, 3]), self.release))
            with self.assertRaisesRegex(RigsmithError, "mirror record changed since review"):
                recover_registration(self.manager)
            self.assertTrue(os.path.lexists(root / selected[0]))
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_mirrors SET root_identity=? WHERE release=?", (recorded_identity, self.release))
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
            self.assertEqual((root / selected[0] / "SKILL.md").read_bytes(),
                             (mirror / "skills" / selected[0] / "SKILL.md").read_bytes())
            repeat = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                       strategy="individual-links")
            self.assertEqual(apply_registration(self.manager, repeat)["operations"], [])
            remove = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                       strategy="individual-links", remove_stale=True)
            self.assertEqual(len(apply_registration(self.manager, remove)["operations"]), 1)
            self.assertFalse(os.path.lexists(root / selected[0]))
            self.assertTrue((mirror / "skills" / selected[0] / "SKILL.md").is_file())
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_link_preview_reports_recorded_mirror_without_enabling_publication(self):
        from rigsmith.native_skills import plan_readonly_skill_mirror, record_readonly_skill_mirror
        self.manager.activate_release(self.release)
        mirror = Path(self.temporary.name) / "mirror"
        mirror.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        observation = {"root_read_only": False, "all_directory_volumes_read_only": False, "checked_directories": 1}
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True), \
                patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation):
            reviewed = plan_readonly_skill_mirror(self.manager, self.release, mirror)
            record_readonly_skill_mirror(self.manager, reviewed)
            preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                        strategy="individual-links")
            self.assertEqual(preview["link_candidate"]["mirror"],
                             {"recorded": reviewed, "status": "verified", "publication_supported": False})
            self.assertTrue(preview["fallback_required"])
            resource = mirror / "skills" / "harness-ai-plans" / "references" / "defaults.json"
            resource.write_bytes(resource.read_bytes() + b"changed")
            changed = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                        strategy="individual-links")
            self.assertEqual(changed["link_candidate"]["mirror"]["status"], "unavailable")
            self.assertNotEqual(changed["revision"], preview["revision"])
            self.assertTrue(changed["fallback_required"])
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_mirror_record_requires_fresh_review_and_preserves_existing_mapping(self):
        from rigsmith.native_skills import forget_readonly_skill_mirror, plan_readonly_skill_mirror, record_readonly_skill_mirror
        mirror = Path(self.temporary.name) / "mirror"
        alternate = Path(self.temporary.name) / "alternate"
        mirror.mkdir()
        alternate.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        shutil.copytree(self.manager.release(self.release) / "skills", alternate / "skills")
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            reviewed = plan_readonly_skill_mirror(self.manager, self.release, mirror)
            entry = mirror / "skills" / "harness-ai-plans" / "SKILL.md"
            original = entry.read_bytes()
            entry.write_bytes(original + b"changed")
            with self.assertRaisesRegex(RigsmithError, "differs from the verified release"):
                record_readonly_skill_mirror(self.manager, reviewed)
            with self.manager.connect() as db:
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='native_skill_mirrors'").fetchone())
            entry.write_bytes(original)
            reviewed = plan_readonly_skill_mirror(self.manager, self.release, mirror)
            record_readonly_skill_mirror(self.manager, reviewed)
            record_readonly_skill_mirror(self.manager, reviewed)
            alternative = plan_readonly_skill_mirror(self.manager, self.release, alternate)
            with self.assertRaisesRegex(RigsmithError, "different protected skill mirror"):
                record_readonly_skill_mirror(self.manager, alternative)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT release, path, root_identity FROM native_skill_mirrors").fetchall(),
                                 [(self.release, str(mirror), json.dumps(reviewed["root_identity"]))])
                db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("pending", "key", "CREATE", None, None, None, "prepared"))
            with self.assertRaisesRegex(RigsmithError, "Recover pending native operations"):
                record_readonly_skill_mirror(self.manager, reviewed)
            with self.assertRaisesRegex(RigsmithError, "Recover pending native operations"):
                forget_readonly_skill_mirror(self.manager, reviewed)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows protected mirror observation")
    def test_protected_mirror_verifies_full_tree_without_relocating_release(self):
        from rigsmith.native_skills import _verify_readonly_skill_mirror
        mirror = Path(self.temporary.name) / "mirror"
        mirror.mkdir()
        shutil.copytree(self.manager.release(self.release) / "skills", mirror / "skills")
        canonical = self.manager.release(self.release)
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            evidence = _verify_readonly_skill_mirror(self.manager, self.release, mirror)
            self.assertEqual(evidence["status"], "read-only-mirror")
            self.assertEqual(evidence["release"], self.release)
            self.assertEqual(evidence["path"], str(mirror))
            self.assertEqual(len(evidence["root_identity"]), 3)
            entry = mirror / "skills" / "harness-ai-plans" / "references" / "defaults.json"
            original = entry.read_bytes()
            entry.write_bytes(original + b"changed")
            with self.assertRaisesRegex(RigsmithError, "differs from the verified release"):
                _verify_readonly_skill_mirror(self.manager, self.release, mirror)
            entry.write_bytes(original)
            extra = mirror / "skills" / "harness-ai-plans" / "extra.txt"
            extra.write_bytes(b"unexpected")
            with self.assertRaisesRegex(RigsmithError, "differs from the verified release"):
                _verify_readonly_skill_mirror(self.manager, self.release, mirror)
            extra.unlink()
            hardlink = mirror / "skills" / "harness-ai-plans" / "hardlink.txt"
            os.link(entry, hardlink)
            with self.assertRaisesRegex(RigsmithError, "unsafe object or volume"):
                _verify_readonly_skill_mirror(self.manager, self.release, mirror)
            hardlink.unlink()
            entry.unlink()
            with self.assertRaisesRegex(RigsmithError, "differs from the verified release"):
                _verify_readonly_skill_mirror(self.manager, self.release, mirror)
            entry.write_bytes(original)
            alias = mirror / "skills" / "harness-ai-plans" / "alias"
            try:
                alias.symlink_to(entry)
            except OSError:
                pass  # Symlink creation may require additional Windows privileges.
            else:
                with self.assertRaisesRegex(RigsmithError, "unsafe object or volume"):
                    _verify_readonly_skill_mirror(self.manager, self.release, mirror)
                alias.unlink()
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=False):
            with self.assertRaisesRegex(RigsmithError, "not read-only"):
                _verify_readonly_skill_mirror(self.manager, self.release, mirror)
        with patch("rigsmith.native_skills.volume_is_read_only", side_effect=[True, False]):
            with self.assertRaisesRegex(RigsmithError, "changed during inspection"):
                _verify_readonly_skill_mirror(self.manager, self.release, mirror)
        self.assertEqual(self.manager.release(self.release), canonical)
        self.manager.verify_release(self.release)

    def test_additive_schema_is_idempotent_and_preserves_existing_rows(self):
        with self.manager.connect() as db:
            db.execute("INSERT INTO receipts VALUES (?, ?, ?, ?)", ("legacy", "file", "hash", None))
            columns = db.execute("PRAGMA table_info(receipts)").fetchall()
        initialize_registration_schema(self.manager)
        initialize_registration_schema(self.manager)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT * FROM receipts").fetchall(), [("legacy", "file", "hash", None)])
            self.assertEqual(db.execute("PRAGMA table_info(receipts)").fetchall(), columns)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"native_skill_intents", "native_skill_destinations", "native_skill_consumers",
                             "native_skill_operations", "native_skill_mirrors"} <= tables)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_shared_link_attachment_and_repeat_preserve_owned_links(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])
        version = self.manager.verify_release(self.release)["version"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        for strategy in ("grouped-link", "individual-links"):
            with self.subTest(strategy=strategy):
                names = ["rigsmith"] if strategy == "grouped-link" else selected
                with self.manager.connect() as db:
                    db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                               ("other", "another-client", "user", None, None, json.dumps(selected), strategy))
                    for name in names:
                        target = self.manager.release(self.release) / "skills"
                        if strategy == "individual-links":
                            target /= name
                        link = root / name
                        try:
                            link.symlink_to(target, target_is_directory=True)
                        except OSError as exc:
                            self.skipTest(f"Directory symlinks unavailable: {exc}")
                        identity = inspect_link_destination(root, name)
                        key = os.path.normcase(os.path.normpath(str(link)))
                        db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                   (key, str(root), name, "user", None, self.release, version, json.dumps(selected),
                                    strategy, json.dumps(identity), None))
                        db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
                with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                        patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
                    preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                                strategy=strategy)
                    self.assertEqual(preview["shared_mutation_conflicts"], [])
                    subset = plan_registration(self.manager, client="codex", scope="user", skills=selected[:-1],
                                               strategy=strategy)
                    self.assertTrue(subset["shared_mutation_conflicts"])
                    copy = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                             strategy="copy")
                    self.assertTrue(copy["shared_mutation_conflicts"])
                    with self.manager.connect() as db:
                        db.execute("UPDATE native_skill_destinations SET release=?", ("0" * 64,))
                    changed_release = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                                        strategy=strategy)
                    self.assertTrue(changed_release["shared_mutation_conflicts"])
                    with self.manager.connect() as db:
                        db.execute("UPDATE native_skill_destinations SET release=?", (self.release,))
                    result = _apply_link_registration(self.manager, preview)
                    self.assertEqual(result["operations"], [])
                    again = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                              strategy=strategy)
                    self.assertEqual(_apply_link_registration(self.manager, again)["intent_id"], result["intent_id"])
                with self.manager.connect() as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM native_skill_consumers").fetchone()[0], 2 * len(names))
                    db.execute("DELETE FROM native_skill_consumers")
                    db.execute("DELETE FROM native_skill_destinations")
                    db.execute("DELETE FROM native_skill_intents")
                for name in names:
                    (root / name).unlink()

    def test_shared_link_retarget_is_reported_as_shared_mutation_conflict(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = ["harness-ai-plans"]
        link = root / selected[0]
        target = self.manager.release(self.release) / "skills" / "harness-code-review"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "individual-links"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "individual-links", json.dumps(inspect_link_destination(root, selected[0])), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                    strategy="individual-links")
        self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], "RETARGET")
        self.assertEqual(preview["shared_mutation_conflicts"], selected)
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
        self.assertTrue(preview["fallback_required"])
        self.assertIn("The owned link type cannot be retargeted safely", preview["link_candidate"]["blockers"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_retarget_review_checks_owner_protection_and_link_identity(self):
        from rigsmith import native_skills
        from rigsmith.native_paths import guard_existing_directory, create_directory_exclusive, set_directory_junction
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = ["harness-ai-plans"]
        link = root / selected[0]
        target = self.manager.release(self.release) / "skills" / "harness-code-review"
        with guard_existing_directory(root, allow_create=True) as parent:
            with create_directory_exclusive(parent, selected[0]) as directory:
                set_directory_junction(directory, target)
        key = os.path.normcase(os.path.normpath(str(link)))
        identity = inspect_link_destination(root, selected[0])
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "individual-links"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "individual-links", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            self.assertEqual(native_skills._review_link_retargets(self.manager, preview), selected)
            self.assertEqual(inspect_link_destination(root, selected[0]), identity)
            with self.manager.connect() as db:
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("other", "another-client", "user", None, None, json.dumps(selected), "individual-links"))
                db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
            shared = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                       strategy="individual-links")
            with self.assertRaisesRegex(RigsmithError, "conflicts or lacks archive protection"):
                native_skills._review_link_retargets(self.manager, shared)
            with self.manager.connect() as db:
                db.execute("DELETE FROM native_skill_consumers WHERE intent_id='other'")
                db.execute("DELETE FROM native_skill_intents WHERE id='other'")
            moved = root / "moved"
            link.rename(moved)
            with guard_existing_directory(root, allow_create=True) as parent:
                with create_directory_exclusive(parent, selected[0]) as directory:
                    set_directory_junction(directory, target)
            with self.assertRaisesRegex(RigsmithError, "changed since preview"):
                native_skills._review_link_retargets(self.manager, preview)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_grouped_retarget_review_rejects_overlapping_native_entry(self):
        from rigsmith import native_skills
        from rigsmith.native_paths import guard_existing_directory, create_directory_exclusive, set_directory_junction
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])
        link = root / "rigsmith"
        with guard_existing_directory(root, allow_create=True) as parent:
            with create_directory_exclusive(parent, "rigsmith") as directory:
                set_directory_junction(directory, self.manager.release(self.release) / "skills" / selected[0])
        foreign = root / selected[0]
        foreign.mkdir()
        (foreign / "user-file").write_text("preserve", encoding="utf-8")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "grouped-link"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), "rigsmith", "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "grouped-link", json.dumps(inspect_link_destination(root, "rigsmith")), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
            with self.assertRaisesRegex(RigsmithError, "overlap existing native entries"):
                native_skills._review_link_retargets(self.manager, preview)
        self.assertEqual((foreign / "user-file").read_text(encoding="utf-8"), "preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_retarget_preserves_link_when_intent_changes_before_mutation_and_recovery(self):
        from rigsmith import native_skills
        from rigsmith.native_paths import guard_existing_directory, create_directory_exclusive, set_directory_junction
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = ["harness-ai-plans"]
        target = self.manager.release(self.release) / "skills" / "harness-code-review"
        with guard_existing_directory(root, allow_create=True) as parent:
            with create_directory_exclusive(parent, selected[0]) as directory:
                set_directory_junction(directory, target)
        key = os.path.normcase(os.path.normpath(str(root / selected[0])))
        identity = inspect_link_destination(root, selected[0])
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "individual-links"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "individual-links", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = native_skills._prepare_link_retargets(self.manager, preview)[0]
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_intents SET selection='[]' WHERE id='intent'")
            with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
                native_skills._execute_prepared_link_retarget(self.manager, operation)
            self.assertEqual(inspect_link_destination(root, selected[0]), identity)
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_intents SET selection=? WHERE id='intent'", (json.dumps(selected),))
            save = native_skills._set_prepared_after
            def interrupt(*args):
                saved = save(*args)
                if args[3].get("phase") == "retargeting":
                    raise OSError("interrupted before retarget")
                return saved
            with patch("rigsmith.native_skills._set_prepared_after", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "interrupted before retarget"):
                    native_skills._execute_prepared_link_retarget(self.manager, operation)
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_intents SET selection='[]' WHERE id='intent'")
            with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
                recover_registration(self.manager)
            self.assertEqual(inspect_link_destination(root, selected[0]), identity)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id='intent'").fetchone()[0], "[]")
                db.execute("UPDATE native_skill_intents SET selection=? WHERE id='intent'", (json.dumps(selected),))
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_retarget_journal_cancels_only_unchanged_owned_junction(self):
        from rigsmith import native_skills
        from rigsmith.native_paths import guard_existing_directory, create_directory_exclusive, set_directory_junction
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = ["harness-ai-plans"]
        target = self.manager.release(self.release) / "skills" / "harness-code-review"
        with guard_existing_directory(root, allow_create=True) as parent:
            with create_directory_exclusive(parent, selected[0]) as directory:
                set_directory_junction(directory, target)
        key = os.path.normcase(os.path.normpath(str(root / selected[0])))
        identity = inspect_link_destination(root, selected[0])
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "individual-links"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "individual-links", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = native_skills._prepare_link_retargets(self.manager, preview)[0]
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT action, state FROM native_skill_operations WHERE id=?",
                                            (operation,)).fetchone(), ("RETARGET_LINK", "prepared"))
            self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "cancelled")
            self.assertEqual(inspect_link_destination(root, selected[0]), identity)
            operation = native_skills._prepare_link_retargets(self.manager, preview)[0]
            link = root / selected[0]
            link.rename(root / "moved")
            link.mkdir()
            (link / "user-file").write_text("preserve", encoding="utf-8")
            self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
            self.assertEqual((link / "user-file").read_text(encoding="utf-8"), "preserve")
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
            (link / "user-file").unlink()
            link.rmdir()
            (root / "moved").rename(link)
            def interrupt_with_competing_writer(*args, **kwargs):
                competing = sqlite3.connect(self.manager.root / "state.db", timeout=0)
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        competing.execute("BEGIN IMMEDIATE")
                finally:
                    competing.close()
                raise OSError("injected after retarget")
            with patch("rigsmith.native_skills._commit_retargeted_link", side_effect=interrupt_with_competing_writer):
                with self.assertRaisesRegex(OSError, "injected after retarget"):
                    native_skills._execute_prepared_link_retarget(self.manager, operation)
            changed_target = inspect_link_destination(root, selected[0])
            with patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value={"status": "unavailable"}):
                with self.assertRaisesRegex(RigsmithError, "archive protection changed"):
                    recover_registration(self.manager)
            self.assertEqual(inspect_link_destination(root, selected[0]), changed_target)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
            updated = inspect_link_destination(root, selected[0])
            self.assertEqual(updated["identity"], identity["identity"])
            self.assertNotEqual(updated["target"], identity["target"])
            self.assertEqual((link / "SKILL.md").read_bytes(),
                             (self.manager.release(self.release) / "skills" / selected[0] / "SKILL.md").read_bytes())
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "completed")
                self.assertEqual(json.loads(db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()[0]), updated)
            from rigsmith.native_paths import guard_owned_link
            with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                with guard_owned_link(parent, selected[0], updated, allow_retarget=True) as held:
                    prior = held["retarget"](target)
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(prior), key))
            fresh = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                      strategy="individual-links")
            self.assertEqual(len(_apply_link_registration(self.manager, fresh)["operations"]), 1)
            self.assertEqual((link / "SKILL.md").read_bytes(),
                             (self.manager.release(self.release) / "skills" / selected[0] / "SKILL.md").read_bytes())
            for interruption in ("before-write", "before-receipt"):
                with self.subTest(interruption=interruption):
                    current = inspect_link_destination(root, selected[0])
                    with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                        with guard_owned_link(parent, selected[0], current, allow_retarget=True) as held:
                            prior = held["retarget"](target)
                    with self.manager.connect() as db:
                        db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(prior), key))
                    fresh = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                              strategy="individual-links")
                    pending = native_skills._prepare_link_retargets(self.manager, fresh)[0]
                    if interruption == "before-write":
                        set_after = native_skills._set_prepared_after
                        def interrupt(manager, identifier, previous, after):
                            result = set_after(manager, identifier, previous, after)
                            if after.get("phase") == "retargeting":
                                raise OSError("injected interruption")
                            return result
                        injector = patch("rigsmith.native_skills._set_prepared_after", side_effect=interrupt)
                    else:
                        injector = patch("rigsmith.native_skills._commit_retargeted_link", side_effect=OSError("injected interruption"))
                    with injector, self.assertRaisesRegex(OSError, "injected interruption"):
                        native_skills._execute_prepared_link_retarget(self.manager, pending)
                    self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
                    self.assertEqual((link / "SKILL.md").read_bytes(),
                                     (self.manager.release(self.release) / "skills" / selected[0] / "SKILL.md").read_bytes())
                    with self.manager.connect() as db:
                        self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (pending,)).fetchone()[0], "completed")
            current = inspect_link_destination(root, selected[0])
            with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                with guard_owned_link(parent, selected[0], current, allow_retarget=True) as held:
                    prior = held["retarget"](target)
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(prior), key))
            fresh = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                      strategy="individual-links")
            pending = native_skills._prepare_link_retargets(self.manager, fresh)[0]
            protected = {"value": True}
            set_after = native_skills._set_prepared_after
            def lose_protection(manager, identifier, previous, after):
                result = set_after(manager, identifier, previous, after)
                if after.get("phase") == "retargeting":
                    protected["value"] = False
                return result
            def protection_check(*args):
                return evidence if protected["value"] else {"status": "unavailable"}
            with patch("rigsmith.native_skills.windows_readonly_archive_evidence", side_effect=protection_check), \
                    patch("rigsmith.native_skills._set_prepared_after", side_effect=lose_protection):
                with self.assertRaisesRegex(RigsmithError, "archive protection changed"):
                    native_skills._execute_prepared_link_retarget(self.manager, pending)
            self.assertEqual(inspect_link_destination(root, selected[0]), prior)
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
            current = inspect_link_destination(root, selected[0])
            with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                with guard_owned_link(parent, selected[0], current, allow_retarget=True) as held:
                    prior = held["retarget"](target)
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(prior), key))
            fresh = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                      strategy="individual-links")
            pending = native_skills._prepare_link_retargets(self.manager, fresh)[0]
            with patch("rigsmith.native_skills._commit_retargeted_link", side_effect=OSError("receipt interrupted")):
                with self.assertRaisesRegex(OSError, "receipt interrupted"):
                    native_skills._execute_prepared_link_retarget(self.manager, pending)
            published = inspect_link_destination(root, selected[0])
            link.rename(root / "owned-interrupted")
            with guard_existing_directory(root, allow_create=True, allow_rename=True) as parent:
                with create_directory_exclusive(parent, selected[0]) as directory:
                    set_directory_junction(directory, self.manager.release(self.release) / "skills" / selected[0])
            replacement = inspect_link_destination(root, selected[0])
            self.assertNotEqual(replacement["identity"], published["identity"])
            self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
            self.assertEqual(inspect_link_destination(root, selected[0]), replacement)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (pending,)).fetchone()[0], "prepared")
                self.assertEqual(json.loads(db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?", (key,)).fetchone()[0]), prior)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_grouped_junction_retarget_preserves_identity_and_release(self):
        from rigsmith.native_paths import guard_existing_directory, create_directory_exclusive, set_directory_junction
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])
        with guard_existing_directory(root, allow_create=True) as parent:
            with create_directory_exclusive(parent, "rigsmith") as directory:
                set_directory_junction(directory, self.manager.release(self.release) / "skills" / selected[0])
        identity = inspect_link_destination(root, "rigsmith")
        key = os.path.normcase(os.path.normpath(str(root / "rigsmith")))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "grouped-link"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), "rigsmith", "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "grouped-link", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
            self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], "RETARGET")
            self.assertEqual(len(_apply_link_registration(self.manager, preview)["operations"]), 1)
            changed = inspect_link_destination(root, "rigsmith")
            self.assertEqual(changed["identity"], identity["identity"])
            self.assertTrue((root / "rigsmith" / selected[0] / "SKILL.md").is_file())
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_individual_junctions_retarget_to_new_verified_release(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        def protection(manager, release):
            return {"status": "read-only-volume", "release": release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", side_effect=protection):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            _apply_link_registration(self.manager, preview)
            root = self.manager.home / ".codex" / "skills"
            original = {name: inspect_link_destination(root, name) for name in selected}
            candidate = Path(self.temporary.name) / "candidate-retarget"
            shutil.copytree(self.manager.release(self.release), candidate)
            entry = candidate / "skills" / selected[0] / "SKILL.md"
            entry.write_bytes(entry.read_bytes() + b"\nAdditional guidance.\n")
            release_b = self.manager.stage_release(candidate)["version_hash"]
            self.select_experimental_link_release(release_b)
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            self.assertEqual([item["status"] for item in preview["link_candidate"]["preview"]["actions"]],
                             ["RETARGET", "RETARGET"])
            self.assertEqual(len(_apply_link_registration(self.manager, preview)["operations"]), 2)
            for name in selected:
                self.assertEqual(inspect_link_destination(root, name)["identity"], original[name]["identity"])
                self.assertEqual((root / name / "SKILL.md").read_bytes(),
                                 (self.manager.release(release_b) / "skills" / name / "SKILL.md").read_bytes())
            with self.manager.connect() as db:
                self.assertEqual({row[0] for row in db.execute("SELECT release FROM native_skill_destinations")}, {release_b})
            self.manager.verify_release(self.release)
            self.manager.verify_release(release_b)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_retarget_and_creation_share_a_reviewed_transition(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        def protection(manager, release):
            return {"status": "read-only-volume", "release": release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", side_effect=protection):
            initial = plan_registration(self.manager, client="codex", scope="user", skills=selected[:1],
                                        strategy="individual-links")
            _apply_link_registration(self.manager, initial)
            root = self.manager.home / ".codex" / "skills"
            old = inspect_link_destination(root, selected[0])
            candidate = Path(self.temporary.name) / "candidate-mixed-retarget"
            shutil.copytree(self.manager.release(self.release), candidate)
            entry = candidate / "skills" / selected[0] / "SKILL.md"
            entry.write_bytes(entry.read_bytes() + b"\nAdditional guidance.\n")
            new_release = self.manager.stage_release(candidate)["version_hash"]
            self.select_experimental_link_release(new_release)
            reviewed = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                         strategy="individual-links")
            self.assertEqual([item["status"] for item in reviewed["link_candidate"]["preview"]["actions"]],
                             ["RETARGET", "CREATE"])
            result = _apply_link_registration(self.manager, reviewed)
            self.assertEqual(len(result["operations"]), 2)
            self.assertEqual(inspect_link_destination(root, selected[0])["identity"], old["identity"])
            for name in selected:
                self.assertEqual((root / name / "SKILL.md").read_bytes(),
                                 (self.manager.release(new_release) / "skills" / name / "SKILL.md").read_bytes())
            self.manager.verify_release(self.release)
            self.manager.verify_release(new_release)
            from rigsmith import native_skills
            third = sorted(verified_packages(self.manager, new_release)["packages"])[2]
            next_candidate = Path(self.temporary.name) / "candidate-race-retarget"
            shutil.copytree(self.manager.release(new_release), next_candidate)
            next_entry = next_candidate / "skills" / selected[0] / "SKILL.md"
            next_entry.write_bytes(next_entry.read_bytes() + b"\nFurther guidance.\n")
            next_release = self.manager.stage_release(next_candidate)["version_hash"]
            self.select_experimental_link_release(next_release)
            reviewed = plan_registration(self.manager, client="codex", scope="user", skills=selected + [third],
                                         strategy="individual-links")
            execute = native_skills._execute_prepared_link_retarget
            def compete(manager, operation):
                execute(manager, operation)
                if not (root / third).exists():
                    (root / third).mkdir()
                    (root / third / "user-file").write_text("preserve", encoding="utf-8")
            with patch("rigsmith.native_skills._execute_prepared_link_retarget", side_effect=compete):
                with self.assertRaisesRegex(RigsmithError, "changed during retarget"):
                    _apply_link_registration(self.manager, reviewed)
            self.assertEqual((root / third / "user-file").read_text(encoding="utf-8"), "preserve")
            self.manager.verify_release(next_release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_selection_and_release_change_reconciles_all_actions(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:3]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        def protection(manager, release):
            return {"status": "read-only-volume", "release": release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", side_effect=protection):
            first = plan_registration(self.manager, client="codex", scope="user", skills=selected[:2],
                                      strategy="individual-links")
            _apply_link_registration(self.manager, first)
            root = self.manager.home / ".codex" / "skills"
            retained = inspect_link_destination(root, selected[1])
            candidate = Path(self.temporary.name) / "candidate-all-actions"
            shutil.copytree(self.manager.release(self.release), candidate)
            entry = candidate / "skills" / selected[1] / "SKILL.md"
            entry.write_bytes(entry.read_bytes() + b"\nRevised guidance.\n")
            release_b = self.manager.stage_release(candidate)["version_hash"]
            self.select_experimental_link_release(release_b)
            reviewed = plan_registration(self.manager, client="codex", scope="user", skills=selected[1:],
                                         strategy="individual-links", remove_stale=True)
            self.assertEqual([item["status"] for item in reviewed["link_candidate"]["preview"]["actions"]],
                             ["REMOVE", "RETARGET", "CREATE"])
            result = _apply_link_registration(self.manager, reviewed)
            self.assertEqual(len(result["operations"]), 3)
            self.assertEqual(inspect_link_destination(root, selected[0]), {"kind": "missing"})
            self.assertEqual(inspect_link_destination(root, selected[1])["identity"], retained["identity"])
            for name in selected[1:]:
                self.assertEqual((root / name / "SKILL.md").read_bytes(),
                                 (self.manager.release(release_b) / "skills" / name / "SKILL.md").read_bytes())
            self.manager.verify_release(self.release)
            self.manager.verify_release(release_b)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_shared_link_attachment_rejects_consumer_change_during_finalization(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = ["harness-ai-plans"]
        link = root / selected[0]
        try:
            link.symlink_to(self.manager.release(self.release) / "skills" / selected[0], target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "individual-links"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "individual-links", json.dumps(inspect_link_destination(root, selected[0])), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        verify = native_skills._verify_link_creation_inputs
        def add_consumer(*args):
            verify(*args)
            with self.manager.connect() as db:
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("late", "late-client", "user", None, None, json.dumps(selected), "individual-links"))
                db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("late", key))
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            with patch("rigsmith.native_skills._verify_link_creation_inputs", side_effect=add_consumer):
                with self.assertRaisesRegex(RigsmithError, "consumers changed during finalization"):
                    native_skills._commit_kept_links(self.manager, preview)
        with self.manager.connect() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT intent_id FROM native_skill_consumers")}, {"other", "late"})
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_intents WHERE client='codex'").fetchone()[0], 0)
            db.execute("DELETE FROM native_skill_consumers WHERE intent_id='late'")
            db.execute("DELETE FROM native_skill_intents WHERE id='late'")
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("own", "codex", "user", None, None, json.dumps(selected), "individual-links"))
        changed = False
        def change_intent(*args):
            nonlocal changed
            verify(*args)
            if not changed:
                changed = True
                with self.manager.connect() as db:
                    db.execute("UPDATE native_skill_intents SET selection=? WHERE id=?", ("[]", "own"))
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            with patch("rigsmith.native_skills._verify_link_creation_inputs", side_effect=change_intent):
                with self.assertRaisesRegex(RigsmithError, "intent changed during link finalization"):
                    native_skills._commit_kept_links(self.manager, preview)
        self.assertTrue(changed)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id='own'").fetchone()[0], "[]")
            self.assertEqual([row[0] for row in db.execute("SELECT intent_id FROM native_skill_consumers")], ["other"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_apply_creates_multiple_individual_links_in_new_root(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            self.assertEqual(preview["actual_strategy"], "individual-links")
            self.assertFalse(preview["fallback_required"])
            result = apply_registration(self.manager, preview)
            self.assertEqual(len(result["operations"]), 2)
            with self.manager.connect() as db:
                before = [json.loads(db.execute("SELECT before_state FROM native_skill_operations WHERE id=?",
                                                (operation,)).fetchone()[0]) for operation in result["operations"]]
            self.assertEqual(before[0]["original_root_state"], before[1]["original_root_state"])
            self.assertTrue(before[1]["original_root_state"]["missing"])
            self.assertFalse(before[1]["root_state"]["missing"])
            again = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                      strategy="individual-links")
            self.assertEqual([item["status"] for item in again["link_candidate"]["preview"]["actions"]],
                             ["KEEP", "KEEP"])
            self.assertEqual(apply_registration(self.manager, again)["operations"], [])
            reduced = plan_registration(self.manager, client="codex", scope="user", skills=selected[:1],
                                        strategy="individual-links", remove_stale=True)
            self.assertEqual([item["status"] for item in reduced["link_candidate"]["preview"]["actions"]],
                             ["KEEP", "REMOVE"])
            self.assertEqual(len(apply_registration(self.manager, reduced)["operations"]), 1)
            root = self.manager.home / ".codex" / "skills"
            self.assertEqual(inspect_link_destination(root, selected[1]), {"kind": "missing"})
            with self.manager.connect() as db:
                self.assertEqual(json.loads(db.execute("SELECT skills FROM native_skill_destinations").fetchone()[0]), selected[:1])
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_selection_change_removes_and_creates_reviewed_destinations(self):
        self.manager.activate_release(self.release)
        skills = sorted(verified_packages(self.manager, self.release)["packages"])[:3]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            first = plan_registration(self.manager, client="codex", scope="user", skills=skills[:2],
                                      strategy="individual-links")
            _apply_link_registration(self.manager, first)
            changed = plan_registration(self.manager, client="codex", scope="user", skills=skills[1:],
                                        strategy="individual-links", remove_stale=True)
            self.assertEqual([action["status"] for action in changed["link_candidate"]["preview"]["actions"]],
                             ["REMOVE", "KEEP", "CREATE"])
            result = _apply_link_registration(self.manager, changed)
            self.assertEqual(len(result["operations"]), 2)
            root = self.manager.home / ".codex" / "skills"
            self.assertEqual(inspect_link_destination(root, skills[0]), {"kind": "missing"})
            self.assertEqual(inspect_link_destination(root, skills[1])["kind"], "junction")
            self.assertEqual(inspect_link_destination(root, skills[2])["kind"], "junction")
            with self.manager.connect() as db:
                self.assertEqual([json.loads(row[0]) for row in db.execute("SELECT skills FROM native_skill_destinations")],
                                 [skills[1:], skills[1:]])
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_selection_change_preserves_competing_new_destination(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        skills = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        root = self.manager.home / ".codex" / "skills"
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        remove = native_skills.remove_registration_links
        def compete(*args, **kwargs):
            result = remove(*args, **kwargs)
            destination = root / skills[1]
            destination.mkdir()
            (destination / "user-file").write_text("preserve", encoding="utf-8")
            return result
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            first = plan_registration(self.manager, client="codex", scope="user", skills=skills[:1],
                                      strategy="individual-links")
            _apply_link_registration(self.manager, first)
            changed = plan_registration(self.manager, client="codex", scope="user", skills=skills[1:],
                                        strategy="individual-links", remove_stale=True)
            with patch("rigsmith.native_skills.remove_registration_links", side_effect=compete):
                with self.assertRaisesRegex(RigsmithError, "changed during removal"):
                    _apply_link_registration(self.manager, changed)
        self.assertEqual((root / skills[1] / "user-file").read_text(encoding="utf-8"), "preserve")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_selection_change_interrupted_before_creation_can_be_replanned(self):
        self.manager.activate_release(self.release)
        skills = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        root = self.manager.home / ".codex" / "skills"
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            first = plan_registration(self.manager, client="codex", scope="user", skills=skills[:1],
                                      strategy="individual-links")
            _apply_link_registration(self.manager, first)
            changed = plan_registration(self.manager, client="codex", scope="user", skills=skills[1:],
                                        strategy="individual-links", remove_stale=True)
            with patch("rigsmith.native_skills._prepare_link_creations", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    _apply_link_registration(self.manager, changed)
            self.assertEqual(inspect_link_destination(root, skills[0]), {"kind": "missing"})
            self.assertEqual(inspect_link_destination(root, skills[1]), {"kind": "missing"})
            replanned = plan_registration(self.manager, client="codex", scope="user", skills=skills[1:],
                                          strategy="individual-links", remove_stale=True)
            self.assertEqual([item["status"] for item in replanned["link_candidate"]["preview"]["actions"]], ["CREATE"])
            _apply_link_registration(self.manager, replanned)
            self.assertEqual(inspect_link_destination(root, skills[1])["kind"], "junction")
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_selection_change_rejects_late_consumer_of_kept_link(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        skills = sorted(verified_packages(self.manager, self.release)["packages"])[:3]
        root = self.manager.home / ".codex" / "skills"
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        remove = native_skills.remove_registration_links
        def add_consumer(*args, **kwargs):
            operations = remove(*args, **kwargs)
            key = os.path.normcase(os.path.normpath(str(root / skills[1])))
            with self.manager.connect() as db:
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("late", "late-client", "user", None, None, json.dumps(skills[:2]), "individual-links"))
                db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("late", key))
            return operations
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            first = plan_registration(self.manager, client="codex", scope="user", skills=skills[:2],
                                      strategy="individual-links")
            _apply_link_registration(self.manager, first)
            changed = plan_registration(self.manager, client="codex", scope="user", skills=skills[1:],
                                        strategy="individual-links", remove_stale=True)
            with patch("rigsmith.native_skills.remove_registration_links", side_effect=add_consumer):
                with self.assertRaisesRegex(RigsmithError, "changed during removal"):
                    _apply_link_registration(self.manager, changed)
            self.assertEqual(inspect_link_destination(root, skills[1])["kind"], "junction")
            self.assertEqual(inspect_link_destination(root, skills[2]), {"kind": "missing"})
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_consumers WHERE intent_id='late'").fetchone()[0], 1)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_selection_change_stops_if_archive_protection_is_lost(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        skills = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        root = self.manager.home / ".codex" / "skills"
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        protection = {"value": evidence}
        remove = native_skills.remove_registration_links
        def lose_protection(*args, **kwargs):
            operations = remove(*args, **kwargs)
            protection["value"] = {"status": "unavailable"}
            return operations
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", side_effect=lambda *args: protection["value"]):
            first = plan_registration(self.manager, client="codex", scope="user", skills=skills[:1],
                                      strategy="individual-links")
            _apply_link_registration(self.manager, first)
            changed = plan_registration(self.manager, client="codex", scope="user", skills=skills[1:],
                                        strategy="individual-links", remove_stale=True)
            with patch("rigsmith.native_skills.remove_registration_links", side_effect=lose_protection):
                with self.assertRaisesRegex(RigsmithError, "protection has not been established"):
                    _apply_link_registration(self.manager, changed)
            self.assertEqual(inspect_link_destination(root, skills[1]), {"kind": "missing"})
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_rejects_replaced_root_and_preserves_pending_operation(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operations = _prepare_link_creations(self.manager, preview)
            _publish_prepared_link(self.manager, operations[0])
            root = self.manager.home / ".codex" / "skills"
            original = root.parent / "original-skills"
            root.rename(original)
            root.mkdir()
            marker = root / "user-file"
            marker.write_text("preserve", encoding="utf-8")
            with self.assertRaisesRegex(RigsmithError, "Native root changed"):
                native_skills._advance_link_root_snapshots(self.manager, operations[0], operations)
            self.assertEqual(marker.read_text(encoding="utf-8"), "preserve")
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?",
                                            (operations[1],)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_interruption_rolls_back_receipt_and_sibling_update(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            with patch("rigsmith.native_skills._advance_link_root_snapshots", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    _apply_link_registration(self.manager, preview)
            root = self.manager.home / ".codex" / "skills"
            self.assertEqual(inspect_link_destination(root, selected[0])["kind"], "junction")
            self.assertEqual(inspect_link_destination(root, selected[1]), {"kind": "missing"})
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state, count(*) FROM native_skill_operations GROUP BY state ORDER BY state").fetchall(),
                                 [("prepared", 2)])
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
            recover_registration(self.manager)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations WHERE state='completed'").fetchone()[0], 1)
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_recovery_with_existing_root_preserves_sibling(self):
        self.manager.activate_release(self.release)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            with patch("rigsmith.native_skills._commit_created_link", side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    _apply_link_registration(self.manager, preview)
            recover_registration(self.manager)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations WHERE state='prepared'").fetchone()[0], 1)
            completed = root / selected[0]
            moved = root / "held-link"
            completed.rename(moved)
            completed.mkdir()
            self.assertEqual([item["state"] for item in recover_unchanged_operations(self.manager)], ["needs_review"])
            completed.rmdir()
            moved.rename(completed)
            result = recover_unchanged_operations(self.manager)
            self.assertEqual([item["state"] for item in result], ["cancelled"])
            again = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                      strategy="individual-links")
            self.assertEqual([action["status"] for action in again["link_candidate"]["preview"]["actions"]],
                             ["KEEP", "CREATE"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_unchanged_link_batch_cancels_all_preparations(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            _prepare_link_creations(self.manager, preview)
            result = recover_unchanged_operations(self.manager)
            self.assertEqual([item["state"] for item in result], ["cancelled", "cancelled"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_recovery_preserves_competing_destination_and_all_journals(self):
        self.manager.activate_release(self.release)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            _prepare_link_creations(self.manager, preview)
            competing = root / selected[1]
            competing.mkdir()
            marker = competing / "user-file"
            marker.write_text("preserve", encoding="utf-8")
            result = recover_unchanged_operations(self.manager)
            self.assertEqual([item["state"] for item in result], ["needs_review", "needs_review"])
            self.assertEqual(marker.read_text(encoding="utf-8"), "preserve")
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations WHERE state='prepared'").fetchone()[0], 2)
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_rejects_changed_pending_context(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operations = _prepare_link_creations(self.manager, preview)
            _publish_prepared_link(self.manager, operations[0])
            with self.manager.connect() as db:
                first, second = [json.loads(db.execute("SELECT before_state FROM native_skill_operations WHERE id=?",
                                                       (operation,)).fetchone()[0]) for operation in operations]
                self.assertEqual(first["original_root_state"], second["original_root_state"])
                self.assertNotEqual(first["root_state"], second["root_state"])
                second["root_state"] = first["root_state"]
                db.execute("UPDATE native_skill_operations SET before_state=? WHERE id=?",
                           (json.dumps(second), operations[1]))
            with self.assertRaisesRegex(RigsmithError, "Native link batch changed"):
                native_skills._advance_link_root_snapshots(self.manager, operations[0], operations[:1])
            with self.manager.connect() as db:
                before, serialized = db.execute("SELECT before_state, after_state FROM native_skill_operations WHERE id=?",
                                                (operations[1],)).fetchone()
                changed = json.loads(serialized)
                changed["context"]["revision"] = "different-review"
                db.execute("UPDATE native_skill_operations SET after_state=? WHERE id=?",
                           (json.dumps(changed), operations[1]))
            with self.assertRaisesRegex(RigsmithError, "Pending native link changed"):
                native_skills._advance_link_root_snapshots(self.manager, operations[0], operations)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT before_state, state FROM native_skill_operations WHERE id=?",
                                            (operations[1],)).fetchone(), (before, "prepared"))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_missing_member_rolls_back_publication_receipt(self):
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operations = _prepare_link_creations(self.manager, preview)
            with self.manager.connect() as db:
                db.execute("DELETE FROM native_skill_operations WHERE id=?", (operations[1],))
            with self.assertRaisesRegex(RigsmithError, "batch member disappeared"):
                _publish_prepared_link(self.manager, operations[0])
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?",
                                            (operations[0],)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_creation_rejects_consumer_added_before_receipt(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        key = os.path.normcase(os.path.normpath(str(root / selected[0])))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        commit = native_skills._commit_created_link
        def add_consumer_before_commit(*args, **kwargs):
            with self.manager.connect() as db:
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("late", "late-client", "user", None, None, json.dumps(selected), "individual-links"))
                db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("late", key))
            return commit(*args, **kwargs)
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            with patch("rigsmith.native_skills._commit_created_link", side_effect=add_consumer_before_commit):
                with self.assertRaisesRegex(RigsmithError, "consumers appeared before creation receipt"):
                    _publish_prepared_link(self.manager, operation)
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchone()[0], "late")
            self.assertEqual(inspect_link_destination(root, selected[0])["kind"], "junction")
            self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_link_receipt_preserves_intent_inserted_after_preparation(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        commit = native_skills._commit_created_link
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            with self.manager.connect() as db:
                context = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0])["context"]

            def insert_intent(*args, **kwargs):
                with self.manager.connect() as db:
                    db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (context["intent_id"], "codex", "user", None, None, "[]", "individual-links"))
                return commit(*args, **kwargs)

            with patch("rigsmith.native_skills._commit_created_link", side_effect=insert_intent):
                with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
                    _publish_prepared_link(self.manager, operation)
            with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
                recover_registration(self.manager)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id=?", (context["intent_id"],)).fetchone()[0], "[]")
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_creation_rejects_consumer_added_before_receipt(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        key = os.path.normcase(os.path.normpath(str(root / selected[0])))
        commit = native_skills._commit_created_copy
        def add_consumer_before_commit(*args, **kwargs):
            with self.manager.connect() as db:
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("late", "late-client", "user", None, None, json.dumps(selected), "copy"))
                db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("late", key))
            return commit(*args, **kwargs)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with patch("rigsmith.native_skills._commit_created_copy", side_effect=add_consumer_before_commit):
            with self.assertRaisesRegex(RigsmithError, "consumers appeared before creation receipt"):
                _publish_prepared_create(self.manager, operation)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchone()[0], "late")
        self.assertEqual((root / selected[0] / "SKILL.md").read_bytes(),
                         (self.manager.release(self.release) / "skills" / selected[0] / "SKILL.md").read_bytes())
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_publication_rejects_legacy_journal_without_intent_evidence(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0])
            del after["context"]["expected_intent"]
            del after["context"]["intent_batch"]
            db.execute("UPDATE native_skill_operations SET after_state=? WHERE id=?", (json.dumps(after, sort_keys=True), operation))
        with self.assertRaisesRegex(RigsmithError, "lacks reviewed intent evidence"):
            _publish_prepared_create(self.manager, operation)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_removal_holds_ownership_lock_during_file_deletion(self):
        from rigsmith import native_paths
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        operation = _prepare_copy_operations(self.manager, preview)[0]
        delete = native_paths._windows_mark_delete
        checked = False

        def verify_lock(handle):
            nonlocal checked
            if not checked:
                competing = sqlite3.connect(self.manager.root / "state.db", timeout=0)
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        competing.execute("BEGIN IMMEDIATE")
                finally:
                    competing.close()
                checked = True
            return delete(handle)

        with patch("rigsmith.native_paths._windows_mark_delete", side_effect=verify_lock):
            _remove_prepared_copy(self.manager, operation)
        self.assertTrue(checked)
        self.assertFalse((self.manager.home / ".codex" / "skills" / selected[0]).exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "completed")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_removal_rejects_changed_intent_before_deleting_files(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        apply_registration(self.manager, preview)
        root = self.manager.home / ".codex" / "skills"
        entry = root / selected[0] / "SKILL.md"
        original = entry.read_bytes()
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], strategy="copy", remove_stale=True)
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_intents SET selection='[]' WHERE id=?", (preview["intent_id"],))
        with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
            _remove_prepared_copy(self.manager, operation)
        self.assertEqual(entry.read_bytes(), original)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id=?", (preview["intent_id"],)).fetchone()[0], "[]")
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_batch_records_earlier_completed_intent_transition(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans", "harness-code-review"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        result = apply_registration(self.manager, preview)
        self.assertEqual(len(result["operations"]), 2)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations WHERE state='completed'").fetchone()[0], 2)
        repeat = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        self.assertEqual(apply_registration(self.manager, repeat)["operations"], [])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_receipt_preserves_intent_inserted_after_preparation(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0])
        context = after["context"]
        commit = native_skills._commit_created_copy

        def insert_intent(*args, **kwargs):
            with self.manager.connect() as db:
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (context["intent_id"], "codex", "user", None, None, json.dumps(selected), "copy"))
                unrelated = {**context, "intent_batch": "0" * 32}
                db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                           ("f" * 32, "unrelated", "CREATE", "{}", json.dumps({"context": unrelated}), None, "completed"))
            return commit(*args, **kwargs)

        with patch("rigsmith.native_skills._commit_created_copy", side_effect=insert_intent):
            with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
                _publish_prepared_create(self.manager, operation)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id=?", (context["intent_id"],)).fetchone()[0], json.dumps(selected))
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
        with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
            recover_registration(self.manager)
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_finalization_preserves_intent_changed_after_preview(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        destination = root / selected[0]
        for relative, data in verified_packages(self.manager, self.release)["packages"][selected[0]].items():
            path = destination / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("own", "codex", "user", None, None, json.dumps(selected), "copy"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "copy", json.dumps(inspect_destination(root, selected[0])), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("own", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        verify = native_skills._verify_held_tree
        changed = False
        def change_intent(*args):
            nonlocal changed
            verify(*args)
            if not changed:
                changed = True
                with self.manager.connect() as db:
                    db.execute("UPDATE native_skill_intents SET selection=? WHERE id=?", ("[]", "own"))
        with patch("rigsmith.native_skills._verify_held_tree", side_effect=change_intent):
            with self.assertRaisesRegex(RigsmithError, "intent changed during finalization"):
                _commit_kept_copies(self.manager, preview)
        self.assertTrue(changed)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id='own'").fetchone()[0], "[]")
            self.assertEqual(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchone()[0], "own")
        self.assertTrue((destination / "SKILL.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_shared_copy_attachment_rejects_consumer_change_during_finalization(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        destination = root / selected[0]
        for relative, data in verified_packages(self.manager, self.release)["packages"][selected[0]].items():
            path = destination / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "copy"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "copy", json.dumps(inspect_destination(root, selected[0])), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        verify = native_skills._verify_held_tree
        added = False
        def add_consumer(*args):
            nonlocal added
            verify(*args)
            if not added:
                added = True
                with self.manager.connect() as db:
                    db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                               ("late", "late-client", "user", None, None, json.dumps(selected), "copy"))
                    db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("late", key))
        with patch("rigsmith.native_skills._verify_held_tree", side_effect=add_consumer):
            with self.assertRaisesRegex(RigsmithError, "copy consumers changed during finalization"):
                _commit_kept_copies(self.manager, preview)
        with self.manager.connect() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT intent_id FROM native_skill_consumers")}, {"other", "late"})
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_intents WHERE client='codex'").fetchone()[0], 0)
            db.execute("DELETE FROM native_skill_consumers WHERE intent_id='late'")
            db.execute("DELETE FROM native_skill_intents WHERE id='late'")
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        calls = 0
        def modify_archive_before_commit(*args):
            nonlocal calls
            calls += 1
            verify(*args)
            if calls == 2:
                entry = self.manager.release(self.release) / "skills" / selected[0] / "SKILL.md"
                entry.write_bytes(entry.read_bytes() + b"modified")
        with patch("rigsmith.native_skills._verify_held_tree", side_effect=modify_archive_before_commit):
            with self.assertRaises(RigsmithError):
                _commit_kept_copies(self.manager, preview)
        self.assertGreaterEqual(calls, 2)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_intents WHERE client='codex'").fetchone()[0], 0)
            self.assertEqual([row[0] for row in db.execute("SELECT intent_id FROM native_skill_consumers")], ["other"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_malformed_link_batch_is_rejected_before_native_writes(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            with self.manager.connect() as db:
                after = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0])
                after["batch"] = [operation, operation]
                db.execute("UPDATE native_skill_operations SET after_state=? WHERE id=?", (json.dumps(after), operation))
            with self.assertRaisesRegex(RigsmithError, "invalid link batch"):
                _publish_prepared_link(self.manager, operation)
            with self.assertRaisesRegex(RigsmithError, "invalid link batch"):
                recover_unchanged_operations(self.manager)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_batch_competing_destination_rolls_back_receipt(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = sorted(verified_packages(self.manager, self.release)["packages"])[:2]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        advance = native_skills._advance_link_root_snapshots
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            operations = _prepare_link_creations(self.manager, preview)
            root = self.manager.home / ".codex" / "skills"
            def compete(*args, **kwargs):
                other = root / selected[1]
                other.mkdir()
                (other / "user-file").write_text("preserve", encoding="utf-8")
                return advance(*args, **kwargs)
            with patch("rigsmith.native_skills._advance_link_root_snapshots", side_effect=compete):
                with self.assertRaisesRegex(RigsmithError, "Pending native link changed"):
                    _publish_prepared_link(self.manager, operations[0])
            self.assertEqual((root / selected[1] / "user-file").read_text(encoding="utf-8"), "preserve")
            with self.manager.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations WHERE state='prepared'").fetchone()[0], 2)

    def test_schema_creation_rolls_back_if_interrupted(self):
        # Establish the pre-existing schema outside the fault injection.
        with self.manager.connect():
            pass
        original_connect = sqlite3.connect

        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if sql.startswith("CREATE TABLE IF NOT EXISTS native_skill_consumers"):
                    raise sqlite3.OperationalError("injected failure")
                return super().execute(sql, parameters)

        def connect(*args, **kwargs):
            return original_connect(*args, **kwargs, factory=FailingConnection)

        with patch("rigsmith.core.sqlite3.connect", side_effect=connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected failure"):
                initialize_registration_schema(self.manager)
        with self.manager.connect() as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='native_skill_intents'").fetchone())
        initialize_registration_schema(self.manager)

    def test_user_preview_is_read_only_and_link_fallback_is_explicit(self):
        self.manager.activate_release(self.release)
        database = self.manager.root / "state.db"
        before = database.read_bytes() if database.exists() else None
        plan = plan_registration(self.manager, client="codex", scope="user",
                                 skills=["harness-ai-plans"], strategy="individual-links")
        self.assertEqual(plan["actual_strategy"], "copy")
        self.assertTrue(plan["fallback_required"])
        self.assertEqual(plan["preview"]["actions"][0]["status"], "CREATE")
        self.assertFalse((self.manager.home / ".codex").exists())
        self.assertEqual(before, database.read_bytes() if database.exists() else None)
        self.assertEqual(plan, plan_registration(self.manager, client="codex", scope="user",
                                                 skills=["harness-ai-plans"], strategy="individual-links"))
        self.assertEqual(plan["link_candidate"]["preview"]["actions"][0]["status"], "CREATE")
        if os.name == "nt":
            self.assertEqual(plan["link_candidate"]["preview"]["actions"][0]["desired"]["kind"], "junction")
        self.assertTrue(plan["link_candidate"]["ownership_available"])
        self.assertIn("Archive write protection has not been established", plan["link_candidate"]["blockers"])

    def test_unsupported_platform_preview_discloses_apply_limitation_without_journaling(self):
        self.manager.activate_release(self.release)
        database = self.manager.root / "state.db"
        before = database.read_bytes() if database.exists() else None
        with patch("rigsmith.native_skills._native_mutation_available", return_value=False):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                        strategy="copy")
            self.assertFalse(preview["platform_mutation_available"])
            self.assertIn("unavailable on this platform", preview["platform_mutation_reason"])
            with self.assertRaisesRegex(RigsmithError, "unavailable on this platform"):
                apply_registration(self.manager, preview)
        with patch("rigsmith.native_skills._native_mutation_available", return_value=True):
            supported = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                          strategy="copy")
            self.assertTrue(supported["platform_mutation_available"])
            self.assertNotEqual(preview["revision"], supported["revision"])
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        self.assertEqual(before, database.read_bytes() if database.exists() else None)

    def test_public_apply_rejects_reviewed_link_fallback_without_native_writes(self):
        self.manager.activate_release(self.release)
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "unavailable"}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                        strategy="individual-links")
            self.assertTrue(preview["fallback_required"])
            with self.assertRaisesRegex(RigsmithError, "explicitly choose the proposed copy"):
                apply_registration(self.manager, preview)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0], 0)
        if os.name == "nt":
            copy = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                     strategy="copy")
            self.assertFalse(copy["fallback_required"])
            apply_registration(self.manager, copy)
            entry = self.manager.home / ".codex" / "skills" / "harness-ai-plans" / "SKILL.md"
            self.assertEqual(entry.read_bytes(), (self.manager.release(self.release) / "skills" /
                                                  "harness-ai-plans" / "SKILL.md").read_bytes())

    def test_malformed_or_wrong_release_protection_never_enables_links(self):
        self.manager.activate_release(self.release)
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        cases = [
            {"status": "read-only-volume"},
            {"status": [], "release": self.release, "root_identity": [1, 2, 3]},
            {"status": "read-only-volume", "release": "0" * 64, "root_identity": [1, 2, 3]},
            {"status": "read-only-volume", "release": self.release, "root_identity": [1, 0, 0]},
            {"status": "read-only-volume", "release": self.release, "root_identity": [True, 2, 3]},
        ]
        for evidence in cases:
            with self.subTest(evidence=evidence), \
                    patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                    patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
                preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                            strategy="individual-links")
                self.assertTrue(preview["fallback_required"])
                with self.assertRaisesRegex(RigsmithError, "explicitly choose the proposed copy"):
                    apply_registration(self.manager, preview)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_link_permission_failure_requires_recovery_and_reviewed_copy_fallback(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            reviewed = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                         strategy="individual-links")
            with patch("rigsmith.native_skills._publish_prepared_link", side_effect=PermissionError("injected denial")):
                with self.assertRaisesRegex(RigsmithError, "recover any pending operations.*explicit copy alternative"):
                    apply_registration(self.manager, reviewed)
        root = self.manager.home / ".codex" / "skills"
        self.assertFalse(root.exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT action, state FROM native_skill_operations").fetchall(),
                             [("CREATE_LINK", "prepared")])
        self.assertEqual([item["state"] for item in recover_unchanged_operations(self.manager)], ["cancelled"])
        copy = plan_registration(self.manager, client="codex", scope="user", skills=selected, strategy="copy")
        self.assertFalse(copy["fallback_required"])
        apply_registration(self.manager, copy)
        self.assertEqual((root / selected[0] / "SKILL.md").read_bytes(),
                         (self.manager.release(self.release) / "skills" / selected[0] / "SKILL.md").read_bytes())
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link registration")
    def test_public_link_failure_after_mutation_keeps_recovery_journal(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        original = native_skills._set_prepared_after
        injected = False
        def fail_after_conversion(manager, operation, previous, after):
            nonlocal injected
            if after.get("phase") == "link-created":
                injected = True
                raise OSError("injected publication interruption")
            return original(manager, operation, previous, after)
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            reviewed = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                         strategy="individual-links")
            with patch("rigsmith.native_skills._set_prepared_after", side_effect=fail_after_conversion):
                with self.assertRaisesRegex(RigsmithError, "recover any pending operations.*explicit copy alternative"):
                    apply_registration(self.manager, reviewed)
            self.assertTrue(injected)
            root = self.manager.home / ".codex" / "skills"
            self.assertEqual(inspect_link_destination(root, selected[0])["kind"], "junction")
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
            self.assertEqual(inspect_link_destination(root, selected[0])["kind"], "junction")
            self.manager.verify_release(self.release)

    def test_link_volume_observation_never_enables_unverified_publication(self):
        self.manager.activate_release(self.release)
        for observed in (True, False):
            with self.subTest(observed=observed), patch("rigsmith.native_skills.volume_is_read_only", return_value=observed), \
                    patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value={"status": "unavailable"}):
                preview = plan_registration(self.manager, client="codex", scope="user",
                                            skills=["harness-ai-plans"], strategy="individual-links")
                self.assertIs(preview["link_candidate"]["root_volume_read_only"], observed)
                self.assertTrue(preview["fallback_required"])
                self.assertIn("Archive write protection has not been established", preview["link_candidate"]["blockers"])
        with patch("rigsmith.native_skills.volume_is_read_only", side_effect=OSError("unavailable")):
            preview = plan_registration(self.manager, client="codex", scope="user",
                                        skills=["harness-ai-plans"], strategy="individual-links")
        self.assertIsNone(preview["link_candidate"]["root_volume_read_only"])
        self.assertTrue(preview["fallback_required"])

    @unittest.skipUnless(os.name == "nt", "Windows junction preparation")
    def test_link_creation_preparation_requires_protection_and_journals_without_publication(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                    strategy="individual-links")
        with self.assertRaisesRegex(RigsmithError, "protection has not been established"):
            _prepare_link_creations(self.manager, preview)
        root = self.manager.home / ".codex" / "skills"
        self.assertFalse(root.exists())
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            operations = _prepare_link_creations(self.manager, preview)
        self.assertEqual(len(operations), 1)
        self.assertFalse(root.exists())
        with self.manager.connect() as db:
            action, before, after, state = db.execute("SELECT action, before_state, after_state, state "
                                                      "FROM native_skill_operations WHERE id=?", (operations[0],)).fetchone()
        self.assertEqual(action, "CREATE_LINK")
        self.assertEqual(json.loads(before)["observed"], {"kind": "missing"})
        self.assertEqual(json.loads(after)["desired"]["kind"], "junction")
        self.assertEqual(state, "prepared")
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "cancelled")
        self.assertFalse(root.exists())

    @unittest.skipUnless(os.name == "nt", "Windows junction preparation")
    def test_link_creation_preparation_rejects_changed_protection_before_journal(self):
        self.manager.activate_release(self.release)
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence",
                      side_effect=[evidence, evidence, {"status": "unavailable"}]):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                        strategy="individual-links")
            with self.assertRaisesRegex(RigsmithError, "protection changed since preview"):
                _prepare_link_creations(self.manager, preview)
        self.assertFalse((self.manager.home / ".codex").exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows junction publication")
    def test_prepared_junction_publication_records_ownership(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            _publish_prepared_link(self.manager, operation)
        root = self.manager.home / ".codex" / "skills"
        identity = inspect_link_destination(root, selection[0])
        self.assertEqual(identity["kind"], "junction")
        self.assertTrue((root / selection[0] / "SKILL.md").is_file())
        self.manager.verify_release(self.release)
        with self.manager.connect() as db:
            state = db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0]
            receipt = db.execute("SELECT strategy, identity FROM native_skill_destinations").fetchone()
        self.assertEqual(state, "completed")
        self.assertEqual(receipt[0], "individual-links")
        self.assertEqual(json.loads(receipt[1]), identity)

    @unittest.skipUnless(os.name == "nt", "Windows junction publication")
    def test_junction_publication_removes_own_link_when_protection_changes(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        from rigsmith import native_skills
        verify = native_skills._verify_link_creation_inputs
        calls = 0

        def reject_after_creation(*args):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RigsmithError("injected protection change")
            return verify(*args)

        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            with patch("rigsmith.native_skills._verify_link_creation_inputs", side_effect=reject_after_creation):
                with self.assertRaisesRegex(RigsmithError, "protection change"):
                    _publish_prepared_link(self.manager, operation)
        self.assertEqual(calls, 3)
        link = self.manager.home / ".codex" / "skills" / selection[0]
        self.assertFalse(os.path.lexists(link))
        self.manager.verify_release(self.release)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows junction publication")
    def test_recovery_commits_junction_after_receipt_failure(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            with patch("rigsmith.native_skills._commit_created_link", side_effect=OSError("injected receipt failure")):
                with self.assertRaisesRegex(OSError, "injected receipt failure"):
                    _publish_prepared_link(self.manager, operation)
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        root = self.manager.home / ".codex" / "skills"
        self.assertEqual(inspect_link_destination(root, selection[0])["kind"], "junction")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "completed")

    def _assert_junction_recovery_after_creation_interruption(self, after_conversion):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        from rigsmith import native_skills
        convert = native_skills.set_directory_junction

        def interrupt(directory, target):
            if after_conversion:
                convert(directory, target)
            raise OSError("injected creation interruption")

        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            with patch("rigsmith.native_skills.set_directory_junction", side_effect=interrupt):
                with self.assertRaisesRegex(OSError, "injected creation interruption"):
                    _publish_prepared_link(self.manager, operation)
            with self.manager.connect() as db:
                after = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0])
            self.assertEqual(after["phase"], "creating-link")
            root = self.manager.home / ".codex" / "skills"
            destination = root / selection[0]
            if not after_conversion:
                foreign = destination / "user-file"
                foreign.write_bytes(b"preserve")
                self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
                self.assertEqual(foreign.read_bytes(), b"preserve")
                foreign.unlink()
            moved = root / "moved-original"
            destination.rename(moved)
            destination.mkdir()
            if after_conversion:
                from rigsmith.native_paths import guard_existing_directory, set_directory_junction
                with guard_existing_directory(destination, allow_create=True, allow_rename=True) as directory:
                    set_directory_junction(directory, self.manager.release(self.release) / "skills" / selection[0])
            with self.assertRaisesRegex(RigsmithError, "object identity changed"):
                recover_registration(self.manager)
            destination.rmdir()
            moved.rename(destination)
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        root = self.manager.home / ".codex" / "skills"
        self.assertEqual(inspect_link_destination(root, selection[0])["kind"], "junction")
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows junction publication")
    def test_recovery_resumes_before_junction_conversion(self):
        self._assert_junction_recovery_after_creation_interruption(False)

    @unittest.skipUnless(os.name == "nt", "Windows junction publication")
    def test_recovery_resumes_after_junction_conversion(self):
        self._assert_junction_recovery_after_creation_interruption(True)

    @unittest.skipUnless(os.name == "nt", "Windows junction publication")
    def test_prepared_junction_preserves_foreign_destination_added_after_review(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selection,
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
            foreign = root / selection[0]
            foreign.mkdir()
            (foreign / "user-file").write_bytes(b"preserve")
            with self.assertRaisesRegex(RigsmithError, "destination changed before publication"):
                _publish_prepared_link(self.manager, operation)
        self.assertEqual((foreign / "user-file").read_bytes(), b"preserve")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")

    @unittest.skipUnless(os.name == "nt", "Windows junction preparation")
    def test_link_creation_recovery_preserves_new_native_root(self):
        self.manager.activate_release(self.release)
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                        strategy="individual-links")
            operation = _prepare_link_creations(self.manager, preview)[0]
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        (root / "user-file").write_bytes(b"preserve")
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        self.assertEqual((root / "user-file").read_bytes(), b"preserve")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    def test_link_volume_observation_checks_child_directories_and_fails_closed(self):
        self.manager.activate_release(self.release)
        with patch("rigsmith.native_skills.volume_is_read_only", side_effect=[True, False]) as observe:
            preview = plan_registration(self.manager, client="codex", scope="user",
                                        skills=["harness-ai-plans"], strategy="individual-links")
        volumes = preview["link_candidate"]["archive_directory_volumes"]
        self.assertTrue(volumes["root_read_only"])
        self.assertFalse(volumes["all_directory_volumes_read_only"])
        self.assertEqual(observe.call_count, 2)
        self.assertTrue(preview["fallback_required"])
        with patch("rigsmith.native_skills.volume_is_read_only", side_effect=[True, OSError("unavailable")]):
            preview = plan_registration(self.manager, client="codex", scope="user",
                                        skills=["harness-ai-plans"], strategy="individual-links")
        volumes = preview["link_candidate"]["archive_directory_volumes"]
        self.assertTrue(volumes["root_read_only"])
        self.assertIsNone(volumes["all_directory_volumes_read_only"])
        self.assertTrue(preview["fallback_required"])

    @unittest.skipUnless(os.name == "nt", "Windows volume capability check")
    def test_archive_evidence_checks_skipped_tree_entries_and_rechecks_volume(self):
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            evidence = windows_readonly_archive_evidence(self.manager, self.release)
        self.assertEqual(evidence["status"], "read-only-volume")
        with patch("rigsmith.native_skills.volume_is_read_only", side_effect=[True, False]):
            evidence = windows_readonly_archive_evidence(self.manager, self.release)
        self.assertEqual(evidence["status"], "unavailable")
        release = self.manager.release(self.release)
        hidden = release / "skills" / "__pycache__"
        hidden.mkdir(exist_ok=True)
        outside = self.manager.home.parent / "outside"
        outside.mkdir()
        try:
            (hidden / "link").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        self.manager.verify_release(self.release)
        with patch("rigsmith.native_skills.volume_is_read_only", return_value=True):
            evidence = windows_readonly_archive_evidence(self.manager, self.release)
        self.assertEqual(evidence["status"], "unavailable")
        self.assertEqual(list(outside.iterdir()), [])

    def test_grouped_link_candidate_rejects_subset_and_foreign_link(self):
        self.manager.activate_release(self.release)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        target = self.manager.release(self.release) / "skills"
        try:
            (root / "rigsmith").symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"], strategy="grouped-link")
        candidate = preview["link_candidate"]
        self.assertIn("A grouped link would expose unselected skills", candidate["blockers"])
        self.assertEqual(candidate["preview"]["actions"][0]["status"], "CONFLICT")
        self.assertTrue(preview["fallback_required"])
        self.assertTrue((root / "rigsmith").is_symlink())

    def test_grouped_link_candidate_detects_nested_skill_outside_inventory(self):
        candidate = Path(self.temporary.name) / "candidate"
        shutil.copytree(self.manager.release(self.release), candidate)
        nested = candidate / "skills" / "unlisted" / "references" / "SKILL.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("---\nname: hidden-probe\ndescription: Nested probe\n---\n", encoding="utf-8")
        release = self.manager.stage_release(candidate)["version_hash"]
        self.manager.activate_release(release)
        preview = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
        link = preview["link_candidate"]
        self.assertIn("skills/unlisted/references/SKILL.md", link["nested_skills"])
        self.assertIn("A grouped link could expose nested skills", link["blockers"])
        self.assertNotIn("unlisted", preview["skills"])
        self.assertTrue(preview["fallback_required"])

    def test_grouped_candidate_detects_unmanifested_skill_in_excluded_directory(self):
        self.manager.activate_release(self.release)
        release = self.manager.release(self.release)
        entry = release / "skills" / "__pycache__" / "shadow" / "SKILL.md"
        entry.parent.mkdir(parents=True)
        entry.write_text("---\nname: hidden-probe\ndescription: Nested probe\n---\n", encoding="utf-8")
        self.manager.verify_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
        candidate = preview["link_candidate"]
        self.assertIn("skills/__pycache__/shadow/SKILL.md", candidate["unmanifested_skills"])
        self.assertIn("A grouped link could expose unmanifested skills", candidate["blockers"])
        self.assertTrue(preview["fallback_required"])

    def test_case_variant_nested_skill_entries_block_link_publication(self):
        candidate = Path(self.temporary.name) / "candidate-case-entry"
        shutil.copytree(self.manager.release(self.release), candidate)
        nested = candidate / "skills" / "harness-ai-plans" / "references" / "nested-probe" / "skill.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("---\nname: nested-probe\ndescription: Nested probe\n---\n", encoding="utf-8")
        release = self.manager.stage_release(candidate)["version_hash"]
        self.manager.activate_release(release)
        relative = "skills/harness-ai-plans/references/nested-probe/skill.md"
        grouped = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
        self.assertIn(relative, grouped["link_candidate"]["nested_skills"])
        self.assertIn("A grouped link could expose nested skills", grouped["link_candidate"]["blockers"])
        self.assertIn("copy alternative has conflicts", grouped["fallback_reason"])
        individual = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                       strategy="individual-links")
        self.assertIn(relative, individual["link_candidate"]["nested_skills"])
        self.assertIn("Individual links could expose nested skills", individual["link_candidate"]["blockers"])
        copy = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"], strategy="copy")
        self.assertEqual(copy["preview"]["actions"][0]["status"], "CONFLICT")
        self.assertIn("Nested skill entries", copy["preview"]["actions"][0]["reason"])
        with self.assertRaisesRegex(RigsmithError, "conflicts requiring review"):
            apply_registration(self.manager, copy)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        mixed = plan_registration(self.manager, client="codex", scope="user",
                                  skills=["harness-ai-plans", "harness-code-review"], strategy="copy")
        self.assertEqual({action["name"]: action["status"] for action in mixed["preview"]["actions"]},
                         {"harness-ai-plans": "CONFLICT", "harness-code-review": "CREATE"})
        with self.assertRaisesRegex(RigsmithError, "conflicts requiring review"):
            apply_registration(self.manager, mixed)
        self.assertFalse((self.manager.home / ".codex" / "skills").exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0], 0)
        from rigsmith import native_skills
        context = {key: individual[key] for key in ("client", "scope", "project", "project_id", "release", "version",
                                                      "project_profile_hash", "skills", "requested_strategy")}
        context.update(intent_id="test-intent", actual_strategy="individual-links")
        after = {"protection": {"status": "read-only-volume", "release": release, "root_identity": [1, 2, 3]}}
        with patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=after["protection"]):
            with self.assertRaisesRegex(RigsmithError, "expose unexpected skills"):
                native_skills._verify_link_creation_inputs(self.manager, Path(individual["preview"]["root"]),
                                                          context, after, "a" * 32)
        hidden = self.manager.release(release) / "skills" / "__pycache__" / "shadow" / "skill.md"
        hidden.parent.mkdir(parents=True)
        hidden.write_text("hidden", encoding="utf-8")
        self.manager.verify_release(release)
        grouped = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
        self.assertIn("skills/__pycache__/shadow/skill.md", grouped["link_candidate"]["unmanifested_skills"])
        self.assertTrue(grouped["fallback_required"])

    def test_managed_grouped_link_is_previewed_without_automatic_copy_transition(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        link = root / "rigsmith"
        target = self.manager.release(self.release) / "skills"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        selected = sorted(verified_packages(self.manager, self.release)["packages"])
        identity = inspect_link_destination(root, "rigsmith")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "grouped-link"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), "rigsmith", "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "grouped-link", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        preview = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
        self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], "KEEP")
        self.assertEqual(preview["link_transition_conflicts"], ["rigsmith"])
        copy = plan_registration(self.manager, client="codex", scope="user", strategy="copy")
        with self.assertRaisesRegex(RigsmithError, "shared or overlapping"):
            _prepare_copy_operations(self.manager, copy)
        removal = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                    strategy="grouped-link", remove_stale=True)
        moved = root / "moved-link"
        link.rename(moved)
        link.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            remove_registration_links(self.manager, removal)
        changed = plan_registration(self.manager, client="codex", scope="user", strategy="grouped-link")
        self.assertEqual(changed["link_candidate"]["preview"]["actions"][0]["status"], "CONFLICT")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link removal")
    def test_reviewed_grouped_link_removal_preserves_release_and_siblings(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        sibling = root / "user-file"
        sibling.write_bytes(b"preserve")
        link = root / "rigsmith"
        target = self.manager.release(self.release) / "skills"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        selected = sorted(verified_packages(self.manager, self.release)["packages"])
        identity = inspect_link_destination(root, "rigsmith")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "grouped-link"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), "rigsmith", "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "grouped-link", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                    strategy="grouped-link", remove_stale=True)
        self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], "REMOVE")
        with patch("rigsmith.native_skills._commit_removed_link", side_effect=OSError("injected receipt failure")):
            with self.assertRaisesRegex(OSError, "injected receipt failure"):
                remove_registration_links(self.manager, preview)
        self.assertFalse(os.path.lexists(link))
        with self.manager.connect() as db:
            operation = db.execute("SELECT id FROM native_skill_operations WHERE action='REMOVE_LINK'").fetchone()[0]
        moved_root = root.parent / "moved-original-skills"
        root.rename(moved_root)
        root.mkdir()
        with self.assertRaisesRegex(RigsmithError, "root identity changed during link recovery"):
            recover_registration(self.manager)
        root.rmdir()
        moved_root.rename(root)
        link.symlink_to(target, target_is_directory=True)
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertTrue(link.is_symlink())
        link.unlink()
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertEqual(sibling.read_bytes(), b"preserve")
        self.manager.verify_release(self.release)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "completed")
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link removal")
    def test_link_removal_and_detach_preserve_changed_intent(self):
        from rigsmith import native_skills
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        root = self.manager.home / ".codex" / "skills"
        key = os.path.normcase(os.path.normpath(str(root / selected[0])))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=selected,
                                        strategy="individual-links")
            apply_registration(self.manager, preview)
            identity = inspect_link_destination(root, selected[0])
            for action in ("REMOVE", "DETACH"):
                if action == "DETACH":
                    with self.manager.connect() as db:
                        db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                                   ("other", "another-client", "user", None, None, json.dumps(selected), "individual-links"))
                        db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
                preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                            strategy="individual-links", remove_stale=True)
                self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], action)
                target = "_remove_prepared_link" if action == "REMOVE" else "_detach_prepared_link"
                execute = getattr(native_skills, target)

                def change_intent(manager, operation_id):
                    with manager.connect() as db:
                        db.execute("UPDATE native_skill_intents SET selection='[]' WHERE id=?", (preview["intent_id"],))
                    return execute(manager, operation_id)

                with patch(f"rigsmith.native_skills.{target}", side_effect=change_intent):
                    with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
                        remove_registration_links(self.manager, preview)
                self.assertEqual(inspect_link_destination(root, selected[0]), identity)
                with self.manager.connect() as db:
                    consumers = {row[0] for row in db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))}
                    self.assertEqual(consumers, {preview["intent_id"]} | ({"other"} if action == "DETACH" else set()))
                    self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id=?", (preview["intent_id"],)).fetchone()[0], "[]")
                    db.execute("UPDATE native_skill_intents SET selection=? WHERE id=?", (json.dumps(selected), preview["intent_id"]))
                self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "cancelled")
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link removal")
    def test_shared_grouped_link_detaches_one_consumer_without_deleting_link(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        target = self.manager.release(self.release) / "skills"
        link = root / "rigsmith"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        selected = sorted(verified_packages(self.manager, self.release)["packages"])
        identity = inspect_link_destination(root, "rigsmith")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            for identifier, client in (("intent", "codex"), ("other", "another-client")):
                db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (identifier, client, "user", None, None, json.dumps(selected), "grouped-link"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), "rigsmith", "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "grouped-link", json.dumps(identity), None))
            for identifier in ("intent", "other"):
                db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", (identifier, key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                    strategy="grouped-link", remove_stale=True)
        self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], "DETACH")
        from rigsmith import native_skills
        detach = native_skills._detach_prepared_link

        def remove_other_before_detach(manager, operation_id):
            with manager.connect() as db:
                db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?", ("other", key))
            detach(manager, operation_id)

        with patch("rigsmith.native_skills._detach_prepared_link", side_effect=remove_other_before_detach):
            with self.assertRaisesRegex(RigsmithError, "shared link consumers changed"):
                remove_registration_links(self.manager, preview)
        self.assertEqual(inspect_link_destination(root, "rigsmith"), identity)
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "cancelled")
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        observation = {"root_read_only": True, "all_directory_volumes_read_only": True, "checked_directories": 1}
        evidence = {"status": "read-only-volume", "release": self.release, "root_identity": [1, 2, 3]}
        with patch("rigsmith.native_skills.observe_archive_directory_volumes", return_value=observation), \
                patch("rigsmith.native_skills.windows_readonly_archive_evidence", return_value=evidence):
            preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                        strategy="grouped-link", remove_stale=True)
            operations = _apply_link_registration(self.manager, preview)["operations"]
        self.assertEqual(len(operations), 1)
        self.assertEqual(inspect_link_destination(root, "rigsmith"), identity)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchall(),
                             [("other",)])
        self.manager.verify_release(self.release)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link removal")
    def test_reviewed_individual_junction_removal_preserves_archive(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        selected = ["harness-ai-plans"]
        link = root / selected[0]
        target = self.manager.release(self.release) / "skills" / selected[0]
        target_name = str(target).removeprefix("\\\\?\\")
        result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), target_name],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            self.skipTest(f"Directory junction unavailable: {result.stderr.strip()}")
        identity = inspect_link_destination(root, selected[0])
        self.assertEqual(identity["kind"], "junction")
        key = os.path.normcase(os.path.normpath(str(link)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selected), "individual-links"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "individual-links", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[],
                                    strategy="individual-links", remove_stale=True)
        self.assertEqual(preview["link_candidate"]["preview"]["actions"][0]["status"], "REMOVE")
        from rigsmith import native_paths
        delete = native_paths._windows_mark_delete
        checked = False
        def verify_lock(handle):
            nonlocal checked
            competing = sqlite3.connect(self.manager.root / "state.db", timeout=0)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    competing.execute("BEGIN IMMEDIATE")
            finally:
                competing.close()
            checked = True
            return delete(handle)
        with patch("rigsmith.native_paths._windows_mark_delete", side_effect=verify_lock):
            self.assertEqual(len(remove_registration_links(self.manager, preview)), 1)
        self.assertTrue(checked)
        self.assertFalse(os.path.lexists(link))
        self.manager.verify_release(self.release)

    def test_project_preview_uses_registered_project_profile(self):
        self.manager.activate_release(self.release)
        project = self.manager.home.parent / "project"
        project.mkdir()
        wanted = self.manager.project_files(project, "default")
        self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
        plan = plan_registration(self.manager, client="codex", scope="project", project=project)
        self.assertIsNotNone(plan["project_id"])
        self.assertEqual(plan["skills"], sorted(self.manager.profiles(self.release)["default"]["skills"]))
        self.assertFalse((project / ".agents").exists())
        with self.assertRaises(RigsmithError):
            plan_registration(self.manager, client="codex", scope="project", project=project,
                              skills=["harness-servicenow-design"])

    def test_pending_native_operation_blocks_preview(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_operations VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("op", "destination", "CREATE", None, None, None, "prepared"))
        with self.assertRaisesRegex(RigsmithError, "interrupted native registration"):
            plan_registration(self.manager, client="codex", scope="user")

    def test_preview_distinguishes_recorded_copy_from_foreign_copy(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        selection = ["harness-ai-plans"]
        package = verified_packages(self.manager, self.release)["packages"][selection[0]]
        native = self.manager.home / ".codex" / "skills"
        destination = native / selection[0]
        for relative, data in package.items():
            file = destination / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        foreign = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        self.assertEqual(foreign["preview"]["actions"][0]["status"], "CONFLICT")
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selection), "copy"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(native), selection[0], "user", None, self.release, self.manager.verify_release(self.release)["version"], json.dumps(selection),
                        "copy", json.dumps(inspect_destination(native, selection[0])), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        owned = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        self.assertEqual(owned["preview"]["actions"][0]["status"], "KEEP")
        self.assertNotEqual(foreign["revision"], owned["revision"])
        (destination / "user-file").write_bytes(b"user data")
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=selection)
                         ["preview"]["actions"][0]["status"], "CONFLICT")
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?",
                       (json.dumps({"kind": "directory", "files": {"SKILL.md": "bad"}, "directories": []}), key))
        with self.assertRaisesRegex(RigsmithError, "Invalid native copy ownership"):
            plan_registration(self.manager, client="codex", scope="user", skills=selection)

    def test_shared_root_does_not_remove_another_consumers_stale_package(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        selected = ["harness-ai-plans"]
        contents = verified_packages(self.manager, self.release)["packages"][selected[0]]
        root = self.manager.home / ".codex" / "skills"
        destination = root / selected[0]
        for name, data in contents.items():
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "copy"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release, self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "copy", json.dumps(inspect_destination(root, selected[0])), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        empty = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        self.assertEqual(empty["preview"]["actions"], [])
        shared = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        self.assertEqual(shared["preview"]["actions"][0]["status"], "KEEP")
        self.assertEqual(shared["shared_destinations"], selected)
        self.assertEqual(shared["shared_mutation_conflicts"], [])
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET release=?, backup=? WHERE destination_key=?",
                       ("0" * 64, "backup-record", key))
        incompatible = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        self.assertEqual(incompatible["shared_mutation_conflicts"], selected)
        self.assertNotEqual(shared["revision"], incompatible["revision"])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_kept_shared_copy_records_consumer_without_rewriting_files(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        selected = ["harness-ai-plans"]
        contents = verified_packages(self.manager, self.release)["packages"][selected[0]]
        root = self.manager.home / ".codex" / "skills"
        destination = root / selected[0]
        for relative, data in contents.items():
            path = destination / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        key = os.path.normcase(os.path.normpath(str(destination)))
        identity = inspect_destination(root, selected[0])
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "copy"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selected[0], "user", None, self.release,
                        self.manager.verify_release(self.release)["version"], json.dumps(selected),
                        "copy", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        intent_id = _commit_kept_copies(self.manager, preview)
        self.assertEqual(inspect_destination(root, selected[0]), identity)
        with self.manager.connect() as db:
            self.assertEqual(set(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))),
                             {("other",), (intent_id,)})
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            _commit_kept_copies(self.manager, preview)
        repeat = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        self.assertEqual(_commit_kept_copies(self.manager, repeat), intent_id)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchone()[0], 2)
        detach = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        self.assertEqual(detach["preview"]["actions"][0]["status"], "DETACH")
        apply_registration(self.manager, detach)
        self.assertEqual(inspect_destination(root, selected[0]), identity)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchall(),
                             [("other",)])
        repeat = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        apply_registration(self.manager, repeat)
        repeat = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        (destination / "user-file").write_bytes(b"preserve")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            _commit_kept_copies(self.manager, repeat)
        self.assertEqual((destination / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_apply_registration_creates_keeps_and_removes_owned_copy(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        first = apply_registration(self.manager, preview)
        self.assertEqual(len(first["operations"]), 1)
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        self.assertTrue((destination / "SKILL.md").is_file())
        repeat = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        again = apply_registration(self.manager, repeat)
        self.assertEqual(again["operations"], [])
        self.assertEqual(again["intent_id"], first["intent_id"])
        remove = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        removed = apply_registration(self.manager, remove)
        self.assertEqual(len(removed["operations"]), 1)
        self.assertFalse(destination.exists())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
            self.assertGreater(db.execute("SELECT count(*) FROM backups").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_detach_rejects_changed_intent_and_preserves_both_consumers(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        key = os.path.normcase(os.path.normpath(str(destination)))
        original = inspect_destination(destination.parent, destination.name)
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "copy"))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_intents SET selection='[]' WHERE id=?", (preview["intent_id"],))
        with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
            _detach_prepared_copy(self.manager, operation)
        self.assertEqual(inspect_destination(destination.parent, destination.name), original)
        with self.manager.connect() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,))},
                             {"other", preview["intent_id"]})
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_detach_rejects_consumer_change_after_review(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        key = os.path.normcase(os.path.normpath(str(destination)))
        original = inspect_destination(destination.parent, destination.name)
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, json.dumps(selected), "copy"))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with self.manager.connect() as db:
            db.execute("DELETE FROM native_skill_consumers WHERE intent_id=? AND destination_key=?", ("other", key))
        with self.assertRaisesRegex(RigsmithError, "shared consumers changed"):
            _detach_prepared_copy(self.manager, operation)
        self.assertEqual(inspect_destination(destination.parent, destination.name), original)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_copy_update_rejects_changed_intent_before_deleting_files(self):
        from rigsmith.native_skills import _update_prepared_copy
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        entry.write_bytes(entry.read_bytes() + b"\nold owned version\n")
        original = entry.read_bytes()
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?",
                       (json.dumps(inspect_destination(destination.parent, destination.name)), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        self.assertEqual(preview["preview"]["actions"][0]["status"], "UPDATE")
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_intents SET selection='[]' WHERE id=?", (preview["intent_id"],))
        with self.assertRaisesRegex(RigsmithError, "intent changed during operation"):
            _update_prepared_copy(self.manager, operation)
        self.assertEqual(entry.read_bytes(), original)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT selection FROM native_skill_intents WHERE id=?", (preview["intent_id"],)).fetchone()[0], "[]")
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_apply_updates_unchanged_owned_copy_with_backup(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        original = entry.read_bytes()
        entry.write_bytes(original + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
            before = db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        self.assertEqual(preview["preview"]["actions"][0]["status"], "UPDATE")
        result = apply_registration(self.manager, preview)
        self.assertEqual(len(result["operations"]), 1)
        self.assertEqual(entry.read_bytes(), original)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0], before + 1)
            state, backup = db.execute("SELECT state, backup FROM native_skill_operations WHERE id=?",
                                       (result["operations"][0],)).fetchone()
            self.assertEqual(state, "completed")
            backup_id = json.loads(backup)["SKILL.md"]
            stored = db.execute("SELECT stored FROM backups WHERE id=?", (backup_id,)).fetchone()[0]
            self.assertEqual(Path(stored).read_bytes(), original + b"\nold owned version\n")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_update_preserves_late_user_file_and_pending_backups(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        entry.write_bytes(entry.read_bytes() + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        from rigsmith import native_paths
        mark_delete = native_paths._windows_mark_delete
        injected = False

        def add_foreign(handle):
            nonlocal injected
            if not injected:
                (destination / "user-file").write_bytes(b"preserve")
                injected = True
            mark_delete(handle)

        with patch("rigsmith.native_paths._windows_mark_delete", side_effect=add_foreign):
            with self.assertRaisesRegex(RigsmithError, "changed during update"):
                apply_registration(self.manager, preview)
        self.assertTrue(injected)
        self.assertEqual((destination / "user-file").read_bytes(), b"preserve")
        with self.manager.connect() as db:
            state, backup = db.execute("SELECT state, backup FROM native_skill_operations WHERE action='UPDATE'").fetchone()
            self.assertEqual(state, "prepared")
            self.assertIn("SKILL.md", json.loads(backup))
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_resumes_interrupted_update_after_validating_backups(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        correct = entry.read_bytes()
        entry.write_bytes(correct + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        with patch("rigsmith.native_skills._publish_prepared_create", side_effect=OSError("injected interruption")):
            with self.assertRaisesRegex(OSError, "injected interruption"):
                apply_registration(self.manager, preview)
        with self.manager.connect() as db:
            backup_map = json.loads(db.execute("SELECT backup FROM native_skill_operations WHERE action='UPDATE'").fetchone()[0])
            stored = Path(db.execute("SELECT stored FROM backups WHERE id=?", (backup_map["SKILL.md"],)).fetchone()[0])
        backup_bytes = stored.read_bytes()
        stored.write_bytes(b"tampered backup")
        with self.assertRaisesRegex(RigsmithError, "backups require review"):
            recover_registration(self.manager)
        self.assertFalse(destination.exists())
        stored.write_bytes(backup_bytes)
        recovered = recover_registration(self.manager)
        self.assertEqual(recovered[0]["state"], "completed")
        self.assertNotIn("retained_stage", recovered[0])
        self.assertEqual(entry.read_bytes(), correct)
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=selected)
                         ["preview"]["actions"][0]["status"], "KEEP")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_completes_removal_after_validating_backups(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        sibling = destination.parent / "user-sibling"
        sibling.write_bytes(b"preserve")
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        with patch("rigsmith.native_skills._commit_removed_copy", side_effect=OSError("injected receipt failure")):
            with self.assertRaisesRegex(OSError, "injected receipt failure"):
                apply_registration(self.manager, preview)
        self.assertFalse(destination.exists())
        with self.manager.connect() as db:
            operation, backup = db.execute("SELECT id, backup FROM native_skill_operations WHERE action='REMOVE'").fetchone()
            backup_id = json.loads(backup)["SKILL.md"]
            stored = Path(db.execute("SELECT stored FROM backups WHERE id=?", (backup_id,)).fetchone()[0])
        destination.mkdir()
        foreign = destination / "user-file"
        foreign.write_bytes(b"preserve new file")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(foreign.read_bytes(), b"preserve new file")
        foreign.unlink()
        destination.rmdir()
        backup_data = stored.read_bytes()
        stored.write_bytes(b"corrupted")
        with self.assertRaisesRegex(RigsmithError, "removal backups require review"):
            recover_registration(self.manager)
        self.assertFalse(destination.exists())
        stored.write_bytes(backup_data)
        result = recover_registration(self.manager)
        self.assertEqual(result[0]["state"], "completed")
        self.assertEqual(sibling.read_bytes(), b"preserve")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "completed")
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_finishes_partially_removed_directories_without_touching_foreign_files(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        from rigsmith import native_skills
        delete_directory = native_skills.delete_empty_directory
        calls = 0

        def interrupt_second(directory):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected directory interruption")
            delete_directory(directory)

        with patch("rigsmith.native_skills.delete_empty_directory", side_effect=interrupt_second):
            with self.assertRaisesRegex(OSError, "injected directory interruption"):
                apply_registration(self.manager, preview)
        self.assertTrue(destination.is_dir())
        original = destination.parent / "moved-original"
        destination.rename(original)
        destination.mkdir()
        with self.assertRaisesRegex(RigsmithError, "identity changed during recovery"):
            recover_registration(self.manager)
        self.assertTrue(destination.is_dir())
        destination.rmdir()
        original.rename(destination)
        foreign = destination / "user-file"
        foreign.write_bytes(b"preserve")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(foreign.read_bytes(), b"preserve")
        foreign.unlink()
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertFalse(destination.exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_finishes_partially_removed_files_with_identity_checks(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        before = inspect_destination(destination.parent, destination.name)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        from rigsmith import native_paths
        mark_delete = native_paths._windows_mark_delete
        calls = 0

        def interrupt_second(handle):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected file interruption")
            mark_delete(handle)

        with patch("rigsmith.native_paths._windows_mark_delete", side_effect=interrupt_second):
            with self.assertRaisesRegex(OSError, "injected file interruption"):
                apply_registration(self.manager, preview)
        remaining = inspect_destination(destination.parent, destination.name)
        self.assertLess(len(remaining["files"]), len(before["files"]))
        foreign = destination / "user-file"
        foreign.write_bytes(b"preserve")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(foreign.read_bytes(), b"preserve")
        foreign.unlink()
        relative = next(iter(remaining["files"]))
        resource = destination / relative
        data = resource.read_bytes()
        moved = destination.parent / "moved-original-file"
        resource.rename(moved)
        resource.write_bytes(data)
        with self.assertRaisesRegex(RigsmithError, "file identity changed during recovery"):
            recover_registration(self.manager)
        self.assertEqual(resource.read_bytes(), data)
        resource.unlink()
        moved.rename(resource)
        checked = False
        def verify_recovery_lock(handle):
            nonlocal checked
            competing = sqlite3.connect(self.manager.root / "state.db", timeout=0)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    competing.execute("BEGIN IMMEDIATE")
            finally:
                competing.close()
            checked = True
            mark_delete(handle)
        with patch("rigsmith.native_paths._windows_mark_delete", side_effect=verify_recovery_lock):
            self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertTrue(checked)
        self.assertFalse(destination.exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_retains_edited_verification_stage(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        correct = entry.read_bytes()
        entry.write_bytes(correct + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        with patch("rigsmith.native_skills._publish_prepared_create", side_effect=OSError("injected interruption")):
            with self.assertRaisesRegex(OSError, "injected interruption"):
                apply_registration(self.manager, preview)
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE action='UPDATE'").fetchone()[0])
        stage = Path(after["verification_stage"])
        (stage / "user-file").write_bytes(b"preserve")
        recovered = recover_registration(self.manager)
        self.assertEqual(recovered[0]["state"], "completed")
        self.assertEqual(recovered[0]["retained_stage"], str(stage))
        self.assertEqual((stage / "user-file").read_bytes(), b"preserve")
        self.assertEqual(entry.read_bytes(), correct)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_handles_update_interrupted_before_removed_phase_is_recorded(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        correct = entry.read_bytes()
        entry.write_bytes(correct + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        from rigsmith import native_skills
        set_after = native_skills._set_prepared_after

        def fail_before_removed(manager, operation_id, previous, after):
            if after.get("phase") == "update-removed":
                raise OSError("injected journal failure")
            return set_after(manager, operation_id, previous, after)

        with patch("rigsmith.native_skills._set_prepared_after", side_effect=fail_before_removed):
            with self.assertRaisesRegex(OSError, "injected journal failure"):
                apply_registration(self.manager, preview)
        self.assertFalse(destination.exists())
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_skill_operations WHERE action='UPDATE'").fetchone()[0])
            self.assertEqual(after["phase"], "update-removing-directories")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertEqual(entry.read_bytes(), correct)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_completes_partially_removed_update_directories(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        correct = entry.read_bytes()
        entry.write_bytes(correct + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        from rigsmith import native_skills
        delete_directory = native_skills.delete_empty_directory
        calls = 0

        def interrupt_second(directory):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected directory interruption")
            delete_directory(directory)

        with patch("rigsmith.native_skills.delete_empty_directory", side_effect=interrupt_second):
            with self.assertRaisesRegex(OSError, "injected directory interruption"):
                apply_registration(self.manager, preview)
        foreign = destination / "user-file"
        foreign.write_bytes(b"preserve")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(foreign.read_bytes(), b"preserve")
        foreign.unlink()
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertEqual(entry.read_bytes(), correct)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_completes_partially_removed_update_files(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        correct = entry.read_bytes()
        entry.write_bytes(correct + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        from rigsmith import native_paths
        mark_delete = native_paths._windows_mark_delete
        calls = 0

        def interrupt_second(handle):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("injected file interruption")
            mark_delete(handle)

        with patch("rigsmith.native_paths._windows_mark_delete", side_effect=interrupt_second):
            with self.assertRaisesRegex(OSError, "injected file interruption"):
                apply_registration(self.manager, preview)
        self.assertFalse(entry.exists())
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertEqual(entry.read_bytes(), correct)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_apply_updates_between_two_verified_releases(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selection))
        candidate = Path(self.temporary.name) / "candidate"
        shutil.copytree(self.manager.release(self.release), candidate)
        entry = candidate / "skills" / selection[0] / "SKILL.md"
        entry.write_bytes(entry.read_bytes() + b"\nAdditional guidance.\n")
        new_resource = candidate / "skills" / selection[0] / "references" / "new-resource.md"
        new_resource.write_bytes(b"Additional resource.\n")
        release_b = self.manager.stage_release(candidate)["version_hash"]
        from rigsmith.native_lifecycle import plan_release_transition
        transition = plan_release_transition(self.manager, release_b)
        self.assertEqual(transition["entries"][0]["preview"]["preview"]["actions"][0]["status"], "UPDATE")
        self.manager.activate_release(release_b)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        self.assertEqual(preview["preview"]["actions"][0]["status"], "KEEP")
        apply_registration(self.manager, preview)
        destination = self.manager.home / ".codex" / "skills" / selection[0]
        package_b = verified_packages(self.manager, release_b)["packages"][selection[0]]
        for relative, data in package_b.items():
            self.assertEqual((destination / relative).read_bytes(), data)
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=selection)
                         ["preview"]["actions"][0]["status"], "KEEP")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT release FROM native_skill_destinations").fetchone()[0], release_b)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_unchanged_copy_receipt_tracks_new_verified_release(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selection))
        destination = self.manager.home / ".codex" / "skills" / selection[0]
        before = inspect_destination(destination.parent, destination.name)
        candidate = Path(self.temporary.name) / "candidate"
        shutil.copytree(self.manager.release(self.release), candidate)
        unrelated = candidate / "skills" / "harness-code-review" / "SKILL.md"
        unrelated.write_bytes(unrelated.read_bytes() + b"\nAdditional guidance.\n")
        release_b = self.manager.stage_release(candidate)["version_hash"]
        self.manager.activate_release(release_b)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        self.assertEqual(preview["preview"]["actions"][0]["status"], "KEEP")
        self.assertEqual(apply_registration(self.manager, preview)["operations"], [])
        self.assertEqual(inspect_destination(destination.parent, destination.name), before)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT release FROM native_skill_destinations").fetchone()[0], release_b)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_update_interruption_after_removal_keeps_backups_and_receipt(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        entry.write_bytes(entry.read_bytes() + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        with patch("rigsmith.native_skills._publish_prepared_create", side_effect=OSError("injected interruption")):
            with self.assertRaisesRegex(OSError, "injected interruption"):
                apply_registration(self.manager, preview)
        self.assertFalse(destination.exists())
        with self.manager.connect() as db:
            state, backup, after = db.execute("SELECT state, backup, after_state FROM native_skill_operations "
                                              "WHERE action='UPDATE'").fetchone()
            self.assertEqual(state, "prepared")
            self.assertEqual(json.loads(after)["phase"], "update-removed")
            self.assertEqual(json.loads(db.execute("SELECT identity FROM native_skill_destinations WHERE destination_key=?",
                                                   (key,)).fetchone()[0]), old)
            self.assertEqual(len(json.loads(backup)), len(old["files"]))
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")

    def test_stage_contains_complete_verified_copy_and_cleans_only_that_tree(self):
        expected = verified_packages(self.manager, self.release)["packages"]["harness-ai-plans"]
        with self.manager.lock():
            with stage_verified_copy(self.manager, self.release, "harness-ai-plans") as (stage, identity):
                self.assertEqual(identity, inspect_destination(stage.parent, stage.name))
                for relative, data in expected.items():
                    self.assertEqual((stage / relative).read_bytes(), data)
        self.assertFalse(stage.exists())
        self.manager.verify_release(self.release)

    def test_stage_is_retained_if_caller_fails(self):
        stage_path = None
        with self.assertRaisesRegex(RuntimeError, "injected interruption"):
            with stage_verified_copy(self.manager, self.release, "harness-ai-plans") as (stage, _):
                stage_path = stage
                raise RuntimeError("injected interruption")
        self.assertTrue((stage_path / "SKILL.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound stage creation")
    def test_stage_creation_rejects_linked_staging_parent(self):
        outside = self.manager.home.parent / "outside"
        outside.mkdir()
        staging = self.manager.root / "native-staging"
        try:
            staging.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        with self.assertRaises(RigsmithError):
            with stage_verified_copy(self.manager, self.release, "harness-ai-plans"):
                pass
        self.assertEqual(list(outside.iterdir()), [])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound stage cleanup")
    def test_stage_cleanup_preserves_late_user_file(self):
        from rigsmith import native_paths
        mark_delete = native_paths._windows_mark_delete
        stage_path = None
        injected = False

        def add_foreign(handle):
            nonlocal injected
            if not injected:
                (stage_path / "user-file").write_bytes(b"preserve")
                injected = True
            mark_delete(handle)

        with self.assertRaisesRegex(RigsmithError, "changed during cleanup"):
            with patch("rigsmith.native_paths._windows_mark_delete", side_effect=add_foreign):
                with stage_verified_copy(self.manager, self.release, "harness-ai-plans") as (stage, _):
                    stage_path = stage
        self.assertTrue(injected)
        self.assertEqual((stage_path / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound stage cleanup")
    def test_stage_cleanup_rejects_matching_replacement_directory(self):
        from rigsmith import native_skills
        clean = native_skills._delete_verified_stage
        replacement = None

        def replace_before_cleanup(parent, leaf, identity, expected_identity, directories, files):
            nonlocal replacement
            replacement = parent / leaf
            moved = parent / "moved-original-stage"
            replacement.rename(moved)
            shutil.copytree(moved, replacement)
            clean(parent, leaf, identity, expected_identity, directories, files)

        with patch("rigsmith.native_skills._delete_verified_stage", side_effect=replace_before_cleanup):
            with self.assertRaisesRegex(RigsmithError, "directory identity changed"):
                with stage_verified_copy(self.manager, self.release, "harness-ai-plans"):
                    pass
        self.assertTrue((replacement / "SKILL.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound stage cleanup")
    def test_stage_cleanup_rejects_matching_replacement_file(self):
        from rigsmith import native_skills
        clean = native_skills._delete_verified_stage
        replacement = None

        def replace_before_cleanup(parent, leaf, identity, expected_identity, directories, files):
            nonlocal replacement
            replacement = parent / leaf / "SKILL.md"
            data = replacement.read_bytes()
            replacement.rename(parent / "moved-original-entry")
            replacement.write_bytes(data)
            clean(parent, leaf, identity, expected_identity, directories, files)

        with patch("rigsmith.native_skills._delete_verified_stage", side_effect=replace_before_cleanup):
            with self.assertRaisesRegex(RigsmithError, "file identity changed"):
                with stage_verified_copy(self.manager, self.release, "harness-ai-plans"):
                    pass
        self.assertTrue(replacement.is_file())

    def test_staging_preserves_unexpected_files(self):
        with self.manager.lock():
            with self.assertRaisesRegex(RigsmithError, "Staged package changed"):
                with stage_verified_copy(self.manager, self.release, "harness-ai-plans") as (stage, _):
                    (stage / "user-file").write_bytes(b"preserve")
        self.assertEqual((stage / "user-file").read_bytes(), b"preserve")
        self.assertTrue((stage / "SKILL.md").is_file())

    def test_preparation_journals_reviewed_create_without_native_writes(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operations = _prepare_copy_operations(self.manager, preview)
        self.assertEqual(len(operations), 1)
        self.assertFalse((self.manager.home / ".codex").exists())
        with self.manager.connect() as db:
            row = db.execute("SELECT action, before_state, after_state, state FROM native_skill_operations WHERE id=?",
                             (operations[0],)).fetchone()
        self.assertEqual(row[0], "CREATE")
        self.assertEqual(json.loads(row[1])["observed"], {"kind": "missing"})
        self.assertEqual(json.loads(row[2])["context"]["revision"], preview["revision"])
        self.assertEqual(row[3], "prepared")
        with self.assertRaisesRegex(RigsmithError, "interrupted native registration"):
            plan_registration(self.manager, client="codex", scope="user")

    def test_preview_and_recovery_detect_native_root_changes(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        first = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            _prepare_copy_operations(self.manager, first)
        root.rmdir()
        root.parent.rmdir()
        second = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        operation = _prepare_copy_operations(self.manager, second)[0]
        root.mkdir(parents=True)
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        self.assertTrue(root.is_dir())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")

    def test_preview_detects_replaced_native_root(self):
        self.manager.activate_release(self.release)
        root = self.manager.home / ".codex" / "skills"
        root.mkdir(parents=True)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        original = root.parent / "moved-original-skills"
        root.rename(original)
        root.mkdir()
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            _prepare_copy_operations(self.manager, preview)
        self.assertTrue(root.is_dir())
        self.assertTrue(original.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native registration")
    def test_recovery_cleans_only_recorded_empty_created_roots(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        create_directory = native_skills.create_directory_exclusive

        def fail_stage(parent, name):
            if name.startswith(".rigsmith-stage-"):
                raise OSError("injected stage failure")
            return create_directory(parent, name)

        with patch("rigsmith.native_skills.create_directory_exclusive", side_effect=fail_stage):
            with self.assertRaisesRegex(OSError, "injected stage failure"):
                _publish_prepared_create(self.manager, operation)
        root = self.manager.home / ".codex" / "skills"
        original = root.parent / "moved-original"
        root.rename(original)
        root.mkdir()
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertTrue(root.is_dir())
        self.assertTrue(original.is_dir())
        root.rmdir()
        original.rename(root)
        foreign = root.parent / "user-file"
        foreign.write_bytes(b"preserve")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(foreign.read_bytes(), b"preserve")
        self.assertFalse(root.exists())
        foreign.unlink()
        self.assertEqual(recover_registration(self.manager)[0]["state"], "cancelled")
        self.assertFalse(root.parent.exists())

    def test_preparation_rejects_stale_preview_and_unreviewed_fallback(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        destination.mkdir(parents=True)
        (destination / "user-file").write_bytes(b"user")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            _prepare_copy_operations(self.manager, preview)
        self.assertEqual((destination / "user-file").read_bytes(), b"user")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0], 0)
        fallback = plan_registration(self.manager, client="codex", scope="user", skills=[], strategy="grouped-link")
        with self.assertRaisesRegex(RigsmithError, "explicitly choose"):
            _prepare_copy_operations(self.manager, fallback)

    def test_preparation_rolls_back_all_journal_rows_on_failure(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        preview = plan_registration(self.manager, client="codex", scope="user",
                                    skills=["harness-ai-plans", "harness-code-review"])
        original_connect = sqlite3.connect
        inserts = 0

        class FailingConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                nonlocal inserts
                if sql.startswith("INSERT INTO native_skill_operations"):
                    inserts += 1
                    if inserts == 2:
                        raise sqlite3.OperationalError("injected journal failure")
                return super().execute(sql, parameters)

        def connect(*args, **kwargs):
            return original_connect(*args, **kwargs, factory=FailingConnection)

        with patch("rigsmith.core.sqlite3.connect", side_effect=connect):
            with self.assertRaisesRegex(sqlite3.OperationalError, "injected journal failure"):
                _prepare_copy_operations(self.manager, preview)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_operations").fetchone()[0], 0)
        self.assertFalse((self.manager.home / ".codex").exists())

    def test_recovery_cancels_unchanged_preparation(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "cancelled")
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
                         ["preview"]["actions"][0]["status"], "CREATE")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0],
                             "cancelled")

    def test_recovery_leaves_changed_destination_and_journal_intact(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        destination.mkdir(parents=True)
        (destination / "foreign").write_bytes(b"preserve")
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        self.assertEqual((destination / "foreign").read_bytes(), b"preserve")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0],
                             "prepared")

    def test_recovery_does_not_cancel_when_staging_tree_remains(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        staging = self.manager.home / ".codex" / f".rigsmith-stage-{operation}"
        staging.mkdir(parents=True)
        (staging / "foreign").write_bytes(b"preserve")
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        self.assertEqual((staging / "foreign").read_bytes(), b"preserve")

    def test_recovery_rejects_journal_outside_approved_root(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        outside = self.manager.home.parent / "outside"
        with self.manager.connect() as db:
            before = json.loads(db.execute("SELECT before_state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0])
            before["parent"] = str(outside)
            key = os.path.normcase(os.path.normpath(str(outside / before["leaf"])))
            db.execute("UPDATE native_skill_operations SET destination_key=?, before_state=? WHERE id=?",
                       (key, json.dumps(before), operation))
        with self.assertRaisesRegex(RigsmithError, "unsafe pending"):
            recover_unchanged_operations(self.manager)

    def prepare_owned_update(self):
        self.manager.activate_release(self.release)
        initialize_registration_schema(self.manager)
        selection = ["harness-ai-plans"]
        package = verified_packages(self.manager, self.release)["packages"][selection[0]]
        root = self.manager.home / ".codex" / "skills"
        destination = root / selection[0]
        for relative, data in package.items():
            path = destination / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (destination / "references" / "defaults.json").write_bytes(b"old version")
        identity = inspect_destination(root, selection[0])
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("intent", "codex", "user", None, None, json.dumps(selection), "copy"))
            db.execute("INSERT INTO native_skill_destinations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (key, str(root), selection[0], "user", None, "0" * 64, "old", json.dumps(selection),
                        "copy", json.dumps(identity), None))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("intent", key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        self.assertEqual(preview["preview"]["actions"][0]["status"], "UPDATE")
        return destination, identity, _prepare_copy_operations(self.manager, preview)[0]

    def prepare_owned_removal(self):
        destination, identity, _ = self.prepare_owned_update()
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "cancelled")
        preview = plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
        self.assertEqual(preview["preview"]["actions"][0]["status"], "REMOVE")
        return destination, identity, _prepare_copy_operations(self.manager, preview)[0]

    def test_owned_update_backups_are_verified_recorded_and_repeatable(self):
        destination, identity, operation = self.prepare_owned_update()
        backups = _backup_prepared_copy(self.manager, operation)
        self.assertEqual(set(backups), set(identity["files"]))
        self.assertEqual(_backup_prepared_copy(self.manager, operation), backups)
        with self.manager.connect() as db:
            for relative, backup_id in backups.items():
                original, stored, expected = db.execute("SELECT original, stored, hash FROM backups WHERE id=?",
                                                         (backup_id,)).fetchone()
                self.assertEqual(Path(original), destination / relative)
                self.assertEqual(Path(stored).read_bytes(), (destination / relative).read_bytes())
                self.assertEqual(expected, identity["files"][relative])
        self.assertEqual(inspect_destination(destination.parent, destination.name), identity)

    def test_backup_aborts_if_user_adds_file_and_preserves_it(self):
        destination, _, operation = self.prepare_owned_update()
        from rigsmith import native_skills
        real_write = native_skills.exclusive_write
        added = False

        def write(path, data):
            nonlocal added
            real_write(path, data)
            if path.name == "content" and not added:
                (destination / "user-file").write_bytes(b"preserve")
                added = True

        with patch("rigsmith.native_skills.exclusive_write", side_effect=write):
            with self.assertRaisesRegex(RigsmithError, "changed during backup"):
                _backup_prepared_copy(self.manager, operation)
        self.assertEqual((destination / "user-file").read_bytes(), b"preserve")
        with self.manager.connect() as db:
            state, backup = db.execute("SELECT state, backup FROM native_skill_operations WHERE id=?", (operation,)).fetchone()
        self.assertEqual(state, "prepared")
        self.assertTrue(json.loads(backup))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native removal")
    def test_remove_owned_copy_preserves_siblings_and_records_backups(self):
        destination, identity, operation = self.prepare_owned_removal()
        sibling = destination.parent / "user-skill"
        sibling.mkdir()
        (sibling / "user-file").write_bytes(b"preserve")
        _remove_prepared_copy(self.manager, operation)
        self.assertFalse(destination.exists())
        self.assertEqual((sibling / "user-file").read_bytes(), b"preserve")
        with self.manager.connect() as db:
            state, backups = db.execute("SELECT state, backup FROM native_skill_operations WHERE id=?", (operation,)).fetchone()
            self.assertEqual(state, "completed")
            self.assertEqual(set(json.loads(backups)), set(identity["files"]))
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=[], remove_stale=True)
                         ["preview"]["actions"], [])

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native removal")
    def test_remove_rejects_user_edit_after_preparation(self):
        destination, _, operation = self.prepare_owned_removal()
        edited = destination / "SKILL.md"
        edited.write_bytes(b"user edit")
        with self.assertRaisesRegex(RigsmithError, "changed before backup"):
            _remove_prepared_copy(self.manager, operation)
        self.assertEqual(edited.read_bytes(), b"user edit")
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native removal")
    def test_remove_preserves_late_user_file_and_leaves_recovery_pending(self):
        destination, _, operation = self.prepare_owned_removal()
        from rigsmith import native_skills
        original_delete = native_skills.delete_empty_directory
        added = False

        def add_foreign(directory):
            nonlocal added
            if not added:
                (directory["path"] / "user-file").write_bytes(b"preserve")
                added = True
            original_delete(directory)

        with patch("rigsmith.native_skills.delete_empty_directory", side_effect=add_foreign):
            with self.assertRaisesRegex(RigsmithError, "not empty"):
                _remove_prepared_copy(self.manager, operation)
        matches = list(destination.rglob("user-file"))
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0].read_bytes(), b"preserve")
        with self.manager.connect() as db:
            state, backups = db.execute("SELECT state, backup FROM native_skill_operations WHERE id=?", (operation,)).fetchone()
        self.assertEqual(state, "prepared")
        self.assertTrue(json.loads(backups))

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native removal")
    def test_remove_rejects_added_shared_consumer_before_changes(self):
        destination, identity, operation = self.prepare_owned_removal()
        with self.manager.connect() as db:
            key = os.path.normcase(os.path.normpath(str(destination)))
            db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("other", "another-client", "user", None, None, '[]', "copy"))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", ("other", key))
        with self.assertRaisesRegex(RigsmithError, "other or changed consumers"):
            _remove_prepared_copy(self.manager, operation)
        self.assertEqual(inspect_destination(destination.parent, destination.name), identity)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_journaled_create_publishes_verified_package_and_receipt(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        operation = _prepare_copy_operations(self.manager, preview)[0]
        _publish_prepared_create(self.manager, operation)
        destination = self.manager.home / ".codex" / "skills" / selection[0]
        package = verified_packages(self.manager, self.release)["packages"][selection[0]]
        for relative, data in package.items():
            self.assertEqual((destination / relative).read_bytes(), data)
        self.assertFalse((destination.parent.parent / f".rigsmith-stage-{operation}").exists())
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=selection)
                         ["preview"]["actions"][0]["status"], "KEEP")
        repeat = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        self.assertEqual(_prepare_copy_operations(self.manager, repeat), [])
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0],
                             "completed")
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_consumers").fetchone()[0], 1)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_entry_is_complete_before_its_discoverable_name_appears(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        rename = native_skills.rename_guarded_file_no_replace
        called = False

        def inspect_before_rename(parent, held, destination):
            nonlocal called
            called = True
            self.assertEqual(destination, "SKILL.md")
            self.assertFalse((parent["path"] / destination).exists())
            self.assertTrue((parent["path"] / "references" / "defaults.json").is_file())
            held["verify"]()
            rename(parent, held, destination)

        with patch("rigsmith.native_skills.rename_guarded_file_no_replace", side_effect=inspect_before_rename):
            _publish_prepared_create(self.manager, operation)
        self.assertTrue(called)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_interruption_before_entry_rename_leaves_unpublished_copy_for_review(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with patch("rigsmith.native_skills.rename_guarded_file_no_replace", side_effect=OSError("injected interruption")) as rename:
            with self.assertRaisesRegex(OSError, "injected interruption"):
                _publish_prepared_create(self.manager, operation)
        rename.assert_called_once()
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        self.assertFalse((destination / "SKILL.md").exists())
        self.assertTrue((destination / f".rigsmith-entry-{operation}").is_file())
        self.assertTrue((destination.parent.parent / f".rigsmith-stage-{operation}").is_dir())
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        with patch("rigsmith.native_skills._commit_created_copy", side_effect=OSError("injected recovery commit failure")):
            with self.assertRaisesRegex(OSError, "injected recovery commit failure"):
                recover_registration(self.manager)
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertTrue((destination / "SKILL.md").is_file())
        self.assertFalse((destination.parent.parent / f".rigsmith-stage-{operation}").exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_interruption_after_entry_rename_preserves_copy_for_review(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        rename = native_skills.rename_guarded_file_no_replace

        def interrupt_after_rename(parent, held, destination):
            rename(parent, held, destination)
            raise OSError("injected interruption")

        with patch("rigsmith.native_skills.rename_guarded_file_no_replace", side_effect=interrupt_after_rename) as hook:
            with self.assertRaisesRegex(OSError, "injected interruption"):
                _publish_prepared_create(self.manager, operation)
        hook.assert_called_once()
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        package = verified_packages(self.manager, self.release)["packages"]["harness-ai-plans"]
        for relative, data in package.items():
            self.assertEqual((destination / relative).read_bytes(), data)
        self.assertTrue((destination.parent.parent / f".rigsmith-stage-{operation}").is_dir())
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertFalse((destination.parent.parent / f".rigsmith-stage-{operation}").exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_create_failure_preserves_partial_stage_and_pending_operation(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        original_create = native_skills.create_file_guarded
        calls = 0

        def fail_second(parent, name, data):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError("injected copy failure")
            return original_create(parent, name, data)

        with patch("rigsmith.native_skills.create_file_guarded", side_effect=fail_second):
            with self.assertRaisesRegex(PermissionError, "injected"):
                _publish_prepared_create(self.manager, operation)
        root = self.manager.home / ".codex" / "skills"
        self.assertTrue((root.parent / f".rigsmith-stage-{operation}").is_dir())
        self.assertFalse((root / "harness-ai-plans").exists())
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_finishes_recorded_partial_publication_without_adopting_foreign_files(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        create = native_skills.create_file_guarded
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        calls = 0

        def fail_third(parent, name, data):
            nonlocal calls
            if parent["path"] == destination or destination in parent["path"].parents:
                calls += 1
                if calls == 3:
                    raise OSError("injected publication interruption")
            return create(parent, name, data)

        with patch("rigsmith.native_skills.create_file_guarded", side_effect=fail_third):
            with self.assertRaisesRegex(OSError, "injected publication interruption"):
                _publish_prepared_create(self.manager, operation)
        self.assertEqual(calls, 3)
        observed = inspect_destination(destination.parent, destination.name)
        self.assertEqual(len(observed["files"]), 2)
        foreign = destination / "user-file"
        foreign.write_bytes(b"preserve")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(foreign.read_bytes(), b"preserve")
        foreign.unlink()
        relative = next(iter(observed["files"]))
        resource = destination / relative
        data = resource.read_bytes()
        moved = destination.parent / "moved-original-file"
        resource.rename(moved)
        resource.write_bytes(data)
        with self.assertRaisesRegex(RigsmithError, "identities require review"):
            recover_registration(self.manager)
        self.assertEqual(resource.read_bytes(), data)
        resource.unlink()
        moved.rename(resource)
        stage = destination.parent.parent / f".rigsmith-stage-{operation}"
        (stage / "user-file").write_bytes(b"preserve stage file")
        recovered = recover_registration(self.manager)
        self.assertEqual(recovered[0]["state"], "completed")
        self.assertEqual(recovered[0]["retained_stage"], str(stage))
        self.assertEqual((stage / "user-file").read_bytes(), b"preserve stage file")
        package = verified_packages(self.manager, self.release)["packages"]["harness-ai-plans"]
        for relative, data in package.items():
            self.assertEqual((destination / relative).read_bytes(), data)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_finishes_recorded_partial_update_publication(self):
        self.manager.activate_release(self.release)
        selected = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selected))
        destination = self.manager.home / ".codex" / "skills" / selected[0]
        entry = destination / "SKILL.md"
        correct = entry.read_bytes()
        entry.write_bytes(correct + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selected)
        from rigsmith import native_skills
        create = native_skills.create_file_guarded
        calls = 0

        def fail_third(parent, name, data):
            nonlocal calls
            if parent["path"] == destination or destination in parent["path"].parents:
                calls += 1
                if calls == 3:
                    raise OSError("injected publication interruption")
            return create(parent, name, data)

        with patch("rigsmith.native_skills.create_file_guarded", side_effect=fail_third):
            with self.assertRaisesRegex(OSError, "injected publication interruption"):
                apply_registration(self.manager, preview)
        self.assertEqual(calls, 3)
        recovered = recover_registration(self.manager)
        self.assertEqual(recovered[0]["state"], "completed")
        self.assertNotIn("retained_stage", recovered[0])
        self.assertEqual(entry.read_bytes(), correct)
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=selected)
                         ["preview"]["actions"][0]["status"], "KEEP")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_does_not_adopt_file_created_before_identity_was_journaled(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        set_after = native_skills._set_prepared_after

        def interrupt_identity_write(manager, operation_id, previous, after):
            if after.get("phase") == "publishing" and len(after.get("installed_files", {})) == 1:
                raise OSError("injected journal interruption")
            return set_after(manager, operation_id, previous, after)

        with patch("rigsmith.native_skills._set_prepared_after", side_effect=interrupt_identity_write):
            with self.assertRaisesRegex(OSError, "injected journal interruption"):
                _publish_prepared_create(self.manager, operation)
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        before = inspect_destination(destination.parent, destination.name)
        self.assertEqual(len(before["files"]), 1)
        self.assertEqual(recover_registration(self.manager)[0]["state"], "needs_review")
        self.assertEqual(inspect_destination(destination.parent, destination.name), before)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_finishes_publication_interrupted_before_directory_creation(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        create = native_skills.create_directory_exclusive
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"

        def fail_first_child(parent, name):
            if parent["path"] == destination:
                raise OSError("injected directory interruption")
            return create(parent, name)

        with patch("rigsmith.native_skills.create_directory_exclusive", side_effect=fail_first_child):
            with self.assertRaisesRegex(OSError, "injected directory interruption"):
                _publish_prepared_create(self.manager, operation)
        self.assertTrue(destination.is_dir())
        self.assertEqual(list(destination.iterdir()), [])
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        package = verified_packages(self.manager, self.release)["packages"]["harness-ai-plans"]
        for relative, data in package.items():
            self.assertEqual((destination / relative).read_bytes(), data)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_create_preserves_destination_added_after_review(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        destination.mkdir(parents=True)
        (destination / "user-file").write_bytes(b"preserve")
        with self.assertRaisesRegex(RigsmithError, "changed before publication"):
            _publish_prepared_create(self.manager, operation)
        self.assertEqual((destination / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_create_preserves_foreign_sibling_staging_name(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        staging = self.manager.home / ".codex" / f".rigsmith-stage-{operation}"
        staging.mkdir(parents=True)
        (staging / "user-file").write_bytes(b"preserve")
        with self.assertRaisesRegex(RigsmithError, "staging path changed"):
            _publish_prepared_create(self.manager, operation)
        self.assertEqual((staging / "user-file").read_bytes(), b"preserve")
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_create_never_replaces_destination_created_during_commit(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        create_directory = native_skills.create_directory_exclusive
        injected = False

        def add_foreign(parent, leaf):
            nonlocal injected
            if leaf == "harness-ai-plans":
                destination = parent["path"] / leaf
                destination.mkdir()
                (destination / "user-file").write_bytes(b"preserve")
                injected = True
            return create_directory(parent, leaf)

        with patch("rigsmith.native_skills.create_directory_exclusive", side_effect=add_foreign):
            with self.assertRaises(FileExistsError):
                _publish_prepared_create(self.manager, operation)
        self.assertTrue(injected)
        root = self.manager.home / ".codex" / "skills"
        self.assertEqual((root / "harness-ai-plans" / "user-file").read_bytes(), b"preserve")
        self.assertTrue((root.parent / f".rigsmith-stage-{operation}").is_dir())
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_create_detects_archive_change_during_staging(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        from rigsmith import native_skills
        create = native_skills.create_file_guarded
        changed = False

        from contextlib import contextmanager

        @contextmanager
        def change_source(parent, name, data):
            nonlocal changed
            with create(parent, name, data) as held:
                if not changed:
                    source = self.manager.release(self.release) / "skills" / "harness-ai-plans" / "references" / "defaults.json"
                    source.write_bytes(b"unexpected")
                    changed = True
                yield held

        with patch("rigsmith.native_skills.create_file_guarded", side_effect=change_source):
            with self.assertRaises(RigsmithError):
                _publish_prepared_create(self.manager, operation)
        self.assertTrue(changed)
        root = self.manager.home / ".codex" / "skills"
        self.assertFalse((root / "harness-ai-plans").exists())
        self.assertTrue((root.parent / f".rigsmith-stage-{operation}").is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_create_commit_failure_leaves_visible_copy_pending_review(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with patch("rigsmith.native_skills._commit_created_copy", side_effect=OSError("injected commit failure")):
            with self.assertRaisesRegex(OSError, "injected commit failure"):
                _publish_prepared_create(self.manager, operation)
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        self.assertTrue((destination / "SKILL.md").is_file())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)
        self.assertEqual(recover_unchanged_operations(self.manager)[0]["state"], "needs_review")
        self.assertEqual(recover_registration(self.manager)[0]["state"], "completed")
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
                         ["preview"]["actions"][0]["status"], "KEEP")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_rejects_replaced_identical_published_directory(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with patch("rigsmith.native_skills._commit_created_copy", side_effect=OSError("injected commit failure")):
            with self.assertRaisesRegex(OSError, "injected commit failure"):
                _publish_prepared_create(self.manager, operation)
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        moved = destination.parent / "moved-original"
        destination.rename(moved)
        shutil.copytree(moved, destination)
        with self.assertRaisesRegex(RigsmithError, "identities require review"):
            recover_registration(self.manager)
        self.assertTrue((destination / "SKILL.md").is_file())
        self.assertTrue((moved / "SKILL.md").is_file())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_skill_operations WHERE id=?", (operation,)).fetchone()[0], "prepared")
            self.assertEqual(db.execute("SELECT count(*) FROM native_skill_destinations").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_rejects_replaced_identical_published_file(self):
        self.manager.activate_release(self.release)
        preview = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        with patch("rigsmith.native_skills._commit_created_copy", side_effect=OSError("injected commit failure")):
            with self.assertRaisesRegex(OSError, "injected commit failure"):
                _publish_prepared_create(self.manager, operation)
        destination = self.manager.home / ".codex" / "skills" / "harness-ai-plans"
        entry = destination / "SKILL.md"
        data = entry.read_bytes()
        original = destination.parent / "moved-original-entry"
        entry.rename(original)
        entry.write_bytes(data)
        with self.assertRaisesRegex(RigsmithError, "identities require review"):
            recover_registration(self.manager)
        self.assertEqual(entry.read_bytes(), data)
        self.assertEqual(original.read_bytes(), data)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_recovery_commits_update_when_final_receipt_write_fails(self):
        self.manager.activate_release(self.release)
        selection = ["harness-ai-plans"]
        apply_registration(self.manager, plan_registration(self.manager, client="codex", scope="user", skills=selection))
        destination = self.manager.home / ".codex" / "skills" / selection[0]
        entry = destination / "SKILL.md"
        desired = entry.read_bytes()
        entry.write_bytes(desired + b"\nold owned version\n")
        old = inspect_destination(destination.parent, destination.name)
        key = os.path.normcase(os.path.normpath(str(destination)))
        with self.manager.connect() as db:
            db.execute("UPDATE native_skill_destinations SET identity=? WHERE destination_key=?", (json.dumps(old), key))
        preview = plan_registration(self.manager, client="codex", scope="user", skills=selection)
        with patch("rigsmith.native_skills._commit_created_copy", side_effect=OSError("injected commit failure")):
            with self.assertRaisesRegex(OSError, "injected commit failure"):
                apply_registration(self.manager, preview)
        self.assertEqual(entry.read_bytes(), desired)
        recovered = recover_registration(self.manager)
        self.assertEqual(recovered[0]["state"], "completed")
        self.assertNotIn("retained_stage", recovered[0])
        self.assertEqual(plan_registration(self.manager, client="codex", scope="user", skills=selection)
                         ["preview"]["actions"][0]["status"], "KEEP")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_project_create_uses_effective_registered_profile(self):
        self.manager.activate_release(self.release)
        project = self.manager.home.parent / "project"
        project.mkdir()
        wanted = self.manager.project_files(project, "default")
        self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
        before = (project / ".rigsmith" / "project.json").read_bytes()
        preview = plan_registration(self.manager, client="codex", scope="project", project=project,
                                    skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        _publish_prepared_create(self.manager, operation)
        self.assertTrue((project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md").is_file())
        self.assertEqual((project / ".rigsmith" / "project.json").read_bytes(), before)
        self.assertEqual(plan_registration(self.manager, client="codex", scope="project", project=project,
                                           skills=["harness-ai-plans"])["preview"]["actions"][0]["status"], "KEEP")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native publication")
    def test_project_create_rejects_profile_change_after_preparation(self):
        self.manager.activate_release(self.release)
        project = self.manager.home.parent / "project"
        project.mkdir()
        wanted = self.manager.project_files(project, "default")
        self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
        preview = plan_registration(self.manager, client="codex", scope="project", project=project,
                                    skills=["harness-ai-plans"])
        operation = _prepare_copy_operations(self.manager, preview)[0]
        settings_path = project / ".rigsmith" / "project.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings["profile"] = "fullstack"
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "profile changed"):
            _publish_prepared_create(self.manager, operation)
        self.assertFalse((project / ".agents").exists())


class SyntheticPackageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def inventory(self, files):
        root = self.root
        for name, contents in files.items():
            # Unsafe manifest paths are deliberately not materialized.
            if ".." not in name and ":" not in name:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(contents)

        class Source:
            def verify_release(self, release_id):
                return {"version": "fixture", "files": {name: digest(data) for name, data in files.items()}}

            def release(self, release_id):
                return root

        return verified_packages(Source(), "fixture")

    def test_nested_skill_is_resource_not_inventory_entry(self):
        result = self.inventory({"skills/probe/SKILL.md": b"---\nname: probe\n---\n",
                                 "skills/probe/references/inner/SKILL.md": b"nested",
                                 "skills/probe/references/other/skill.md": b"nested"})
        self.assertEqual(list(result["packages"]), ["probe"])
        self.assertEqual(result["nested_skills"], ["probe/references/inner/SKILL.md", "probe/references/other/skill.md"])

    def test_case_aliased_directory_and_unsafe_paths_are_rejected(self):
        base = {"skills/probe/SKILL.md": b"---\nname: probe\n---\n"}
        for additions in ({"skills/probe/Foo/a": b"a", "skills/probe/foo/b": b"b"},
                          {"skills/probe/../escape": b"a"},
                          {"skills/probe/aux.txt": b"a"}):
            with self.subTest(additions=additions), self.assertRaises(RigsmithError):
                self.inventory(base | additions)

    def test_folder_must_match_skill_metadata(self):
        with self.assertRaises(RigsmithError):
            self.inventory({"skills/probe/SKILL.md": b"---\nname: different\n---\n"})

    def test_observation_distinguishes_missing_files_and_extra_directories(self):
        native = self.root / "native"
        native.mkdir()
        self.assertEqual(inspect_destination(native, "probe"), {"kind": "missing"})
        package = native / "probe"
        (package / "references" / "empty").mkdir(parents=True)
        (package / "SKILL.md").write_bytes(b"content")
        self.assertEqual(inspect_destination(native, "probe"),
                         {"kind": "directory", "files": {"SKILL.md": digest(b"content")},
                          "directories": ["references", "references/empty"]})

    def test_observation_does_not_follow_links(self):
        native = self.root / "native"
        native.mkdir()
        target = self.root / "target"
        target.mkdir()
        try:
            (native / "probe").symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        self.assertEqual(inspect_destination(native, "probe"),
                         {"kind": "symlink", "target": os.readlink(native / "probe")})
        (native / "probe").unlink()
        (native / "probe").mkdir()
        (native / "probe" / "nested").symlink_to(target, target_is_directory=True)
        with self.assertRaises(RigsmithError):
            inspect_destination(native, "probe")

    def test_link_preview_tracks_the_link_object_without_adopting_matching_links(self):
        target = self.root / "release" / "skills" / "probe"
        target.mkdir(parents=True)
        other_target = self.root / "other-release" / "skills" / "probe"
        other_target.mkdir(parents=True)
        first_root = self.root / "first" / "skills"
        second_root = self.root / "second" / "skills"
        first_root.mkdir(parents=True)
        second_root.mkdir(parents=True)
        first = first_root / "probe"
        second = second_root / "probe"
        try:
            first.symlink_to(target, target_is_directory=True)
            second.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        desired = {"probe": {"kind": "symlink", "target": str(target)}}
        first_identity = inspect_link_destination(first_root, "probe")
        second_identity = inspect_link_destination(second_root, "probe")
        self.assertNotEqual(first_identity["identity"], second_identity["identity"])
        self.assertEqual(plan_link_destinations(first_root, desired, {})["actions"][0]["status"], "CONFLICT")
        self.assertEqual(plan_link_destinations(first_root, desired, {"probe": first_identity})["actions"][0]["status"], "KEEP")
        retarget = {"probe": {"kind": "symlink", "target": str(other_target)}}
        self.assertEqual(plan_link_destinations(first_root, retarget, {"probe": first_identity})["actions"][0]["status"], "RETARGET")
        self.assertEqual(plan_link_destinations(first_root, {}, {"probe": first_identity}, remove_stale=True)
                         ["actions"][0]["status"], "REMOVE")
        moved = first_root / "moved"
        first.rename(moved)
        first.symlink_to(target, target_is_directory=True)
        self.assertEqual(plan_link_destinations(first_root, desired, {"probe": first_identity})["actions"][0]["status"], "CONFLICT")
        self.assertTrue(target.is_dir())
        self.assertTrue(second.is_symlink())

    @unittest.skipUnless(os.name == "nt", "Windows distinguishes file and directory symlinks")
    def test_link_preview_rejects_file_symlink(self):
        root = self.root / "native"
        root.mkdir()
        target = self.root / "file"
        target.write_bytes(b"preserve")
        try:
            (root / "probe").symlink_to(target)
        except OSError as exc:
            self.skipTest(f"File symlinks unavailable: {exc}")
        self.assertEqual(inspect_link_destination(root, "probe"), {"kind": "file-symlink"})
        desired = {"probe": {"kind": "symlink", "target": str(target)}}
        self.assertEqual(plan_link_destinations(root, desired, {})["actions"][0]["status"], "CONFLICT")
        self.assertEqual(target.read_bytes(), b"preserve")

    def test_link_preview_rejects_case_alias_and_unsafe_target(self):
        root = self.root / "native"
        root.mkdir()
        (root / "Probe").mkdir()
        target = self.root / "target"
        target.mkdir()
        desired = {"probe": {"kind": "symlink", "target": str(target)}}
        self.assertEqual(plan_link_destinations(root, desired, {})["actions"][0]["status"], "CONFLICT")
        with self.assertRaisesRegex(RigsmithError, "Invalid native link target"):
            plan_link_destinations(root, {"probe": {"kind": "symlink", "target": "relative/path"}}, {})

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_link_preview_distinguishes_junction_and_preserves_target(self):
        root = self.root / "native"
        root.mkdir()
        target = self.root / "target"
        target.mkdir()
        result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(root / "probe"), str(target)],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            self.skipTest(f"Directory junction unavailable: {result.stderr.strip()}")
        receipt = inspect_link_destination(root, "probe")
        self.assertEqual(receipt["kind"], "junction")
        desired = {"probe": {"kind": "junction", "target": str(target)}}
        self.assertEqual(plan_link_destinations(root, desired, {"probe": receipt})["actions"][0]["status"], "KEEP")
        (target / "user-file").write_bytes(b"preserve")
        self.assertEqual(inspect_link_destination(root, "probe"), receipt)
        self.assertEqual((target / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link deletion")
    def test_owned_directory_symlink_is_deleted_without_touching_target(self):
        from rigsmith.native_paths import guard_existing_directory, guard_owned_link

        root = self.root / "native"
        root.mkdir()
        target = self.root / "target"
        target.mkdir()
        (target / "user-file").write_bytes(b"preserve")
        link = root / "probe"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        identity = inspect_link_destination(root, "probe")
        with guard_existing_directory(root, allow_create=True) as parent:
            with guard_owned_link(parent, "probe", identity) as held:
                with self.assertRaises(OSError):
                    link.rename(root / "moved")
                held["delete"]()
        self.assertFalse(os.path.lexists(link))
        self.assertEqual((target / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link deletion")
    def test_owned_junction_is_deleted_without_touching_target(self):
        from rigsmith.native_paths import guard_existing_directory, guard_owned_link

        root = self.root / "native"
        root.mkdir()
        target = self.root / "target"
        target.mkdir()
        (target / "user-file").write_bytes(b"preserve")
        link = root / "probe"
        result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(link), str(target)],
                                capture_output=True, text=True, check=False)
        if result.returncode:
            self.skipTest(f"Directory junction unavailable: {result.stderr.strip()}")
        identity = inspect_link_destination(root, "probe")
        with guard_existing_directory(root, allow_create=True) as parent:
            with guard_owned_link(parent, "probe", identity) as held:
                held["delete"]()
        self.assertFalse(os.path.lexists(link))
        self.assertEqual((target / "user-file").read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native link deletion")
    def test_owned_link_guard_rejects_same_target_replacement(self):
        from rigsmith.native_paths import guard_existing_directory, guard_owned_link

        root = self.root / "native"
        root.mkdir()
        target = self.root / "target"
        target.mkdir()
        link = root / "probe"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        identity = inspect_link_destination(root, "probe")
        link.rename(root / "moved")
        link.symlink_to(target, target_is_directory=True)
        with guard_existing_directory(root, allow_create=True) as parent:
            with self.assertRaisesRegex(RigsmithError, "identity changed"):
                with guard_owned_link(parent, "probe", identity):
                    pass
        self.assertTrue(link.is_symlink())
        self.assertTrue(target.is_dir())

    def test_unmanaged_and_modified_destinations_remain_conflicts(self):
        original = {"kind": "directory", "files": {"SKILL.md": digest(b"old")}, "directories": []}
        changed = {"kind": "directory", "files": {"SKILL.md": digest(b"new")}, "directories": []}
        missing = {"kind": "missing"}
        self.assertEqual(classify_destination(original, None, original), "CONFLICT")
        self.assertEqual(classify_destination(missing, None, original), "CREATE")
        self.assertEqual(classify_destination(missing, original, original), "CONFLICT")
        self.assertEqual(classify_destination(changed, original, changed), "CONFLICT")
        self.assertEqual(classify_destination(original, original, original), "KEEP")
        self.assertEqual(classify_destination(original, original, changed), "UPDATE")
        self.assertEqual(classify_destination(original, original, None), "STALE")
        self.assertEqual(classify_destination(original, original, None, remove_stale=True), "REMOVE")

    def test_case_alias_at_native_root_is_conflict(self):
        native = self.root / "native"
        (native / "Probe").mkdir(parents=True)
        with self.assertRaises(RigsmithError):
            inspect_destination(native, "probe")

    def test_copy_preview_is_read_only_and_revision_tracks_files(self):
        native = self.root / "native"
        native.mkdir()
        packages = {"probe": {"SKILL.md": b"skill", "references/a": b"a"}}
        plan = plan_copy_destinations(native, packages, {})
        self.assertEqual(plan["actions"][0]["status"], "CREATE")
        self.assertEqual(list(native.iterdir()), [])
        self.assertEqual(plan, plan_copy_destinations(native, packages, {}))
        (native / "probe").mkdir()
        (native / "probe" / "SKILL.md").write_bytes(b"skill")
        conflict = plan_copy_destinations(native, packages, {})
        self.assertEqual(conflict["actions"][0]["status"], "CONFLICT")
        self.assertNotEqual(plan["revision"], conflict["revision"])

    def test_copy_preview_rejects_nested_discoverable_skills(self):
        for nested in ("refs/SKILL.md", "refs/skill.md", "refs/SkIlL.Md"):
            with self.subTest(nested=nested), self.assertRaisesRegex(RigsmithError, "Nested skill"):
                plan_copy_destinations(self.root, {"probe": {"SKILL.md": b"a", nested: b"b"}}, {})

    def test_copy_preview_flags_extra_files_and_stale_entries(self):
        native = self.root / "native"
        package = native / "probe"
        package.mkdir(parents=True)
        (package / "SKILL.md").write_bytes(b"skill")
        desired = {"probe": {"SKILL.md": b"skill"}}
        receipt = inspect_destination(native, "probe")
        self.assertEqual(plan_copy_destinations(native, desired, {"probe": receipt})["actions"][0]["status"], "KEEP")
        self.assertEqual(plan_copy_destinations(native, {}, {"probe": receipt})["actions"][0]["status"], "STALE")
        (package / "extra").write_bytes(b"user")
        self.assertEqual(plan_copy_destinations(native, desired, {"probe": receipt})["actions"][0]["status"], "CONFLICT")

    def test_copy_preview_reports_unsafe_nested_link_as_conflict(self):
        native = self.root / "native"
        package = native / "probe"
        package.mkdir(parents=True)
        target = self.root / "target"
        target.mkdir()
        try:
            (package / "link").symlink_to(target, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Directory symlinks unavailable: {exc}")
        plan = plan_copy_destinations(native, {"probe": {"SKILL.md": b"skill"}}, {})
        self.assertEqual(plan["actions"][0]["status"], "CONFLICT")
        self.assertEqual(plan["actions"][0]["observed"]["kind"], "unsafe")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native mutation")
    def test_owned_copy_guard_holds_files_and_never_deletes_unselected_resources(self):
        root = self.root / "native"
        package = root / "probe"
        (package / "references").mkdir(parents=True)
        (package / "SKILL.md").write_bytes(b"skill")
        (package / "references" / "data").write_bytes(b"reference")
        identity = inspect_destination(root, "probe")
        with _guard_owned_copy(root, "probe", identity) as held:
            with self.assertRaises(OSError):
                (package / "SKILL.md").write_bytes(b"changed")
            held["files"]["SKILL.md"]["delete"]()
            held["release_files"]()
        self.assertFalse((package / "SKILL.md").exists())
        self.assertEqual((package / "references" / "data").read_bytes(), b"reference")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound native mutation")
    def test_owned_copy_guard_detects_an_added_file_before_mutation(self):
        from contextlib import contextmanager
        from rigsmith import native_skills

        root = self.root / "native"
        package = root / "probe"
        package.mkdir(parents=True)
        (package / "SKILL.md").write_bytes(b"skill")
        identity = inspect_destination(root, "probe")
        original = native_skills.guard_owned_file

        @contextmanager
        def inject(parent, name, expected):
            with original(parent, name, expected) as handle:
                (package / "user-file").write_bytes(b"preserve")
                yield handle

        with patch("rigsmith.native_skills.guard_owned_file", side_effect=inject):
            with self.assertRaisesRegex(RigsmithError, "contents changed"):
                with _guard_owned_copy(root, "probe", identity):
                    pass
        self.assertEqual((package / "SKILL.md").read_bytes(), b"skill")
        self.assertEqual((package / "user-file").read_bytes(), b"preserve")


if __name__ == "__main__":
    unittest.main()
