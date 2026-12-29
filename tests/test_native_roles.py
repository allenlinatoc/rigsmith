import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from rigsmith.core import Manager, RigsmithError, SOURCE_ROOT, atomic_write, digest, distribution_files, json_bytes
from rigsmith.native_paths import guard_existing_directory, guard_owned_file
from rigsmith.native_role_lifecycle import (initialize_role_schema, inspect_role_recovery, plan_candidate_roles, plan_registered_roles, prepare_role_operations,
                                           publish_staged_role_create, recover_unstarted_role_operations,
                                           publish_staged_role_update, remove_prepared_role,
                                           guard_completed_transition_roles, resume_transition_role_batch,
                                           stage_prepared_role_create, stage_prepared_role_update)


@unittest.skipUnless(os.name == "nt", "Windows native role planning")
class NativeRolePlanningTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.manager = Manager(self.root / "home")
        self.project = self.root / "project"
        self.project.mkdir()
        self.release = self.manager.stage_release(SOURCE_ROOT)["version_hash"]
        self.manager.activate_release(self.release)
        profile = dict(self.manager.profiles()["default"], id="role-test", workflows=[])
        self.manager.save_profile(profile)
        self.profile = profile
        wanted = self.manager.project_files(self.project, "role-test")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())

    def own_role(self, name, data):
        root = self.project / ".codex" / "agents"
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{name}.toml"
        path.write_bytes(data)
        info = path.lstat()
        with guard_existing_directory(root) as parent:
            with guard_owned_file(parent, path.name, digest(data), allow_delete=False) as held:
                handle_identity = list(held["identity"])
        initialize_role_schema(self.manager)
        with self.manager.connect() as db:
            project_id = self.manager._live_identity(db, self.project)
            db.execute("INSERT INTO native_role_receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (project_id, str(self.project), name, str(path), self.release, digest(data),
                        str(info.st_dev), str(info.st_ino), json.dumps(handle_identity)))
        return path

    def enable_project_roles(self):
        with self.manager.connect() as db:
            project_id = self.manager._live_identity(db, self.project)
            db.execute("CREATE TABLE IF NOT EXISTS project_discovery_choices "
                       "(project_id TEXT PRIMARY KEY, project_path TEXT NOT NULL, clients TEXT NOT NULL, "
                       "agents_enabled INTEGER NOT NULL, skills_enabled INTEGER NOT NULL, router_only INTEGER NOT NULL, "
                       "review_revision TEXT NOT NULL)")
            db.execute("INSERT INTO project_discovery_choices VALUES (?, ?, ?, 1, 0, 0, ?)",
                       (project_id, str(self.project), json.dumps(["codex"]), "a" * 64))
        return project_id

    def candidate_release(self):
        files = distribution_files(self.manager.release(self.release))
        files["agents/solution-architect/instructions.md"] += b"\nCandidate instructions.\n"
        with patch("rigsmith.core.distribution_files", return_value=files):
            return self.manager.stage_release(self.manager.release(self.release))["version_hash"]

    def role_transition(self, *, attempted=True, deactivate=False):
        from rigsmith.native_lifecycle import plan_release_transition

        project_id = self.enable_project_roles()
        candidate = self.release if deactivate else self.candidate_release()
        preview = plan_release_transition(self.manager, candidate, deactivate=deactivate)
        role = preview["role_entries"][0]["preview"]
        journal = {"schema_version": 1, "id": uuid.uuid4().hex, "preview": preview,
                   "completed": [], "attempted": [], "role_completed": [],
                   "role_attempted": [project_id] if attempted else [], "ready": False,
                   "accept_incomplete": False}
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        return journal, role

    def synthetic_release_journal(self, preview):
        from rigsmith.native_skills import initialize_registration_schema

        initialize_registration_schema(self.manager)
        journal = {"schema_version": 1, "id": uuid.uuid4().hex, "preview": preview,
                   "completed": [], "attempted": [], "role_completed": [], "role_attempted": [],
                   "ready": False, "accept_incomplete": False}
        if preview.get("role_disabled_ids") and not preview["incompatible_archive"]:
            from rigsmith.project_removal import _advance_parent_state, plan_project_removal_operation, prepare_project_removal

            review = plan_project_removal_operation(self.manager, self.project, set())
            parent = prepare_project_removal(self.manager, review)
            self.assertEqual(parent["review"]["native"]["role_transition"], preview)
            parent = _advance_parent_state(self.manager, parent, "prepared", "roles_started")
            journal.update(id=parent["child_id"], project_removal_id=parent["id"],
                           project_removal_revision=review["revision"])
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        return journal

    def test_candidate_role_batch_requires_parent_review_and_attempt(self):
        from rigsmith.native_lifecycle import verify_transition_role

        journal, role = self.role_transition(attempted=False)
        with self.assertRaisesRegex(RigsmithError, "not approved"):
            verify_transition_role(self.manager, journal["id"], role)
        with self.assertRaisesRegex(RigsmithError, "not approved"):
            prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        self.assertFalse((self.project / ".codex").exists())
        journal["role_attempted"] = [role["project_id"]]
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        operations = prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        self.assertEqual(len(operations), len(role["actions"]))
        with self.manager.connect() as db:
            rows = db.execute("SELECT after_state FROM native_role_operations WHERE state='prepared'").fetchall()
        self.assertEqual({json.loads(row[0])["transition_id"] for row in rows}, {journal["id"]})
        self.assertFalse((self.project / ".codex").exists())
        staged = stage_prepared_role_create(self.manager, operations[0])
        published = publish_staged_role_create(self.manager, operations[0])
        self.assertEqual(digest(Path(published["path"]).read_bytes()), staged["hash"])
        self.assertEqual(self.manager.active()["release"], self.release)
        with self.assertRaisesRegex(RigsmithError, "parent release recovery"):
            recover_unstarted_role_operations(self.manager, self.project)
        inspection = inspect_role_recovery(self.manager, self.project)
        self.assertTrue(all("reviewed release transition" in item["next_action"] for item in inspection["operations"]))

    def test_candidate_role_batch_rejects_changed_choice_and_pointer(self):
        journal, role = self.role_transition()
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=0 WHERE project_id=?", (role["project_id"],))
        with self.assertRaisesRegex(RigsmithError, "role selection changed"):
            prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=1 WHERE project_id=?", (role["project_id"],))
        active = self.manager.root / "active.json"
        before = active.read_bytes()
        active.write_bytes(json_bytes({"release": journal["preview"]["release"]}))
        with self.assertRaisesRegex(RigsmithError, "release transition changed"):
            prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        active.write_bytes(before)
        self.assertFalse((self.project / ".codex").exists())

    def test_candidate_role_update_recovers_after_first_rename(self):
        from rigsmith import native_role_lifecycle

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        journal, role = self.role_transition()
        operations = prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        with self.manager.connect() as db:
            operation = db.execute("SELECT id FROM native_role_operations WHERE role_id=? AND action='UPDATE'",
                                   (target.stem,)).fetchone()[0]
        self.assertIn(operation, operations)
        staged = stage_prepared_role_update(self.manager, operation)
        rename = native_role_lifecycle.rename_guarded_file_no_replace

        def interrupted(*args, **kwargs):
            rename(*args, **kwargs)
            raise OSError("interrupted after old role rename")

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after old role rename"):
                publish_staged_role_update(self.manager, operation)
        self.assertFalse(target.exists())
        result = publish_staged_role_update(self.manager, operation)
        self.assertEqual(digest(target.read_bytes()), staged["hash"])
        self.assertEqual(result["hash"], staged["hash"])
        self.assertEqual(self.manager.active()["release"], self.release)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT release_id FROM native_role_receipts WHERE role_id=?",
                                        (target.stem,)).fetchone()[0], journal["preview"]["release"])

    def test_candidate_role_removal_recovers_after_delete(self):
        from rigsmith import native_role_lifecycle

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        foreign = target.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        journal, role = self.role_transition(deactivate=True)
        operations = prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        self.assertEqual(len(operations), 1)
        delete = native_role_lifecycle._delete_held_role

        def interrupted(*args, **kwargs):
            delete(*args, **kwargs)
            raise OSError("interrupted after role delete")

        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after role delete"):
                remove_prepared_role(self.manager, operations[0])
        self.assertFalse(target.exists())
        self.assertTrue(remove_prepared_role(self.manager, operations[0])["removed"])
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        self.assertEqual(self.manager.active()["release"], self.release)
        with self.manager.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (target.stem,)).fetchone())

    def test_candidate_role_stage_rechecks_parent_after_preparation(self):
        journal, role = self.role_transition()
        operations = prepare_role_operations(self.manager, role, _transition_id=journal["id"])
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=0 WHERE project_id=?", (role["project_id"],))
        with self.assertRaisesRegex(RigsmithError, "role selection changed"):
            stage_prepared_role_create(self.manager, operations[0])
        self.assertFalse((self.project / ".codex").exists())

    def test_candidate_role_operation_rejects_removed_parent_link(self):
        journal, role = self.role_transition()
        operation = prepare_role_operations(self.manager, role, _transition_id=journal["id"])[0]
        with self.manager.connect() as db:
            encoded = db.execute("SELECT after_state FROM native_role_operations WHERE id=?", (operation,)).fetchone()[0]
            changed = json.loads(encoded)
            del changed["transition_id"]
            db.execute("UPDATE native_role_operations SET after_state=? WHERE id=?", (json.dumps(changed), operation))
        with self.assertRaisesRegex(RigsmithError, "Invalid pending role create"):
            stage_prepared_role_create(self.manager, operation)
        with self.assertRaisesRegex(RigsmithError, "parent release recovery"):
            recover_unstarted_role_operations(self.manager, self.project)
        self.assertFalse((self.project / ".codex").exists())

    def test_candidate_role_receipt_commit_rechecks_choice_and_recovers(self):
        from rigsmith import native_role_lifecycle

        journal, role = self.role_transition()
        operation = prepare_role_operations(self.manager, role, _transition_id=journal["id"])[0]
        stage_prepared_role_create(self.manager, operation)
        commit = native_role_lifecycle._commit_created_role

        def change_choice(*args, **kwargs):
            with self.manager.connect() as db:
                db.execute("UPDATE project_discovery_choices SET agents_enabled=0 WHERE project_id=?", (role["project_id"],))
            return commit(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_created_role", side_effect=change_choice):
            with self.assertRaisesRegex(RigsmithError, "role selection changed"):
                publish_staged_role_create(self.manager, operation)
        with self.manager.connect() as db:
            row = db.execute("SELECT role_id, after_state FROM native_role_operations WHERE id=?", (operation,)).fetchone()
            self.assertEqual(json.loads(row[1])["phase"], "publishing")
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (row[0],)).fetchone())
            db.execute("UPDATE project_discovery_choices SET agents_enabled=1 WHERE project_id=?", (role["project_id"],))
        result = publish_staged_role_create(self.manager, operation)
        self.assertTrue(Path(result["path"]).is_file())

    def test_candidate_role_receipt_commit_rejects_changed_reviewed_action(self):
        from rigsmith import native_role_lifecycle

        journal, role = self.role_transition()
        operation = prepare_role_operations(self.manager, role, _transition_id=journal["id"])[0]
        stage_prepared_role_create(self.manager, operation)
        commit = native_role_lifecycle._commit_created_role
        saved = []

        def change_action(*args, **kwargs):
            with self.manager.connect() as db:
                encoded = db.execute("SELECT before_state FROM native_role_operations WHERE id=?", (operation,)).fetchone()[0]
                saved.append(encoded)
                changed = json.loads(encoded)
                changed["unexpected"] = True
                db.execute("UPDATE native_role_operations SET before_state=? WHERE id=?", (json.dumps(changed), operation))
            return commit(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_created_role", side_effect=change_action):
            with self.assertRaisesRegex(RigsmithError, "differs from its reviewed release transition"):
                publish_staged_role_create(self.manager, operation)
        with self.manager.connect() as db:
            role_id = db.execute("SELECT role_id FROM native_role_operations WHERE id=?", (operation,)).fetchone()[0]
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role_id,)).fetchone())
            db.execute("UPDATE native_role_operations SET before_state=? WHERE id=?", (saved[0], operation))
        self.assertTrue(Path(publish_staged_role_create(self.manager, operation)["path"]).is_file())

    def test_candidate_role_publication_holds_parent_journal(self):
        from rigsmith import native_role_lifecycle

        journal, role = self.role_transition()
        operation = prepare_role_operations(self.manager, role, _transition_id=journal["id"])[0]
        stage_prepared_role_create(self.manager, operation)
        parent = self.manager.root / "native-release-operation.json"
        before = parent.read_bytes()
        rename = native_role_lifecycle.rename_guarded_file_no_replace
        blocked = []

        def edit_parent(*args, **kwargs):
            with self.assertRaises(PermissionError):
                parent.write_bytes(b"changed")
            blocked.append(True)
            return rename(*args, **kwargs)

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=edit_parent):
            publish_staged_role_create(self.manager, operation)
        self.assertEqual(blocked, [True])
        self.assertEqual(parent.read_bytes(), before)

    def test_candidate_role_batch_resumes_all_creates_and_is_idempotent(self):
        journal, role = self.role_transition()
        active = (self.manager.root / "active.json").read_bytes()
        first = resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertEqual(first["state"], "synchronized")
        self.assertEqual(len(first["operations"]), len(role["actions"]))
        for action in role["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])
        second = resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertEqual(set(second["operations"]), set(first["operations"]))
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)

    def test_candidate_role_batch_reconciles_update_and_creates(self):
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        foreign = target.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        journal, role = self.role_transition()
        result = resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertEqual(result["state"], "synchronized")
        self.assertTrue(any(item["action"] == "UPDATE" for item in role["actions"]))
        self.assertTrue(any(item["action"] == "CREATE" for item in role["actions"]))
        for action in role["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_candidate_role_batch_reconciles_deactivation_removal(self):
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        foreign = target.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        journal, role = self.role_transition(deactivate=True)
        first = resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertEqual(first["state"], "synchronized")
        self.assertFalse(target.exists())
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        second = resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertEqual(set(second["operations"]), set(first["operations"]))
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_completed_candidate_role_guard_holds_files_and_checks_receipts(self):
        journal, role = self.role_transition()
        resume_transition_role_batch(self.manager, journal["id"], role)
        journal["role_completed"] = [role["project_id"]]
        journal["ready"] = True
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        target = self.project / role["actions"][0]["path"]
        original = target.read_bytes()
        with guard_completed_transition_roles(self.manager, journal["id"], role) as verify:
            with self.manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                verify(db)
                with self.assertRaises(PermissionError):
                    target.write_bytes(b"foreign")
                verify(db)
        self.assertEqual(target.read_bytes(), original)

    def test_completed_candidate_role_guard_rejects_changed_operation_link(self):
        journal, role = self.role_transition()
        result = resume_transition_role_batch(self.manager, journal["id"], role)
        journal["role_completed"] = [role["project_id"]]
        journal["ready"] = True
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        with self.manager.connect() as db:
            db.execute("UPDATE native_role_transition_links SET review_revision=? WHERE operation_id=?",
                       ("0" * 64, result["operations"][0]))
        with guard_completed_transition_roles(self.manager, journal["id"], role) as verify:
            with self.manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaisesRegex(RigsmithError, "differs from the release review"):
                    verify(db)
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_candidate_role_batch_recovers_after_publication_rename(self):
        from rigsmith import native_role_lifecycle

        journal, role = self.role_transition()
        rename = native_role_lifecycle.rename_guarded_file_no_replace

        def interrupted(*args, **kwargs):
            rename(*args, **kwargs)
            raise OSError("interrupted after candidate rename")

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after candidate rename"):
                resume_transition_role_batch(self.manager, journal["id"], role)
        result = resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertEqual(result["state"], "synchronized")
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_candidate_role_batch_preserves_unrecorded_stage(self):
        from rigsmith import native_role_lifecycle

        journal, role = self.role_transition()
        with patch.object(native_role_lifecycle, "create_file_guarded", side_effect=OSError("interrupted staging")):
            with self.assertRaisesRegex(OSError, "interrupted staging"):
                resume_transition_role_batch(self.manager, journal["id"], role)
        with self.assertRaisesRegex(RigsmithError, "unrecorded identity"):
            resume_transition_role_batch(self.manager, journal["id"], role)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_role_operations WHERE state='prepared'").fetchone())
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_candidate_role_batch_rejects_tampered_action_before_resuming(self):
        journal, role = self.role_transition()
        operation = prepare_role_operations(self.manager, role, _transition_id=journal["id"])[0]
        with self.manager.connect() as db:
            encoded = db.execute("SELECT before_state FROM native_role_operations WHERE id=?", (operation,)).fetchone()[0]
            changed = json.loads(encoded)
            changed["unexpected"] = True
            db.execute("UPDATE native_role_operations SET before_state=? WHERE id=?", (json.dumps(changed), operation))
        with self.assertRaisesRegex(RigsmithError, "differs from the recorded release review"):
            resume_transition_role_batch(self.manager, journal["id"], role)
        self.assertFalse((self.project / ".codex").exists())

    def test_role_release_preview_and_apply_reconciles_role_only_project(self):
        from rigsmith.native_lifecycle import apply_release_transition, has_native_registrations, plan_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        project_id = self.enable_project_roles()
        candidate = self.candidate_release()
        self.assertTrue(has_native_registrations(self.manager))
        preview = plan_release_transition(self.manager, candidate)
        self.assertEqual(preview["entries"], [])
        self.assertEqual(len(preview["role_entries"]), 1)
        entry = preview["role_entries"][0]
        self.assertEqual(entry["project_id"], project_id)
        self.assertEqual(entry["preview"]["release"], candidate)
        self.assertEqual(next(item for item in entry["preview"]["actions"] if item["name"] == role.stem)["action"], "UPDATE")
        result = apply_release_transition(self.manager, preview)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(self.manager.active()["release"], candidate)
        for action in entry["preview"]["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_release_recovers_after_interrupted_update(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.native_lifecycle import apply_release_transition, plan_release_transition, recover_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        candidate = self.candidate_release()
        preview = plan_release_transition(self.manager, candidate)
        rename = native_role_lifecycle.rename_guarded_file_no_replace

        def interrupted(*args, **kwargs):
            rename(*args, **kwargs)
            raise OSError("interrupted after rename")

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after rename"):
                apply_release_transition(self.manager, preview)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertTrue((self.manager.root / "native-release-operation.json").exists())
        recover_release_transition(self.manager)
        self.assertEqual(self.manager.active()["release"], candidate)
        expected = next(action for action in preview["role_entries"][0]["preview"]["actions"]
                        if action["name"] == target.stem)
        self.assertEqual(digest(target.read_bytes()), expected["after"])
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_release_deactivation_preserves_foreign_role(self):
        from rigsmith.native_lifecycle import _finish_transition, plan_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        foreign = target.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        self.enable_project_roles()
        preview = plan_release_transition(self.manager, self.release, deactivate=True)
        _finish_transition(self.manager, self.synthetic_release_journal(preview))
        self.assertFalse(target.exists())
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        self.assertFalse((self.manager.root / "active.json").exists())

    def test_reviewed_role_deactivation_and_reactivation_preserve_choice(self):
        from rigsmith.native_lifecycle import plan_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        foreign = target.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        self.enable_project_roles()
        preview = plan_release_transition(self.manager, self.release, deactivate=True)
        self.manager.deactivate(native_preview=preview)
        self.assertFalse(target.exists())
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        activation = self.manager.plan_release_activation(self.release)
        self.assertEqual(len(activation["role_entries"]), 1)
        self.manager.activate_release(self.release, native_preview=activation)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')

    def test_role_conflicts_block_even_incomplete_release_acceptance(self):
        from rigsmith.native_lifecycle import apply_release_transition, plan_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        target = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        target.write_bytes(original + b"\n# local edit\n")
        candidate = self.candidate_release()
        preview = plan_release_transition(self.manager, candidate)
        self.assertTrue(preview["role_entries"][0]["conflicts"])
        with self.assertRaisesRegex(RigsmithError, "role conflicts block"):
            apply_release_transition(self.manager, preview, accept_incomplete=True)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertEqual(target.read_bytes(), original + b"\n# local edit\n")
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_release_rejects_archive_without_journal_protocol(self):
        from rigsmith.native_lifecycle import apply_release_transition, plan_release_transition

        self.enable_project_roles()
        files = distribution_files(self.manager.release(self.release))
        module = "rigsmith/native_role_lifecycle.py"
        marker = b"_ROLE_RELEASE_JOURNAL_VERSION = 2\n"
        self.assertIn(marker, files[module])
        files[module] = files[module].replace(marker, b"", 1)
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        preview = plan_release_transition(self.manager, candidate)
        self.assertTrue(preview["incompatible_archive"])
        with self.assertRaisesRegex(RigsmithError, "predates native lifecycle"):
            apply_release_transition(self.manager, preview)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_release_rejects_archive_without_project_guards(self):
        from rigsmith.native_lifecycle import apply_release_transition, plan_release_transition

        self.enable_project_roles()
        files = distribution_files(self.manager.release(self.release))
        marker = b"_ROLE_PROJECT_GUARD_VERSION = 2\n"
        self.assertIn(marker, files["rigsmith/core.py"])
        files["rigsmith/core.py"] = files["rigsmith/core.py"].replace(marker, b"", 1)
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        preview = plan_release_transition(self.manager, candidate)
        self.assertTrue(preview["incompatible_archive"])
        with self.assertRaisesRegex(RigsmithError, "predates native lifecycle"):
            apply_release_transition(self.manager, preview)
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_role_release_rejects_archive_missing_parent_recovery_module(self):
        from rigsmith.native_lifecycle import apply_release_transition, plan_release_transition

        self.enable_project_roles()
        files = distribution_files(self.manager.release(self.release))
        self.assertIn("rigsmith/project_removal.py", files)
        del files["rigsmith/project_removal.py"]
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        preview = plan_release_transition(self.manager, candidate)
        self.assertTrue(preview["incompatible_archive"])
        with self.assertRaisesRegex(RigsmithError, "predates native lifecycle"):
            apply_release_transition(self.manager, preview)
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_role_refresh_requires_review_and_second_apply_is_noop(self):
        from rigsmith.native_lifecycle import apply_native_action, plan_native_action, refresh_registrations

        self.enable_project_roles()
        initial = self.manager.plan_release_activation(self.release)
        self.manager.activate_release(self.release, native_preview=initial)
        preview = plan_native_action(self.manager, "refresh")
        actions = preview["preview"]["role_entries"][0]["preview"]["actions"]
        self.assertTrue(actions)
        self.assertTrue(all(action["action"] == "KEEP" for action in actions))
        before = {action["path"]: (self.project / action["path"]).stat().st_ino for action in actions}
        with self.assertRaisesRegex(RigsmithError, "Review the native role refresh preview"):
            refresh_registrations(self.manager)
        self.assertEqual(apply_native_action(self.manager, preview)["state"], "completed")
        self.assertEqual(before, {path: (self.project / path).stat().st_ino for path in before})

    def test_pinned_project_roles_remain_unchanged_across_active_release_change(self):
        wanted = self.manager.project_files(self.project, "role-test", "pinned", self.release)
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        payloads = self.manager.project_role_payloads(self.project)["files"]
        paths = {path: self.own_role(Path(path).stem, data) for path, data in payloads.items()}
        before = {path: (item.read_bytes(), item.stat().st_ino) for path, item in paths.items()}
        self.enable_project_roles()
        candidate = self.candidate_release()
        preview = self.manager.plan_release_activation(candidate)
        actions = preview["role_entries"][0]["preview"]["actions"]
        self.assertTrue(actions)
        self.assertTrue(all(action["action"] == "KEEP" for action in actions))
        self.manager.activate_release(candidate, native_preview=preview)
        self.assertEqual(self.manager.active()["release"], candidate)
        self.assertEqual(before, {path: (item.read_bytes(), item.stat().st_ino) for path, item in paths.items()})
        with self.manager.connect() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT release_id FROM native_role_receipts")}, {self.release})

    def test_default_role_switch_reserves_override_without_blocking_pointer(self):
        from rigsmith import native_lifecycle

        wanted = self.manager.project_files(self.project, "default")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        profiles = self.manager.root / "profiles"
        (profiles / "role-test.json").unlink()
        profiles.rmdir()
        self.enable_project_roles()
        candidate = self.candidate_release()
        preview = self.manager.plan_release_activation(candidate)
        original = native_lifecycle.atomic_write
        checked = []

        def check_override(path, data):
            if path == self.manager.root / "active.json":
                self.assertTrue(profiles.is_dir())
                with self.assertRaises(OSError):
                    (profiles / "default.json").write_bytes(b"{}")
                checked.append(path)
            original(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=check_override):
            self.manager.activate_release(candidate, native_preview=preview)
        self.assertEqual(checked, [self.manager.root / "active.json"])
        self.assertEqual(self.manager.active()["release"], candidate)
        self.assertFalse((profiles / "default.json").exists())

    def test_mixed_skill_and_role_release_recovers_before_pointer(self):
        from rigsmith import native_lifecycle
        from rigsmith.native_skills import apply_registration, plan_registration

        self.enable_project_roles()
        initial = self.manager.plan_release_activation(self.release)
        self.manager.activate_release(self.release, native_preview=initial)
        skill = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                  strategy="copy", remove_stale=True)
        apply_registration(self.manager, skill)
        candidate = self.candidate_release()
        preview = self.manager.plan_release_activation(candidate)
        self.assertTrue(preview["entries"])
        self.assertTrue(preview["role_entries"])
        with patch.object(native_lifecycle, "_publish_reviewed_pointer", side_effect=OSError("before pointer")):
            with self.assertRaisesRegex(OSError, "before pointer"):
                self.manager.activate_release(candidate, native_preview=preview)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertTrue(native_lifecycle.pending_transition(self.manager)["ready"])
        native_lifecycle.recover_release_transition(self.manager)
        self.assertEqual(self.manager.active()["release"], candidate)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))
        for action in preview["role_entries"][0]["preview"]["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])

    def test_verified_project_relocation_retargets_role_ownership(self):
        from rigsmith.native_lifecycle import apply_native_action, plan_native_action
        from rigsmith.native_skills import apply_registration, plan_registration

        self.enable_project_roles()
        self.manager.activate_release(self.release, native_preview=self.manager.plan_release_activation(self.release))
        skill = plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                  strategy="copy", remove_stale=True)
        apply_registration(self.manager, skill)
        root = self.project / ".codex" / "agents"
        foreign = root / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        owned = {path.name: (path.read_bytes(), path.stat().st_ino) for path in root.glob("*.toml")
                 if path != foreign}
        with self.manager.connect() as db:
            prior_receipts = db.execute("SELECT role_id, release_id, content_hash, file_dev, file_ino, handle_identity "
                                        "FROM native_role_receipts ORDER BY role_id").fetchall()
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertEqual(len(preview["native_roles"]["roles"]), len(owned))
        self.assertTrue(preview["native"]["destinations"])
        self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.connect() as db:
            rows = db.execute("SELECT project_path, destination FROM native_role_receipts").fetchall()
            choice = db.execute("SELECT project_path FROM project_discovery_choices").fetchone()
            current_receipts = db.execute("SELECT role_id, release_id, content_hash, file_dev, file_ino, handle_identity "
                                          "FROM native_role_receipts ORDER BY role_id").fetchall()
        self.assertEqual(current_receipts, prior_receipts)
        self.assertEqual(choice[0], str(moved))
        self.assertTrue(all(path == str(moved) and Path(destination).parent == moved / ".codex" / "agents"
                            for path, destination in rows))
        for name, (content, inode) in owned.items():
            target = moved / ".codex" / "agents" / name
            self.assertEqual((target.read_bytes(), target.stat().st_ino), (content, inode))
        self.assertEqual((moved / ".codex" / "agents" / "personal.toml").read_bytes(), b'name = "personal"\n')
        self.assertEqual(apply_native_action(self.manager, plan_native_action(self.manager, "refresh"))["state"], "completed")

    def test_role_relocation_rejects_modified_file_before_registry_change(self):
        self.enable_project_roles()
        self.manager.activate_release(self.release, native_preview=self.manager.plan_release_activation(self.release))
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        target = Path(preview["native_roles"]["roles"][0]["target"])
        target.write_bytes(target.read_bytes() + b"\n# local edit\n")
        with self.assertRaisesRegex(RigsmithError, "role changed or is unavailable"):
            self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT project_path FROM project_discovery_choices").fetchone()[0], str(self.project))
            self.assertTrue(all(row[0] == str(self.project) for row in db.execute("SELECT project_path FROM native_role_receipts")))

    def test_role_relocation_rejects_identical_file_replacement(self):
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        target = Path(preview["native_roles"]["roles"][0]["target"])
        target.rename(target.with_name("prior.toml"))
        target.write_bytes(original)
        with self.assertRaisesRegex(RigsmithError, "role changed or is unavailable"):
            self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT project_path FROM native_role_receipts").fetchone()[0], str(self.project))

    def test_role_relocation_refuses_orphaned_ownership(self):
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "no enabled project choice"):
            self.manager.plan_relocation(self.project, moved)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT project_path FROM native_role_receipts").fetchone()[0], str(self.project))

    def test_role_relocation_holds_files_and_registry_during_rekey(self):
        import sqlite3
        from contextlib import closing, contextmanager
        from rigsmith import native_paths

        self.enable_project_roles()
        self.manager.activate_release(self.release, native_preview=self.manager.plan_release_activation(self.release))
        moved = self.root / "moved"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        original = native_paths.guard_owned_file
        checked = []
        checked_config = []

        @contextmanager
        def guarded(parent, name, expected_hash, **kwargs):
            with original(parent, name, expected_hash, **kwargs) as held:
                if parent["path"] == moved / ".codex" / "agents":
                    with self.assertRaises(PermissionError):
                        (parent["path"] / name).write_bytes(b"changed")
                    with closing(sqlite3.connect(self.manager.root / "state.db", timeout=0.05)) as competing:
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            competing.execute("UPDATE native_role_receipts SET content_hash=?", ("0" * 64,))
                    checked.append(name)
                elif parent["path"] == moved / ".rigsmith":
                    with self.assertRaises(PermissionError):
                        (parent["path"] / name).write_bytes(b"changed")
                    checked_config.append(name)
                yield held

        with patch.object(native_paths, "guard_owned_file", side_effect=guarded):
            self.manager.apply_relocation(preview, confirmed=True)
        self.assertEqual(len(checked), len(preview["native_roles"]["roles"]))
        self.assertEqual(set(checked_config), {"project.json", "RIGSMITH.md"})

    def test_project_uninstall_previews_roles_and_preserves_owned_files(self):
        from rigsmith.native_lifecycle import plan_project_native_changes

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        project_json = (self.project / ".rigsmith" / "project.json").read_bytes()
        database = self.manager.root / "state.db"
        before_database = database.read_bytes()
        preview = plan_project_native_changes(self.manager, self.project, None)
        self.assertEqual(database.read_bytes(), before_database)
        self.assertEqual(preview["role_removal"]["actions"][0]["action"], "REMOVE")
        self.assertEqual(preview["role_transition"]["role_disabled_ids"], [preview["role_removal"]["project_id"]])
        self.assertIn("Native role project removal requires lifecycle integration before uninstall", preview["conflicts"])
        plan = self.manager.plan_project(self.project, None)
        with self.assertRaisesRegex(RigsmithError, "role project removal requires lifecycle integration"):
            self.manager.apply_project(self.project, None, plan, set())
        self.assertEqual(role.read_bytes(), original)
        self.assertEqual((self.project / ".rigsmith" / "project.json").read_bytes(), project_json)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_role_receipts").fetchone())

    def test_scoped_role_removal_uses_journal_without_switching_pointer(self):
        from rigsmith.native_lifecycle import _finish_transition, apply_release_transition, plan_project_role_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        foreign = role.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        project_id = self.enable_project_roles()
        pointer = (self.manager.root / "active.json").read_bytes()
        review = plan_project_role_removal(self.manager, self.project)
        transition = review["transition"]
        self.assertEqual(transition["intent_ids"], [])
        self.assertEqual(transition["role_disabled_ids"], [project_id])
        self.assertEqual(transition["before_hash"], transition["after_hash"])
        with self.assertRaisesRegex(RigsmithError, "durable project removal operation"):
            apply_release_transition(self.manager, transition)
        self.assertEqual(role.read_bytes(), original)
        result = _finish_transition(self.manager, self.synthetic_release_journal(transition), _retain_journal=True)
        self.assertEqual(result["state"], "completed")
        self.assertFalse(role.exists())
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        self.assertEqual((self.manager.root / "active.json").read_bytes(), pointer)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT agents_enabled FROM project_discovery_choices WHERE project_id=?",
                                        (project_id,)).fetchone()[0], 1)
            self.assertFalse(db.execute("SELECT 1 FROM native_role_receipts WHERE project_id=?", (project_id,)).fetchone())

    def test_scoped_role_removal_rejects_unselected_project(self):
        from rigsmith.native_lifecycle import plan_release_transition

        ident = self.enable_project_roles()
        pointer = self.manager.active()
        with self.assertRaisesRegex(RigsmithError, "Scoped role removal"):
            plan_release_transition(self.manager, self.release, pointer=pointer, intent_ids=[],
                                    role_project_ids=[ident], role_disabled_ids=["other"])

    def test_scoped_role_removal_journal_rejects_missing_disable_selection(self):
        from rigsmith.native_lifecycle import pending_transition, plan_project_role_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        transition = plan_project_role_removal(self.manager, self.project)["transition"]
        journal = self.synthetic_release_journal(transition)
        journal["preview"].pop("role_disabled_ids")
        journal["preview"]["revision"] = digest(json_bytes({key: value for key, value in journal["preview"].items()
                                                             if key != "revision"}))
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        with self.assertRaisesRegex(RigsmithError, "role release review is invalid"):
            pending_transition(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_scoped_role_removal_reports_archive_without_recovery_support(self):
        from rigsmith.native_lifecycle import pending_transition, plan_project_role_removal

        files = distribution_files(self.manager.release(self.release))
        marker = b"_ROLE_SCOPED_REMOVAL_VERSION = 2\n"
        module = "rigsmith/native_role_lifecycle.py"
        self.assertIn(marker, files[module])
        files[module] = files[module].replace(marker, b"", 1)
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        self.manager.activate_release(candidate)
        self.release = candidate
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = plan_project_role_removal(self.manager, self.project)
        self.assertTrue(review["transition"]["incompatible_archive"])
        self.assertIn("Active release cannot recover native role removal", review["conflicts"])
        self.assertEqual(role.read_bytes(), original)
        self.synthetic_release_journal(review["transition"])
        with self.assertRaisesRegex(RigsmithError, "disable selection is invalid"):
            pending_transition(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_scoped_role_removal_rechecks_choice_before_mutation(self):
        from rigsmith.native_lifecycle import _finish_transition, plan_project_role_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        project_id = self.enable_project_roles()
        transition = plan_project_role_removal(self.manager, self.project)["transition"]
        journal = self.synthetic_release_journal(transition)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=0 WHERE project_id=?", (project_id,))
        with self.assertRaisesRegex(RigsmithError, "role selection changed"):
            _finish_transition(self.manager, journal, _retain_journal=True)
        self.assertEqual(role.read_bytes(), original)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_role_receipts WHERE project_id=?", (project_id,)).fetchone())

    def test_scoped_role_removal_recovers_after_file_deletion(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.native_lifecycle import _finish_transition, plan_project_role_removal
        from rigsmith.project_removal import pending_project_removal, resume_project_removal_roles

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        pointer = (self.manager.root / "active.json").read_bytes()
        transition = plan_project_role_removal(self.manager, self.project)["transition"]
        journal = self.synthetic_release_journal(transition)
        delete = native_role_lifecycle._delete_held_role

        def interrupted(*args, **kwargs):
            delete(*args, **kwargs)
            raise OSError("interrupted after scoped role deletion")

        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after scoped role deletion"):
                _finish_transition(self.manager, journal, _retain_journal=True)
        self.assertFalse(role.exists())
        self.assertEqual((self.manager.root / "active.json").read_bytes(), pointer)
        parent = pending_project_removal(self.manager)
        result = resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(result["state"], "roles_completed")
        self.assertFalse(role.exists())
        self.assertTrue((self.manager.root / "native-release-operation.json").exists())
        self.assertEqual((self.manager.root / "active.json").read_bytes(), pointer)

    def test_scoped_role_removal_preserves_other_project(self):
        from rigsmith.native_lifecycle import _finish_transition, plan_project_role_removal

        first = self.project
        path, original = next(iter(self.manager.project_role_payloads(first)["files"].items()))
        first_role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        second = self.root / "second-project"
        second.mkdir()
        wanted = self.manager.project_files(second, "role-test")
        self.manager.apply_project(second, wanted, self.manager.plan_project(second, wanted), set())
        self.project = second
        try:
            second_role = self.own_role(Path(path).stem, original)
            second_id = self.enable_project_roles()
        finally:
            self.project = first
        review = plan_project_role_removal(self.manager, first)["transition"]
        self.assertEqual(len(review["role_entries"]), 1)
        _finish_transition(self.manager, self.synthetic_release_journal(review), _retain_journal=True)
        self.assertFalse(first_role.exists())
        self.assertEqual(second_role.read_bytes(), original)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_role_receipts WHERE project_id=?", (second_id,)).fetchone())

    def test_project_removal_parent_prepares_blocks_and_cancels_without_mutation(self):
        from rigsmith.native_lifecycle import plan_native_action, registration_status
        from rigsmith.project_removal import (cancel_unstarted_project_removal, pending_project_removal,
                                              plan_project_removal_operation, prepare_project_removal)

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = plan_project_removal_operation(self.manager, self.project, set())
        pointer = (self.manager.root / "active.json").read_bytes()
        with self.manager.connect() as db:
            role_rows = db.execute("SELECT * FROM native_role_receipts").fetchall()
        parent = prepare_project_removal(self.manager, review)
        self.assertEqual(parent["state"], "prepared")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT * FROM native_role_receipts").fetchall(), role_rows)
        self.assertEqual(role.read_bytes(), original)
        self.assertEqual(registration_status(self.manager)["project_removals"][0]["state"], "prepared")
        recovery = self.manager.recover()[0]
        self.assertEqual(recovery["kind"], "project-removal")
        self.assertIn(f"project-removal resume {parent['id']}", recovery["next_action"])
        with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
            self.manager.activate_release(self.release)
        with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
            self.manager.deactivate()
        with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
            self.manager.save_profile(self.profile)
        with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
            plan_native_action(self.manager, "refresh")
        with patch("rigsmith.core.subprocess.run") as run:
            with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
                self.manager.plan_update("https://invalid.example/repository")
            run.assert_not_called()
        from rigsmith.cli import parser, run as run_cli

        args = parser().parse_args(["--home", str(self.manager.home), "activate", "--source", str(SOURCE_ROOT)])
        with patch.object(Manager, "stage_release") as stage:
            with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
                run_cli(args)
            stage.assert_not_called()
        with self.assertRaisesRegex(RigsmithError, "project removal requires recovery"):
            self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        result = cancel_unstarted_project_removal(self.manager, parent["id"])
        self.assertEqual(result["state"], "cancelled")
        self.assertIsNone(pending_project_removal(self.manager))
        self.assertEqual((self.manager.root / "active.json").read_bytes(), pointer)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_rejects_stale_review_before_preparation(self):
        from rigsmith.project_removal import plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = plan_project_removal_operation(self.manager, self.project, set())
        role.write_bytes(original + b"\n# changed\n")
        with self.assertRaises(RigsmithError):
            prepare_project_removal(self.manager, review)
        self.assertFalse((self.manager.root / "native-project-removal.json").exists())
        self.assertEqual(role.read_bytes(), original + b"\n# changed\n")

    def test_project_removal_parent_rejects_unsupported_platform_before_writes(self):
        from rigsmith import project_removal

        with patch.object(project_removal.os, "name", "posix"):
            with self.assertRaisesRegex(RigsmithError, "only on Windows"):
                project_removal.prepare_project_removal(self.manager, {})
        self.assertFalse((self.manager.root / "native-project-removal.json").exists())
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='native_project_removal_state'").fetchone())

    def test_project_removal_parent_rechecks_review_before_child_start(self):
        from rigsmith.project_removal import (pending_project_removal, plan_project_removal_operation,
                                              prepare_project_removal, resume_project_removal_roles)

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        role.write_bytes(original + b"\n# changed\n")
        with self.assertRaisesRegex(RigsmithError, "changed since preparation"):
            resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(pending_project_removal(self.manager)["state"], "prepared")
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())
        self.assertEqual(role.read_bytes(), original + b"\n# changed\n")

    def test_project_removal_parent_preserves_unbound_file_after_interruption(self):
        from rigsmith import project_removal
        from rigsmith.project_removal import pending_project_removal, plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = plan_project_removal_operation(self.manager, self.project, set())
        write = project_removal.exclusive_write

        def interrupted(*args, **kwargs):
            write(*args, **kwargs)
            raise OSError("interrupted after parent write")

        with patch.object(project_removal, "exclusive_write", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after parent write"):
                prepare_project_removal(self.manager, review)
        self.assertTrue((self.manager.root / "native-project-removal.json").exists())
        with self.assertRaisesRegex(RigsmithError, "journal or state is missing"):
            pending_project_removal(self.manager)
        with self.assertRaisesRegex(RigsmithError, "journal or state is missing"):
            self.manager.activate_release(self.release)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_cancel_interruption_preserves_unresolved_state(self):
        from rigsmith import native_paths
        from rigsmith.project_removal import (cancel_unstarted_project_removal, pending_project_removal,
                                              plan_project_removal_operation, prepare_project_removal)

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        mark = native_paths._windows_mark_delete

        def interrupted(*args, **kwargs):
            mark(*args, **kwargs)
            raise OSError("interrupted after parent deletion")

        with patch.object(native_paths, "_windows_mark_delete", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after parent deletion"):
                cancel_unstarted_project_removal(self.manager, parent["id"])
        with self.assertRaisesRegex(RigsmithError, "journal or state is missing"):
            pending_project_removal(self.manager)
        self.assertEqual(role.read_bytes(), original)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_project_removal_state WHERE id=?",
                                        (parent["id"],)).fetchone()[0], "prepared")

    def test_project_removal_parent_rejects_missing_journal_or_changed_state(self):
        from rigsmith.project_removal import pending_project_removal, plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_state SET review_revision=? WHERE id=?", ("0" * 64, parent["id"]))
        with self.assertRaisesRegex(RigsmithError, "state differs"):
            pending_project_removal(self.manager)
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_state SET review_revision=? WHERE id=?",
                       (parent["review"]["revision"], parent["id"]))
        (self.manager.root / "native-project-removal.json").unlink()
        with self.assertRaisesRegex(RigsmithError, "journal or state is missing"):
            pending_project_removal(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_does_not_infer_child_completion(self):
        from rigsmith.project_removal import pending_project_removal, plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_state SET state='roles_completed' WHERE id=?", (parent["id"],))
        with self.assertRaisesRegex(RigsmithError, "Completed role child is missing"):
            pending_project_removal(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_rejects_unsafe_reviewed_file_path(self):
        from rigsmith.project_removal import pending_project_removal, plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        journal_path = self.manager.root / "native-project-removal.json"
        journal = json.loads(journal_path.read_bytes())
        journal["review"]["actions"][0]["path"] = "../outside"
        journal["review"]["revision"] = digest(json_bytes({key: value for key, value in journal["review"].items()
                                                             if key != "revision"}))
        atomic_write(journal_path, json_bytes(journal))
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_state SET review_revision=? WHERE id=?",
                       (journal["review"]["revision"], parent["id"]))
        with self.assertRaisesRegex(RigsmithError, "Invalid managed path"):
            pending_project_removal(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_rejects_nonremoval_role_action(self):
        from rigsmith.project_removal import pending_project_removal, plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        journal_path = self.manager.root / "native-project-removal.json"
        journal = json.loads(journal_path.read_bytes())
        review = journal["review"]
        role_plan = review["native"]["role_removal"]
        role_plan["actions"][0]["action"] = "KEEP"
        role_plan["revision"] = digest(json_bytes({key: value for key, value in role_plan.items() if key != "revision"}))
        transition = review["native"]["role_transition"]
        transition["role_entries"][0]["preview"] = role_plan
        transition["revision"] = digest(json_bytes({key: value for key, value in transition.items() if key != "revision"}))
        review["revision"] = digest(json_bytes({key: value for key, value in review.items() if key != "revision"}))
        atomic_write(journal_path, json_bytes(journal))
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_state SET review_revision=? WHERE id=?", (review["revision"], parent["id"]))
        with self.assertRaisesRegex(RigsmithError, "Invalid project removal authorization"):
            pending_project_removal(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_resumes_interrupted_role_cleanup(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.native_lifecycle import registration_status
        from rigsmith.project_removal import (cancel_unstarted_project_removal, pending_project_removal,
                                              plan_project_removal_operation, prepare_project_removal,
                                              resume_project_removal_roles)

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        foreign = role.parent / "personal.toml"
        foreign.write_bytes(b'name = "personal"\n')
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        pointer = (self.manager.root / "active.json").read_bytes()
        delete = native_role_lifecycle._delete_held_role

        def interrupted(*args, **kwargs):
            delete(*args, **kwargs)
            raise OSError("interrupted after role deletion")

        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted after role deletion"):
                resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(pending_project_removal(self.manager)["state"], "roles_started")
        self.assertFalse(role.exists())
        self.assertEqual(registration_status(self.manager)["state"], "pending")
        with self.assertRaisesRegex(RigsmithError, "has started"):
            cancel_unstarted_project_removal(self.manager, parent["id"])
        result = resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(result["state"], "roles_completed")
        self.assertFalse(result["complete"])
        self.assertTrue((self.manager.root / "native-release-operation.json").exists())
        self.assertEqual((self.manager.root / "active.json").read_bytes(), pointer)
        self.assertEqual(foreign.read_bytes(), b'name = "personal"\n')
        self.assertEqual(self.manager.recover()[0]["stage"], "roles_completed")

    def test_project_removal_parent_is_held_during_role_deletion(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.project_removal import plan_project_removal_operation, prepare_project_removal, resume_project_removal_roles

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        parent_path = self.manager.root / "native-project-removal.json"
        delete = native_role_lifecycle._delete_held_role
        checked = []

        def attempt_tampering(*args, **kwargs):
            with self.assertRaises(PermissionError):
                parent_path.write_bytes(b"changed")
            checked.append(True)
            return delete(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=attempt_tampering):
            result = resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(checked, [True])
        self.assertEqual(result["state"], "roles_completed")
        self.assertFalse(role.exists())
        self.assertEqual(resume_project_removal_roles(self.manager, parent["id"])["state"], "roles_completed")

    def test_project_removal_parent_preserves_missing_child_after_mutation(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.project_removal import (pending_project_removal, plan_project_removal_operation,
                                              prepare_project_removal, resume_project_removal_roles)

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        delete = native_role_lifecycle._delete_held_role

        def interrupted(*args, **kwargs):
            delete(*args, **kwargs)
            raise OSError("interrupted after role deletion")

        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=interrupted):
            with self.assertRaises(OSError):
                resume_project_removal_roles(self.manager, parent["id"])
        (self.manager.root / "native-release-operation.json").unlink()
        with self.assertRaisesRegex(RigsmithError, "missing after operations began"):
            resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(pending_project_removal(self.manager)["state"], "roles_started")
        self.assertFalse(role.exists())
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_role_receipts").fetchone())

    def test_project_removal_parent_recovers_before_child_creation(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = project_removal.prepare_project_removal(
            self.manager, project_removal.plan_project_removal_operation(self.manager, self.project, set()))
        write = project_removal.exclusive_write

        def interrupted(target, data):
            if target.name == "native-release-operation.json":
                raise OSError("interrupted before child creation")
            return write(target, data)

        with patch.object(project_removal, "exclusive_write", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "before child creation"):
                project_removal.resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "roles_started")
        self.assertEqual(role.read_bytes(), original)
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())
        result = project_removal.resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(result["state"], "roles_completed")
        self.assertFalse(role.exists())

    def test_project_removal_parent_recovers_after_child_verification(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        parent = project_removal.prepare_project_removal(
            self.manager, project_removal.plan_project_removal_operation(self.manager, self.project, set()))
        advance = project_removal._advance_parent_state

        def interrupted(manager, record, expected, target):
            if target == "roles_completed":
                raise OSError("interrupted after child verification")
            return advance(manager, record, expected, target)

        with patch.object(project_removal, "_advance_parent_state", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "after child verification"):
                project_removal.resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "roles_started")
        self.assertFalse(role.exists())
        with self.manager.connect() as db:
            before = db.execute("SELECT COUNT(*) FROM native_role_operations").fetchone()[0]
        result = project_removal.resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(result["state"], "roles_completed")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM native_role_operations").fetchone()[0], before)

    def test_scoped_role_child_requires_bound_project_parent(self):
        from rigsmith.native_lifecycle import pending_transition, plan_project_role_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        transition = plan_project_role_removal(self.manager, self.project)["transition"]
        journal = {"schema_version": 1, "id": uuid.uuid4().hex, "preview": transition, "completed": [],
                   "attempted": [], "role_completed": [], "role_attempted": [], "ready": False,
                   "accept_incomplete": False}
        atomic_write(self.manager.root / "native-release-operation.json", json_bytes(journal))
        with self.assertRaisesRegex(RigsmithError, "not bound to the pending project removal"):
            pending_transition(self.manager)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_cli_and_dashboard_recovery(self):
        import http.cookiejar
        import io
        import threading
        import urllib.error
        import urllib.request
        from contextlib import redirect_stdout
        from rigsmith.cli import parser, run
        from rigsmith.project_removal import pending_project_removal
        from webui.server import make_server

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        uninstall = ["--home", str(self.manager.home), "uninstall", "--project", str(self.project)]
        with redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RigsmithError, "removal-revision"):
                run(parser().parse_args(uninstall + ["--apply", "--removal-revision", "0" * 64]))
        self.assertIsNone(pending_project_removal(self.manager))
        preview = io.StringIO()
        with redirect_stdout(preview):
            self.assertEqual(run(parser().parse_args(uninstall)), 0)
        revision = json.JSONDecoder().raw_decode(preview.getvalue()[preview.getvalue().index("{"):])[0]["native"]["removal_revision"]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run(parser().parse_args(uninstall + ["--apply", "--removal-revision", revision])), 2)
        parent = pending_project_removal(self.manager)
        self.assertEqual(parent["review"]["revision"], revision)
        output = io.StringIO()
        args = parser().parse_args(["--home", str(self.manager.home), "project-removal", "status"])
        with redirect_stdout(output):
            self.assertEqual(run(args), 0)
        self.assertEqual(json.loads(output.getvalue())["id"], parent["id"])
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(body):
            request = urllib.request.Request(base + "/api/project-removal/resume", data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        with self.assertRaises(urllib.error.HTTPError) as error:
            post({"id": parent["id"]})
        error.exception.close()
        self.assertEqual(role.read_bytes(), original)
        result = post({"id": parent["id"], "confirmed": True})
        self.assertEqual(result["state"], "roles_completed")
        self.assertFalse(result["complete"])
        self.assertFalse(role.exists())
        output = io.StringIO()
        args = parser().parse_args(["--home", str(self.manager.home), "project-removal", "resume", parent["id"]])
        with redirect_stdout(output):
            self.assertEqual(run(args), 2)
        self.assertEqual(json.loads(output.getvalue())["state"], "skills_completed")
        self.assertEqual(post({"id": parent["id"], "confirmed": True})["state"], "files_started")
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(run(args), 0)
        completed = json.loads(output.getvalue())
        self.assertTrue(completed["complete"])
        self.assertEqual(post({"id": parent["id"], "confirmed": True}), completed)

    def test_project_removal_dashboard_rechecks_uninstall_before_preparing(self):
        import http.cookiejar
        import threading
        import urllib.error
        import urllib.request
        from rigsmith.project_removal import pending_project_removal
        from webui.server import make_server

        wanted = self.manager.project_files(self.project, "role-test")
        wanted["extra.md"] = b"managed"
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(route, body):
            request = urllib.request.Request(base + "/api/" + route, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            with opener.open(request) as response:
                return json.loads(response.read())

        request = {"project": str(self.project), "operation": "uninstall"}
        plan = post("plan", request)
        self.assertEqual(plan["native"]["conflicts"], [])
        self.assertIsNone(pending_project_removal(self.manager))
        extra = self.project / ".rigsmith" / "extra.md"
        extra.write_bytes(b"local changes")
        with self.assertRaises(urllib.error.HTTPError) as stale:
            post("apply", {"id": plan["id"], "preserve": []})
        stale.exception.close()
        self.assertIsNone(pending_project_removal(self.manager))
        fresh = post("plan", request)
        self.assertTrue(fresh["native"]["removal_revision"])
        self.assertTrue(next(row["review"] for row in fresh["actions"] if row["path"] == extra.name))
        result = post("apply", {"id": fresh["id"], "preserve": [extra.name]})
        self.assertEqual(result["state"], "prepared")
        self.assertEqual(pending_project_removal(self.manager)["review"]["preserve"], [extra.name])
        self.assertEqual(role.read_bytes(), original)
        self.assertEqual(extra.read_bytes(), b"local changes")

    def test_project_removal_launcher_uses_recorded_release_and_detects_missing_parent(self):
        import subprocess
        import sys
        from rigsmith.cli import launcher
        from rigsmith.project_removal import plan_project_removal_operation, prepare_project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        files = distribution_files(self.manager.release(self.release))
        module = "rigsmith/project_removal.py"
        self.assertIn(b"_PROJECT_REMOVAL_PARENT_VERSION = 11\n", files[module])
        files[module] = files[module].replace(b"_PROJECT_REMOVAL_PARENT_VERSION = 11\n",
                                              b"_PROJECT_REMOVAL_PARENT_VERSION = 0\n", 1)
        with patch("rigsmith.core.distribution_files", return_value=files):
            incompatible = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        files = distribution_files(self.manager.release(self.release))
        module = "rigsmith/native_skills.py"
        self.assertIn(b"_PROJECT_REMOVAL_SKILL_GUARD_VERSION = 4\n", files[module])
        files[module] = files[module].replace(b"_PROJECT_REMOVAL_SKILL_GUARD_VERSION = 4\n",
                                              b"_PROJECT_REMOVAL_SKILL_GUARD_VERSION = 0\n", 1)
        with patch("rigsmith.core.distribution_files", return_value=files):
            missing_skill_guard = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        files = distribution_files(self.manager.release(self.release))
        module = "rigsmith/native_lifecycle.py"
        self.assertIn(b"_PROJECT_REMOVAL_FILE_HANDOFF_VERSION = 2\n", files[module])
        files[module] = files[module].replace(b"_PROJECT_REMOVAL_FILE_HANDOFF_VERSION = 2\n",
                                              b"_PROJECT_REMOVAL_FILE_HANDOFF_VERSION = 0\n", 1)
        with patch("rigsmith.core.distribution_files", return_value=files):
            missing_file_guard = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        launcher(self.manager)
        parent = prepare_project_removal(self.manager, plan_project_removal_operation(self.manager, self.project, set()))
        active = self.manager.root / "active.json"
        pointer = active.read_bytes()
        active.write_bytes(json_bytes({"release": "0" * 64}))
        command = [sys.executable, "-B", str(self.manager.root / "bin" / "rigsmith.py"), "project-removal", "status"]
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["id"], parent["id"])
        parent_path = self.manager.root / "native-project-removal.json"
        parent_bytes = parent_path.read_bytes()
        for candidate in (incompatible, missing_skill_guard, missing_file_guard):
            altered = json.loads(parent_bytes)
            altered["review"]["native"]["role_transition"]["release"] = candidate
            parent_path.write_bytes(json_bytes(altered))
            result = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("requires a compatible release", result.stderr)
        parent_path.write_bytes(parent_bytes)
        active.write_bytes(pointer)
        parent_path.unlink()
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Project removal journal is missing", result.stderr)
        self.assertEqual(role.read_bytes(), original)

    def test_project_removal_parent_retains_skill_and_project_stages(self):
        from rigsmith.native_skills import apply_registration, plan_registration
        from rigsmith.project_removal import plan_project_removal_operation, prepare_project_removal, resume_project_removal_roles

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                  strategy="copy", remove_stale=True)
        apply_registration(self.manager, skill)
        skill_path = self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md"
        skill_before = (skill_path.read_bytes(), skill_path.stat().st_ino)
        settings = self.project / ".rigsmith" / "project.json"
        settings_before = settings.read_bytes()
        review = plan_project_removal_operation(self.manager, self.project, set())
        self.assertTrue(review["native"]["registrations"])
        parent = prepare_project_removal(self.manager, review)
        result = resume_project_removal_roles(self.manager, parent["id"])
        self.assertFalse(result["complete"])
        self.assertFalse(role.exists())
        self.assertEqual((skill_path.read_bytes(), skill_path.stat().st_ino), skill_before)
        self.assertEqual(settings.read_bytes(), settings_before)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_skill_intents WHERE scope='project'").fetchone())

    def test_project_removal_prepares_bound_skill_batch_atomically(self):
        from rigsmith import project_removal
        from rigsmith.native_skills import (_remove_prepared_copy, apply_registration, plan_registration,
                                            recover_unchanged_operations)

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                  skills=["harness-ai-plans"], strategy="copy", remove_stale=True)
        apply_registration(self.manager, skill)
        skill_path = self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md"
        original_skill = skill_path.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        with self.assertRaisesRegex(RigsmithError, "parent recovery"):
            apply_registration(self.manager, skill)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        self.assertFalse(role.exists())
        with patch.object(project_removal, "_validated_skill_batches", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal._prepare_project_removal_skills(self.manager, parent["id"])
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone())
        result = project_removal._prepare_project_removal_skills(self.manager, parent["id"])
        self.assertFalse(result["complete"])
        self.assertEqual(skill_path.read_bytes(), original_skill)
        with self.manager.connect() as db:
            self.assertEqual(project_removal._validated_skill_batches(db, project_removal.pending_project_removal(self.manager)),
                             result["batches"])
            self.assertTrue(db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone())
        with self.assertRaisesRegex(RigsmithError, "parent recovery"):
            recover_unchanged_operations(self.manager)
        operation = next(iter(result["batches"].values()))[0]
        with self.assertRaisesRegex(RigsmithError, "parent recovery"):
            _remove_prepared_copy(self.manager, operation)
        self.assertEqual(project_removal._prepare_project_removal_skills(self.manager, parent["id"]), result)
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_skill_batches SET review_revision='changed' WHERE parent_id=?", (parent["id"],))
        with self.manager.connect() as db:
            with self.assertRaisesRegex(RigsmithError, "Invalid project removal skill batch"):
                project_removal._validated_skill_batches(db, project_removal.pending_project_removal(self.manager))
        self.assertEqual(skill_path.read_bytes(), original_skill)

    def test_project_removal_prepares_empty_skill_batch_idempotently(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        self.assertEqual(review["native"]["registrations"], [])
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        result = project_removal._prepare_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(result["batches"], {})
        self.assertEqual(project_removal._prepare_project_removal_skills(self.manager, parent["id"]), result)

    def test_project_removal_skill_batch_rejects_changed_policy_before_commit(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans"], strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        skill_path = self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md"
        original_skill = skill_path.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        original_planner = native_skills.plan_registration

        def change_policy(*args, **kwargs):
            result = original_planner(*args, **kwargs)
            with self.manager.connect() as db:
                db.execute("UPDATE native_skill_policies SET selection=? WHERE intent_id=?", ("[]", result["intent_id"]))
            return result

        with patch.object(native_skills, "plan_registration", side_effect=change_policy):
            with self.assertRaisesRegex(RigsmithError, "ownership changed before preparation"):
                project_removal._prepare_project_removal_skills(self.manager, parent["id"])
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone())
        self.assertEqual(skill_path.read_bytes(), original_skill)

    def test_project_removal_skill_cleanup_resumes_after_file_deletion(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans"], strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        skill_dir = self.project / ".agents" / "skills" / "harness-ai-plans"
        settings = self.project / ".rigsmith" / "project.json"
        settings_before = settings.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        prepared = project_removal._prepare_project_removal_skills(self.manager, parent["id"])
        item_id = next(iter(prepared["batches"].values()))[0]
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_skill_operations SELECT ?, destination_key, action, before_state, after_state, backup, state "
                       "FROM native_skill_operations WHERE id=?", ("f" * 32, item_id))
        with self.assertRaisesRegex(RigsmithError, "Unrelated or missing native skill operations"):
            project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertTrue(skill_dir.exists())
        with self.manager.connect() as db:
            db.execute("DELETE FROM native_skill_operations WHERE id=?", ("f" * 32,))
        with patch.object(native_skills, "_commit_removed_copy", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertFalse(skill_dir.exists())
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "roles_completed")
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone())
        with patch.object(project_removal, "_finish_project_removal_skills", side_effect=RigsmithError("before receipt")):
            with self.assertRaisesRegex(RigsmithError, "before receipt"):
                project_removal.resume_project_removal_skills(self.manager, parent["id"])
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_skill_intents WHERE scope='project'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM native_skill_operations WHERE state='prepared'").fetchone())

        finish = project_removal._finish_project_removal_skills

        def interrupt_after_commit(*args):
            finish(*args)
            raise RigsmithError("after receipt")

        with patch.object(project_removal, "_finish_project_removal_skills", side_effect=interrupt_after_commit):
            with self.assertRaisesRegex(RigsmithError, "after receipt"):
                project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "skills_completed")
        result = project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(result["state"], "skills_completed")
        self.assertFalse(result["complete"])
        self.assertEqual(settings.read_bytes(), settings_before)
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM native_skill_intents WHERE scope='project'").fetchone())
            self.assertTrue(db.execute("SELECT 1 FROM native_project_removal_skill_completions WHERE parent_id=?", (parent["id"],)).fetchone())
        self.assertEqual(project_removal.resume_project_removal_skills(self.manager, parent["id"]), result)

    def test_project_removal_skill_cleanup_preserves_changed_interrupted_files(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans"], strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        skill_dir = self.project / ".agents" / "skills" / "harness-ai-plans"
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        update = native_skills._set_prepared_after

        def interrupt(manager, item_id, previous, after):
            if after.get("phase") == "removing-directories":
                raise RigsmithError("interrupted")
            return update(manager, item_id, previous, after)

        with patch.object(native_skills, "_set_prepared_after", side_effect=interrupt):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal.resume_project_removal_skills(self.manager, parent["id"])
        foreign = skill_dir / "foreign.txt"
        foreign.write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "changed; inspect project removal"):
            project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(foreign.read_text(encoding="utf-8"), "preserve")
        foreign.unlink()
        result = project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(result["state"], "skills_completed")

    def test_project_removal_skill_completion_rejects_changed_receipt(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        result = project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(result["state"], "skills_completed")
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_skill_completions SET operations_hash='changed' WHERE parent_id=?",
                       (parent["id"],))
        with self.assertRaisesRegex(RigsmithError, "completion receipt changed"):
            project_removal.pending_project_removal(self.manager)

    def test_project_removal_holds_completed_skill_names_and_backups(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans", "harness-code-review"],
                                                strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        parent = project_removal.pending_project_removal(self.manager)
        root = self.project / ".agents" / "skills"
        with self.manager.connect() as db:
            encoded = db.execute("SELECT backup FROM native_skill_operations WHERE action='REMOVE' AND state='completed' "
                                 "AND backup IS NOT NULL ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        backup_id = next(iter(json.loads(encoded).values()))
        backup = self.manager.root / "backups" / backup_id / "content"
        backup_before = backup.read_bytes()
        metadata = backup.parent / "backup.json"
        metadata_before = metadata.read_bytes()
        with project_removal._guard_completed_skill_results(self.manager, parent) as verify:
            with self.manager.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                verify(db)
                for name in ("harness-ai-plans", "harness-code-review"):
                    with self.assertRaises(OSError):
                        (root / name).mkdir()
                with self.assertRaises(OSError):
                    backup.write_bytes(b"changed")
                with self.assertRaises(OSError):
                    metadata.write_bytes(b"changed")
                verify(db)
        self.assertEqual(backup.read_bytes(), backup_before)
        (root / "harness-ai-plans").mkdir()
        with self.assertRaises(OSError):
            with project_removal._guard_completed_skill_results(self.manager, parent):
                pass
        (root / "harness-ai-plans").rmdir()
        backup.write_bytes(b"changed")
        with self.assertRaisesRegex(RigsmithError, "backups require review"):
            with project_removal._guard_completed_skill_results(self.manager, parent):
                pass
        backup.write_bytes(backup_before)
        metadata.write_bytes(b"{}")
        with self.assertRaisesRegex(RigsmithError, "backup metadata requires review"):
            with project_removal._guard_completed_skill_results(self.manager, parent):
                pass
        metadata.write_bytes(metadata_before)
        files = project_removal._prepare_project_removal_files(self.manager, parent["id"])
        self.assertEqual(files["state"], "files_prepared")
        (root / "harness-ai-plans").mkdir()
        with self.assertRaises(OSError):
            project_removal._prepare_project_removal_files(self.manager, parent["id"])
        (root / "harness-ai-plans").rmdir()
        atomic_write(backup, backup_before)
        with self.assertRaisesRegex(RigsmithError, "skill object identity changed"):
            project_removal._prepare_project_removal_files(self.manager, parent["id"])
        self.assertEqual(backup.read_bytes(), backup_before)

    def test_project_removal_rejects_backup_replacement_before_skill_completion(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans"],
                                                strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        with patch.object(project_removal, "_finish_project_removal_skills", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal.resume_project_removal_skills(self.manager, parent["id"])
        with self.manager.connect() as db:
            encoded = db.execute("SELECT backup FROM native_skill_operations WHERE action='REMOVE' "
                                 "AND state='completed'").fetchone()[0]
        backup_id = next(iter(json.loads(encoded).values()))
        backup = self.manager.root / "backups" / backup_id / "backup.json"
        before = backup.read_bytes()
        atomic_write(backup, before)
        with self.assertRaisesRegex(RigsmithError, "skill object identity changed"):
            project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "roles_completed")

    def test_project_removal_review_binds_original_file_backup(self):
        from rigsmith import project_removal

        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        config = self.project / ".rigsmith"
        config.mkdir(exist_ok=True)
        router = config / "RIGSMITH.md"
        router.write_bytes(b"preexisting router")
        wanted = self.manager.project_files(self.project, "role-test")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        receipt = next(item for item in review["file_receipts"] if item["path"] == "RIGSMITH.md")
        self.assertEqual(receipt["original"]["id"], backup_id)
        self.assertEqual(receipt["original"]["hash"], digest(b"preexisting router"))
        backup = self.manager.root / "backups" / backup_id / "content"
        backup_before = backup.read_bytes()
        backup.write_bytes(b"changed")
        with self.assertRaisesRegex(RigsmithError, "original backup requires review"):
            project_removal.prepare_project_removal(self.manager, review)
        self.assertEqual(role.read_bytes(), original)
        backup.write_bytes(backup_before)
        parent = project_removal.prepare_project_removal(self.manager, review)
        backup.write_bytes(b"changed again")
        with self.assertRaisesRegex(RigsmithError, "original backup requires review"):
            project_removal.resume_project_removal_roles(self.manager, parent["id"])
        self.assertEqual(role.read_bytes(), original)
        backup.write_bytes(backup_before)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        validate = project_removal._check_project_file_receipts

        def check_held(db, manager, recorded_parent):
            with self.assertRaises(OSError):
                router.write_bytes(b"competing write")
            return validate(db, manager, recorded_parent)

        with patch.object(project_removal, "_check_project_file_receipts", side_effect=check_held):
            files = project_removal._prepare_project_removal_files(self.manager, parent["id"])
        prepared = next(item for item in files["actions"] if item["path"] == "RIGSMITH.md")
        self.assertEqual(prepared["after"], digest(b"preexisting router"))
        self.assertNotEqual(router.read_bytes(), b"preexisting router")
        self.assertEqual(project_removal._prepare_project_removal_files(self.manager, parent["id"]), files)
        unchanged = router.read_bytes()
        atomic_write(router, unchanged)
        with self.assertRaisesRegex(RigsmithError, "identities changed"):
            project_removal._prepare_project_removal_files(self.manager, parent["id"])
        self.assertEqual(router.read_bytes(), unchanged)

    def test_project_removal_file_preparation_rejects_replaced_backup(self):
        from rigsmith import project_removal

        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        config = self.project / ".rigsmith"
        config.mkdir(exist_ok=True)
        (config / "RIGSMITH.md").write_bytes(b"preexisting router")
        wanted = self.manager.project_files(self.project, "role-test")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        files = project_removal._prepare_project_removal_files(self.manager, parent["id"])
        item = next(item for item in files["actions"] if item["path"] == "RIGSMITH.md")
        self.assertIsNotNone(item["original_identity"])
        original_backup = next(item["original"] for item in review["file_receipts"] if item["path"] == "RIGSMITH.md")
        content = Path(original_backup["stored"])
        data = content.read_bytes()
        atomic_write(content, data)
        with self.assertRaisesRegex(RigsmithError, "identities changed"):
            project_removal._prepare_project_removal_files(self.manager, parent["id"])
        self.assertEqual(content.read_bytes(), data)

    def test_project_removal_file_backup_rejects_replaced_original(self):
        from rigsmith import project_removal

        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        config = self.project / ".rigsmith"
        config.mkdir(exist_ok=True)
        (config / "RIGSMITH.md").write_bytes(b"preexisting router")
        wanted = self.manager.project_files(self.project, "role-test")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        original_backup = next(item["original"] for item in review["file_receipts"] if item["path"] == "RIGSMITH.md")
        content = Path(original_backup["stored"])
        data = content.read_bytes()
        atomic_write(content, data)
        with self.assertRaisesRegex(RigsmithError, "original backup identity changed"):
            project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertEqual(content.read_bytes(), data)
        with self.manager.connect() as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_project_removal_file_backups'").fetchone()
            if table:
                self.assertFalse(db.execute("SELECT 1 FROM native_project_removal_file_backups WHERE parent_id=?", (parent["id"],)).fetchone())

    def test_project_removal_file_handoff_is_atomic_and_bound(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        settings = self.project / ".rigsmith" / "project.json"
        before = (router.read_bytes(), settings.read_bytes())
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertFalse(role.exists())
        with patch.object(project_removal, "_verify_file_handoff", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "skills_completed")
        self.assertEqual((router.read_bytes(), settings.read_bytes()), before)
        self.assertEqual(project_removal.resume_project_removal(self.manager, parent["id"])["state"], "files_started")
        result = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        self.assertEqual(result["state"], "files_started")
        self.assertEqual(len(result["operation_ids"]), len(review["actions"]))
        self.assertEqual(project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True), result)
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "files_started")
        self.assertEqual(project_removal.pending_project_removal(self.manager)["id"], parent["id"])
        self.assertEqual((router.read_bytes(), settings.read_bytes()), before)
        link_backup = self.manager._link_project_backup

        def check_new_backup_is_held(db, backup_id, project_id, project, relative):
            content = self.manager.root / "backups" / backup_id / "content"
            with self.assertRaises(OSError):
                content.write_bytes(b"competing write")
            return link_backup(db, backup_id, project_id, project, relative)

        with patch.object(self.manager, "_link_project_backup", side_effect=check_new_backup_is_held):
            backups = project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertEqual(len(backups["backups"]), len(review["actions"]))
        self.assertEqual(project_removal._prepare_project_removal_file_backups(self.manager, parent["id"]), backups)
        self.assertEqual((router.read_bytes(), settings.read_bytes()), before)
        backed_up = self.manager.root / "backups" / backups["backups"][0]["backup_id"] / "content"
        contents = backed_up.read_bytes()
        atomic_write(backed_up, contents)
        with self.assertRaisesRegex(RigsmithError, "backup identity changed"):
            project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertEqual(backed_up.read_bytes(), contents)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=0 WHERE project_id=?", (review["project_id"],))
        with self.assertRaisesRegex(RigsmithError, "hand-off changed"):
            project_removal.pending_project_removal(self.manager)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=1 WHERE project_id=?", (review["project_id"],))
        active = self.manager.root / "active.json"
        pointer = active.read_bytes()
        active.write_bytes(json_bytes({"release": "0" * 64}))
        with self.assertRaisesRegex(RigsmithError, "hand-off changed"):
            project_removal.pending_project_removal(self.manager)
        active.write_bytes(pointer)
        with self.manager.connect() as db:
            role_operation = db.execute("SELECT operation_id FROM native_role_transition_links WHERE transition_id=?", (parent["child_id"],)).fetchone()[0]
            db.execute("UPDATE native_role_operations SET state='prepared' WHERE id=?", (role_operation,))
        with self.assertRaisesRegex(RigsmithError, "role operations remain pending"):
            project_removal.pending_project_removal(self.manager)
        with self.manager.connect() as db:
            db.execute("UPDATE native_role_operations SET state='completed' WHERE id=?", (role_operation,))
        with self.manager.connect() as db:
            db.execute("DELETE FROM native_project_removal_file_operations WHERE id=?", (result["operation_ids"][0],))
        with self.assertRaisesRegex(RigsmithError, "hand-off changed"):
            project_removal.pending_project_removal(self.manager)
        self.assertEqual((router.read_bytes(), settings.read_bytes()), before)

    def test_project_removal_file_backup_retries_before_directory_creation(self):
        from rigsmith import native_paths, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        with patch.object(native_paths, "create_directory_exclusive", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        with self.manager.connect() as db:
            backup_id, state = db.execute("SELECT backup_id, state FROM native_project_removal_file_backups").fetchone()
        self.assertEqual(state, "allocated")
        self.assertFalse((self.manager.root / "backups" / backup_id).exists())
        result = project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertTrue(any(item["backup_id"] == backup_id for item in result["backups"]))
        self.assertEqual(router.read_bytes(), before)

    def test_project_removal_file_backup_preserves_partial_directory(self):
        from rigsmith import native_paths, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        with patch.object(native_paths, "create_file_guarded", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        with self.manager.connect() as db:
            backup_id, state = db.execute("SELECT backup_id, state FROM native_project_removal_file_backups").fetchone()
        self.assertEqual(state, "allocated")
        partial = self.manager.root / "backups" / backup_id
        self.assertTrue(partial.is_dir())
        with self.assertRaisesRegex(RigsmithError, "backup requires inspection"):
            project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertTrue(partial.is_dir())
        self.assertEqual(router.read_bytes(), before)

    def test_project_removal_file_backups_respect_preserve_selection(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        before = {name: (self.project / ".rigsmith" / name).read_bytes() for name in ("RIGSMITH.md", "project.json")}
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set(before))
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        result = project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertEqual(result["backups"], [])
        self.assertEqual({name: (self.project / ".rigsmith" / name).read_bytes() for name in before}, before)

    def test_project_removal_preserved_file_does_not_require_missing_original_backup(self):
        from rigsmith import project_removal

        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        config = self.project / ".rigsmith"
        config.mkdir(exist_ok=True)
        router = config / "RIGSMITH.md"
        router.write_bytes(b"preexisting router")
        wanted = self.manager.project_files(self.project, "role-test")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT backup FROM receipts WHERE scope=? AND path='RIGSMITH.md'", (str(self.project),)).fetchone()[0]
        backup = self.manager.root / "backups" / backup_id / "content"
        self.assertEqual(backup.read_bytes(), b"preexisting router")
        backup.unlink()
        with self.assertRaisesRegex(RigsmithError, "original backup requires review"):
            project_removal.plan_project_removal_operation(self.manager, self.project, set())
        before = router.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, {"RIGSMITH.md"})
        receipt = next(item for item in review["file_receipts"] if item["path"] == "RIGSMITH.md")
        self.assertEqual(receipt["backup_id"], backup_id)
        self.assertIsNone(receipt["original"])
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        result = project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertNotIn("RIGSMITH.md", {item["path"] for item in result["backups"]})
        self.assertEqual(router.read_bytes(), before)
        self.assertFalse(backup.exists())

    def test_project_removal_file_backup_rejects_replaced_source(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        atomic_write(router, before)
        with self.assertRaisesRegex(RigsmithError, "file identity changed before backup"):
            project_removal._prepare_project_removal_file_backups(self.manager, parent["id"])
        self.assertEqual(router.read_bytes(), before)

    def test_project_removal_resumes_on_both_sides_of_retirement(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        config = self.project / ".rigsmith"
        foreign = config / "foreign.txt"
        foreign.write_bytes(b"keep")
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        operation_id = project_removal.prepare_project_removal(self.manager, review)["id"]

        def resume():
            return project_removal.resume_project_removal(self.manager, operation_id)

        for state in ("roles_completed", "skills_completed", "files_started"):
            self.assertEqual(resume()["state"], state)
        from rigsmith import native_paths
        rename_file = native_paths.rename_guarded_file_no_replace
        moves = []

        def interrupt_second_move(directory, held, destination):
            rename_file(directory, held, destination)
            moves.append(destination)
            if len(moves) == 2:
                raise RigsmithError("second move")

        with patch.object(native_paths, "rename_guarded_file_no_replace", side_effect=interrupt_second_move):
            with self.assertRaisesRegex(RigsmithError, "second move"):
                resume()
        with self.manager.connect() as db:
            batch = db.execute("SELECT id, state FROM native_project_removal_file_operations "
                               "WHERE parent_id=? ORDER BY position", (operation_id,)).fetchall()
        self.assertEqual(moves, [f".rigsmith-rm-{row[0]}" for row in batch])
        self.assertEqual([row[1] for row in batch], ["ready", "moving"])
        with patch.object(project_removal, "_commit_project_removal", side_effect=RigsmithError("before commit")):
            with self.assertRaisesRegex(RigsmithError, "before commit"):
                resume()
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(self.project),)).fetchone())
        with patch.object(project_removal, "_retire_removal_journals", side_effect=RigsmithError("after commit")):
            with self.assertRaisesRegex(RigsmithError, "after commit"):
                resume()
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "committed")
        saved_path = config / moves[-1]
        held_path = config / "held-original"
        saved_path.rename(held_path)
        saved_path.write_bytes(held_path.read_bytes())
        with self.assertRaisesRegex(RigsmithError, "identity changed after retirement"):
            resume()
        self.assertEqual(saved_path.read_bytes(), held_path.read_bytes())
        saved_path.unlink()
        held_path.rename(saved_path)
        with self.manager.connect() as db:
            for table, column in (("receipts", "scope"), ("projects", "path"), ("project_identities", "path"),
                                  ("project_discovery_choices", "project_path")):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (str(self.project),)).fetchone())
        result = resume()
        self.assertTrue(result["complete"])
        self.assertEqual(resume(), result)
        self.assertIsNone(project_removal.pending_project_removal(self.manager))
        self.assertFalse((config / "RIGSMITH.md").exists())
        self.assertFalse((config / "project.json").exists())
        self.assertEqual(list(config.glob(".rigsmith-rm-*")), [])
        self.assertEqual(foreign.read_bytes(), b"keep")


    def test_project_removal_seals_file_execution_after_verified_backups(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        with patch.object(project_removal, "_verify_file_execution", side_effect=RigsmithError("interrupted")):
            with self.assertRaisesRegex(RigsmithError, "interrupted"):
                project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        self.assertEqual(project_removal.pending_project_removal(self.manager)["state"], "files_started")
        result = project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        self.assertEqual(result["state"], "files_executing")
        self.assertEqual(project_removal._seal_project_removal_file_execution(self.manager, parent["id"]), result)
        self.assertEqual(router.read_bytes(), before)
        with self.manager.connect() as db:
            db.execute("UPDATE native_project_removal_file_execution SET backups_hash='changed' WHERE parent_id=?", (parent["id"],))
        with self.assertRaisesRegex(RigsmithError, "execution receipt changed"):
            project_removal.pending_project_removal(self.manager)
        self.assertEqual(router.read_bytes(), before)

    def test_project_removal_file_move_recovers_from_interrupted_rename(self):
        from rigsmith import native_paths, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        foreign = self.project / ".rigsmith" / "foreign.txt"
        foreign.write_bytes(b"preserve")
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        handoff = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        index = next(i for i, action in enumerate(handoff["actions"]) if action["path"] == "RIGSMITH.md")
        item_id = handoff["operation_ids"][index]
        rename = native_paths.rename_guarded_file_no_replace

        def interrupted(*args, **kwargs):
            rename(*args, **kwargs)
            raise RigsmithError("interrupted after rename")

        with patch.object(native_paths, "rename_guarded_file_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(RigsmithError, "interrupted after rename"):
                project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        tombstone = router.parent / f".rigsmith-rm-{item_id}"
        self.assertFalse(router.exists())
        self.assertEqual(tombstone.read_bytes(), before)
        self.assertEqual(foreign.read_bytes(), b"preserve")
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_project_removal_file_operations WHERE id=?", (item_id,)).fetchone()[0], "moving")
        result = project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(result["state"], "moved")
        self.assertEqual(project_removal._move_project_removal_file(self.manager, parent["id"], item_id), result)
        self.assertEqual(tombstone.read_bytes(), before)
        self.assertEqual(foreign.read_bytes(), b"preserve")

    def test_project_removal_file_move_preserves_ambiguous_paths(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        settings = self.project / ".rigsmith" / "project.json"
        before, settings_before = router.read_bytes(), settings.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        handoff = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        index = next(i for i, action in enumerate(handoff["actions"]) if action["path"] == "RIGSMITH.md")
        item_id = handoff["operation_ids"][index]
        atomic_write(settings, settings_before)
        with self.assertRaisesRegex(RigsmithError, "Another reviewed project file identity changed"):
            project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(router.read_bytes(), before)

    def test_project_removal_file_move_retries_before_rename_and_rejects_replacement(self):
        from rigsmith import native_paths, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        handoff = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        index = next(i for i, action in enumerate(handoff["actions"]) if action["path"] == "RIGSMITH.md")
        item_id = handoff["operation_ids"][index]
        with patch.object(native_paths, "rename_guarded_file_no_replace", side_effect=RigsmithError("before rename")):
            with self.assertRaisesRegex(RigsmithError, "before rename"):
                project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(router.read_bytes(), before)
        result = project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(result["state"], "moved")
        tombstone = router.parent / f".rigsmith-rm-{item_id}"
        router.write_bytes(b"foreign")
        with self.assertRaisesRegex(RigsmithError, "move is ambiguous"):
            project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(router.read_bytes(), b"foreign")
        router.unlink()
        atomic_write(tombstone, before)
        with self.assertRaisesRegex(RigsmithError, "Moved project file identity changed"):
            project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(tombstone.read_bytes(), before)

    def test_project_removal_file_moves_require_other_moves_to_be_verified(self):
        from rigsmith import native_paths, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        config = self.project / ".rigsmith"
        router, settings = config / "RIGSMITH.md", config / "project.json"
        router_before, settings_before = router.read_bytes(), settings.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        handoff = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        ids = {action["path"]: item_id for action, item_id in zip(handoff["actions"], handoff["operation_ids"])}
        rename = native_paths.rename_guarded_file_no_replace

        def interrupted(*args, **kwargs):
            rename(*args, **kwargs)
            raise RigsmithError("interrupted after rename")

        with patch.object(native_paths, "rename_guarded_file_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(RigsmithError, "interrupted after rename"):
                project_removal._move_project_removal_file(self.manager, parent["id"], ids["RIGSMITH.md"])
        with self.assertRaisesRegex(RigsmithError, "other interrupted project file operation"):
            project_removal._move_project_removal_file(self.manager, parent["id"], ids["project.json"])
        self.assertEqual(settings.read_bytes(), settings_before)
        project_removal._move_project_removal_file(self.manager, parent["id"], ids["RIGSMITH.md"])
        result = project_removal._move_project_removal_file(self.manager, parent["id"], ids["project.json"])
        self.assertEqual(result["state"], "moved")
        self.assertEqual((config / f".rigsmith-rm-{ids['RIGSMITH.md']}").read_bytes(), router_before)
        self.assertEqual((config / f".rigsmith-rm-{ids['project.json']}").read_bytes(), settings_before)

    def test_project_removal_restores_original_after_interrupted_publication(self):
        from rigsmith import native_paths, project_removal

        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        config = self.project / ".rigsmith"
        config.mkdir(exist_ok=True)
        router = config / "RIGSMITH.md"
        router.write_bytes(b"preexisting router")
        wanted = self.manager.project_files(self.project, "role-test")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        generated = router.read_bytes()
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        handoff = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        ids = {action["path"]: item_id for action, item_id in zip(handoff["actions"], handoff["operation_ids"])}
        item_id = ids["RIGSMITH.md"]
        project_removal._move_project_removal_file(self.manager, parent["id"], item_id)
        rename = native_paths.rename_guarded_file_no_replace

        def interrupted(*args, **kwargs):
            rename(*args, **kwargs)
            raise RigsmithError("interrupted after publication")

        with patch.object(native_paths, "rename_guarded_file_no_replace", side_effect=interrupted):
            with self.assertRaisesRegex(RigsmithError, "interrupted after publication"):
                project_removal._restore_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(router.read_bytes(), b"preexisting router")
        tombstone = config / f".rigsmith-rm-{item_id}"
        self.assertEqual(tombstone.read_bytes(), generated)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM native_project_removal_file_operations WHERE id=?", (item_id,)).fetchone()[0], "publishing")
        result = project_removal._restore_project_removal_file(self.manager, parent["id"], item_id)
        self.assertEqual(result["state"], "ready")
        self.assertEqual(project_removal._restore_project_removal_file(self.manager, parent["id"], item_id), result)
        self.assertEqual(router.read_bytes(), b"preexisting router")
        self.assertEqual(tombstone.read_bytes(), generated)

    def test_project_removal_records_preserved_and_missing_original_files(self):
        from rigsmith import project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        config = self.project / ".rigsmith"
        router, settings = config / "RIGSMITH.md", config / "project.json"
        router_before, settings_before = router.read_bytes(), settings.read_bytes()
        review = project_removal.plan_project_removal_operation(self.manager, self.project, {"RIGSMITH.md"})
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        project_removal.resume_project_removal_skills(self.manager, parent["id"])
        handoff = project_removal._prepare_project_removal_files(self.manager, parent["id"], _begin=True)
        project_removal._seal_project_removal_file_execution(self.manager, parent["id"])
        ids = {action["path"]: item_id for action, item_id in zip(handoff["actions"], handoff["operation_ids"])}
        self.assertEqual(project_removal._restore_project_removal_file(self.manager, parent["id"], ids["RIGSMITH.md"])["state"], "ready")
        self.assertEqual(router.read_bytes(), router_before)
        project_removal._move_project_removal_file(self.manager, parent["id"], ids["project.json"])
        self.assertEqual(project_removal._restore_project_removal_file(self.manager, parent["id"], ids["project.json"])["state"], "ready")
        self.assertFalse(settings.exists())
        self.assertEqual((config / f".rigsmith-rm-{ids['project.json']}").read_bytes(), settings_before)
        self.assertEqual(router.read_bytes(), router_before)

    def test_project_removal_skill_cleanup_preserves_shared_consumer(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans"], strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        skill_file = self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md"
        before = skill_file.read_bytes()
        other = "e" * 32
        with self.manager.connect() as db:
            key = db.execute("SELECT destination_key FROM native_skill_destinations WHERE leaf='harness-ai-plans'").fetchone()[0]
            db.execute("INSERT INTO native_skill_intents VALUES (?, 'codex', 'user', NULL, NULL, ?, 'copy')",
                       (other, json.dumps(["harness-ai-plans"])))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", (other, key))
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        self.assertEqual(review["native"]["registrations"][0]["preview"]["actions"][0]["status"], "DETACH")
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        result = project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(result["state"], "skills_completed")
        self.assertEqual(skill_file.read_bytes(), before)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT intent_id FROM native_skill_consumers WHERE destination_key=?", (key,)).fetchall(), [(other,)])
            self.assertTrue(db.execute("SELECT 1 FROM native_skill_intents WHERE id=?", (other,)).fetchone())
        atomic_write(skill_file, before)
        with self.assertRaisesRegex(RigsmithError, "skill object identity changed"):
            project_removal._prepare_project_removal_files(self.manager, parent["id"])
        self.assertEqual(skill_file.read_bytes(), before)

    def test_project_removal_detects_shared_replacement_before_skill_receipt(self):
        from rigsmith import native_skills, project_removal

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        skill = native_skills.plan_registration(self.manager, client="codex", scope="project", project=self.project,
                                                skills=["harness-ai-plans"], strategy="copy", remove_stale=True)
        native_skills.apply_registration(self.manager, skill)
        skill_file = self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md"
        before = skill_file.read_bytes()
        other = "e" * 32
        with self.manager.connect() as db:
            key = db.execute("SELECT destination_key FROM native_skill_destinations WHERE leaf='harness-ai-plans'").fetchone()[0]
            db.execute("INSERT INTO native_skill_intents VALUES (?, 'codex', 'user', NULL, NULL, ?, 'copy')",
                       (other, json.dumps(["harness-ai-plans"])))
            db.execute("INSERT INTO native_skill_consumers VALUES (?, ?)", (other, key))
        review = project_removal.plan_project_removal_operation(self.manager, self.project, set())
        parent = project_removal.prepare_project_removal(self.manager, review)
        project_removal.resume_project_removal_roles(self.manager, parent["id"])
        with patch.object(project_removal, "_finish_project_removal_skills", side_effect=RigsmithError("before receipt")):
            with self.assertRaisesRegex(RigsmithError, "before receipt"):
                project_removal.resume_project_removal_skills(self.manager, parent["id"])
        atomic_write(skill_file, before)
        with self.assertRaisesRegex(RigsmithError, "identity changed after detach"):
            project_removal.resume_project_removal_skills(self.manager, parent["id"])
        self.assertEqual(skill_file.read_bytes(), before)
        with self.manager.connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM native_skill_consumers WHERE intent_id=? AND destination_key=?", (other, key)).fetchone())

    def test_forgetting_missing_role_project_preserves_role_ownership(self):
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        moved = self.root / "moved"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "review native roles before forgetting"):
            self.manager.forget_missing_project(self.project)
        self.assertEqual((moved / role.relative_to(self.project)).read_bytes(), original)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT project_path FROM native_role_receipts").fetchone()[0], str(self.project))

    def test_skill_conflicts_block_role_reconciliation_even_when_incomplete_accepted(self):
        from rigsmith.native_lifecycle import apply_release_transition
        from rigsmith.native_skills import apply_registration, plan_registration

        self.enable_project_roles()
        initial = self.manager.plan_release_activation(self.release)
        self.manager.activate_release(self.release, native_preview=initial)
        skill = plan_registration(self.manager, client="codex", scope="user", skills=["harness-ai-plans"],
                                  strategy="copy", remove_stale=True)
        apply_registration(self.manager, skill)
        skill_path = self.manager.home / ".codex" / "skills" / "harness-ai-plans" / "SKILL.md"
        skill_path.write_bytes(skill_path.read_bytes() + b"\nlocal change\n")
        candidate = self.candidate_release()
        preview = self.manager.plan_release_activation(candidate)
        self.assertTrue(any(entry["conflicts"] for entry in preview["entries"]))
        role = preview["role_entries"][0]["preview"]["actions"][0]
        role_path = self.project / role["path"]
        original = role_path.read_bytes()
        with self.assertRaisesRegex(RigsmithError, "skill conflicts block role reconciliation"):
            apply_release_transition(self.manager, preview, accept_incomplete=True)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertEqual(role_path.read_bytes(), original)
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_release_coordinator_blocks_pointer_on_role_drift(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.native_lifecycle import _finish_transition, plan_release_transition

        self.enable_project_roles()
        candidate = self.candidate_release()
        preview = plan_release_transition(self.manager, candidate)
        role_plan = preview["role_entries"][0]["preview"]
        target = self.project / role_plan["actions"][0]["path"]
        guard = native_role_lifecycle.guard_completed_transition_roles

        def change_before_guard(*args, **kwargs):
            target.write_bytes(b"# changed after publication\n")
            return guard(*args, **kwargs)

        with patch.object(native_role_lifecycle, "guard_completed_transition_roles", side_effect=change_before_guard):
            with self.assertRaises(RigsmithError):
                _finish_transition(self.manager, self.synthetic_release_journal(preview))
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertEqual(target.read_bytes(), b"# changed after publication\n")
        self.assertTrue((self.manager.root / "native-release-operation.json").exists())

    def test_role_release_preview_reports_orphan_ownership_and_preserves_it(self):
        from rigsmith.native_lifecycle import has_native_registrations, plan_release_transition, registration_status

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.assertTrue(has_native_registrations(self.manager))
        preview = plan_release_transition(self.manager, self.release)
        self.assertIn("no enabled project choice", preview["role_entries"][0]["conflicts"][0])
        self.assertEqual(registration_status(self.manager)["state"], "out_of_sync")
        self.assertEqual(role.read_bytes(), original)

    def test_role_choice_appearing_during_empty_release_apply_blocks_pointer(self):
        from rigsmith.native_lifecycle import apply_release_transition, plan_release_transition

        candidate = self.candidate_release()
        preview = plan_release_transition(self.manager, candidate)
        self.assertEqual(preview["role_entries"], [])
        original_backup = self.manager.backup

        def add_role_choice(path):
            self.enable_project_roles()
            return original_backup(path)

        active = (self.manager.root / "active.json").read_bytes()
        with patch.object(self.manager, "backup", side_effect=add_role_choice):
            with self.assertRaisesRegex(RigsmithError, "role selection changed"):
                apply_release_transition(self.manager, preview)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_choice_after_activation_inventory_blocks_unreviewed_switch(self):
        from rigsmith import native_lifecycle

        candidate = self.candidate_release()
        active = (self.manager.root / "active.json").read_bytes()
        inventory = native_lifecycle.has_native_registrations

        def add_choice(manager):
            result = inventory(manager)
            self.enable_project_roles()
            return result

        with patch.object(native_lifecycle, "has_native_registrations", side_effect=add_choice):
            with self.assertRaisesRegex(RigsmithError, "Review the native role release preview"):
                self.manager.activate_release(candidate)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)

    def test_role_release_requires_explicit_review_before_manager_apply(self):
        self.enable_project_roles()
        candidate = self.candidate_release()
        reviewed = self.manager.plan_release_activation(candidate)
        with self.assertRaisesRegex(RigsmithError, "Review the native role release preview"):
            self.manager.activate_release(candidate)
        self.manager.activate_release(candidate, native_preview=reviewed)
        self.assertEqual(self.manager.active()["release"], candidate)

    def test_active_pointer_restore_rechecks_late_role_choice(self):
        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        before = (self.manager.root / "active.json").read_bytes()
        backup = self.manager.backup

        def add_role_choice(path):
            self.enable_project_roles()
            return backup(path)

        with patch.object(self.manager, "backup", side_effect=add_role_choice):
            with self.assertRaisesRegex(RigsmithError, "role selection changed"):
                self.manager.restore_backup(backup_id)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), before)

    def test_active_pointer_restore_requires_role_review(self):
        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        self.enable_project_roles()
        with self.assertRaisesRegex(RigsmithError, "Review native role release reconciliation"):
            self.manager.restore_backup(backup_id)
        self.assertEqual(self.manager.active()["release"], candidate)

    def test_active_pointer_restore_preview_is_bound_to_role_selection(self):
        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        self.enable_project_roles()
        active = (self.manager.root / "active.json").read_bytes()
        database = self.manager.root / "state.db"
        before_database = database.read_bytes()
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        self.assertEqual(database.read_bytes(), before_database)
        self.assertEqual(reviewed["backup_id"], backup_id)
        self.assertEqual(reviewed["transition"]["release"], self.release)
        self.assertEqual(len(reviewed["transition"]["role_entries"]), 1)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=0")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET agents_enabled=1")
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_active_pointer_restore_preview_rejects_changed_backup(self):
        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        with self.manager.connect() as db:
            stored = Path(db.execute("SELECT stored FROM backups WHERE id=?", (backup_id,)).fetchone()[0])
        stored.write_bytes(b"changed")
        with self.assertRaisesRegex(RigsmithError, "integrity"):
            self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(self.manager.active()["release"], candidate)

    def test_active_pointer_restore_rejects_replaced_identical_backup(self):
        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        stored = Path(reviewed["backup_stored"])
        original = stored.read_bytes()
        stored.rename(stored.with_name("prior-content"))
        stored.write_bytes(original)
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(self.manager.active()["release"], candidate)

    def test_active_pointer_restore_rejects_changed_backup_metadata(self):
        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        metadata = Path(reviewed["backup_stored"]).parent / "backup.json"
        changed = json.loads(metadata.read_bytes())
        changed["created"] = "changed"
        metadata.write_bytes(json_bytes(changed))
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(self.manager.active()["release"], candidate)

    def test_active_pointer_restore_cli_and_dashboard_share_review(self):
        import http.cookiejar
        import io
        import threading
        import urllib.request
        from contextlib import redirect_stdout
        from rigsmith.cli import parser, run
        from webui.server import make_server

        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        self.enable_project_roles()
        output = io.StringIO()
        args = parser().parse_args(["--home", str(self.manager.home), "restore", backup_id, "--preview-native"])
        with redirect_stdout(output):
            self.assertEqual(run(args), 0)
        cli_preview = json.loads(output.getvalue())
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        preview = post("/api/native/release/plan", {"action": "restore", "backup_id": backup_id})
        self.assertEqual(preview["revision"], cli_preview["revision"])
        self.assertEqual(preview["preview"], cli_preview["transition"])
        result = post("/api/native/release/apply", {"id": preview["id"], "confirmed": True})
        self.assertTrue(result["restored"])
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_active_pointer_restore_reviewed_cli_apply_without_roles(self):
        import io
        from contextlib import redirect_stdout
        from rigsmith.cli import parser, run

        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        review = self.manager.plan_active_pointer_restore(backup_id)
        args = parser().parse_args(["--home", str(self.manager.home), "restore", backup_id,
                                    "--native-revision", review["revision"]])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run(args), 0)
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_active_pointer_restore_rechecks_backup_row_under_pointer_lock(self):
        from rigsmith import native_lifecycle

        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        before = (self.manager.root / "active.json").read_bytes()
        original_guard = native_lifecycle._guard_restore_backup

        def change_row(*args, **kwargs):
            with self.manager.connect() as db:
                db.execute("UPDATE backups SET original=? WHERE id=?", (str(self.project), backup_id))
            return original_guard(*args, **kwargs)

        with patch.object(native_lifecycle, "_guard_restore_backup", side_effect=change_row):
            with self.assertRaisesRegex(RigsmithError, "backup record changed"):
                self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), before)

    def test_active_pointer_restore_holds_backup_files_during_pointer_write(self):
        import sqlite3
        from contextlib import closing
        from rigsmith import native_lifecycle

        backup_id = self.manager.backup(self.manager.root / "active.json")
        candidate = self.candidate_release()
        self.manager.activate_release(candidate)
        reviewed = self.manager.plan_active_pointer_restore(backup_id)
        stored = Path(reviewed["backup_stored"])
        metadata = stored.parent / "backup.json"
        original_write = native_lifecycle.atomic_write
        checked = []

        def attempt_replacement(path, data):
            if path == self.manager.root / "active.json":
                for target in (stored, metadata):
                    with self.assertRaises(PermissionError):
                        target.write_bytes(b"changed")
                with closing(sqlite3.connect(self.manager.root / "state.db", timeout=0.05)) as competing:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        competing.execute("UPDATE backups SET hash=? WHERE id=?", ("0" * 64, backup_id))
                checked.append(True)
            return original_write(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=attempt_replacement):
            self.manager.restore_backup(backup_id, reviewed_restore=reviewed)
        self.assertEqual(checked, [True])
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_active_pointer_restore_reviewed_dashboard_apply_without_roles(self):
        import http.cookiejar
        import threading
        import urllib.request
        from webui.server import make_server

        backup_id = self.manager.backup(self.manager.root / "active.json")
        self.manager.activate_release(self.candidate_release())
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, body):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        review = post("/api/native/release/plan", {"action": "restore", "backup_id": backup_id})
        result = post("/api/native/release/apply", {"id": review["id"], "confirmed": True})
        self.assertTrue(result["restored"])
        self.assertEqual(self.manager.active()["release"], self.release)

    def test_skill_registration_appearing_after_inventory_still_requires_review(self):
        from rigsmith import native_lifecycle
        from rigsmith.native_skills import apply_registration, plan_registration

        candidate = self.candidate_release()
        active = (self.manager.root / "active.json").read_bytes()
        inventory = native_lifecycle.has_native_registrations

        def add_registration(manager):
            result = inventory(manager)
            plan = plan_registration(manager, client="codex", scope="user", skills=["versioning-semantic"],
                                     strategy="copy")
            apply_registration(manager, plan)
            return result

        with patch.object(native_lifecycle, "has_native_registrations", side_effect=add_registration):
            with self.assertRaisesRegex(RigsmithError, "Review the native release preview"):
                self.manager.activate_release(candidate, accept_incomplete=True)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_empty_role_release_transition_still_switches_with_existing_database(self):
        from rigsmith.native_lifecycle import plan_release_transition

        candidate = self.candidate_release()
        preview = plan_release_transition(self.manager, candidate)
        self.assertEqual(preview["role_entries"], [])
        self.manager.activate_release(candidate, native_preview=preview)
        self.assertEqual(self.manager.active()["release"], candidate)

    def test_role_release_preview_reports_offline_project_without_dropping_choice(self):
        from rigsmith.native_lifecycle import plan_release_transition

        project_id = self.enable_project_roles()
        moved = self.root / "offline-project"
        self.project.rename(moved)
        preview = plan_release_transition(self.manager, self.release)
        entry = preview["role_entries"][0]
        self.assertEqual(entry["project_id"], project_id)
        self.assertTrue(entry["conflicts"])
        self.assertNotIn("preview", entry)
        self.assertTrue((moved / ".rigsmith" / "project.json").is_file())

    def test_role_release_preview_reports_drift_in_status(self):
        from rigsmith.native_lifecycle import registration_status

        payloads = self.manager.project_role_payloads(self.project)["files"]
        owned = [self.own_role(Path(path).stem, data) for path, data in payloads.items()]
        self.enable_project_roles()
        status = registration_status(self.manager)
        self.assertEqual(status["state"], "synchronized")
        self.assertEqual(status["role_registrations"][0]["state"], "synchronized")
        owned[0].write_bytes(owned[0].read_bytes() + b"\n# edited\n")
        status = registration_status(self.manager)
        self.assertEqual(status["state"], "out_of_sync")
        self.assertEqual(status["role_registrations"][0]["state"], "conflict")

    def test_role_profile_preview_includes_role_only_project_before_settings_change(self):
        from rigsmith.native_lifecycle import plan_profile_refresh

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        settings_file = self.project / ".rigsmith" / "project.json"
        before = settings_file.read_bytes()
        projected = dict(self.profile, agents=[])
        preview = plan_profile_refresh(self.manager, profile=projected, allow_conflicts=True)
        self.assertEqual(preview["entries"], [])
        self.assertEqual(next(item for item in preview["role_entries"][0]["preview"]["actions"]
                              if item["name"] == role.stem)["action"], "REMOVE")
        with self.assertRaisesRegex(RigsmithError, "Review the current native role"):
            self.manager.save_profile(projected)
        self.assertEqual(settings_file.read_bytes(), before)
        self.assertEqual(role.read_bytes(), original)
        self.manager.save_profile(projected, native_revision=preview["revision"])
        self.assertFalse(role.exists())
        self.assertEqual(settings_file.read_bytes(), before)
        self.assertEqual(plan_profile_refresh(self.manager, profile=projected)["role_entries"][0]["preview"]["actions"], [])

    def test_role_only_project_pin_is_reviewed_before_project_files_change(self):
        from rigsmith.native_lifecycle import plan_project_native_changes

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        settings_file = self.project / ".rigsmith" / "project.json"
        before = settings_file.read_bytes()
        wanted = self.manager.project_files(self.project, "role-test", "pinned", self.release)
        preview = self.manager.plan_project(self.project, wanted)
        native = plan_project_native_changes(self.manager, self.project, wanted)
        self.assertEqual(native["conflicts"], [])
        with self.assertRaisesRegex(RigsmithError, "Review the current native role"):
            self.manager.apply_project(self.project, wanted, preview, set())
        self.assertEqual(settings_file.read_bytes(), before)
        self.assertEqual(role.read_bytes(), original)
        result = self.manager.apply_project(self.project, wanted, preview, set(), native_revision=native["transition"]["revision"])
        self.assertTrue(result["complete"])
        self.assertEqual(settings_file.read_bytes(), wanted["project.json"])
        self.assertEqual(role.read_bytes(), original)
        self.manager.save_profile(dict(self.profile, agents=[]))
        self.assertEqual(role.read_bytes(), original)
        following = self.manager.project_files(self.project, self.profile["id"])
        follow_review = plan_project_native_changes(self.manager, self.project, following)["transition"]
        self.manager.apply_project(self.project, following, self.manager.plan_project(self.project, following), set(),
                                   native_revision=follow_review["revision"])
        self.assertFalse(role.exists())

    def test_role_profile_projection_recovers_interrupted_deselection(self):
        from rigsmith import native_role_lifecycle
        from rigsmith.native_lifecycle import plan_profile_refresh, recover_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        foreign = role.parent / "unmanaged.toml"
        foreign.write_bytes(b'name = "unmanaged"\n')
        projected = dict(self.profile, agents=[])
        review = plan_profile_refresh(self.manager, profile=projected)
        remove = native_role_lifecycle._commit_removed_role

        def interrupted(*args, **kwargs):
            remove(*args, **kwargs)
            raise OSError("after role receipt")

        with patch.object(native_role_lifecycle, "_commit_removed_role", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "after role receipt"):
                self.manager.save_profile(projected, native_revision=review["revision"])
        self.assertTrue((self.manager.root / "native-release-operation.json").exists())
        recover_release_transition(self.manager)
        self.assertEqual(self.manager.profiles()["role-test"]["agents"], [])
        self.assertFalse(role.exists())
        self.assertEqual(foreign.read_bytes(), b'name = "unmanaged"\n')
        self.assertFalse((self.manager.root / "native-release-operation.json").exists())

    def test_role_profile_projection_rejects_new_choice_and_orphaned_receipt(self):
        from rigsmith.native_lifecycle import plan_profile_refresh

        projected = dict(self.profile, agents=[])
        self.assertIsNone(plan_profile_refresh(self.manager, profile=projected))
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        with self.assertRaisesRegex(RigsmithError, "no verified project choice"):
            self.manager.save_profile(projected)
        self.enable_project_roles()
        review = plan_profile_refresh(self.manager, profile=projected)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET review_revision=?", ("b" * 64,))
        with self.assertRaisesRegex(RigsmithError, "Review the current native role"):
            self.manager.save_profile(projected, native_revision=review["revision"])
        self.assertEqual(role.read_bytes(), original)
        self.assertEqual(self.manager.profiles()["role-test"], self.profile)


    def test_role_release_preview_deactivation_retains_pointer_and_role(self):
        from rigsmith.native_lifecycle import plan_release_transition

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        active = (self.manager.root / "active.json").read_bytes()
        preview = plan_release_transition(self.manager, self.release, deactivate=True)
        self.assertEqual(next(item for item in preview["role_entries"][0]["preview"]["actions"]
                              if item["name"] == role.stem)["action"], "REMOVE")
        with self.assertRaisesRegex(RigsmithError, "Review the native role release preview"):
            self.manager.deactivate()
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.manager.deactivate(native_preview=preview)
        self.assertFalse((self.manager.root / "active.json").exists())
        self.assertFalse(role.exists())

    def test_role_choice_appearing_before_empty_deactivation_preserves_router(self):
        from rigsmith.native_lifecycle import plan_release_transition

        router = self.manager.router_path("codex")
        self.manager.install_router("codex")
        original_router = router.read_bytes()
        active = (self.manager.root / "active.json").read_bytes()
        preview = plan_release_transition(self.manager, self.release, deactivate=True)
        prepare_routers = self.manager._prepare_deactivate_routers

        def add_choice():
            reviewed = prepare_routers()
            self.enable_project_roles()
            return reviewed

        with patch.object(self.manager, "_prepare_deactivate_routers", side_effect=add_choice):
            with self.assertRaisesRegex(RigsmithError, "role selection changed"):
                self.manager.deactivate(native_preview=preview)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertEqual(router.read_bytes(), original_router)

    def test_role_choice_cannot_be_inserted_during_guarded_router_removal(self):
        import sqlite3
        from contextlib import closing

        router = self.manager.router_path("codex")
        self.manager.install_router("codex")
        project_id = self.enable_project_roles()
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_discovery_choices WHERE project_id=?", (project_id,))
        original = self.manager._deactivate_routers
        rejected = []

        def concurrent_insert(*args, **kwargs):
            with closing(sqlite3.connect(self.manager.root / "state.db", timeout=0)) as other:
                with self.assertRaises(sqlite3.OperationalError):
                    other.execute("INSERT INTO project_discovery_choices VALUES (?, ?, ?, 1, 0, 0, ?)",
                                  (project_id, str(self.project), json.dumps(["codex"]), "a" * 64))
                rejected.append(True)
            return original(*args, **kwargs)

        with patch.object(self.manager, "_deactivate_routers", side_effect=concurrent_insert):
            result = self.manager.deactivate()
        self.assertEqual(rejected, [True])
        self.assertEqual(result["state"], "completed")
        self.assertFalse(router.exists())
        self.assertFalse((self.manager.root / "active.json").exists())
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM project_discovery_choices WHERE project_id=?", (project_id,)).fetchone())

    def test_interrupted_router_cleanup_preserves_backup_and_requires_inspection(self):
        from rigsmith.native_lifecycle import pending_transition, registration_status

        router = self.manager.router_path("codex")
        router.parent.mkdir(parents=True, exist_ok=True)
        router.write_bytes(b"Personal instructions\n")
        self.manager.install_router("codex")
        active = (self.manager.root / "active.json").read_bytes()
        original = self.manager._deactivate_routers

        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("interrupted router cleanup")

        with patch.object(self.manager, "_deactivate_routers", side_effect=interrupted):
            with self.assertRaisesRegex(OSError, "interrupted router cleanup"):
                self.manager.deactivate()
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")
        journal = pending_transition(self.manager)
        self.assertEqual(journal["router_cleanup"]["state"], "started")
        self.assertTrue(journal["router_cleanup"]["items"][0]["backup"])
        status = registration_status(self.manager)
        self.assertEqual(status["router_cleanup"], journal["router_cleanup"])
        self.assertEqual(status["router_cleanup"]["items"][0]["path"], str(router))
        journal_path = self.manager.root / "native-release-operation.json"
        saved = journal_path.read_bytes()
        journal["router_cleanup"]["items"][0]["backup"] = None
        journal_path.write_text(json.dumps(journal), encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "Invalid router deactivation recovery record"):
            pending_transition(self.manager)
        journal_path.write_bytes(saved)
        changed = json.loads(saved)
        changed["router_cleanup"]["state"] = "completed"
        journal_path.write_text(json.dumps(changed), encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "no matching transaction receipt"):
            pending_transition(self.manager)
        journal_path.write_bytes(saved)
        with self.assertRaisesRegex(RigsmithError, "inspect the recorded router paths"):
            self.manager.deactivate()
        self.assertIsNotNone(pending_transition(self.manager))
        self.assertEqual(router.read_bytes(), b"Personal instructions\n")

    def test_deactivation_rejects_original_router_backup_outside_owned_store(self):
        from rigsmith.native_lifecycle import pending_transition

        router = self.manager.router_path("codex")
        router.parent.mkdir(parents=True, exist_ok=True)
        router.write_bytes(b"Personal instructions\n")
        self.manager.install_router("codex")
        before = router.read_bytes()
        foreign = self.root / "foreign-backup"
        foreign.write_bytes(b"Personal instructions\n")
        with self.manager.connect() as db:
            backup_id = db.execute("SELECT original_backup FROM integrations WHERE target='codex'").fetchone()[0]
            db.execute("UPDATE backups SET stored=? WHERE id=?", (str(foreign), backup_id))
        with self.assertRaisesRegex(RigsmithError, "Original global instructions backup failed verification"):
            self.manager.deactivate()
        self.assertEqual(router.read_bytes(), before)
        self.assertEqual(foreign.read_bytes(), b"Personal instructions\n")
        self.assertTrue((self.manager.root / "active.json").is_file())
        self.assertIsNotNone(pending_transition(self.manager))

    def test_deactivation_rejects_shared_router_destination_before_mutation(self):
        from rigsmith.native_lifecycle import pending_transition

        router = self.manager.router_path("codex")
        self.manager.install_router("codex")
        before = router.read_bytes()
        active = (self.manager.root / "active.json").read_bytes()
        with self.manager.connect() as db:
            record = db.execute("SELECT original_backup, installed_hash, path FROM integrations WHERE target='codex'").fetchone()
            db.execute("INSERT INTO integrations (target, original_backup, installed_hash, path) VALUES ('claude', ?, ?, ?)", record)
        with self.assertRaisesRegex(RigsmithError, "integrations share a router"):
            self.manager.deactivate()
        self.assertEqual(router.read_bytes(), before)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertIsNotNone(pending_transition(self.manager))

    def test_role_release_dashboard_preview_exposes_conflicts(self):
        import http.cookiejar
        import threading
        import urllib.request
        from webui.server import make_server

        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        self.enable_project_roles()
        role.write_bytes(original + b"\n# changed\n")
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        request = urllib.request.Request(base + "/api/native/release/plan",
                                         data=json.dumps({"action": "rollback", "release": self.release}).encode(),
                                         headers={"Content-Type": "application/json", "Origin": base})
        result = json.loads(opener.open(request).read())
        self.assertEqual(result["preview"]["role_entries"][0]["project"], str(self.project))
        self.assertTrue(any("missing, replaced or modified" in item for item in result["conflicts"]))
        self.assertEqual(role.read_bytes(), original + b"\n# changed\n")

    def prepare_removal(self):
        from rigsmith.core import read_verified_release_file

        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        manifest = self.manager.verify_release(self.release)
        selected = [slug for slug in self.profile["agents"]
                    if json.loads(read_verified_release_file(self.manager.release(self.release), manifest,
                                                             f"agents/{slug}/agent.json"))["id"] != Path(path).stem]
        self.manager.save_profile(dict(self.profile, agents=selected))
        role = self.own_role(Path(path).stem, data)
        plan = plan_registered_roles(self.manager, self.project)
        self.assertEqual(next(item for item in plan["actions"] if item["name"] == role.stem)["action"], "REMOVE")
        operations = prepare_role_operations(self.manager, plan)
        with self.manager.connect() as db:
            operation_id = db.execute("SELECT id FROM native_role_operations WHERE role_id=? AND action='REMOVE'",
                                      (role.stem,)).fetchone()[0]
        self.assertIn(operation_id, operations)
        return role, data, operation_id

    def prepare_update(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, desired = next(iter(payloads.items()))
        name = Path(path).stem
        old = f'name = "{name}"\n'.encode()
        role = self.own_role(name, old)
        plan = plan_registered_roles(self.manager, self.project)
        self.assertEqual(next(item for item in plan["actions"] if item["name"] == name)["action"], "UPDATE")
        prepare_role_operations(self.manager, plan)
        with self.manager.connect() as db:
            operation_id = db.execute("SELECT id FROM native_role_operations WHERE role_id=? AND action='UPDATE'",
                                      (name,)).fetchone()[0]
        staged = stage_prepared_role_update(self.manager, operation_id)
        return role, old, desired, operation_id, Path(staged["stage"])

    def test_planning_is_read_only_and_never_adopts_matching_foreign_files(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        role = self.project / path
        role.parent.mkdir(parents=True)
        role.write_bytes(data)
        database = self.manager.root / "state.db"
        before = database.read_bytes()
        preview = plan_registered_roles(self.manager, self.project)
        actions = {item["name"]: item for item in preview["actions"]}
        self.assertEqual(actions[role.stem]["action"], "CONFLICT")
        self.assertTrue(any(item["action"] == "CREATE" for item in actions.values()))
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(preview, plan_registered_roles(self.manager, self.project))
        self.assertEqual(role.read_bytes(), data)

    def test_candidate_role_plan_uses_verified_release_and_cannot_authorize_writes(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, original = next(iter(payloads.items()))
        role = self.own_role(Path(path).stem, original)
        files = distribution_files(self.manager.release(self.release))
        files["agents/solution-architect/instructions.md"] += b"\nCandidate instructions.\n"
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        database = self.manager.root / "state.db"
        before = database.read_bytes()
        active = (self.manager.root / "active.json").read_bytes()
        plan = plan_candidate_roles(self.manager, self.project, candidate)
        self.assertEqual(plan["release"], candidate)
        self.assertEqual(plan["projection"]["candidate_release"], candidate)
        self.assertEqual(next(item for item in plan["actions"] if item["name"] == role.stem)["action"], "UPDATE")
        self.assertEqual(plan, plan_candidate_roles(self.manager, self.project, candidate))
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            prepare_role_operations(self.manager, plan)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active)
        self.assertEqual(role.read_bytes(), original)

    def test_candidate_role_plan_honors_pin_snapshot_and_disabled_selection(self):
        wanted = self.manager.project_files(self.project, "role-test", "pinned", self.release)
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        files = distribution_files(self.manager.release(self.release))
        files["agents/solution-architect/instructions.md"] += b"\nCandidate instructions.\n"
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        plan = plan_candidate_roles(self.manager, self.project, candidate,
                                    profile_override=dict(self.profile, agents=[]))
        self.assertEqual(plan["release"], self.release)
        self.assertEqual(next(item for item in plan["actions"] if item["name"] == role.stem)["action"], "KEEP")
        disabled = plan_candidate_roles(self.manager, self.project, candidate, enabled=False)
        self.assertEqual(next(item for item in disabled["actions"] if item["name"] == role.stem)["action"], "REMOVE")
        self.assertEqual(role.read_bytes(), original)

    def test_candidate_role_plan_projects_profile_change_without_editing_it(self):
        path, original = next(iter(self.manager.project_role_payloads(self.project)["files"].items()))
        role = self.own_role(Path(path).stem, original)
        profile_file = self.manager.root / "profiles" / "role-test.json"
        profile_before = profile_file.read_bytes()
        projected = dict(self.profile, agents=[])
        plan = plan_candidate_roles(self.manager, self.project, self.release, profile_override=projected)
        self.assertEqual(next(item for item in plan["actions"] if item["name"] == role.stem)["action"], "REMOVE")
        self.assertTrue(plan["projection"]["enabled"])
        self.assertEqual(profile_file.read_bytes(), profile_before)
        self.assertEqual(role.read_bytes(), original)
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            prepare_role_operations(self.manager, plan)

    def test_candidate_role_plan_rejects_settings_changed_during_inspection(self):
        from rigsmith import native_role_lifecycle

        settings = self.project / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        observe = native_role_lifecycle.preview_project_roles

        def changed(*args, **kwargs):
            result = observe(*args, **kwargs)
            settings.write_bytes(original + b" ")
            return result

        with patch.object(native_role_lifecycle, "preview_project_roles", side_effect=changed):
            with self.assertRaisesRegex(RigsmithError, "changed since their receipt|changed while planning"):
                plan_candidate_roles(self.manager, self.project, self.release)
        self.assertEqual(settings.read_bytes(), original + b" ")

    def test_candidate_role_plan_rechecks_receipts_after_inspection(self):
        from rigsmith import native_role_lifecycle

        settings = self.project / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        inspect = native_role_lifecycle._plan_registered_roles

        def changed(*args, **kwargs):
            result = inspect(*args, **kwargs)
            settings.write_bytes(original + b" ")
            return result

        with patch.object(native_role_lifecycle, "_plan_registered_roles", side_effect=changed):
            with self.assertRaisesRegex(RigsmithError, "changed since their receipt"):
                plan_candidate_roles(self.manager, self.project, self.release)
        self.assertEqual(settings.read_bytes(), original + b" ")

    def test_candidate_role_plan_rejects_profile_changed_after_inspection(self):
        from rigsmith import native_role_lifecycle

        profile_file = self.manager.root / "profiles" / "role-test.json"
        inspect = native_role_lifecycle._plan_registered_roles

        def changed(*args, **kwargs):
            result = inspect(*args, **kwargs)
            profile_file.write_text(json.dumps(dict(self.profile, agents=[])), encoding="utf-8")
            return result

        with patch.object(native_role_lifecycle, "_plan_registered_roles", side_effect=changed):
            with self.assertRaisesRegex(RigsmithError, "profile changed while planning"):
                plan_candidate_roles(self.manager, self.project, self.release)

    def test_owned_roles_plan_keep_update_remove_and_detect_tampering(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        roles = {Path(path).stem: data for path, data in payloads.items()}
        names = sorted(roles)
        metadata = self.manager.verify_release(self.release)
        from rigsmith.core import read_verified_release_file
        selected = []
        for slug in self.profile["agents"]:
            agent = json.loads(read_verified_release_file(self.manager.release(self.release), metadata,
                                                          f"agents/{slug}/agent.json"))
            if agent["id"] != names[2]:
                selected.append(slug)
        self.manager.save_profile(dict(self.profile, agents=selected))
        # Model a prior publication after configuring the desired profile.
        self.own_role(names[0], roles[names[0]])
        self.own_role(names[1], f'name = "{names[1]}"\n'.encode())
        removed = self.own_role(names[2], roles[names[2]])
        tampered = self.own_role(names[3], roles[names[3]])
        tampered.write_bytes(roles[names[3]] + b"\n# user edit\n")
        plan = plan_registered_roles(self.manager, self.project)
        actions = {item["name"]: item["action"] for item in plan["actions"]}
        self.assertEqual(actions[names[0]], "KEEP")
        self.assertEqual(actions[names[1]], "UPDATE")
        self.assertEqual(actions[names[2]], "REMOVE")
        self.assertEqual(actions[names[3]], "CONFLICT")
        self.assertEqual(removed.read_bytes(), roles[names[2]])
        self.assertEqual(tampered.read_bytes(), roles[names[3]] + b"\n# user edit\n")

    def test_replacement_and_other_scope_names_are_conflicts(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        names = sorted(Path(path).stem for path in payloads)
        data = payloads[f".codex/agents/{names[0]}.toml"]
        path = self.own_role(names[0], data)
        path.rename(path.with_suffix(".saved"))
        path.write_bytes(data)
        foreign = self.manager.home / ".codex" / "agents" / "personal.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text(f'name = "{names[1]}"\n', encoding="utf-8")
        plan = plan_registered_roles(self.manager, self.project)
        actions = {item["name"]: item for item in plan["actions"]}
        self.assertEqual(actions[names[0]]["action"], "CONFLICT")
        self.assertEqual(actions[names[1]]["action"], "CONFLICT")
        self.assertEqual(path.read_bytes(), data)
        self.assertTrue(foreign.is_file())

    def test_pending_operations_and_invalid_receipts_stop_planning(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        self.own_role(Path(path).stem, data)
        with self.manager.connect() as db:
            project_id = self.manager._live_identity(db, self.project)
            db.execute("INSERT INTO native_role_operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("pending", project_id, str(self.project), Path(path).stem, "CREATE", None, None, "prepared"))
        with self.assertRaisesRegex(RigsmithError, "requires recovery"):
            plan_registered_roles(self.manager, self.project)
        with self.manager.connect() as db:
            db.execute("DELETE FROM native_role_operations WHERE id='pending'")
            db.execute("UPDATE native_role_receipts SET handle_identity='[]'")
        with self.assertRaisesRegex(RigsmithError, "receipt is invalid"):
            plan_registered_roles(self.manager, self.project)

    def test_changed_project_configuration_blocks_role_planning(self):
        settings = self.project / ".rigsmith" / "project.json"
        before = settings.read_bytes()
        settings.write_bytes(before + b" ")
        with self.assertRaisesRegex(RigsmithError, "changed since their receipt"):
            plan_registered_roles(self.manager, self.project)
        self.assertEqual(settings.read_bytes(), before + b" ")

    def test_another_projects_recorded_destination_is_a_conflict(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        role = self.project / path
        initialize_role_schema(self.manager)
        with self.manager.connect() as db:
            db.execute("INSERT INTO native_role_receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ("foreign-project", str(self.project), role.stem, str(role), self.release,
                        digest(data), "1", "1", "[1, 0, 1]"))
        plan = plan_registered_roles(self.manager, self.project)
        action = next(item for item in plan["actions"] if item["name"] == role.stem)
        self.assertEqual(action["action"], "CONFLICT")
        self.assertIn("Destination is owned by another project", action["conflicts"])
        self.assertFalse(role.exists())

    def test_ownership_changes_during_preview_are_rejected(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        self.own_role(Path(path).stem, data)
        original = native_role_lifecycle.preview_project_roles

        def change_receipt(*args, **kwargs):
            result = original(*args, **kwargs)
            with self.manager.connect() as db:
                db.execute("UPDATE native_role_receipts SET content_hash=?", ("0" * 64,))
            return result

        with patch.object(native_role_lifecycle, "preview_project_roles", side_effect=change_receipt):
            with self.assertRaisesRegex(RigsmithError, "ownership changed while planning"):
                plan_registered_roles(self.manager, self.project)

    def test_mismatched_handle_identity_does_not_prove_ownership(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        role = self.own_role(Path(path).stem, data)
        with self.manager.connect() as db:
            db.execute("UPDATE native_role_receipts SET handle_identity=?", ("[1, 0, 1]",))
        plan = plan_registered_roles(self.manager, self.project)
        action = next(item for item in plan["actions"] if item["name"] == role.stem)
        self.assertEqual(action["action"], "CONFLICT")
        self.assertEqual(role.read_bytes(), data)

    def test_missing_owned_role_is_not_silently_recreated(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, data = next(iter(payloads.items()))
        role = self.own_role(Path(path).stem, data)
        role.unlink()
        plan = plan_registered_roles(self.manager, self.project)
        action = next(item for item in plan["actions"] if item["name"] == role.stem)
        self.assertEqual(action["action"], "CONFLICT")
        self.assertIn("Owned role is missing, replaced or modified", action["conflicts"])
        self.assertFalse(role.exists())

    def test_preparing_reviewed_roles_journals_without_publishing(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        self.assertEqual(len(operations), len(preview["actions"]))
        self.assertEqual(len(set(operations)), len(operations))
        self.assertFalse((self.project / ".codex").exists())
        with self.manager.connect() as db:
            rows = db.execute("SELECT id, role_id, action, before_state, after_state, state "
                              "FROM native_role_operations ORDER BY role_id").fetchall()
        self.assertEqual({row[0] for row in rows}, set(operations))
        for operation_id, role, action, before_json, after_json, state in rows:
            before, after = json.loads(before_json), json.loads(after_json)
            self.assertEqual((action, state, after["phase"]), ("CREATE", "prepared", "prepared"))
            self.assertEqual(after["review_revision"], preview["revision"])
            self.assertEqual(after["staging_leaf"], f".rigsmith-role-{operation_id}.stage")
            self.assertEqual(before["name"], role)
        with self.assertRaisesRegex(RigsmithError, "requires recovery"):
            plan_registered_roles(self.manager, self.project)

    def test_preparation_rejects_stale_and_conflicting_review(self):
        preview = plan_registered_roles(self.manager, self.project)
        foreign = self.project / ".codex" / "agents" / "personal.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "harness-developer"\n', encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            prepare_role_operations(self.manager, preview)
        conflict = plan_registered_roles(self.manager, self.project)
        with self.assertRaisesRegex(RigsmithError, "conflicts requiring review"):
            prepare_role_operations(self.manager, conflict)
        with self.manager.connect() as db:
            names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("native_role_operations", names)
        self.assertTrue(foreign.is_file())

    def test_recovery_cancels_only_unstarted_unchanged_role_operations(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        self.assertEqual(set(recover_unstarted_role_operations(self.manager, self.project)), set(operations))
        self.assertFalse((self.project / ".codex").exists())
        self.assertEqual(plan_registered_roles(self.manager, self.project), preview)
        with self.manager.connect() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT state FROM native_role_operations")}, {"cancelled"})

    def test_recovery_preserves_foreign_destinations_and_pending_batch(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        role = self.project / preview["actions"][0]["path"]
        role.parent.mkdir(parents=True)
        role.write_bytes(b"foreign")
        with self.assertRaisesRegex(RigsmithError, "destination changed"):
            recover_unstarted_role_operations(self.manager, self.project)
        self.assertEqual(role.read_bytes(), b"foreign")
        with self.manager.connect() as db:
            rows = db.execute("SELECT id, state FROM native_role_operations").fetchall()
        self.assertEqual({row[0] for row in rows}, set(operations))
        self.assertEqual({row[1] for row in rows}, {"prepared"})

    def test_recovery_preserves_staging_and_noninitial_phases(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        root = self.project / ".codex" / "agents"
        root.mkdir(parents=True)
        staged = root / f".rigsmith-role-{operations[0]}.stage"
        staged.write_bytes(b"unknown stage")
        with self.assertRaisesRegex(RigsmithError, "staging exists"):
            recover_unstarted_role_operations(self.manager, self.project)
        self.assertEqual(staged.read_bytes(), b"unknown stage")
        staged.unlink()
        with self.manager.connect() as db:
            row = db.execute("SELECT after_state FROM native_role_operations WHERE id=?", (operations[0],)).fetchone()
            after = json.loads(row[0])
            after["phase"] = "staging"
            db.execute("UPDATE native_role_operations SET after_state=? WHERE id=?", (json.dumps(after), operations[0]))
        with self.assertRaisesRegex(RigsmithError, "Cannot safely recover"):
            recover_unstarted_role_operations(self.manager, self.project)

    def test_recovery_preserves_unchanged_owned_update_and_remove_targets(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        roles = {Path(path).stem: data for path, data in payloads.items()}
        names = sorted(roles)
        old_data = f'name = "{names[0]}"\n'.encode()
        metadata = self.manager.verify_release(self.release)
        from rigsmith.core import read_verified_release_file
        selected = [slug for slug in self.profile["agents"]
                    if json.loads(read_verified_release_file(self.manager.release(self.release), metadata,
                                                             f"agents/{slug}/agent.json"))["id"] != names[1]]
        self.manager.save_profile(dict(self.profile, agents=selected))
        self.enable_project_roles()
        updated = self.own_role(names[0], old_data)
        removed = self.own_role(names[1], roles[names[1]])
        preview = plan_registered_roles(self.manager, self.project)
        actions = {item["name"]: item["action"] for item in preview["actions"]}
        self.assertEqual((actions[names[0]], actions[names[1]]), ("UPDATE", "REMOVE"))
        operations = prepare_role_operations(self.manager, preview)
        self.assertEqual(set(recover_unstarted_role_operations(self.manager, self.project)), set(operations))
        self.assertEqual(updated.read_bytes(), old_data)
        self.assertEqual(removed.read_bytes(), roles[names[1]])

    def test_staging_creates_guarded_files_and_records_batch_root(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        first = stage_prepared_role_create(self.manager, operations[0])
        second = stage_prepared_role_create(self.manager, operations[1])
        payloads = self.manager.project_role_payloads(self.project)["files"]
        with self.manager.connect() as db:
            rows = db.execute("SELECT id, role_id, after_state FROM native_role_operations ORDER BY role_id").fetchall()
        by_id = {row[0]: row for row in rows}
        for result in (first, second):
            row = by_id[result["operation_id"]]
            after = json.loads(row[2])
            stage = Path(result["stage"])
            self.assertEqual(after["phase"], "staged")
            self.assertEqual(after["root_phase"], "ready")
            self.assertEqual(stage.read_bytes(), payloads[f".codex/agents/{row[1]}.toml"])
            self.assertEqual(result["identity"], after["stage_handle_identity"])
            self.assertFalse((stage.parent / f"{row[1]}.toml").exists())
        self.assertTrue(all(json.loads(row[2])["root_phase"] == "ready" for row in rows))
        with self.assertRaisesRegex(RigsmithError, "Cannot safely recover"):
            recover_unstarted_role_operations(self.manager, self.project)

    def test_staging_rejects_changed_user_scope_before_writing(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "foreign"\n', encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "changed before staging"):
            stage_prepared_role_create(self.manager, operations[0])
        self.assertFalse((self.project / ".codex").exists())
        self.assertTrue(foreign.is_file())

    def test_staging_failure_preserves_the_pending_phase(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        with patch.object(native_role_lifecycle, "create_file_guarded", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                stage_prepared_role_create(self.manager, operations[0])
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_role_operations WHERE id=?",
                                          (operations[0],)).fetchone()[0])
        self.assertEqual((after["root_phase"], after["phase"]), ("ready", "staging"))
        self.assertNotIn("stage_handle_identity", after)
        with self.assertRaisesRegex(RigsmithError, "Cannot safely recover"):
            recover_unstarted_role_operations(self.manager, self.project)

    def test_staging_does_not_adopt_a_directory_created_after_review(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        original = native_role_lifecycle.create_directory_exclusive
        injected = []

        def add_foreign_directory(parent, name):
            if name == ".codex" and not injected:
                (self.project / ".codex").mkdir()
                (self.project / ".codex" / "sentinel").write_bytes(b"foreign")
                injected.append(True)
            return original(parent, name)

        with patch.object(native_role_lifecycle, "create_directory_exclusive", side_effect=add_foreign_directory):
            with self.assertRaises(OSError):
                stage_prepared_role_create(self.manager, operations[0])
        self.assertEqual((self.project / ".codex" / "sentinel").read_bytes(), b"foreign")
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_role_operations WHERE id=?",
                                          (operations[0],)).fetchone()[0])
        self.assertEqual(after["root_phase"], "creating")
        self.assertFalse((self.project / ".codex" / "agents").exists())

    def test_recovery_inspection_reports_staged_and_unrecorded_states_without_writes(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        first = stage_prepared_role_create(self.manager, operations[0])
        with patch.object(native_role_lifecycle, "create_file_guarded", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                stage_prepared_role_create(self.manager, operations[1])
        database = self.manager.root / "state.db"
        before = database.read_bytes()
        status = inspect_role_recovery(self.manager, self.project)
        by_id = {item["id"]: item for item in status["operations"]}
        self.assertEqual(by_id[operations[0]]["phase"], "staged")
        self.assertIn("publish_staged_role_create", by_id[operations[0]]["next_action"])
        self.assertEqual(by_id[operations[1]]["phase"], "staging")
        self.assertIn("identity was not recorded", by_id[operations[1]]["next_action"])
        self.assertEqual(by_id[operations[0]]["stage"], first["stage"])
        self.assertEqual(database.read_bytes(), before)

    def test_staged_creates_publish_with_receipts_and_second_plan_is_noop(self):
        preview = plan_registered_roles(self.manager, self.project)
        operations = prepare_role_operations(self.manager, preview)
        payloads = self.manager.project_role_payloads(self.project)["files"]
        for operation_id in operations:
            staged = stage_prepared_role_create(self.manager, operation_id)
            published = publish_staged_role_create(self.manager, operation_id)
            self.assertFalse(Path(staged["stage"]).exists())
            self.assertEqual(Path(published["path"]).read_bytes(),
                             payloads[Path(published["path"]).relative_to(self.project).as_posix()])
        final = plan_registered_roles(self.manager, self.project)
        self.assertTrue(all(action["action"] == "KEEP" for action in final["actions"]))
        self.assertEqual(prepare_role_operations(self.manager, final), [])

    def test_publication_recovers_after_rename_before_receipt(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        with patch.object(native_role_lifecycle, "_commit_created_role", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                publish_staged_role_create(self.manager, operations[0])
        with self.manager.connect() as db:
            role, encoded, state = db.execute("SELECT role_id, after_state, state FROM native_role_operations WHERE id=?",
                                              (operations[0],)).fetchone()
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role,)).fetchone())
        self.assertEqual((json.loads(encoded)["phase"], state), ("publishing", "prepared"))
        self.assertFalse(Path(staged["stage"]).exists())
        recovered = publish_staged_role_create(self.manager, operations[0])
        self.assertTrue(Path(recovered["path"]).is_file())
        with self.manager.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role,)).fetchone())
            self.assertEqual(db.execute("SELECT state FROM native_role_operations WHERE id=?",
                                        (operations[0],)).fetchone()[0], "completed")

    def test_publication_recovers_before_rename_and_preserves_foreign_target(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                publish_staged_role_create(self.manager, operations[0])
        self.assertTrue(Path(staged["stage"]).is_file())
        with self.manager.connect() as db:
            role = db.execute("SELECT role_id FROM native_role_operations WHERE id=?", (operations[0],)).fetchone()[0]
        foreign = self.project / ".codex" / "agents" / f"{role}.toml"
        foreign.write_bytes(b"foreign")
        with self.assertRaisesRegex(RigsmithError, "require inspection"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertEqual(foreign.read_bytes(), b"foreign")
        self.assertTrue(Path(staged["stage"]).is_file())
        foreign.unlink()
        result = publish_staged_role_create(self.manager, operations[0])
        self.assertTrue(Path(result["path"]).is_file())

    def test_publication_rejects_replaced_stage_even_with_matching_bytes(self):
        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        stage = Path(staged["stage"])
        content = stage.read_bytes()
        original = stage.with_suffix(".saved")
        stage.rename(original)
        stage.write_bytes(content)
        with self.assertRaisesRegex(RigsmithError, "does not match its recorded stage"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertEqual(stage.read_bytes(), content)
        self.assertEqual(original.read_bytes(), content)

    def test_publication_rejects_user_scope_drift_and_preserves_stage(self):
        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "foreign"\n', encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "user scope changed"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertTrue(Path(staged["stage"]).is_file())
        self.assertTrue(foreign.is_file())

    def test_publication_rejects_project_receipt_change_after_staging(self):
        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        wanted = self.manager.project_files(self.project, "role-test")
        wanted["project.json"] += b" "
        project_plan = self.manager.plan_project(self.project, wanted)
        self.assertTrue(self.manager.apply_project(self.project, wanted, project_plan, set())["complete"])
        with self.assertRaisesRegex(RigsmithError, "changed since receipt"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertTrue(Path(staged["stage"]).is_file())

    def test_publication_rejects_replaced_root(self):
        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        root = self.project / ".codex" / "agents"
        moved = root.with_name("agents-moved")
        root.rename(moved)
        root.mkdir()
        with self.assertRaisesRegex(RigsmithError, "root changed"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertTrue((moved / Path(staged["stage"]).name).is_file())

    def test_publication_does_not_replace_newly_recorded_owner(self):
        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        staged = stage_prepared_role_create(self.manager, operations[0])
        with self.manager.connect() as db:
            role = db.execute("SELECT role_id FROM native_role_operations WHERE id=?", (operations[0],)).fetchone()[0]
            destination = self.project / ".codex" / "agents" / f"{role}.toml"
            db.execute("INSERT INTO native_role_receipts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ("foreign-project", str(self.project), role, str(destination), self.release,
                        "0" * 64, "1", "1", "[1, 0, 1]"))
        with self.assertRaisesRegex(RigsmithError, "gained another owner"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertTrue(Path(staged["stage"]).is_file())
        self.assertFalse(destination.exists())

    def test_recovery_refuses_changed_file_after_interrupted_rename(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        stage_prepared_role_create(self.manager, operations[0])
        with patch.object(native_role_lifecycle, "_commit_created_role", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                publish_staged_role_create(self.manager, operations[0])
        with self.manager.connect() as db:
            role = db.execute("SELECT role_id FROM native_role_operations WHERE id=?", (operations[0],)).fetchone()[0]
        destination = self.project / ".codex" / "agents" / f"{role}.toml"
        changed = destination.read_bytes() + b"\n# user edit\n"
        destination.write_bytes(changed)
        with self.assertRaisesRegex(RigsmithError, "does not match the recorded stage"):
            publish_staged_role_create(self.manager, operations[0])
        self.assertEqual(destination.read_bytes(), changed)
        with self.manager.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role,)).fetchone())

    def test_publication_detects_user_scope_created_after_rename_before_receipt(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        stage_prepared_role_create(self.manager, operations[0])
        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        original = native_role_lifecycle._commit_created_role

        def add_user_role(*args, **kwargs):
            foreign.parent.mkdir(parents=True)
            foreign.write_text('name = "foreign"\n', encoding="utf-8")
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_created_role", side_effect=add_user_role):
            with self.assertRaisesRegex(RigsmithError, "Directory changed during observation"):
                publish_staged_role_create(self.manager, operations[0])
        self.assertEqual(foreign.read_text(encoding="utf-8"), 'name = "foreign"\n')
        with self.manager.connect() as db:
            role, encoded = db.execute("SELECT role_id, after_state FROM native_role_operations WHERE id=?",
                                       (operations[0],)).fetchone()
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role,)).fetchone())
        self.assertEqual(json.loads(encoded)["phase"], "publishing")
        self.assertTrue((self.project / ".codex" / "agents" / f"{role}.toml").is_file())
        foreign.unlink()
        foreign.parent.rmdir()
        foreign.parent.parent.rmdir()
        self.assertTrue(Path(publish_staged_role_create(self.manager, operations[0])["path"]).is_file())

    def test_publication_detects_transient_user_scope_after_rename(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        operations = prepare_role_operations(self.manager, plan_registered_roles(self.manager, self.project))
        stage_prepared_role_create(self.manager, operations[0])
        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        original = native_role_lifecycle._commit_created_role

        def briefly_add_user_role(*args, **kwargs):
            foreign.parent.mkdir(parents=True)
            foreign.write_text('name = "foreign"\n', encoding="utf-8")
            foreign.unlink()
            foreign.parent.rmdir()
            foreign.parent.parent.rmdir()
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_created_role", side_effect=briefly_add_user_role):
            with self.assertRaisesRegex(RigsmithError, "Directory changed during observation"):
                publish_staged_role_create(self.manager, operations[0])
        with self.manager.connect() as db:
            role, encoded = db.execute("SELECT role_id, after_state FROM native_role_operations WHERE id=?",
                                       (operations[0],)).fetchone()
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role,)).fetchone())
        self.assertEqual(json.loads(encoded)["phase"], "publishing")
        self.assertTrue((self.project / ".codex" / "agents" / f"{role}.toml").is_file())
        self.assertTrue(Path(publish_staged_role_create(self.manager, operations[0])["path"]).is_file())

    def test_removal_deletes_only_the_unchanged_owned_role(self):
        role, _, operation_id = self.prepare_removal()
        sibling = role.parent / "personal.toml"
        sibling.write_text('name = "personal"\n', encoding="utf-8")
        foreign = self.manager.home / ".codex" / "agents" / "personal.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text(f'name = "{role.stem}"\n', encoding="utf-8")
        result = remove_prepared_role(self.manager, operation_id)
        self.assertTrue(result["removed"])
        self.assertFalse(role.exists())
        self.assertEqual(sibling.read_text(encoding="utf-8"), 'name = "personal"\n')
        self.assertEqual(foreign.read_text(encoding="utf-8"), f'name = "{role.stem}"\n')
        with self.manager.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role.stem,)).fetchone())
            self.assertEqual(db.execute("SELECT state FROM native_role_operations WHERE id=?", (operation_id,)).fetchone()[0],
                             "completed")

    def test_removal_recovers_after_delete_before_receipt_update(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, _, operation_id = self.prepare_removal()
        with patch.object(native_role_lifecycle, "_commit_removed_role", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                remove_prepared_role(self.manager, operation_id)
        self.assertFalse(role.exists())
        with self.manager.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role.stem,)).fetchone())
            after = json.loads(db.execute("SELECT after_state FROM native_role_operations WHERE id=?", (operation_id,)).fetchone()[0])
        self.assertEqual(after["phase"], "removing")
        status = inspect_role_recovery(self.manager, self.project)
        self.assertIn("remove_prepared_role", next(item for item in status["operations"] if item["id"] == operation_id)["next_action"])
        self.assertTrue(remove_prepared_role(self.manager, operation_id)["removed"])

    def test_removal_recovers_before_delete_and_rejects_replacement(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, data, operation_id = self.prepare_removal()
        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                remove_prepared_role(self.manager, operation_id)
        original = role.with_suffix(".saved")
        role.rename(original)
        role.write_bytes(data)
        with self.assertRaisesRegex(RigsmithError, "identity changed"):
            remove_prepared_role(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), data)
        self.assertEqual(original.read_bytes(), data)
        role.unlink()
        original.rename(role)
        self.assertTrue(remove_prepared_role(self.manager, operation_id)["removed"])

    def test_removal_refuses_edited_or_reselected_roles(self):
        role, data, operation_id = self.prepare_removal()
        changed = data + b"\n# user edit\n"
        role.write_bytes(changed)
        with self.assertRaisesRegex(RigsmithError, "changed since receipt"):
            remove_prepared_role(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), changed)
        role.write_bytes(data)
        # Simulate an external edit while removal is pending.
        (self.manager.root / "profiles" / "role-test.json").write_text(
            json.dumps(self.profile), encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "selection changed"):
            remove_prepared_role(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), data)

    def test_removal_recovery_preserves_new_file_at_deleted_destination(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, data, operation_id = self.prepare_removal()
        with patch.object(native_role_lifecycle, "_commit_removed_role", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                remove_prepared_role(self.manager, operation_id)
        self.assertFalse(role.exists())
        role.write_bytes(data)
        with self.assertRaisesRegex(RigsmithError, "identity changed"):
            remove_prepared_role(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), data)
        with self.manager.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM native_role_receipts WHERE role_id=?", (role.stem,)).fetchone())
        role.unlink()
        self.assertTrue(remove_prepared_role(self.manager, operation_id)["removed"])

    def test_removal_and_creates_share_a_reviewed_batch_root(self):
        role, _, operation_id = self.prepare_removal()
        self.assertTrue(remove_prepared_role(self.manager, operation_id)["removed"])
        with self.manager.connect() as db:
            creates = [row[0] for row in db.execute("SELECT id FROM native_role_operations "
                                                    "WHERE action='CREATE' AND state='prepared' ORDER BY role_id")]
        self.assertTrue(creates)
        for create_id in creates:
            stage_prepared_role_create(self.manager, create_id)
            publish_staged_role_create(self.manager, create_id)
        self.assertFalse(role.exists())
        final = plan_registered_roles(self.manager, self.project)
        self.assertTrue(all(item["action"] == "KEEP" for item in final["actions"]))
        self.assertEqual(prepare_role_operations(self.manager, final), [])

    def test_update_stages_new_payload_without_touching_owned_old_file(self):
        payloads = self.manager.project_role_payloads(self.project)["files"]
        path, desired = next(iter(payloads.items()))
        name = Path(path).stem
        old = f'name = "{name}"\n'.encode()
        role = self.own_role(name, old)
        plan = plan_registered_roles(self.manager, self.project)
        self.assertEqual(next(item for item in plan["actions"] if item["name"] == name)["action"], "UPDATE")
        prepare_role_operations(self.manager, plan)
        with self.manager.connect() as db:
            operation_id = db.execute("SELECT id FROM native_role_operations WHERE role_id=? AND action='UPDATE'",
                                      (name,)).fetchone()[0]
        stage = stage_prepared_role_update(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), old)
        self.assertEqual(Path(stage["stage"]).read_bytes(), desired)
        with self.manager.connect() as db:
            after = json.loads(db.execute("SELECT after_state FROM native_role_operations WHERE id=?", (operation_id,)).fetchone()[0])
        self.assertEqual((after["phase"], after["root_phase"]), ("staged", "ready"))

    def test_update_publishes_new_receipt_and_removes_only_owned_backup(self):
        role, old, desired, operation_id, stage = self.prepare_update()
        sentinel = role.parent / "personal.toml"
        sentinel.write_text(f'name = "{role.stem}"\n', encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "conflicts with the pending update"):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), old)
        sentinel.write_text('name = "personal"\n', encoding="utf-8")
        result = publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(Path(result["path"]).read_bytes(), desired)
        self.assertFalse(stage.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), 'name = "personal"\n')
        self.assertFalse((role.parent / f".rigsmith-role-{operation_id}.backup").exists())
        with self.manager.connect() as db:
            receipt = db.execute("SELECT content_hash FROM native_role_receipts WHERE role_id=?", (role.stem,)).fetchone()
            state = db.execute("SELECT state FROM native_role_operations WHERE id=?", (operation_id,)).fetchone()[0]
        self.assertEqual(receipt[0], digest(desired))
        self.assertEqual(state, "completed")

    def test_update_recovers_if_interrupted_before_old_rename(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, desired, operation_id, stage = self.prepare_update()
        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), old)
        self.assertTrue(stage.is_file())
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)

    def test_update_recovers_after_old_rename_before_new_rename(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, desired, operation_id, stage = self.prepare_update()
        original = native_role_lifecycle.rename_guarded_file_no_replace
        calls = []

        def interrupt_second(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                raise OSError("interrupted")
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=interrupt_second):
            with self.assertRaises(OSError):
                publish_staged_role_update(self.manager, operation_id)
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        self.assertFalse(role.exists())
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(stage.read_bytes(), desired)
        role.write_bytes(b"foreign")
        with self.assertRaisesRegex(RigsmithError, "require inspection"):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(role.read_bytes(), b"foreign")
        role.unlink()
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)

    def test_update_recovers_after_new_rename_before_receipt(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, desired, operation_id, stage = self.prepare_update()
        with patch.object(native_role_lifecycle, "_commit_role_update", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                publish_staged_role_update(self.manager, operation_id)
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        self.assertEqual(role.read_bytes(), desired)
        self.assertEqual(backup.read_bytes(), old)
        self.assertFalse(stage.exists())
        status = inspect_role_recovery(self.manager, self.project)
        self.assertIn("publish_staged_role_update", next(item for item in status["operations"] if item["id"] == operation_id)["next_action"])
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)
        self.assertFalse(backup.exists())

    def test_update_recovers_before_and_after_backup_deletion(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, desired, operation_id, _ = self.prepare_update()
        with patch.object(native_role_lifecycle, "_delete_held_role", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                publish_staged_role_update(self.manager, operation_id)
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        self.assertEqual(role.read_bytes(), desired)
        self.assertEqual(backup.read_bytes(), old)
        with patch.object(native_role_lifecycle, "_finish_role_update", side_effect=OSError("interrupted again")):
            with self.assertRaises(OSError):
                publish_staged_role_update(self.manager, operation_id)
        self.assertFalse(backup.exists())
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)

    def test_update_preserves_replaced_backup_even_with_matching_bytes(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, _, operation_id, _ = self.prepare_update()
        original = native_role_lifecycle.rename_guarded_file_no_replace
        calls = []

        def interrupt_second(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                raise OSError("interrupted")
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=interrupt_second):
            with self.assertRaises(OSError):
                publish_staged_role_update(self.manager, operation_id)
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        saved = backup.with_suffix(".saved")
        backup.rename(saved)
        backup.write_bytes(old)
        with self.assertRaisesRegex(RigsmithError, "backup identity changed"):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(saved.read_bytes(), old)
        self.assertFalse(role.exists())

    def test_update_detects_new_user_scope_before_receipt_commit(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, desired, operation_id, _ = self.prepare_update()
        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        original = native_role_lifecycle._commit_role_update

        def add_user_role(*args, **kwargs):
            foreign.parent.mkdir(parents=True)
            foreign.write_text('name = "foreign"\n', encoding="utf-8")
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_role_update", side_effect=add_user_role):
            with self.assertRaisesRegex(RigsmithError, "Directory changed during observation"):
                publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(foreign.read_text(encoding="utf-8"), 'name = "foreign"\n')
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        self.assertEqual(role.read_bytes(), desired)
        self.assertEqual(backup.read_bytes(), old)
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT content_hash FROM native_role_receipts WHERE role_id=?",
                                        (role.stem,)).fetchone()[0], digest(old))
        foreign.unlink()
        foreign.parent.rmdir()
        foreign.parent.parent.rmdir()
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)

    def test_update_detects_transient_user_scope_before_receipt_commit(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, old, desired, operation_id, _ = self.prepare_update()
        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        original = native_role_lifecycle._commit_role_update

        def briefly_add_user_role(*args, **kwargs):
            foreign.parent.mkdir(parents=True)
            foreign.write_text('name = "foreign"\n', encoding="utf-8")
            foreign.unlink()
            foreign.parent.rmdir()
            foreign.parent.parent.rmdir()
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_role_update", side_effect=briefly_add_user_role):
            with self.assertRaisesRegex(RigsmithError, "Directory changed during observation"):
                publish_staged_role_update(self.manager, operation_id)
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        self.assertEqual(role.read_bytes(), desired)
        self.assertEqual(backup.read_bytes(), old)
        self.assertFalse(foreign.parent.parent.exists())
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)

    def test_update_detects_transient_existing_user_role_edit(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        foreign = self.manager.home / ".codex" / "agents" / "foreign.toml"
        foreign.parent.mkdir(parents=True)
        original_user = b'name = "foreign"\n'
        foreign.write_bytes(original_user)
        role, old, desired, operation_id, _ = self.prepare_update()
        original = native_role_lifecycle._commit_role_update

        def briefly_edit_user_role(*args, **kwargs):
            foreign.write_bytes(b'name = "changed"\n')
            foreign.write_bytes(original_user)
            return original(*args, **kwargs)

        with patch.object(native_role_lifecycle, "_commit_role_update", side_effect=briefly_edit_user_role):
            with self.assertRaisesRegex(RigsmithError, "Directory changed during observation"):
                publish_staged_role_update(self.manager, operation_id)
        backup = role.parent / f".rigsmith-role-{operation_id}.backup"
        self.assertEqual(role.read_bytes(), desired)
        self.assertEqual(backup.read_bytes(), old)
        self.assertEqual(foreign.read_bytes(), original_user)
        self.assertEqual(Path(publish_staged_role_update(self.manager, operation_id)["path"]).read_bytes(), desired)

    def test_update_and_creates_finish_with_a_noop_plan(self):
        role, _, desired, operation_id, _ = self.prepare_update()
        publish_staged_role_update(self.manager, operation_id)
        with self.manager.connect() as db:
            creates = [row[0] for row in db.execute("SELECT id FROM native_role_operations "
                                                    "WHERE action='CREATE' AND state='prepared' ORDER BY role_id")]
        for create_id in creates:
            stage_prepared_role_create(self.manager, create_id)
            publish_staged_role_create(self.manager, create_id)
        self.assertEqual(role.read_bytes(), desired)
        plan = plan_registered_roles(self.manager, self.project)
        self.assertTrue(all(item["action"] == "KEEP" for item in plan["actions"]))
        self.assertEqual(prepare_role_operations(self.manager, plan), [])

    def test_update_holds_project_settings_unchanged_during_rename(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, _, desired, operation_id, _ = self.prepare_update()
        settings = self.project / ".rigsmith" / "project.json"
        original_settings = settings.read_bytes()
        original_rename = native_role_lifecycle.rename_guarded_file_no_replace
        attempts = []

        def try_edit(*args, **kwargs):
            with self.assertRaises(PermissionError):
                settings.write_bytes(original_settings + b" ")
            attempts.append(True)
            return original_rename(*args, **kwargs)

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=try_edit):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(settings.read_bytes(), original_settings)
        self.assertEqual(role.read_bytes(), desired)

    def test_update_holds_following_release_pointer_during_rename(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, _, desired, operation_id, _ = self.prepare_update()
        pointer = self.manager.root / "active.json"
        original_pointer = pointer.read_bytes()
        original_rename = native_role_lifecycle.rename_guarded_file_no_replace

        def try_edit(*args, **kwargs):
            with self.assertRaises(PermissionError):
                pointer.write_bytes(original_pointer + b" ")
            return original_rename(*args, **kwargs)

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=try_edit):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(pointer.read_bytes(), original_pointer)
        self.assertEqual(role.read_bytes(), desired)

    def test_update_uses_pinned_profile_snapshot(self):
        wanted = self.manager.project_files(self.project, "role-test", "pinned", self.release)
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        role, _, desired, operation_id, _ = self.prepare_update()
        result = publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(Path(result["path"]).read_bytes(), desired)
        self.assertEqual(role.read_bytes(), desired)

    def test_update_holds_existing_profile_during_renames(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        role, _, desired, operation_id, _ = self.prepare_update()
        profile_path = self.manager.root / "profiles" / "role-test.json"
        original_profile = profile_path.read_bytes()
        original_rename = native_role_lifecycle.rename_guarded_file_no_replace
        calls = []

        def change_profile(*args, **kwargs):
            result = original_rename(*args, **kwargs)
            calls.append(True)
            if len(calls) == 1:
                modified = dict(self.profile, agents=[])
                with self.assertRaises(PermissionError):
                    profile_path.write_text(json.dumps(modified), encoding="utf-8")
            return result

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=change_profile):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(profile_path.read_bytes(), original_profile)
        self.assertEqual(role.read_bytes(), desired)

    def test_update_reserves_absent_profile_override_during_renames(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        wanted = self.manager.project_files(self.project, "default")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        role, _, desired, operation_id, _ = self.prepare_update()
        profile_path = self.manager.root / "profiles" / "default.json"
        self.assertFalse(profile_path.exists())
        original_rename = native_role_lifecycle.rename_guarded_file_no_replace
        calls = []

        def create_override(*args, **kwargs):
            result = original_rename(*args, **kwargs)
            calls.append(True)
            if len(calls) == 1:
                with self.assertRaises(OSError):
                    profile_path.write_text(json.dumps(dict(self.manager.profiles()["default"], agents=[])), encoding="utf-8")
            return result

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=create_override):
            publish_staged_role_update(self.manager, operation_id)
        self.assertFalse(profile_path.exists())
        self.assertEqual(role.read_bytes(), desired)

    def test_update_reserves_missing_profile_directory_during_renames(self):
        from unittest.mock import patch
        from rigsmith import native_role_lifecycle

        wanted = self.manager.project_files(self.project, "default")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        profiles = self.manager.root / "profiles"
        (profiles / "role-test.json").unlink()
        profiles.rmdir()
        role, _, desired, operation_id, _ = self.prepare_update()
        original_rename = native_role_lifecycle.rename_guarded_file_no_replace
        attempts = []

        def create_override_parent(*args, **kwargs):
            with self.assertRaises(OSError):
                profiles.mkdir()
            attempts.append(True)
            return original_rename(*args, **kwargs)

        with patch.object(native_role_lifecycle, "rename_guarded_file_no_replace", side_effect=create_override_parent):
            publish_staged_role_update(self.manager, operation_id)
        self.assertEqual(len(attempts), 2)
        self.assertFalse(profiles.exists())
        self.assertEqual(role.read_bytes(), desired)


if __name__ == "__main__":
    unittest.main()
