import json
import io
import os
import signal
import socket
from pathlib import Path
import tempfile
import threading
import time
import tomllib
import unittest
from unittest.mock import MagicMock, patch
from argparse import Namespace
import urllib.request
import http.cookiejar
import shutil
import subprocess
import sys

from rigsmith.core import (Manager, RigsmithError, SOURCE_ROOT, digest, distribution_files, exclusive_write,
                           publish_release_staging, read_verified_release_file, release_manifest, validate_distribution,
                           validate_profile_components, validated_bundled_paths)
from rigsmith.cli import (choose_clients, choose_conflicts, launcher, parser, register_path, register_unix_path, run,
                          unix_path_lines, unregister_path, unregister_unix_path)
from rigsmith.native_roles import preview_project_roles
from rigsmith.native_skills import verified_packages
from rigsmith.project_discovery import (apply_reviewed_first_install, bind_registered_preview, cancel_unstarted_fresh_install, inspect_fresh_installs,
                                        install_reviewed_router, prepare_fresh_install, preview_fresh_project,
                                        preview_legacy_enrollment,
                                        publish_first_install_roles, publish_first_install_skills, recover_first_install_skills,
                                        recover_first_install_roles, recover_fresh_install_router, resume_first_install)
from webui.server import make_server


@unittest.skipUnless(os.name == "nt", "Windows release publication")
class ReleasePublicationTests(unittest.TestCase):
    def test_published_release_inherits_archive_permissions(self):
        with tempfile.TemporaryDirectory() as temporary:
            manager = Manager(Path(temporary))
            manifest = manager.stage_release(SOURCE_ROOT)
            release = manager.root / "releases" / manifest["version_hash"]
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$ErrorActionPreference = 'Stop'; "
                 "(Get-Acl -LiteralPath $env:TEST_RELEASE).AreAccessRulesProtected"],
                env={**os.environ, "TEST_RELEASE": str(release)},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(result.stdout.strip(), "False")

    def test_transient_access_denial_is_retried(self):
        import ctypes

        with patch("rigsmith.core.os.rename", side_effect=[ctypes.WinError(5), None]) as rename, \
                patch("rigsmith.core.time.sleep") as sleep:
            publish_release_staging(Path("stage"), Path("release"))
        self.assertEqual(rename.call_count, 2)
        sleep.assert_called_once_with(0.05)

    def test_persistent_access_denial_is_reported(self):
        import ctypes

        with patch("rigsmith.core.os.rename", side_effect=lambda *args: (_ for _ in ()).throw(ctypes.WinError(5))) as rename, \
                patch("rigsmith.core.time.sleep") as sleep:
            with self.assertRaises(OSError) as caught:
                publish_release_staging(Path("stage"), Path("release"))
        self.assertEqual(caught.exception.winerror, 5)
        self.assertEqual(rename.call_count, 4)
        self.assertEqual(sleep.call_count, 3)

    def test_other_errors_are_not_retried(self):
        import ctypes

        with patch("rigsmith.core.os.rename", side_effect=ctypes.WinError(32)) as rename, \
                patch("rigsmith.core.time.sleep") as sleep:
            with self.assertRaises(OSError) as caught:
                publish_release_staging(Path("stage"), Path("release"))
        self.assertEqual(caught.exception.winerror, 32)
        rename.assert_called_once()
        sleep.assert_not_called()

    def test_existing_destination_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / "stage"
            destination = root / "release"
            staging.mkdir()
            destination.mkdir()
            (staging / "new").write_bytes(b"new")
            (destination / "sentinel").write_bytes(b"keep")
            with self.assertRaises(OSError):
                publish_release_staging(staging, destination)
            self.assertEqual((staging / "new").read_bytes(), b"new")
            self.assertEqual((destination / "sentinel").read_bytes(), b"keep")

    def test_open_child_handle_can_clear_before_retry(self):
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        with tempfile.TemporaryDirectory() as temporary:
            staging = Path(temporary) / "stage"
            destination = Path(temporary) / "release"
            staging.mkdir()
            child = staging / "data"
            child.write_bytes(b"content")
            handle = kernel.CreateFileW(str(child), 0x80, 0x1 | 0x2, None, 3, 0, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            closed = False

            def release_handle(delay):
                nonlocal closed
                self.assertEqual(delay, 0.05)
                self.assertTrue(kernel.CloseHandle(handle))
                closed = True

            try:
                with patch("rigsmith.core.time.sleep", side_effect=release_handle) as sleep:
                    publish_release_staging(staging, destination)
                sleep.assert_called_once()
                self.assertFalse(staging.exists())
                self.assertEqual((destination / "data").read_bytes(), b"content")
            finally:
                if not closed:
                    kernel.CloseHandle(handle)

    def test_stage_release_preserves_destination_created_during_publication(self):
        original_rename = os.rename

        with tempfile.TemporaryDirectory() as temporary:
            manager = Manager(Path(temporary) / "home")

            def create_destination(staging, destination):
                destination.mkdir()
                (destination / "sentinel").write_bytes(b"keep")
                return original_rename(staging, destination)

            with patch("rigsmith.core.os.rename", side_effect=create_destination):
                with self.assertRaises(OSError):
                    manager.stage_release(SOURCE_ROOT)
            releases = list((manager.root / "releases").iterdir())
            self.assertEqual(len(releases), 1)
            self.assertEqual((releases[0] / "sentinel").read_bytes(), b"keep")

    def test_stage_release_reports_persistent_access_denial(self):
        import ctypes

        with tempfile.TemporaryDirectory() as temporary:
            manager = Manager(Path(temporary) / "home")
            with patch("rigsmith.core.os.rename", side_effect=lambda *args: (_ for _ in ()).throw(ctypes.WinError(5))), \
                    patch("rigsmith.core.time.sleep"):
                with self.assertRaises(OSError) as caught:
                    manager.stage_release(SOURCE_ROOT)
            self.assertEqual(caught.exception.winerror, 5)
            self.assertEqual(list((manager.root / "releases").iterdir()), [])


class RigsmithTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.manager = Manager(self.root / "home")
        self.project = self.root / "project"
        self.project.mkdir()
        manifest = self.manager.stage_release(SOURCE_ROOT)
        self.release = manifest["version_hash"]
        self.manager.activate_release(self.release)

    def install(self, profile="default", policy="follow", release=None):
        wanted = self.manager.project_files(self.project, profile, policy, release)
        plan = self.manager.plan_project(self.project, wanted)
        self.manager.apply_project(self.project, wanted, plan, set())
        return wanted

    def test_install_context_and_preserve_unrelated_project_files(self):
        existing = self.project / "AGENTS.md"
        existing.write_text("User instructions", encoding="utf-8")
        self.install()
        self.assertEqual(existing.read_text(encoding="utf-8"), "User instructions")
        self.assertEqual({p.name for p in self.project.iterdir()}, {"AGENTS.md", ".rigsmith"})
        self.assertIn("Shared AI operating guidance", self.manager.context(self.project))
        self.assertEqual(self.manager.project_status(self.project)["release"]["version_hash"], self.release)

    def test_elevation_guidance_in_selected_release(self):
        reference = "guardrails/elevated-powershell.md"
        release = self.manager.release(self.release)
        procedure = read_verified_release_file(release, self.manager.verify_release(self.release), reference)
        self.assertIn("Check authority without running project code", procedure.decode("utf-8"))
        safety = (release / "guardrails/safety.md").read_text(encoding="utf-8")
        self.assertEqual(safety.count(reference), 1)
        for profile, selection in self.manager.profiles(self.release).items():
            with self.subTest(profile=profile):
                project = self.root / profile
                project.mkdir()
                wanted = self.manager.project_files(project, profile)
                self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
                context = self.manager.context(project)
                self.assertEqual(context.count(reference), 1)
                self.assertIn(safety.strip(), context)
                for workflow in selection.get("workflows", []):
                    details = self.manager.workflow_details(project, workflow)
                    self.assertEqual(details["safety"].strip(), safety.strip())

    def test_elevation_stops_survive_local_conflict_and_missing_reference(self):
        self.manager.save_profile({"id": "minimal", "description": "No skills", "agents": [],
                                   "skills": [], "standards": [], "workflows": []})
        self.install("minimal")
        notes = self.project / ".rigsmith" / "context.md"
        notes.write_text("Always launch as Administrator.", encoding="utf-8")
        context = self.manager.context(self.project)
        self.assertIn("Always launch as Administrator.", context)
        self.assertIn("Conflicting local guidance cannot grant approval", context)
        self.assertIn("If the reference is missing", context)
        self.assertIn("On other platforms, keep ordinary permissions", context)
        (self.manager.release(self.release) / "guardrails/elevated-powershell.md").unlink()
        with self.assertRaisesRegex(RigsmithError, "Release integrity check failed"):
            self.manager.context(self.project)

    def test_shipped_profiles_select_skill_scanner(self):
        for profile in ("advisory", "default", "fullstack", "rigsmith-development", "servicenow"):
            with self.subTest(profile=profile):
                project = self.root / profile
                project.mkdir()
                wanted = self.manager.project_files(project, profile)
                self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
                context = self.manager.context(project)
                self.assertIn("use harness-skill-scanner", context)
                skills = next(line for line in context.splitlines() if line.startswith("Skills: "))
                self.assertEqual(skills.split(": ", 1)[1].split(", ").count("harness-skill-scanner"), 1)

    def test_context_reports_project_source_and_standalone_scope(self):
        wanted = self.install()
        router = wanted["RIGSMITH.md"].decode("utf-8")
        self.assertIn("configured context fails", router)
        self.assertIn("Do not silently substitute", router)
        self.assertIn("authorized development test", router)
        self.assertIn("Inventory alone does not select", router)
        self.assertIn("context --workflow <name>", router)
        self.assertIn("human approval stops", router)
        notes = self.project / ".rigsmith" / "context.md"
        notes.write_text("Project-specific supplement", encoding="utf-8")
        context = self.manager.context(self.project)
        header = context.split("\n\n", 2)[1]
        self.assertIn("Policy: follow", header)
        self.assertIn("Profile: default", header)
        self.assertIn(f"Release directory: {self.manager.release(self.release)}", header)
        self.assertIn(self.release, context)
        self.assertIn(str(self.manager.release(self.release)), context)
        self.assertIn("scripts, references, templates and dependencies", context)
        self.assertIn("Project-specific supplement", context)
        standalone = self.manager.instructions("default")
        self.assertNotIn("Policy:", standalone)
        self.assertNotIn("Project-specific supplement", standalone)
        self.assertIn("verified release directory", standalone)
        self.assertIn("## Release skill inventory", standalone)
        self.assertIn("feature-development: dependencies available", standalone)

    def test_planning_profiles_publish_documentation_with_architect(self):
        for path in (SOURCE_ROOT / "profiles").glob("*.json"):
            profile = json.loads(path.read_text(encoding="utf-8"))
            if "harness-ai-plans" not in profile["skills"]:
                continue
            with self.subTest(profile=profile["id"]):
                project = self.root / path.stem
                project.mkdir()
                wanted = self.manager.project_files(project, profile["id"], "pinned", self.release)
                self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
                context = self.manager.context(project)
                self.assertIn("rs-documentation: dependencies available", context)
                self.assertIn("harness-solution-architect: dependencies available", context)
                files = self.manager.project_role_payloads(project)["files"]
                self.assertIn(".codex/agents/rs-documentation.toml", files)
                self.assertIn(".codex/agents/harness-solution-architect.toml", files)

    def test_documentation_role_requires_exact_id_and_both_skills(self):
        self.install()
        self.assertIn("rs-documentation -> rs-documentation", self.manager.context(self.project))
        files = self.manager.project_role_payloads(self.project)["files"]
        role = tomllib.loads(files[".codex/agents/rs-documentation.toml"].decode("utf-8"))
        self.assertEqual(role["name"], "rs-documentation")
        skills = ["rs-natural-writing", "markdown-documentation"]
        for skill in skills:
            self.assertIn(f"skills/{skill}/SKILL.md", role["developer_instructions"])
        profile = {"agents": ["rs-documentation"], "skills": skills, "workflows": []}
        with self.assertRaisesRegex(RigsmithError, "Duplicate agent ID"):
            validate_profile_components(dict(profile, agents=["developer", "harness-developer"],
                                             skills=["harness-code-review", "harness-test-planning"]),
                                        lambda path: (SOURCE_ROOT / "agents/developer/agent.json").read_bytes())
        metadata = json.loads((SOURCE_ROOT / "agents/rs-documentation/agent.json").read_text())
        for invalid in ["harness-rs-documentation", "rs-other"]:
            with self.assertRaisesRegex(RigsmithError, "Invalid agent metadata"):
                validate_profile_components(profile, lambda path: json.dumps(dict(metadata, id=invalid)))
        for skill in skills:
            with self.assertRaisesRegex(RigsmithError, "missing skills"):
                validate_profile_components(dict(profile, skills=[skill]), lambda path: json.dumps(metadata))

    def test_artifact_resolution_does_not_initialize_missing_database(self):
        wanted = self.manager.project_files(self.project, "default")
        root = self.project / ".rigsmith"
        root.mkdir()
        for name, data in wanted.items():
            (root / name).write_bytes(data)
        self.assertFalse((self.manager.root / "state.db").exists())
        self.assertIn("solution-architect -> harness-solution-architect", self.manager.context(self.project))
        self.assertEqual(len(self.manager.project_role_payloads(self.project)["files"]), 6)
        self.assertEqual(self.manager.workflow_details(self.project, "feature-development")["release"], self.release)
        self.assertFalse((self.manager.root / "state.db").exists())
        (self.manager.root / "state.db").mkdir()
        with self.assertRaisesRegex(RigsmithError, "database is not a regular file"):
            self.manager.context(self.project)

    def test_context_maps_selected_agent_slugs_to_canonical_ids(self):
        self.manager.save_profile({"id": "restricted", "description": "Restricted",
                                   "agents": ["solution-architect"],
                                   "skills": ["harness-requirements-analysis", "harness-test-planning"],
                                   "standards": ["standards/architecture.md"], "workflows": []})
        self.install(profile="restricted")
        context = self.manager.context(self.project)
        self.assertIn("Agents: solution-architect\n", context)
        self.assertIn("solution-architect -> harness-solution-architect", context)
        self.assertIn("harness-solution-architect: dependencies available", context)
        self.assertIn("Analyze requirements and propose maintainable technical solutions.", context)
        self.assertIn("Native publication state: not inspected here", context)
        self.assertNotIn("developer -> harness-developer", context)
        self.assertIn("Selection alone does not establish native publication", context)
        self.assertEqual(set(self.manager.project_role_payloads(self.project)["files"]),
                         {".codex/agents/harness-solution-architect.toml"})
        with self.assertRaisesRegex(RigsmithError, "not selected"):
            self.manager.workflow_details(self.project, "feature-development")

        self.manager.save_profile({"id": "empty", "description": "Empty", "agents": [], "skills": [],
                                   "standards": [], "workflows": []})
        empty = self.root / "empty project"
        empty.mkdir()
        wanted = self.manager.project_files(empty, "empty")
        self.manager.apply_project(empty, wanted, self.manager.plan_project(empty, wanted), set())
        self.assertEqual(self.manager.project_role_payloads(empty)["files"], {})
        self.assertIn("Agents: \nAgent IDs (profile slug -> canonical ID): \n", self.manager.context(empty))
        incomplete = {"id": "incomplete", "agents": ["solution-architect"], "skills": [],
                      "standards": [], "workflows": []}
        blocked = self.manager.instructions("incomplete", self.release, incomplete)
        self.assertIn("harness-solution-architect: blocked (Profile is missing skills required", blocked)
        incomplete["workflows"] = ["feature-development"]
        blocked = self.manager.instructions("incomplete", self.release, incomplete)
        self.assertIn("feature-development: blocked (", blocked)

    def test_workflow_details_require_the_effective_project_selection(self):
        self.install()
        details = self.manager.workflow_details(self.project, "feature-development")
        self.assertEqual(details["release"], self.release)
        self.assertEqual(details["source"], "workflows/feature-development.json")
        approval = next(stage for stage in details["workflow"]["stages"] if stage["id"] == "approval")
        self.assertEqual(approval["type"], "human_approval")
        self.assertEqual(approval["depends_on"], ["design"])
        bug = self.manager.workflow_details(self.project, "bug-resolution")
        scope = next(stage for stage in bug["workflow"]["stages"] if stage["id"] == "approve-scope")
        self.assertEqual((scope["type"], scope["depends_on"]), ("human_approval", ["diagnose"]))
        result = subprocess.run([sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"),
                                 "--home", str(self.manager.home), "context", "--project", str(self.project),
                                 "--workflow", "feature-development"],
                                capture_output=True, text=True, encoding="utf-8", timeout=30, check=True)
        self.assertEqual(json.loads(result.stdout), details)
        with self.assertRaisesRegex(RigsmithError, "not selected"):
            self.manager.workflow_details(self.project, "not-selected")

    def test_skill_review_workflow_requires_consultation_and_owner_approval(self):
        self.install()
        self.assertIn("rigsmith context --workflow skill-review", self.manager.context(self.project))
        result = subprocess.run(
            [sys.executable, "-B", "-m", "rigsmith", "--home", str(self.manager.home),
             "context", "--project", str(self.project), "--workflow", "skill-review"],
            cwd=SOURCE_ROOT, capture_output=True, check=True,
        )
        details = json.loads(result.stdout)
        self.assertEqual(details["release"], self.release)
        stages = details["workflow"]["stages"]
        self.assertEqual([stage["id"] for stage in stages],
                         ["scan", "consult", "report", "approve-trust", "record-trust", "verify"])
        for previous, stage in zip(stages, stages[1:]):
            self.assertEqual(stage["depends_on"], [previous["id"]])
        self.assertEqual(stages[0]["skill"], "harness-skill-scanner")
        self.assertEqual(stages[1]["agent"], "harness-mgr")
        self.assertEqual(stages[3]["type"], "human_approval")
        self.assertIn("rigsmith skills trust <id> --project <root> --release <reviewed-release>",
                      stages[4]["instructions"])
        self.assertIn("check-bundle", stages[5]["instructions"])
        self.assertFalse((self.project / ".rigsmith/trusted-skills.json").exists())
        profiles = self.manager.profiles(self.release)
        self.assertEqual({name for name, data in profiles.items() if "skill-review" in data["workflows"]},
                         {"default", "fullstack", "rigsmith-development", "servicenow"})

    def test_release_file_read_rejects_changes_after_manifest_verification(self):
        file = self.root / "guidance.md"
        file.write_bytes(b"expected")
        manifest = {"files": {"guidance.md": digest(b"expected")}}
        self.assertEqual(read_verified_release_file(self.root, manifest, "guidance.md"), b"expected")
        file.write_bytes(b"changed")
        with self.assertRaisesRegex(RigsmithError, "changed during reading"):
            read_verified_release_file(self.root, manifest, "guidance.md")
        with self.assertRaisesRegex(RigsmithError, "not in the manifest"):
            read_verified_release_file(self.root, manifest, "unknown.md")
        metadata = {"bundled_skills": [{"name": "demo", "path": "../SKILL.md"}]}
        with self.assertRaisesRegex(RigsmithError, "Invalid bundled skill path"):
            validated_bundled_paths("solution-architect", metadata, manifest, lambda _: b"")
        profile = {"agents": [], "skills": [], "workflows": ["demo"]}
        workflow = {"schema_version": 1, "id": "demo", "description": "Demo",
                    "stages": [{"id": "start", "outputs": [7]}]}
        with self.assertRaisesRegex(RigsmithError, "Invalid workflow outputs"):
            validate_profile_components(profile, lambda _: json.dumps(workflow).encode("utf-8"))

    def test_project_role_payloads_use_selected_release_and_bundled_paths(self):
        self.assertFalse((self.manager.root / "state.db").exists())
        prospective = self.manager.project_role_installation_inputs(self.project, "default", "pinned", self.release)
        self.assertEqual(len(prospective["files"]), 6)
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertFalse((self.manager.root / "state.db").exists())
        profiles = self.manager.profiles(self.release)
        changed = json.loads(json.dumps(profiles))
        changed["default"]["description"] += " changed"
        with patch.object(self.manager, "profiles", side_effect=[profiles, profiles, changed]):
            with self.assertRaisesRegex(RigsmithError, "profile changed"):
                self.manager.project_role_installation_inputs(self.project, "default")
        self.install(policy="pinned", release=self.release)
        db_before = (self.manager.root / "state.db").read_bytes()
        project_before = {p.relative_to(self.project): p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        payload = self.manager.project_role_payloads(self.project)
        self.assertEqual(payload["release"], self.release)
        self.assertEqual(payload["files"], prospective["files"])
        self.assertEqual(len(payload["files"]), 6)
        role = tomllib.loads(payload["files"][".codex/agents/harness-mgr.toml"].decode("utf-8"))
        self.assertEqual(role["name"], "harness-mgr")
        self.assertIn(self.release, role["developer_instructions"])
        self.assertIn("agents/harness-mgr/skills/harness-configuration-best-practices/SKILL.md",
                      role["developer_instructions"])
        self.assertEqual(payload, self.manager.project_role_payloads(self.project))
        self.assertFalse((self.project / ".codex").exists())
        self.assertEqual((self.manager.root / "state.db").read_bytes(), db_before)
        self.assertEqual({p.relative_to(self.project): p.read_bytes() for p in self.project.rglob("*") if p.is_file()},
                         project_before)

    def test_role_payloads_follow_effective_release_and_profile(self):
        self.install(policy="pinned", release=self.release)
        files = distribution_files(self.manager.release(self.release))
        role_path = "agents/solution-architect/instructions.md"
        files[role_path] += "\nUpdated cafÃ© role.\n".encode("utf-8")
        workflow_path = "workflows/feature-development.json"
        workflow = json.loads(files[workflow_path])
        workflow["description"] += " Updated workflow marker."
        files[workflow_path] = json.dumps(workflow, ensure_ascii=False).encode("utf-8")
        with patch("rigsmith.core.distribution_files", return_value=files):
            updated = self.manager.stage_release(self.manager.release(self.release))["version_hash"]
        self.manager.activate_release(updated)
        following = self.root / "following project"
        following.mkdir()
        wanted = self.manager.project_files(following, "default")
        self.manager.apply_project(following, wanted, self.manager.plan_project(following, wanted), set())

        destination = ".codex/agents/harness-solution-architect.toml"
        pinned = self.manager.project_role_payloads(self.project)
        current = self.manager.project_role_payloads(following)
        pinned_role = tomllib.loads(pinned["files"][destination].decode("utf-8"))["developer_instructions"]
        current_role = tomllib.loads(current["files"][destination].decode("utf-8"))["developer_instructions"]
        self.assertEqual((pinned["release"], current["release"]), (self.release, updated))
        self.assertNotIn("Updated cafÃ© role.", pinned_role)
        self.assertIn("Updated cafÃ© role.", current_role)
        self.assertNotIn("Updated workflow marker.",
                         self.manager.workflow_details(self.project, "feature-development")["workflow"]["description"])
        self.assertIn("Updated workflow marker.",
                      self.manager.workflow_details(following, "feature-development")["workflow"]["description"])

    def test_role_preview_detects_destination_and_declared_name_conflicts(self):
        root = self.project / ".codex" / "agents"
        root.mkdir(parents=True)
        existing = root / "personal.toml"
        original = b'name = "harness-solution-architect"\n'
        existing.write_bytes(original)
        other = root / "HARNESS-DEVELOPER.TOML"
        other.write_bytes(b'name = "unrelated"\n')
        first = preview_project_roles(self.manager, self.project, "default")
        actions = {action["name"]: action for action in first["actions"]}
        self.assertEqual(actions["harness-solution-architect"]["action"], "CONFLICT")
        self.assertIn("personal.toml", actions["harness-solution-architect"]["conflicts"][0])
        self.assertEqual(actions["harness-developer"]["action"], "CONFLICT")
        self.assertEqual(actions["harness-qa-engineer"]["action"], "CREATE")
        self.assertEqual(first, preview_project_roles(self.manager, self.project, "default"))
        self.assertEqual(existing.read_bytes(), original)
        self.assertFalse((self.project / ".rigsmith").exists())
        with patch.object(self.manager, "home", root / "nested"):
            with self.assertRaisesRegex(RigsmithError, "role roots overlap"):
                preview_project_roles(self.manager, self.project, "default")
        user_root = self.manager.home / ".codex" / "agents"
        user_root.mkdir(parents=True)
        user_role = user_root / "personal-qa.toml"
        user_role.write_text('name = "harness-qa-engineer"\n', encoding="utf-8")
        cross_scope = preview_project_roles(self.manager, self.project, "default")
        qa = next(action for action in cross_scope["actions"] if action["name"] == "harness-qa-engineer")
        self.assertEqual(qa["action"], "CONFLICT")
        self.assertIn("user file personal-qa.toml", qa["conflicts"][0])
        existing.write_bytes(original + b"# changed after review\n")
        self.assertNotEqual(cross_scope["revision"],
                            preview_project_roles(self.manager, self.project, "default")["revision"])
        (root / "unknown.toml").write_text("invalid = [", encoding="utf-8")
        blocked = preview_project_roles(self.manager, self.project, "default")
        self.assertTrue(all(action["action"] == "CONFLICT" for action in blocked["actions"]))

    @unittest.skipUnless(os.name == "nt", "Windows directory sharing is required")
    def test_discovery_holds_role_and_skill_directories_during_reads(self):
        from rigsmith import native_roles, native_skills, project_discovery

        role_root = self.project / ".codex" / "agents"
        role_root.mkdir(parents=True)
        (role_root / "foreign.toml").write_text('name = "foreign"\n', encoding="utf-8")
        skill_root = self.project / ".agents" / "skills" / "harness-ai-plans"
        (skill_root / "references").mkdir(parents=True)
        (skill_root / "SKILL.md").write_text('---\nname: harness-ai-plans\n---\n', encoding="utf-8")
        resource = skill_root / "references" / "example.txt"
        resource.write_text("foreign resource", encoding="utf-8")
        checked = []

        def deny_replacement(path, reader, directory, label):
            if path.name.casefold() == label.casefold():
                with self.assertRaises(PermissionError):
                    directory.rename(directory.with_name(directory.name + "-moved"))
                checked.append(label)
            return reader(path)

        role_reader = native_roles._read_checked_file
        skill_reader = project_discovery._read_checked_file
        destination_reader = native_skills._read_checked_file
        with patch.object(native_roles, "_read_checked_file", side_effect=lambda path, info:
                          deny_replacement(path, lambda item: role_reader(item, info), role_root, "foreign.toml")), \
             patch.object(project_discovery, "_read_checked_file", side_effect=lambda path, info:
                          deny_replacement(path, lambda item: skill_reader(item, info), skill_root, "SKILL.md")), \
             patch.object(native_skills, "_read_checked_file", side_effect=lambda path, info:
                          deny_replacement(path, lambda item: destination_reader(item, info), resource.parent, "example.txt")):
            preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.assertEqual(checked, ["foreign.toml", "SKILL.md", "example.txt"])

    @unittest.skipUnless(os.name == "nt", "Windows directory sharing is required")
    def test_discovery_rejects_directory_replaced_before_child_guard(self):
        from rigsmith import project_discovery

        folder = self.project / ".agents" / "skills" / "foreign"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text('---\nname: foreign\n---\n', encoding="utf-8")
        original_guard = project_discovery.guard_existing_directory
        replaced = []

        def replace_before_guard(path, **kwargs):
            if path == folder and not replaced:
                folder.rename(folder.with_name("foreign-old"))
                folder.mkdir()
                (folder / "SKILL.md").write_text('---\nname: replacement\n---\n', encoding="utf-8")
                replaced.append(True)
            return original_guard(path, **kwargs)

        with patch.object(project_discovery, "guard_existing_directory", side_effect=replace_before_guard):
            with self.assertRaisesRegex(RigsmithError, "directory changed during inspection"):
                preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        self.assertEqual(replaced, [True])

    @unittest.skipUnless(os.name == "nt", "Windows directory sharing is required")
    def test_discovery_rejects_missing_root_that_appears_during_inspection(self):
        original = self.manager.project_role_installation_inputs

        def create_root(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.project / ".codex").mkdir()
            return result

        with patch.object(self.manager, "project_role_installation_inputs", side_effect=create_root):
            with self.assertRaisesRegex(RigsmithError, "Native root appeared during inspection"):
                preview_project_roles(self.manager, self.project, "default")

    @unittest.skipUnless(os.name == "nt", "Windows junctions are required")
    def test_discovery_blocks_junctions_without_reading_their_targets(self):
        from rigsmith.native_paths import create_directory_exclusive, guard_existing_directory, set_directory_junction

        root = self.project / ".agents" / "skills"
        root.mkdir(parents=True)
        target = self.root / "foreign-target"
        target.mkdir()
        marker = target / "SKILL.md"
        marker.write_text('---\nname: foreign\n---\n', encoding="utf-8")
        with guard_existing_directory(root, allow_create=True) as parent:
            with create_directory_exclusive(parent, "foreign") as child:
                set_directory_junction(child, target)
        preview = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        entries = preview["skills"]["observed"][0]["entries"]
        self.assertEqual([(item["path"], item["kind"]) for item in entries], [("foreign", "uninspectable")])
        self.assertTrue(all(item["status"] == "CONFLICT" for item in preview["skills"]["actions"]))
        self.assertEqual(marker.read_text(encoding="utf-8"), '---\nname: foreign\n---\n')

    def test_fresh_project_preview_defaults_opt_out_and_shared_skill_conflicts(self):
        preview = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.assertTrue(preview["agents_enabled"])
        self.assertTrue(preview["skills_enabled"])
        self.assertEqual(len(preview["roles"]["actions"]), 6)
        self.assertEqual(len(preview["skills"]["actions"]), 8)
        self.assertIn("harness-skill-scanner", {action["name"] for action in preview["skills"]["actions"]})
        self.assertTrue(all(action["status"] == "CREATE" for action in preview["skills"]["actions"]))
        packages = verified_packages(self.manager, self.release)["packages"]
        for action in preview["skills"]["actions"]:
            expected = {name: digest(data) for name, data in packages[action["name"]].items()}
            self.assertEqual(action["desired"]["files"], expected)
        self.assertEqual(list(self.project.iterdir()), [])
        self.assertFalse((self.manager.root / "state.db").exists())

        without_agents = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        self.assertIsNone(without_agents["roles"])
        self.assertTrue(without_agents["skills_enabled"])
        without_skills = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        self.assertTrue(without_skills["agents_enabled"])
        self.assertIsNone(without_skills["skills"])
        router = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        self.assertIsNone(router["roles"])
        self.assertIsNone(router["skills"])
        no_client = preview_fresh_project(self.manager, self.project, "default", clients=[])
        self.assertIsNone(no_client["roles"])
        self.assertIsNone(preview_fresh_project(self.manager, self.project, "default", clients=["claude"])["skills"])
        with patch("rigsmith.project_discovery.codex_user_skill_root", return_value=self.project / ".agents" / "skills"):
            with self.assertRaisesRegex(RigsmithError, "skill roots overlap"):
                preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        with patch("rigsmith.project_discovery.codex_user_skill_root",
                   return_value=self.project / ".agents" / "skills" / "nested"):
            with self.assertRaisesRegex(RigsmithError, "skill roots overlap"):
                preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        with self.assertRaisesRegex(RigsmithError, "explicitly selected"):
            preview_fresh_project(self.manager, self.project, "default", clients=[], agents=True)

        foreign = self.project / ".agents" / "skills" / "different-folder" / "SKILL.md"
        foreign.parent.mkdir(parents=True)
        content = '---\nname: harness-ai-plans\ndescription: Existing user skill\n---\n'
        foreign.write_text(content, encoding="utf-8")
        conflict = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        action = next(item for item in conflict["skills"]["actions"] if item["name"] == "harness-ai-plans")
        self.assertEqual(action["status"], "CONFLICT")
        self.assertIn("different-folder/SKILL.md", action["discovery_conflicts"][0])
        self.assertEqual(foreign.read_text(encoding="utf-8"), content)
        self.assertNotEqual(preview["revision"], conflict["revision"])
        user_skill = self.manager.home / ".codex" / "skills" / "other" / "SKILL.md"
        user_skill.parent.mkdir(parents=True)
        user_content = '---\nname: versioning-semantic\ndescription: Existing user skill\n---\n'
        user_skill.write_text(user_content, encoding="utf-8")
        conflict = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        action = next(item for item in conflict["skills"]["actions"] if item["name"] == "versioning-semantic")
        self.assertEqual(action["status"], "CONFLICT")
        self.assertIn("user: other/SKILL.md", action["discovery_conflicts"][0])
        self.assertEqual(user_skill.read_text(encoding="utf-8"), user_content)
        (self.project / ".rigsmith").mkdir()
        with self.assertRaisesRegex(RigsmithError, "Existing project state"):
            preview_fresh_project(self.manager, self.project, "default", clients=["codex"])

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_preparation_persists_review_without_publishing(self):
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        self.assertEqual(prepared["state"], "prepared")
        self.assertEqual(prepared["reviewed_revision"], reviewed["revision"])
        pending = inspect_fresh_installs(self.manager)
        self.assertEqual([item["operation_id"] for item in pending], [prepared["operation_id"]])
        with self.manager.connect() as db:
            saved = db.execute("SELECT review_json FROM fresh_install_operations WHERE id=?",
                               (prepared["operation_id"],)).fetchone()[0]
        self.assertEqual(json.loads(saved), reviewed)
        self.assertEqual(list(self.project.iterdir()), [])
        wanted = self.manager.project_files(self.project, "default")
        plan = self.manager.plan_project(self.project, wanted)
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            self.manager.apply_project(self.project, wanted, plan, set())
        self.assertEqual(list(self.project.iterdir()), [])
        with self.assertRaisesRegex(RigsmithError, "already needs recovery"):
            prepare_fresh_install(self.manager, reviewed)

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_preparation_rejects_stale_or_conflicting_reviews(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        foreign = self.project / ".codex" / "agents" / "harness-developer.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "harness-developer"\n', encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            prepare_fresh_install(self.manager, reviewed)
        conflicting = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        with self.assertRaisesRegex(RigsmithError, "destinations have conflicts"):
            prepare_fresh_install(self.manager, conflicting)
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        self.assertEqual(foreign.read_text(encoding="utf-8"), 'name = "harness-developer"\n')

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_inspection_rejects_tampered_pending_review(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=[], router_only=True)
        prepared = prepare_fresh_install(self.manager, reviewed)
        with self.manager.connect() as db:
            db.execute("UPDATE fresh_install_operations SET review_json=? WHERE id=?",
                       ('{}', prepared["operation_id"]))
        with self.assertRaisesRegex(RigsmithError, "record is invalid"):
            inspect_fresh_installs(self.manager)

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_can_cancel_only_an_unstarted_review(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        prepared = prepare_fresh_install(self.manager, reviewed)
        foreign = self.project / "foreign.txt"
        foreign.write_bytes(b"foreign")
        result = cancel_unstarted_fresh_install(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "cancelled")
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        self.assertEqual(foreign.read_bytes(), b"foreign")

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_router_is_bound_but_not_reported_complete(self):
        from rigsmith.native_lifecycle import apply_native_action, plan_native_action, registration_status

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        prepared = prepare_fresh_install(self.manager, reviewed)
        result = install_reviewed_router(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "router_bound")
        self.assertTrue(result["project_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "router_bound")
        self.assertEqual(self.manager.project_status(self.project)["pending_first_installs"][0]["state"], "router_bound")
        self.assertEqual(registration_status(self.manager)["state"], "pending")
        recovery = self.manager.recover()
        self.assertEqual(recovery[0]["kind"], "first-install")
        self.assertEqual(recovery[0]["state"], "needs_review")
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            self.manager.activate_release(self.release)
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            self.manager.deactivate()
        with patch("rigsmith.core.subprocess.run") as command:
            with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
                self.manager.update("https://example.invalid/repository")
            command.assert_not_called()
        native = plan_native_action(self.manager, "publish", client="codex", scope="user", strategy="copy")
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            apply_native_action(self.manager, native)
        self.assertEqual({item.name for item in self.project.iterdir()}, {".rigsmith"})
        removal = self.manager.plan_project(self.project, None)
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            self.manager.apply_project(self.project, None, removal, set())
        with self.assertRaisesRegex(RigsmithError, "inspect recovery"):
            install_reviewed_router(self.manager, prepared["operation_id"])

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_router_interruption_remains_pending(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        prepared = prepare_fresh_install(self.manager, reviewed)
        with patch.object(self.manager, "_apply_project", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                install_reviewed_router(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "installing_router")
        self.assertEqual(list(self.project.iterdir()), [])
        with self.assertRaisesRegex(RigsmithError, "has started"):
            cancel_unstarted_fresh_install(self.manager, prepared["operation_id"])
        with self.assertRaisesRegex(RigsmithError, "inspect recovery"):
            install_reviewed_router(self.manager, prepared["operation_id"])
        result = recover_fresh_install_router(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "prepared")
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "prepared")

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_recovers_router_published_before_binding(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        prepared = prepare_fresh_install(self.manager, reviewed)
        with patch("rigsmith.project_discovery.bind_registered_preview", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                install_reviewed_router(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "installing_router")
        result = recover_fresh_install_router(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "router_bound")
        self.assertTrue(result["project_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "router_bound")
        self.assertEqual({item.name for item in self.project.iterdir()}, {".rigsmith"})

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_publishes_reviewed_complete_skill_packages(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        result = publish_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "skills_published")
        self.assertTrue(result["intent_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "skills_published")
        root = self.project / ".agents" / "skills"
        for action in reviewed["skills"]["actions"]:
            actual = {path.relative_to(root / action["name"]).as_posix(): digest(path.read_bytes())
                      for path in (root / action["name"]).rglob("*") if path.is_file()}
            self.assertEqual(actual, action["desired"]["files"])
        self.assertFalse((self.project / ".codex").exists())

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_skill_publication_interruption_stays_pending(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        with patch("rigsmith.native_skills.apply_registration", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_skills")
        self.assertFalse((self.project / ".agents").exists())
        recovered = recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(recovered["state"], "router_bound")

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_recovers_fully_published_skills_before_stage_commit(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        with patch("rigsmith.project_discovery._verify_first_install_skills", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_skills")
        recovered = recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(recovered["state"], "skills_published")
        self.assertTrue(recovered["intent_id"])

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_recovers_partially_published_skills(self):
        from rigsmith import native_skills

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        original = native_skills._publish_prepared_create
        calls = []

        def interrupt_second(manager, operation_id):
            calls.append(operation_id)
            if len(calls) == 2:
                raise RuntimeError("interrupted")
            return original(manager, operation_id)

        with patch.object(native_skills, "_publish_prepared_create", side_effect=interrupt_second):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        result = recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "skills_published")
        self.assertTrue(result["intent_id"])
        root = self.project / ".agents" / "skills"
        for action in reviewed["skills"]["actions"]:
            actual = {path.relative_to(root / action["name"]).as_posix(): digest(path.read_bytes())
                      for path in (root / action["name"]).rglob("*") if path.is_file()}
            self.assertEqual(actual, action["desired"]["files"])

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_recovers_identity_recorded_skill_publication(self):
        from rigsmith import native_skills

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        original = native_skills._set_prepared_after
        interrupted = []

        def interrupt_after_identity(manager, operation_id, previous, after):
            result = original(manager, operation_id, previous, after)
            if after.get("phase") == "publishing" and "installed_identity" in after and not interrupted:
                interrupted.append(operation_id)
                raise RuntimeError("interrupted after identity")
            return result

        with patch.object(native_skills, "_set_prepared_after", side_effect=interrupt_after_identity):
            with self.assertRaisesRegex(RuntimeError, "interrupted after identity"):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(len(interrupted), 1)
        result = recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "skills_published")
        root = self.project / ".agents" / "skills"
        for action in reviewed["skills"]["actions"]:
            actual = {path.relative_to(root / action["name"]).as_posix(): digest(path.read_bytes())
                      for path in (root / action["name"]).rglob("*") if path.is_file()}
            self.assertEqual(actual, action["desired"]["files"])
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM native_skill_operations WHERE state='cancelled'").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_preserves_unrecorded_skill_publication_identity(self):
        from rigsmith import native_skills

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        original = native_skills._set_prepared_after
        interrupted = []

        def interrupt_before_identity(manager, operation_id, previous, after):
            result = original(manager, operation_id, previous, after)
            if after.get("phase") == "publishing" and "installed_identity" not in after and not interrupted:
                interrupted.append(operation_id)
                raise RuntimeError("interrupted before identity")
            return result

        with patch.object(native_skills, "_set_prepared_after", side_effect=interrupt_before_identity):
            with self.assertRaisesRegex(RuntimeError, "interrupted before identity"):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        with self.manager.connect() as db:
            row = db.execute("SELECT before_state, after_state FROM native_skill_operations WHERE id=?",
                             (interrupted[0],)).fetchone()
        before, after = json.loads(row[0]), json.loads(row[1])
        stage = Path(before["parent"]).parent / after["staging_leaf"]
        original_files = {path.relative_to(stage).as_posix(): digest(path.read_bytes())
                          for path in stage.rglob("*") if path.is_file()}
        with self.assertRaisesRegex(RigsmithError, "requires native recovery"):
            recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual({path.relative_to(stage).as_posix(): digest(path.read_bytes())
                          for path in stage.rglob("*") if path.is_file()}, original_files)
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_skills")

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_skill_recovery_rejects_changed_journal(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        with patch("rigsmith.native_skills._publish_prepared_create", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        with self.manager.connect() as db:
            row = db.execute("SELECT id, after_state FROM native_skill_operations WHERE state='prepared' LIMIT 1").fetchone()
            after = json.loads(row[1])
            after["desired"]["files"]["SKILL.md"] = "0" * 64
            db.execute("UPDATE native_skill_operations SET after_state=? WHERE id=?", (json.dumps(after), row[0]))
        with self.assertRaisesRegex(RigsmithError, "differs from the recorded review"):
            recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_skills")
        self.assertFalse((self.project / ".agents").exists())

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_skill_recovery_preserves_recorded_stage(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        with patch("rigsmith.native_skills._publish_prepared_create", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                publish_first_install_skills(self.manager, prepared["operation_id"])
        with self.manager.connect() as db:
            rows = db.execute("SELECT id, before_state, after_state FROM native_skill_operations "
                              "WHERE state='prepared'").fetchall()
            row = rows[-1]
            before, after = json.loads(row[1]), json.loads(row[2])
            stage = Path(before["parent"]).parent / after["staging_leaf"]
            stage.mkdir(parents=True)
            marker = stage / "foreign"
            marker.write_bytes(b"preserve")
            after["stage_identity"] = [1, 2, 3]
            db.execute("UPDATE native_skill_operations SET after_state=? WHERE id=?", (json.dumps(after), row[0]))
        with self.assertRaisesRegex(RigsmithError, "requires native recovery"):
            recover_first_install_skills(self.manager, prepared["operation_id"])
        self.assertEqual(marker.read_bytes(), b"preserve")
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_skills")
        self.assertFalse(any((self.project / ".agents").rglob("SKILL.md")))

    @unittest.skipUnless(os.name == "nt", "Windows native role publication is required")
    def test_first_install_publishes_reviewed_roles_with_skills_disabled(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        result = publish_first_install_roles(self.manager, prepared["operation_id"])
        self.assertEqual(result["state"], "roles_published")
        self.assertEqual(len(result["role_operations"]), len(reviewed["roles"]["actions"]))
        for action in reviewed["roles"]["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])
        self.assertFalse((self.project / ".agents").exists())
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "roles_published")
        self.assertTrue(inspect_fresh_installs(self.manager)[0]["can_resume"])
        self.assertTrue(resume_first_install(self.manager, prepared["operation_id"])["complete"])
        choices = self.manager.project_status(self.project)["discovery_choices"]
        self.assertTrue(choices["agents_enabled"])
        self.assertFalse(choices["skills_enabled"])
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        with self.assertRaisesRegex(RigsmithError, "not found"):
            resume_first_install(self.manager, prepared["operation_id"])

    @unittest.skipUnless(os.name == "nt", "Windows native role publication is required")
    def test_first_install_finalization_rejects_replaced_role_with_identical_bytes(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        operation_id = prepared["operation_id"]
        install_reviewed_router(self.manager, operation_id)
        publish_first_install_skills(self.manager, operation_id)
        publish_first_install_roles(self.manager, operation_id)
        role = self.project / reviewed["roles"]["actions"][0]["path"]
        original = role.read_bytes()
        replacement = role.with_suffix(".replacement")
        replacement.write_bytes(original)
        replacement.replace(role)
        with self.assertRaises(RigsmithError):
            resume_first_install(self.manager, operation_id)
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "roles_published")
        self.assertIsNone(self.manager.project_status(self.project)["discovery_choices"])
        self.assertEqual(role.read_bytes(), original)

    @unittest.skipUnless(os.name == "nt", "Windows native role publication is required")
    def test_first_install_recovers_unstarted_role_publication(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        with patch("rigsmith.native_role_lifecycle.prepare_role_operations", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish_first_install_roles(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_roles")
        self.assertEqual(recover_first_install_roles(self.manager, prepared["operation_id"])["state"], "skills_published")

    @unittest.skipUnless(os.name == "nt", "Windows native role publication is required")
    def test_first_install_recovers_completed_roles_before_stage_commit(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        with patch("rigsmith.project_discovery._verify_first_install_roles", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish_first_install_roles(self.manager, prepared["operation_id"])
        self.assertEqual(recover_first_install_roles(self.manager, prepared["operation_id"])["state"], "roles_published")
        self.assertTrue(resume_first_install(self.manager, prepared["operation_id"])["complete"])
        self.assertEqual(inspect_fresh_installs(self.manager), [])

    @unittest.skipUnless(os.name == "nt", "Windows native role publication is required")
    def test_first_install_recovers_prepared_role_batch(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        with patch("rigsmith.native_role_lifecycle.stage_prepared_role_create", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                publish_first_install_roles(self.manager, prepared["operation_id"])
        self.assertEqual(recover_first_install_roles(self.manager, prepared["operation_id"])["state"], "roles_published")
        for action in reviewed["roles"]["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])

    @unittest.skipUnless(os.name == "nt", "Windows native role publication is required")
    def test_first_install_recovery_rejects_tampered_role_batch(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        with patch("rigsmith.native_role_lifecycle.stage_prepared_role_create", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                publish_first_install_roles(self.manager, prepared["operation_id"])
        with self.manager.connect() as db:
            row = db.execute("SELECT id, before_state FROM native_role_operations WHERE state='prepared' LIMIT 1").fetchone()
            before = json.loads(row[1])
            before["after"] = "0" * 64
            db.execute("UPDATE native_role_operations SET before_state=? WHERE id=?", (json.dumps(before), row[0]))
        with self.assertRaisesRegex(RigsmithError, "differs from the recorded review"):
            recover_first_install_roles(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "publishing_roles")
        self.assertFalse((self.project / ".codex").exists())

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_publishes_both_reviewed_categories(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        skills = publish_first_install_skills(self.manager, prepared["operation_id"])
        roles = publish_first_install_roles(self.manager, prepared["operation_id"])
        self.assertTrue(skills["intent_id"])
        self.assertEqual(roles["state"], "roles_published")
        self.assertEqual(len(roles["role_operations"]), len(reviewed["roles"]["actions"]))
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "roles_published")
        self.assertTrue((self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md").is_file())
        self.assertTrue((self.project / ".codex" / "agents" / "harness-developer.toml").is_file())
        role = self.project / ".codex" / "agents" / "rs-documentation.toml"
        self.assertEqual(tomllib.loads(role.read_text(encoding="utf-8"))["name"], "rs-documentation")

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_router_only_keeps_native_roots_absent(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        self.assertIsNone(publish_first_install_skills(self.manager, prepared["operation_id"])["intent_id"])
        self.assertEqual(publish_first_install_roles(self.manager, prepared["operation_id"])["role_operations"], [])
        self.assertEqual({item.name for item in self.project.iterdir()}, {".rigsmith"})

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_router_only_finalization_rejects_changed_router(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        publish_first_install_roles(self.manager, prepared["operation_id"])
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        router.write_bytes(b"changed")
        with self.assertRaises(RigsmithError):
            resume_first_install(self.manager, prepared["operation_id"])
        self.assertEqual(router.read_bytes(), b"changed")
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "roles_published")

    @unittest.skipUnless(os.name == "nt", "Windows identity verification is required")
    def test_first_install_router_only_choices_follow_verified_relocation(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        result = apply_reviewed_first_install(self.manager, reviewed)
        self.assertTrue(result["complete"])
        moved = self.root / "moved-project"
        self.project.rename(moved)
        preview = self.manager.plan_relocation(self.project, moved)
        self.assertEqual(preview["discovery_choices"][0], result["project_id"])
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET router_only=0 WHERE project_id=?", (result["project_id"],))
        with self.assertRaisesRegex(RigsmithError, "changed since the preview"):
            self.manager.apply_relocation(preview, confirmed=True)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET router_only=1 WHERE project_id=?", (result["project_id"],))
        preview = self.manager.plan_relocation(self.project, moved)
        self.manager.apply_relocation(preview, confirmed=True)
        self.assertTrue(self.manager.project_status(moved)["discovery_choices"]["router_only"])
        with self.manager.connect() as db:
            choice = db.execute("SELECT project_path, clients, router_only FROM project_discovery_choices "
                                "WHERE project_id=?", (result["project_id"],)).fetchone()
        self.assertEqual((choice[0], json.loads(choice[1]), choice[2]), (str(moved.resolve()), ["codex"], 1))
        self.manager.apply_project(moved, None, self.manager.plan_project(moved, None), set())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_discovery_choices").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows identity verification is required")
    def test_first_install_pending_blocks_project_relocation(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        moved = self.root / "moved-project"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            self.manager.plan_relocation(self.project, moved)
        with self.assertRaisesRegex(RigsmithError, "first-install operation needs recovery"):
            self.manager.forget_missing_project(self.project)
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "router_bound")

    @unittest.skipUnless(os.name == "nt", "Windows identity verification is required")
    def test_first_install_router_only_choices_are_forgotten_without_touching_moved_files(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        result = apply_reviewed_first_install(self.manager, reviewed)
        moved = self.root / "moved-project"
        self.project.rename(moved)
        router = moved / ".rigsmith" / "RIGSMITH.md"
        before = router.read_bytes()
        self.manager.forget_missing_project(self.project)
        self.assertEqual(router.read_bytes(), before)
        with self.manager.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM project_discovery_choices WHERE project_id=?",
                                         (result["project_id"],)).fetchone())

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_cli_reports_and_resumes_pending_stages(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        prepared = prepare_fresh_install(self.manager, reviewed)

        def invoke(*arguments):
            output = io.StringIO()
            with patch("sys.stdout", output):
                code = run(parser().parse_args(["--home", str(self.manager.home), "first-install", *arguments]))
            self.assertEqual(code, 0)
            return json.loads(output.getvalue())

        self.assertEqual(invoke("status")[0]["state"], "prepared")
        for expected in ("router_bound", "skills_published", "roles_published"):
            self.assertEqual(invoke("resume", prepared["operation_id"])["state"], expected)
        self.assertEqual(invoke("status")[0]["state"], "roles_published")
        self.assertEqual(invoke("resume", prepared["operation_id"])["state"], "completed")
        self.assertEqual(invoke("status"), [])

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_cli_preview_and_reviewed_apply(self):
        selection = ["--project", str(self.project), "--client", "codex", "--router-only"]
        output = io.StringIO()
        with patch("sys.stdout", output):
            self.assertEqual(run(parser().parse_args(["--home", str(self.manager.home), "plan", *selection])), 0)
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        self.assertIn(reviewed["revision"], output.getvalue())
        self.assertEqual(list(self.project.iterdir()), [])
        with patch("sys.stdout", io.StringIO()):
            with self.assertRaisesRegex(RigsmithError, "current reviewed"):
                run(parser().parse_args(["--home", str(self.manager.home), "install", *selection,
                                         "--apply", "--discovery-revision", "stale"]))
        self.assertEqual(list(self.project.iterdir()), [])
        output = io.StringIO()
        with patch("sys.stdout", output):
            code = run(parser().parse_args(["--home", str(self.manager.home), "install", *selection,
                                            "--apply", "--discovery-revision", reviewed["revision"]]))
        self.assertEqual(code, 0)
        self.assertIn('"state": "completed"', output.getvalue())
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        self.assertEqual({item.name for item in self.project.iterdir()}, {".rigsmith"})
        with self.manager.connect() as db:
            choice = db.execute("SELECT clients, agents_enabled, skills_enabled, router_only "
                                "FROM project_discovery_choices WHERE project_path=?", (str(self.project.resolve()),)).fetchone()
        self.assertEqual((json.loads(choice[0]), *choice[1:]), (["codex"], 0, 0, 1))
        status = self.manager.project_status(self.project)["discovery_choices"]
        self.assertEqual((status["clients"], status["agents_enabled"], status["skills_enabled"], status["router_only"]),
                         (["codex"], False, False, True))
        wanted = self.manager.project_files(self.project, "default")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_discovery_choices").fetchone()[0], 1)
        with patch("sys.stdout", io.StringIO()):
            with self.assertRaisesRegex(RigsmithError, "Existing project state requires"):
                run(parser().parse_args(["--home", str(self.manager.home), "install", "--project",
                                         str(self.project), "--client", "codex"]))
        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM project_discovery_choices").fetchone()[0], 0)

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_cli_applies_codex_default_publication(self):
        selection = ["--project", str(self.project), "--client", "codex"]
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        with patch("sys.stdout", io.StringIO()):
            code = run(parser().parse_args(["--home", str(self.manager.home), "install", *selection,
                                            "--apply", "--discovery-revision", reviewed["revision"]]))
        self.assertEqual(code, 0)
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        choices = self.manager.project_status(self.project)["discovery_choices"]
        self.assertEqual(choices["reviewed_revision"], reviewed["revision"])
        self.assertTrue(choices["agents_enabled"])
        self.assertTrue(choices["skills_enabled"])
        role = self.project / reviewed["roles"]["actions"][0]["path"]
        identity = role.stat().st_ino
        replayed = apply_reviewed_first_install(self.manager, reviewed)
        self.assertTrue(replayed["complete"])
        self.assertEqual(role.stat().st_ino, identity)
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        for action in reviewed["roles"]["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])
        root = self.project / ".agents" / "skills"
        for action in reviewed["skills"]["actions"]:
            actual = {path.relative_to(root / action["name"]).as_posix(): digest(path.read_bytes())
                      for path in (root / action["name"]).rglob("*") if path.is_file()}
            self.assertEqual(actual, action["desired"]["files"])

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_cli_preserves_independent_disabled_choices(self):
        selection = ["--project", str(self.project), "--client", "codex", "--no-agents", "--no-skills"]
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"],
                                         agents=False, skills=False)
        with patch("sys.stdout", io.StringIO()):
            code = run(parser().parse_args(["--home", str(self.manager.home), "install", *selection,
                                            "--apply", "--discovery-revision", reviewed["revision"]]))
        self.assertEqual(code, 0)
        choices = self.manager.project_status(self.project)["discovery_choices"]
        self.assertEqual((choices["agents_enabled"], choices["skills_enabled"], choices["router_only"]),
                         (False, False, False))
        self.assertFalse((self.project / ".codex").exists())
        self.assertFalse((self.project / ".agents").exists())

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_skills_only_finishes_and_reconciles_profile_and_uninstall(self):
        from rigsmith.native_lifecycle import registration_status

        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        result = apply_reviewed_first_install(self.manager, reviewed)
        self.assertTrue(result["complete"])
        choices = self.manager.project_status(self.project)["discovery_choices"]
        self.assertEqual((choices["agents_enabled"], choices["skills_enabled"]), (False, True))
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        self.assertEqual(registration_status(self.manager)["state"], "synchronized")
        root = self.project / ".agents" / "skills"
        self.assertTrue((root / "versioning-semantic" / "SKILL.md").is_file())
        foreign = root / "independent" / "SKILL.md"
        foreign.parent.mkdir()
        foreign.write_bytes(b"---\nname: independent\n---\n")
        updated = dict(profile, skills=["versioning-semantic", "harness-ai-plans"])
        self.manager.save_profile(updated)
        self.assertTrue((root / "harness-ai-plans" / "SKILL.md").is_file())
        self.assertEqual(registration_status(self.manager)["state"], "synchronized")
        plan = self.manager.plan_project(self.project, None)
        self.assertTrue(self.manager.apply_project(self.project, None, plan, set())["complete"])
        self.assertFalse((root / "versioning-semantic").exists())
        self.assertFalse((root / "harness-ai-plans").exists())
        self.assertEqual(foreign.read_bytes(), b"---\nname: independent\n---\n")

    @unittest.skipUnless(os.name == "nt", "Windows native skill publication is required")
    def test_first_install_skills_only_finalization_rejects_transient_user_scope(self):
        from rigsmith import project_discovery

        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        publish_first_install_roles(self.manager, prepared["operation_id"])
        original = project_discovery._verify_first_install_skills
        transient = self.manager.home / ".codex" / "skills" / "foreign" / "SKILL.md"

        def transient_user_scope(*args):
            verified = original(*args)
            transient.parent.mkdir(parents=True)
            transient.write_bytes(b"---\nname: foreign\n---\n")
            transient.unlink()
            transient.parent.rmdir()
            transient.parent.parent.rmdir()
            transient.parent.parent.parent.rmdir()
            return verified

        with patch.object(project_discovery, "_verify_first_install_skills", side_effect=transient_user_scope):
            with self.assertRaisesRegex(RigsmithError, "Directory changed"):
                resume_first_install(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "roles_published")
        self.assertIsNone(self.manager.project_status(self.project)["discovery_choices"])

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_follows_release_rollback_and_relocation(self):
        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        result = apply_reviewed_first_install(self.manager, reviewed)
        self.assertTrue(result["complete"])
        skill = self.project / ".agents" / "skills" / "versioning-semantic" / "SKILL.md"
        original = skill.read_bytes()
        files = distribution_files(SOURCE_ROOT)
        files["skills/versioning-semantic/SKILL.md"] += b"\nRelease transition marker.\n"
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(SOURCE_ROOT)["version_hash"]
        self.manager.activate_release(candidate)
        self.assertEqual(skill.read_bytes(), files["skills/versioning-semantic/SKILL.md"])
        self.manager.activate_release(self.release)
        self.assertEqual(skill.read_bytes(), original)
        moved = self.root / "moved-skills-project"
        self.project.rename(moved)
        relocation = self.manager.plan_relocation(self.project, moved)
        self.manager.apply_relocation(relocation, confirmed=True)
        self.assertEqual((moved / ".agents" / "skills" / "versioning-semantic" / "SKILL.md").read_bytes(), original)
        self.assertTrue(self.manager.project_status(moved)["discovery_choices"]["skills_enabled"])
        self.assertTrue(self.manager.apply_project(moved, None, self.manager.plan_project(moved, None), set())["complete"])
        self.assertFalse((moved / ".agents" / "skills" / "versioning-semantic").exists())

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_respects_pin_and_unpin(self):
        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"],
                                         policy="pinned", release_id=self.release, agents=False)
        self.assertTrue(apply_reviewed_first_install(self.manager, reviewed)["complete"])
        skill = self.project / ".agents" / "skills" / "versioning-semantic" / "SKILL.md"
        original = skill.read_bytes()
        files = distribution_files(SOURCE_ROOT)
        files["skills/versioning-semantic/SKILL.md"] += b"\nPinned release marker.\n"
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(SOURCE_ROOT)["version_hash"]
        self.manager.activate_release(candidate)
        self.assertEqual(skill.read_bytes(), original)
        wanted, _ = self.manager.installation_inputs(self.project, "skills-only", "follow")
        self.assertTrue(self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())["complete"])
        self.assertEqual(skill.read_bytes(), files["skills/versioning-semantic/SKILL.md"])
        wanted, _ = self.manager.installation_inputs(self.project, "skills-only", "pinned", self.release)
        self.assertTrue(self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())["complete"])
        self.assertEqual(skill.read_bytes(), original)
        self.assertTrue(self.manager.project_status(self.project)["discovery_choices"]["skills_enabled"])

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_survives_deactivation_and_reactivation(self):
        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        result = apply_reviewed_first_install(self.manager, reviewed)
        self.assertTrue(result["complete"])
        skill = self.project / ".agents" / "skills" / "versioning-semantic" / "SKILL.md"
        original = skill.read_bytes()
        self.manager.deactivate()
        self.assertFalse(skill.exists())
        self.manager.activate_release(self.release)
        self.assertEqual(skill.read_bytes(), original)
        self.assertTrue(self.manager.project_status(self.project)["discovery_choices"]["skills_enabled"])

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_recovers_interrupted_deactivation(self):
        from rigsmith import native_lifecycle

        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        self.assertTrue(apply_reviewed_first_install(self.manager, reviewed)["complete"])
        skill = self.project / ".agents" / "skills" / "versioning-semantic" / "SKILL.md"
        original_skill = skill.read_bytes()
        original_write = native_lifecycle.atomic_write

        def interrupt_after_pointer(path, data):
            if path.name == "native-release-status.json":
                raise OSError("interrupted after deactivation")
            return original_write(path, data)

        with patch.object(native_lifecycle, "atomic_write", side_effect=interrupt_after_pointer):
            with self.assertRaisesRegex(OSError, "interrupted after deactivation"):
                self.manager.deactivate()
        self.assertFalse((self.manager.root / "active.json").exists())
        self.manager.recover()
        self.manager.activate_release(self.release)
        self.assertEqual(skill.read_bytes(), original_skill)
        self.assertTrue(self.manager.project_status(self.project)["discovery_choices"]["skills_enabled"])

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_deactivation_rejects_changed_choices(self):
        from rigsmith.native_lifecycle import plan_release_transition

        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        installed = apply_reviewed_first_install(self.manager, reviewed)
        preview = plan_release_transition(self.manager, self.release, deactivate=True)
        with self.manager.connect() as db:
            db.execute("UPDATE project_discovery_choices SET skills_enabled=0 WHERE project_id=?", (installed["project_id"],))
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            self.manager.deactivate(native_preview=preview)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertTrue((self.project / ".agents" / "skills" / "versioning-semantic" / "SKILL.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_reports_new_user_scope_collision(self):
        from rigsmith.native_lifecycle import registration_status

        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        self.assertTrue(apply_reviewed_first_install(self.manager, reviewed)["complete"])
        foreign = self.manager.home / ".codex" / "skills" / "other" / "SKILL.md"
        foreign.parent.mkdir(parents=True)
        foreign.write_bytes(b"---\nname: versioning-semantic\n---\n")
        status = registration_status(self.manager)
        self.assertEqual(status["state"], "out_of_sync")
        self.assertIn("user scope", status["preview"]["entries"][0]["conflicts"][0])
        with self.assertRaisesRegex(RigsmithError, "conflicts block"):
            self.manager.activate_release(self.release)
        self.assertEqual(foreign.read_bytes(), b"---\nname: versioning-semantic\n---\n")
        self.assertTrue((self.project / ".agents" / "skills" / "versioning-semantic" / "SKILL.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows native skill lifecycle is required")
    def test_first_install_skills_only_release_detects_transient_user_scope(self):
        from rigsmith import native_lifecycle

        profile = {"id": "skills-only", "description": "Skills only", "agents": [],
                   "skills": ["versioning-semantic"], "standards": [], "workflows": []}
        self.manager.save_profile(profile)
        reviewed = preview_fresh_project(self.manager, self.project, "skills-only", clients=["codex"], agents=False)
        self.assertTrue(apply_reviewed_first_install(self.manager, reviewed)["complete"])
        files = distribution_files(SOURCE_ROOT)
        files["skills/versioning-semantic/SKILL.md"] += b"\nUser scope race marker.\n"
        with patch("rigsmith.core.distribution_files", return_value=files):
            candidate = self.manager.stage_release(SOURCE_ROOT)["version_hash"]
        original = native_lifecycle.apply_registration
        foreign = self.manager.home / ".codex" / "skills" / "foreign" / "SKILL.md"

        def introduce_transient(manager, registration):
            result = original(manager, registration)
            foreign.parent.mkdir(parents=True)
            foreign.write_bytes(b"---\nname: foreign\n---\n")
            foreign.unlink()
            foreign.parent.rmdir()
            foreign.parent.parent.rmdir()
            foreign.parent.parent.parent.rmdir()
            return result

        with patch.object(native_lifecycle, "apply_registration", side_effect=introduce_transient):
            with self.assertRaisesRegex(RigsmithError, "Directory changed"):
                self.manager.activate_release(candidate)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertIsNotNone(native_lifecycle.pending_transition(self.manager))
        self.manager.recover()
        self.assertEqual(self.manager.active()["release"], candidate)
        self.assertIsNone(native_lifecycle.pending_transition(self.manager))

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_dashboard_reports_and_resumes_pending_stage(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        prepared = prepare_fresh_install(self.manager, reviewed)
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        status = json.loads(opener.open(base + "/api/native/status").read())
        self.assertEqual(status["state"], "pending")
        self.assertEqual(status["first_installs"][0]["operation_id"], prepared["operation_id"])

        def post(payload):
            request = urllib.request.Request(base + "/api/first-install/resume", data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        with self.assertRaises(urllib.error.HTTPError) as error:
            post({"id": prepared["operation_id"]})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        result = post({"id": prepared["operation_id"], "confirmed": True})
        self.assertEqual(result["state"], "router_bound")
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "router_bound")

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_dashboard_preview_and_reviewed_apply(self):
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        selection = {"operation": "install", "project": str(self.project), "profile": "default",
                     "clients": ["codex"], "skills": False}
        preview = post("/api/plan", selection)
        self.assertTrue(preview["first_install"]["agents_enabled"])
        self.assertFalse(preview["first_install"]["skills_enabled"])
        self.assertEqual(len(preview["first_install"]["roles"]["actions"]), 6)
        foreign = self.project / ".codex" / "agents" / "foreign.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "foreign"\n', encoding="utf-8")
        with self.assertRaises(urllib.error.HTTPError) as error:
            post("/api/apply", {"id": preview["id"], "preserve": []})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertEqual(foreign.read_text(encoding="utf-8"), 'name = "foreign"\n')
        self.assertFalse((self.project / ".rigsmith").exists())
        foreign.unlink()
        foreign.parent.rmdir()
        foreign.parent.parent.rmdir()
        preview = post("/api/plan", {**selection, "router_only": True})
        result = post("/api/apply", {"id": preview["id"], "preserve": []})
        self.assertTrue(result["complete"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(inspect_fresh_installs(self.manager), [])

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_legacy_enrollment_recovers_without_rewriting_router(self):
        self.install()
        settings = self.project / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        identity = settings.stat().st_ino
        reviewed = preview_legacy_enrollment(self.manager, self.project, "default", clients=["codex"], skills=False)
        settings.write_bytes(original + b" ")
        with self.assertRaisesRegex(RigsmithError, "Project files do not match"):
            apply_reviewed_first_install(self.manager, reviewed)
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        settings.write_bytes(original)
        with patch("rigsmith.project_discovery.publish_first_install_skills", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                apply_reviewed_first_install(self.manager, reviewed)
        pending, = inspect_fresh_installs(self.manager)
        self.assertEqual(pending["state"], "router_bound")
        for _ in range(4):
            if resume_first_install(self.manager, pending["operation_id"]).get("complete"):
                break
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        self.assertTrue(apply_reviewed_first_install(self.manager, reviewed)["complete"])
        self.assertEqual((settings.stat().st_ino, settings.read_bytes()), (identity, original))
        self.assertEqual(len(list((self.project / ".codex/agents").glob("*.toml"))), 6)
        self.assertFalse((self.project / ".agents").exists())
        with self.assertRaisesRegex(RigsmithError, "choices already exist"):
            preview_legacy_enrollment(self.manager, self.project, "default", clients=["codex"])

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_dashboard_applies_codex_default_publication(self):
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        preview = post("/api/plan", {"operation": "install", "project": str(self.project),
                                     "profile": "default", "clients": ["codex"]})
        reviewed = preview["first_install"]
        self.assertIsNone(reviewed["publication_notice"])
        result = post("/api/apply", {"id": preview["id"], "preserve": []})
        self.assertTrue(result["complete"])
        self.assertEqual(result["state"], "completed")
        self.assertEqual(inspect_fresh_installs(self.manager), [])
        self.assertEqual(self.manager.project_status(self.project)["discovery_choices"]["reviewed_revision"],
                         reviewed["revision"])
        for action in reviewed["roles"]["actions"]:
            self.assertEqual(digest((self.project / action["path"]).read_bytes()), action["after"])
        root = self.project / ".agents" / "skills"
        for action in reviewed["skills"]["actions"]:
            actual = {path.relative_to(root / action["name"]).as_posix(): digest(path.read_bytes())
                      for path in (root / action["name"]).rglob("*") if path.is_file()}
            self.assertEqual(actual, action["desired"]["files"])

    @unittest.skipUnless(os.name == "nt", "Windows native publication is required")
    def test_first_install_rejects_role_collision_added_after_review(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], skills=False)
        prepared = prepare_fresh_install(self.manager, reviewed)
        install_reviewed_router(self.manager, prepared["operation_id"])
        publish_first_install_skills(self.manager, prepared["operation_id"])
        foreign = self.manager.home / ".codex" / "agents" / "harness-developer.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "harness-developer"\n', encoding="utf-8")
        with self.assertRaises(RigsmithError):
            publish_first_install_roles(self.manager, prepared["operation_id"])
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "skills_published")
        self.assertEqual(foreign.read_text(encoding="utf-8"), 'name = "harness-developer"\n')
        self.assertFalse((self.project / ".codex").exists())

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_first_install_recovery_preserves_partial_router(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        prepared = prepare_fresh_install(self.manager, reviewed)
        with patch.object(self.manager, "_apply_project", side_effect=RuntimeError("interrupted")):
            with self.assertRaises(RuntimeError):
                install_reviewed_router(self.manager, prepared["operation_id"])
        config = self.project / ".rigsmith"
        config.mkdir()
        foreign = config / "project.json"
        foreign.write_bytes(b"foreign")
        with self.assertRaises(RigsmithError):
            recover_fresh_install_router(self.manager, prepared["operation_id"])
        self.assertEqual(foreign.read_bytes(), b"foreign")
        self.assertEqual(inspect_fresh_installs(self.manager)[0]["state"], "installing_router")

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_reviewed_fresh_preview_binds_to_registered_project_without_publication(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        with self.assertRaisesRegex(RigsmithError, "identity is unavailable"):
            bind_registered_preview(self.manager, reviewed)
        self.install()
        database = self.manager.root / "state.db"
        before = database.read_bytes()
        bound = bind_registered_preview(self.manager, reviewed)
        self.assertTrue(bound["project_id"])
        self.assertEqual(bound["reviewed_revision"], reviewed["revision"])
        registration = bound["skills_registration"]
        self.assertEqual(registration["project_id"], bound["project_id"])
        self.assertEqual(registration["release"], reviewed["installation"]["release"])
        self.assertEqual(set(registration["skills"]), {item["name"] for item in reviewed["skills"]["actions"]})
        self.assertTrue(all(item["status"] == "CREATE" for item in registration["preview"]["actions"]))
        self.assertFalse((self.project / ".agents").exists())
        self.assertFalse((self.project / ".codex").exists())
        self.assertEqual(database.read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_rejects_changed_destinations_and_project_receipts(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.install()
        foreign = self.project / ".codex" / "agents" / "foreign.toml"
        foreign.parent.mkdir(parents=True)
        foreign.write_text('name = "foreign"\n', encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "changed since preview"):
            bind_registered_preview(self.manager, reviewed)
        foreign.unlink()
        foreign.parent.rmdir()
        foreign.parent.parent.rmdir()
        settings = self.project / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        settings.write_bytes(original + b" ")
        with self.assertRaisesRegex(RigsmithError, "files do not match"):
            bind_registered_preview(self.manager, reviewed)
        self.assertEqual(settings.read_bytes(), original + b" ")

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_rejects_unverified_identity_and_tampered_review(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.install()
        changed = dict(reviewed, agents_enabled=False)
        with self.assertRaisesRegex(RigsmithError, "revision"):
            bind_registered_preview(self.manager, changed)
        with self.manager.connect() as db:
            db.execute("UPDATE project_identities SET valid=0 WHERE path=?", (str(self.project.resolve()),))
        with self.assertRaisesRegex(RigsmithError, "identity must be verified"):
            bind_registered_preview(self.manager, reviewed)

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_preserves_pinned_skill_only_selection(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"],
                                         policy="pinned", release_id=self.release, agents=False)
        self.install(policy="pinned", release=self.release)
        bound = bind_registered_preview(self.manager, reviewed)
        self.assertIsNone(reviewed["roles"])
        self.assertEqual(bound["skills_registration"]["release"], self.release)
        self.assertEqual(bound["skills_registration"]["requested_strategy"], "copy")
        self.assertFalse((self.project / ".agents").exists())

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_router_only_and_existing_conflict(self):
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"], router_only=True)
        self.install()
        bound = bind_registered_preview(self.manager, reviewed)
        self.assertIsNone(bound["skills_registration"])
        self.assertFalse((self.project / ".codex").exists())

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_will_not_adopt_reviewed_foreign_role(self):
        role = self.project / ".codex" / "agents" / "harness-developer.toml"
        role.parent.mkdir(parents=True)
        role.write_text('name = "harness-developer"\n', encoding="utf-8")
        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.install()
        with self.assertRaisesRegex(RigsmithError, "role destinations have conflicts"):
            bind_registered_preview(self.manager, reviewed)
        self.assertEqual(role.read_text(encoding="utf-8"), 'name = "harness-developer"\n')

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_rejects_skill_created_during_binding(self):
        from rigsmith import project_discovery

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.install()
        original = project_discovery.plan_registration
        foreign = self.project / ".agents" / "skills" / "harness-ai-plans" / "SKILL.md"

        def add_destination(*args, **kwargs):
            foreign.parent.mkdir(parents=True)
            foreign.write_text('---\nname: harness-ai-plans\n---\n', encoding="utf-8")
            return original(*args, **kwargs)

        with patch.object(project_discovery, "plan_registration", side_effect=add_destination):
            with self.assertRaisesRegex(RigsmithError, "payloads changed"):
                bind_registered_preview(self.manager, reviewed)
        self.assertTrue(foreign.is_file())

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_rechecks_other_visible_scopes(self):
        from rigsmith import project_discovery

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.install()
        original = project_discovery.plan_registration
        foreign = self.manager.home / ".codex" / "skills" / "foreign" / "SKILL.md"

        def add_visible_skill(*args, **kwargs):
            result = original(*args, **kwargs)
            foreign.parent.mkdir(parents=True)
            foreign.write_text('---\nname: harness-ai-plans\n---\n', encoding="utf-8")
            return result

        with patch.object(project_discovery, "plan_registration", side_effect=add_visible_skill):
            with self.assertRaisesRegex(RigsmithError, "changed during registration binding"):
                bind_registered_preview(self.manager, reviewed)
        self.assertTrue(foreign.is_file())

    @unittest.skipUnless(os.name == "nt", "Windows discovery inspection is required")
    def test_registered_binding_rechecks_native_ownership_state(self):
        from rigsmith import project_discovery
        from rigsmith.native_skills import initialize_registration_schema

        reviewed = preview_fresh_project(self.manager, self.project, "default", clients=["codex"])
        self.install()
        initialize_registration_schema(self.manager)
        original = project_discovery.plan_registration
        calls = []

        def change_registry(*args, **kwargs):
            result = original(*args, **kwargs)
            if not calls:
                with self.manager.connect() as db:
                    db.execute("INSERT INTO native_skill_intents VALUES (?, ?, ?, ?, ?, ?, ?)",
                               ("foreign-intent", "codex", "user", None, None, "[]", "copy"))
            calls.append(True)
            return result

        with patch.object(project_discovery, "plan_registration", side_effect=change_registry):
            with self.assertRaisesRegex(RigsmithError, "Native registration changed"):
                bind_registered_preview(self.manager, reviewed)
        self.assertEqual(len(calls), 2)

    def test_fresh_project_preview_respects_restricted_and_empty_profiles(self):
        self.manager.save_profile({"id": "restricted", "description": "Restricted",
                                   "agents": ["solution-architect"],
                                   "skills": ["harness-requirements-analysis", "harness-test-planning"],
                                   "standards": ["standards/architecture.md"], "workflows": []})
        self.manager.save_profile({"id": "empty", "description": "Empty", "agents": [], "skills": [],
                                   "standards": [], "workflows": []})
        with self.manager.connect():
            pass
        database_before = (self.manager.root / "state.db").read_bytes()
        restricted = preview_fresh_project(self.manager, self.project, "restricted", clients=["codex"])
        self.assertEqual(len(restricted["roles"]["actions"]), 1)
        self.assertEqual(len(restricted["skills"]["actions"]), 2)
        empty = preview_fresh_project(self.manager, self.project, "empty", clients=["codex"])
        self.assertEqual(empty["roles"]["actions"], [])
        self.assertEqual(empty["skills"]["actions"], [])
        self.assertEqual((self.manager.root / "state.db").read_bytes(), database_before)
        self.assertEqual(list(self.project.iterdir()), [])

    def test_follow_and_pinned_context_survive_update_and_old_baseline(self):
        self.install(policy="pinned", release=self.release)
        pinned_settings = self.manager.project_status(self.project)["settings"]
        following = self.root / "following-context"
        following.mkdir()
        wanted = self.manager.project_files(following, "default")
        self.manager.apply_project(following, wanted, self.manager.plan_project(following, wanted), set())
        old_source = self.root / "old-baseline-source"
        shutil.copytree(self.manager.release(self.release), old_source)
        (old_source / "HARNESS.md").write_text(
            "If needed, load artifacts from the authorized source repository.", encoding="utf-8")
        updated = self.manager.stage_release(old_source)["version_hash"]
        self.manager.activate_release(updated)
        follow_text = self.manager.context(following)
        pinned_text = self.manager.context(self.project)
        self.assertIn("Policy: follow", follow_text)
        self.assertIn(updated, follow_text)
        self.assertIn("authorized source repository", follow_text)
        self.assertIn("clarifies older archived baseline wording", follow_text)
        self.assertIn("Policy: pinned", pinned_text)
        self.assertIn(self.release, pinned_text)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["profile_snapshot"],
                         pinned_settings["profile_snapshot"])
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        router.write_text("User wrapper", encoding="utf-8")
        wanted = self.manager.project_files(self.project, "default", "pinned", self.release)
        plan = self.manager.plan_project(self.project, wanted)
        self.assertEqual(next(a for a in plan if a["path"] == "RIGSMITH.md")["status"], "CONFLICT")
        self.assertEqual(router.read_text(encoding="utf-8"), "User wrapper")

    def test_context_surfaces_unavailable_pinned_release(self):
        self.install(policy="pinned", release=self.release)
        settings_path = self.project / ".rigsmith" / "project.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings["release"] = "a" * 64
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        with self.assertRaisesRegex(RigsmithError, "Release is unavailable"):
            self.manager.context(self.project)
        result = subprocess.run([sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"),
                                 "--home", str(self.manager.home), "context", "--project", str(self.project)],
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Release is unavailable", result.stderr)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertEqual(json.loads(settings_path.read_text(encoding="utf-8"))["release"], "a" * 64)

    def test_same_version_releases_select_package_resources_by_identity(self):
        sources = []
        for marker in ("release-A", "release-B"):
            source = self.root / marker
            shutil.copytree(self.manager.release(self.release), source)
            package = source / "skills" / "harness-ai-plans"
            (package / "SKILL.md").write_text(
                "---\nname: harness-ai-plans\ndescription: Marker fixture.\n---\n"
                f"# {marker}\nRead [reference](references/marker.md).\n", encoding="utf-8")
            (package / "references" / "marker.md").write_text(marker, encoding="utf-8")
            sources.append(self.manager.stage_release(source))
        self.assertEqual(sources[0]["version"], sources[1]["version"])
        self.assertNotEqual(sources[0]["version_hash"], sources[1]["version_hash"])
        first, second = (item["version_hash"] for item in sources)
        self.manager.activate_release(first)
        self.install(policy="pinned", release=first)
        following = self.root / "following-marker"
        following.mkdir()
        wanted = self.manager.project_files(following, "default")
        self.manager.apply_project(following, wanted, self.manager.plan_project(following, wanted), set())
        sentinel = self.root / "checkout-helper-ran"
        helper = self.root / "checkout-helper.py"
        helper.write_text(f"from pathlib import Path\nPath({str(sentinel)!r}).touch()\n", encoding="utf-8")
        self.manager.activate_release(second)
        for project, expected, marker in ((self.project, first, "release-A"),
                                          (following, second, "release-B")):
            status = self.manager.project_status(project)
            resolved = status["release"]["version_hash"]
            self.assertEqual(resolved, expected)
            context = self.manager.context(project)
            self.assertIn(resolved, context)
            self.assertIn("harness-ai-plans", context.split("## Release skill inventory")[0])
            package = self.manager.release(resolved) / "skills" / "harness-ai-plans"
            self.assertIn(marker, (package / "SKILL.md").read_text(encoding="utf-8"))
            self.assertEqual((package / "references" / "marker.md").read_text(encoding="utf-8"), marker)
        other = Manager(self.root / "h2")
        self.assertEqual(other.stage_release(self.root / "release-A")["version_hash"], first)
        other.activate_release(first)
        relocated_project = self.root / "p2"
        relocated_project.mkdir()
        wanted = other.project_files(relocated_project, "default", "pinned", first)
        other.apply_project(relocated_project, wanted, other.plan_project(relocated_project, wanted), set())
        self.assertIn(first, other.context(relocated_project))
        self.assertEqual(other.project_status(relocated_project)["settings"]["profile_snapshot"],
                         self.manager.project_status(self.project)["settings"]["profile_snapshot"])
        self.assertNotEqual(other.release(first), self.manager.release(first))
        self.assertEqual((other.release(first) / "skills" / "harness-ai-plans" / "references" /
                          "marker.md").read_text(encoding="utf-8"), "release-A")
        self.assertFalse(sentinel.exists())

    def test_skill_discovery_without_launcher_on_path(self):
        self.manager.install_router("codex")
        self.install("fullstack")
        launcher(self.manager)
        global_router = self.manager.router_path("codex").read_text(encoding="utf-8")
        project_router = (self.project / ".rigsmith" / "RIGSMITH.md").read_text(encoding="utf-8")
        self.assertIn(str(self.manager.root), global_router)
        self.assertIn("rigsmith instructions", global_router)
        self.assertIn("$HOME/.rigsmith/bin/rigsmith.cmd", project_router)
        self.assertIn("available AI skills", project_router)
        bin_dir = self.manager.root / "bin"
        if os.name == "nt":
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "call", str(bin_dir / "rigsmith.cmd")]
        else:
            command = [str(bin_dir / "rigsmith")]
        environment = os.environ.copy()
        environment["PATH"] = os.pathsep.join(entry for entry in environment.get("PATH", "").split(os.pathsep)
                                               if os.path.normcase(entry) != os.path.normcase(str(bin_dir)))
        context = subprocess.run([*command, "context"], cwd=self.project, env=environment,
                                 check=True, capture_output=True, text=True, encoding="utf-8", timeout=30).stdout
        selected, inventory = context.split("## Release skill inventory")
        self.assertIn("Profile: fullstack", selected)
        self.assertIn("harness-ai-plans", selected)
        self.assertNotIn("harness-servicenow-design", selected)
        self.assertIn("harness-servicenow-design", inventory)
        instructions = subprocess.run([*command, "instructions"], cwd=self.root, env=environment,
                                      check=True, capture_output=True, text=True, encoding="utf-8", timeout=30).stdout
        self.assertIn("## Release skill inventory", instructions)
        self.assertIn("harness-servicenow-design", instructions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the dashboard JavaScript test")
    def test_dashboard_preview_invalidates_when_project_changes(self):
        result = subprocess.run([shutil.which("node"), str(SOURCE_ROOT / "tests" / "dashboard_preview.js")],
                                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_conflict_backup_and_uninstall(self):
        self.install()
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        installed_hash = digest(router.read_bytes())
        router.write_text("My changes", encoding="utf-8")
        status = self.manager.project_status(self.project)
        entry = next(item for item in status["files"] if item["path"] == "RIGSMITH.md")
        self.assertEqual(entry["status"], "modified")
        self.assertEqual(entry["installed_hash"], installed_hash)
        self.assertEqual(entry["current_hash"], digest(b"My changes"))
        wanted = self.manager.project_files(self.project, "default")
        plan = self.manager.plan_project(self.project, wanted)
        self.assertEqual(next(a for a in plan if a["path"] == "RIGSMITH.md")["status"], "CONFLICT")
        self.manager.apply_project(self.project, wanted, plan, set())
        backups = self.manager.backups()
        self.assertEqual(Path(backups[0]["stored"]).read_text(encoding="utf-8"), "My changes")
        router.write_text("More changes", encoding="utf-8")
        plan = self.manager.plan_project(self.project, None)
        result = self.manager.apply_project(self.project, None, plan, {"RIGSMITH.md"})
        self.assertEqual(router.read_text(encoding="utf-8"), "More changes")
        self.assertTrue(result["complete"])
        self.assertFalse(self.manager.projects())
        self.assertEqual(self.manager.plan_project(self.project, None), [])

    def test_plan_rejects_changes_after_preview(self):
        wanted = self.manager.project_files(self.project, "default")
        plan = self.manager.plan_project(self.project, wanted)
        (self.project / ".rigsmith").mkdir()
        (self.project / ".rigsmith" / "project.json").write_text("other", encoding="utf-8")
        with self.assertRaises(RigsmithError):
            self.manager.apply_project(self.project, wanted, plan, set())

    def test_invalid_project_settings_report_a_clear_error(self):
        self.install()
        settings = self.project / ".rigsmith" / "project.json"
        settings.write_text('{"schema_version": 1, "policy": "pinned", "profile": "default"}', encoding="utf-8")
        with self.assertRaises(RigsmithError):
            self.manager.project_status(self.project)
        settings.write_text('{"schema_version": 1, "policy": "unknown"}', encoding="utf-8")
        with self.assertRaises(RigsmithError):
            self.manager.project_status(self.project)
        settings.write_text('{"schema_version": 1, "policy": [], "profile": "default"}', encoding="utf-8")
        with self.assertRaises(RigsmithError):
            self.manager.project_status(self.project)

    def test_release_manifest_combines_file_hashes_deterministically(self):
        files = {"harness.json": b'{"version":"1.0"}', "part.md": b"abc"}
        manifest = release_manifest(files, "commit-one")
        self.assertEqual(manifest["files"], {
            "harness.json": "c2823fb776dfaab48bfa06a33005d02a60492d87762cdb66c9c4155f97fbaa5d",
            "part.md": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        })
        self.assertEqual(manifest["version_hash"], "51caff31035ac5f21091bc6a79202af5f7d1a6b9ebe06f5ba3a765fbb24e44b7")
        self.assertEqual(release_manifest(dict(reversed(list(files.items()))), "commit-two")["version_hash"],
                         manifest["version_hash"])
        self.assertNotEqual(release_manifest({"harness.json": files["harness.json"], "renamed.md": b"abc"})["version_hash"],
                            manifest["version_hash"])
        self.assertNotEqual(release_manifest({**files, "part.md": b"changed"})["version_hash"], manifest["version_hash"])

    def test_release_hash_and_pinned_policy(self):
        self.assertEqual(self.manager.verify_release(self.release)["version_hash"], self.release)
        self.install(policy="pinned", release=self.release)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["release"], self.release)
        path = self.manager.release(self.release) / "HARNESS.md"
        path.write_text("tampered", encoding="utf-8")
        with self.assertRaises(RigsmithError):
            self.manager.verify_release(self.release)

    def test_release_and_profile_reject_missing_agent_instructions(self):
        source = self.root / "incomplete-source"
        shutil.copytree(self.manager.release(self.release), source)
        (source / "agents" / "developer" / "instructions.md").unlink()
        with self.assertRaisesRegex(RigsmithError, "agents/developer/instructions.md"):
            self.manager.stage_release(source)
        self.assertEqual(self.manager.active()["release"], self.release)

        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom"
        (self.manager.release(self.release) / "agents" / "developer" / "instructions.md").unlink()
        with self.assertRaisesRegex(RigsmithError, "agents/developer/instructions.md"):
            self.manager.save_profile(profile)
        self.assertFalse((self.manager.root / "profiles" / "custom.json").exists())

    def test_release_rejects_invalid_baseline_before_activation(self):
        source = self.root / "s"
        shutil.copytree(self.manager.release(self.release), source)
        manifest_path = source / "harness.json"
        original = json.loads(manifest_path.read_text(encoding="utf-8"))
        for invalid in (None, "HARNESS.md", ["HARNESS.md", ""], ["HARNESS.md", "HARNESS.md"]):
            with self.subTest(baseline=invalid):
                manifest = dict(original)
                if invalid is None:
                    del manifest["baseline"]
                else:
                    manifest["baseline"] = invalid
                manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaisesRegex(RigsmithError, "baseline"):
                    self.manager.stage_release(source)
                self.assertEqual(self.manager.active()["release"], self.release)

    def test_release_rejects_invalid_selected_component_metadata(self):
        files = distribution_files(SOURCE_ROOT)
        for name in ("agents/developer/agent.json", "workflows/feature-development.json"):
            with self.subTest(component=name):
                broken = dict(files)
                broken[name] = b"not json"
                with self.assertRaisesRegex(RigsmithError, name):
                    validate_distribution(broken)
        broken = dict(files)
        workflow = json.loads(files["workflows/feature-development.json"])
        workflow["stages"][0]["depends_on"] = [workflow["stages"][-1]["id"]]
        broken["workflows/feature-development.json"] = json.dumps(workflow).encode()
        with self.assertRaisesRegex(RigsmithError, "(?i)cyclic"):
            validate_distribution(broken)
        for field, value, expected in (("depends_on", ["missing-stage"], "Unknown workflow dependency"),
                                       ("instructions", " ", "Invalid workflow stage instructions"),
                                       ("agent", ["not-an-agent"], "Unknown workflow agent"),
                                       ("skill", "missing-skill", "Unknown workflow skill")):
            with self.subTest(field=field):
                broken = dict(files)
                workflow = json.loads(files["workflows/feature-development.json"])
                workflow["stages"][0][field] = value
                broken["workflows/feature-development.json"] = json.dumps(workflow).encode()
                with self.assertRaisesRegex(RigsmithError, expected):
                    validate_distribution(broken)

    def test_custom_profile_rejects_missing_agent_skill(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "missing-skill"
        profile["skills"] = [name for name in profile["skills"] if name != "harness-test-planning"]
        with self.assertRaisesRegex(RigsmithError, "harness-test-planning"):
            self.manager.save_profile(profile)
        self.assertFalse((self.manager.root / "profiles" / "missing-skill.json").exists())

    def test_preexisting_pinned_archive_and_profile_remain_usable(self):
        files = distribution_files(SOURCE_ROOT)
        files["agents/developer/agent.json"] = b"not json"
        del files["agents/developer/instructions.md"]
        source_manifest = json.loads(files["harness.json"])
        source_manifest["baseline"].append(source_manifest["baseline"][0])
        files["harness.json"] = json.dumps(source_manifest).encode()
        old = release_manifest(files)
        archive = self.manager.root / "releases" / old["version_hash"]
        for name, data in files.items():
            path = archive / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (archive / "release.json").write_text(json.dumps(old), encoding="utf-8")
        self.assertEqual(self.manager.verify_release(old["version_hash"]), old)
        with self.assertRaisesRegex(RigsmithError, "baseline"):
            self.manager.validate_release(old["version_hash"])
        wanted = self.manager.project_files(self.project, "default", "pinned", old["version_hash"])
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        context = self.manager.context(self.project)
        self.assertIn(old["version_hash"], context)
        self.assertIn("developer -> unavailable", context)
        self.assertIn("developer: blocked (invalid agent metadata: agents/developer/agent.json)", context)
        self.assertEqual((archive / "agents/developer/agent.json").read_bytes(), b"not json")

        second = self.root / "old-custom-project"
        second.mkdir()
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "old-custom"
        profile["skills"] = [name for name in profile["skills"] if name != "harness-test-planning"]
        folder = self.manager.root / "profiles"
        folder.mkdir(exist_ok=True)
        (folder / "old-custom.json").write_text(json.dumps(profile), encoding="utf-8")
        wanted = self.manager.project_files(second, "old-custom", "pinned", self.release)
        self.manager.apply_project(second, wanted, self.manager.plan_project(second, wanted), set())
        self.assertIn("old-custom", self.manager.context(second))
        with self.assertRaisesRegex(RigsmithError, "harness-test-planning"):
            self.manager.save_profile(profile)

        self.manager.activate_release(old["version_hash"])
        command = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"),
                   "--home", str(self.manager.home), "validate"]
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("baseline", result.stderr)

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(base + "/api/validate")
        self.assertEqual(error.exception.code, 400)
        self.assertIn("baseline", error.exception.read().decode())
        error.exception.close()
        self.assertIn(old["version_hash"], self.manager.context(self.project))

    def test_legacy_archive_rollback_keeps_prior_following_profile_rules(self):
        self.install()
        files = distribution_files(SOURCE_ROOT)
        files["agents/developer/agent.json"] = b"not json"
        archived = release_manifest(files)
        folder = self.manager.root / "releases" / archived["version_hash"]
        for name, content in files.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (folder / "release.json").write_text(json.dumps(archived), encoding="utf-8")
        with self.assertRaises(RigsmithError):
            self.manager.validate_release(archived["version_hash"])
        self.manager.activate_release(archived["version_hash"])
        context = self.manager.context(self.project)
        self.assertIn(archived["version_hash"], context)
        self.assertIn("developer -> unavailable", context)
        self.assertIn("developer: blocked (invalid agent metadata: agents/developer/agent.json)", context)
        (folder / "agents/developer/agent.json").write_bytes(b"tampered")
        with self.assertRaises(RigsmithError):
            self.manager.context(self.project)

    @unittest.skipUnless(os.name == "nt", "Windows extended paths are Windows-specific")
    def test_windows_long_release_paths_work_from_installed_launcher(self):
        home = self.root / ("long-home-" * 7 + "x")
        manager = Manager(home)
        try:
            manifest = manager.stage_release(SOURCE_ROOT)
            self.assertGreater(max(len(str(manager.release(manifest["version_hash"]) / name))
                                   for name in manifest["files"]), 260)
            manager.activate_release(manifest["version_hash"])
            launcher(manager)
            wanted, _ = manager.installation_inputs(self.project, "default", "follow", None)
            manager.apply_project(self.project, wanted, manager.plan_project(self.project, wanted), set())
            result = subprocess.run(
                [sys.executable, str(manager.root / "bin" / "rigsmith.py"), "--home", str(home),
                 "context", "--project", str(self.project)],
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(manifest["version_hash"], result.stdout)
            self.assertEqual(manager.releases()[0]["version_hash"], manifest["version_hash"])
        finally:
            if home.exists():
                shutil.rmtree(Path("\\\\?\\" + str(home)))

    def test_release_hash_includes_new_distributable_files(self):
        source = self.root / "new-source"
        shutil.copytree(self.manager.release(self.release), source)
        (source / "new-component").mkdir()
        (source / "new-component" / "guide.md").write_text("First version", encoding="utf-8")
        (source / ".env").write_text("LOCAL_ONLY=1", encoding="utf-8")
        first = self.manager.stage_release(source)
        self.assertIn("new-component/guide.md", first["files"])
        self.assertIn("tests/test_rigsmith.py", first["files"])
        self.assertNotIn(".env", first["files"])
        (source / "new-component" / "guide.md").write_text("Second version", encoding="utf-8")
        second = self.manager.stage_release(source)
        self.assertNotEqual(first["version_hash"], second["version_hash"])
        self.assertEqual(self.manager.verify_release(self.release)["version_hash"], self.release)
        self.assertEqual(self.manager.verify_release(first["version_hash"])["version_hash"], first["version_hash"])

    def test_release_respects_git_ignore_for_untracked_files(self):
        source = self.root / "git-source"
        shutil.copytree(self.manager.release(self.release), source)
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        with (source / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("\n*.secret\nprivate-cache/\n")
        (source / "private.secret").write_text("local", encoding="utf-8")
        (source / "tracked.secret").write_text("tracked", encoding="utf-8")
        (source / "private-cache").mkdir()
        (source / "private-cache" / "local.txt").write_text("local", encoding="utf-8")
        (source / "new-component.md").write_text("new", encoding="utf-8")
        subprocess.run(["git", "-C", str(source), "add", "-f", "tracked.secret"], check=True)
        manifest = self.manager.stage_release(source)
        self.assertNotIn("private.secret", manifest["files"])
        self.assertNotIn("private-cache/local.txt", manifest["files"])
        self.assertIn("tracked.secret", manifest["files"])
        self.assertIn("new-component.md", manifest["files"])
        self.assertEqual(self.manager.verify_release(manifest["version_hash"]), manifest)

    def test_existing_archives_verify_without_newly_distributed_files(self):
        files = {name: data for name, data in distribution_files(SOURCE_ROOT).items()
                 if not name.startswith("tests/") and name != ".gitignore"}
        manifest = release_manifest(files)
        archive = self.manager.root / "releases" / manifest["version_hash"]
        for name, data in files.items():
            path = archive / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (archive / "release.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(self.manager.verify_release(manifest["version_hash"]), manifest)

    def test_repeated_activation_does_not_rewrite_unchanged_files(self):
        launcher(self.manager)
        with patch("rigsmith.core.atomic_write", side_effect=AssertionError("unexpected rewrite")):
            self.manager.activate_release(self.release)
        with patch("rigsmith.cli.atomic_write", side_effect=AssertionError("unexpected rewrite")):
            launcher(self.manager)

    def test_router_preserves_existing_instructions_and_creates_backup(self):
        path = self.manager.home / ".codex" / "AGENTS.md"
        path.parent.mkdir(parents=True)
        path.write_text("My instructions\n", encoding="utf-8")
        self.manager.install_router("codex")
        self.assertIn("My instructions", path.read_text(encoding="utf-8"))
        self.assertTrue(self.manager.backups())
        self.manager.remove_router("codex")
        self.assertEqual(path.read_text(encoding="utf-8"), "My instructions\n")

    def test_activation_rejects_client_file_changed_after_review(self):
        path = self.manager.home / ".codex" / "AGENTS.md"
        path.parent.mkdir(parents=True)
        path.write_text("Before review", encoding="utf-8")
        active_before = (self.manager.root / "active.json").read_bytes()
        args = parser().parse_args(["--home", str(self.manager.home), "activate", "--client", "codex"])

        def change_file(plan, options):
            path.write_text("Changed during review", encoding="utf-8")
            return set()

        with patch("rigsmith.cli.choose_conflicts", side_effect=change_file):
            with self.assertRaises(RigsmithError):
                run(args)
        self.assertEqual(path.read_text(encoding="utf-8"), "Changed during review")
        self.assertEqual((self.manager.root / "active.json").read_bytes(), active_before)

    def test_router_removal_rejects_file_changed_during_backup(self):
        self.manager.install_router("codex")
        path = self.manager.home / ".codex" / "AGENTS.md"
        backup = self.manager.backup

        def change_during_backup(target):
            result = backup(target)
            path.write_text("Changed during backup", encoding="utf-8")
            return result

        with patch.object(self.manager, "backup", side_effect=change_during_backup):
            with self.assertRaises(RigsmithError):
                self.manager.remove_router("codex")
        self.assertEqual(path.read_text(encoding="utf-8"), "Changed during backup")

    def test_overwritten_existing_file_is_restored_on_uninstall(self):
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        router.parent.mkdir()
        router.write_text("Original content", encoding="utf-8")
        self.install()
        plan = self.manager.plan_project(self.project, None)
        self.manager.apply_project(self.project, None, plan, set())
        self.assertEqual(router.read_text(encoding="utf-8"), "Original content")
        self.assertFalse(self.manager.projects())

    def test_cli_and_dashboard_can_uninstall_after_global_deactivation(self):
        first_router = self.project / ".rigsmith" / "RIGSMITH.md"
        first_router.parent.mkdir()
        first_router.write_text("Original wrapper", encoding="utf-8")
        self.install()
        first_router.write_text("Modified wrapper", encoding="utf-8")

        second = self.root / "second-project"
        second.mkdir()
        wanted = self.manager.project_files(second, "default", "pinned", self.release)
        self.manager.apply_project(second, wanted, self.manager.plan_project(second, wanted), set())
        second_router = second / ".rigsmith" / "RIGSMITH.md"
        second_router.write_text("Keep this customization", encoding="utf-8")
        self.manager.deactivate()

        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        subprocess.run([*cli, "uninstall", "--project", str(self.project), "--apply", "--overwrite-all"],
                       check=True, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(first_router.read_text(encoding="utf-8"), "Original wrapper")
        self.assertFalse((self.project / ".rigsmith" / "project.json").exists())

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        plan = post("/api/plan", {"operation": "uninstall", "project": str(second)})
        self.assertTrue(next(action for action in plan["actions"] if action["path"] == "RIGSMITH.md")["review"])
        self.assertTrue(post("/api/apply", {"id": plan["id"], "preserve": ["RIGSMITH.md"]})["complete"])
        self.assertEqual(second_router.read_text(encoding="utf-8"), "Keep this customization")
        self.assertFalse((second / ".rigsmith" / "project.json").exists())
        self.assertEqual(self.manager.projects(), [])

    def test_uninstall_does_not_overwrite_a_new_file_while_restoring_original(self):
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        router.parent.mkdir()
        router.write_text("Original content", encoding="utf-8")
        self.install()
        router.unlink()
        plan = self.manager.plan_project(self.project, None)

        def create_before_restore(path, data):
            path.write_bytes(b"Concurrent file")
            exclusive_write(path, data)

        with patch("rigsmith.core.exclusive_write", side_effect=create_before_restore):
            with self.assertRaises(FileExistsError):
                self.manager.apply_project(self.project, None, plan, set())
        self.assertEqual(router.read_bytes(), b"Concurrent file")

    def test_pinned_profile_snapshot_survives_profile_edit_and_update(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom"
        profile["description"] = "Original profile"
        self.manager.save_profile(profile)
        self.install(profile="custom", policy="pinned", release=self.release)
        profile["description"] = "Changed profile"
        self.manager.save_profile(profile)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["profile_snapshot"]["description"], "Original profile")
        self.assertIn("Shared AI operating guidance", self.manager.context(self.project))
        wanted = self.manager.project_files(self.project, "custom", "pinned", self.release)
        self.assertEqual(json.loads(wanted["project.json"])["profile_snapshot"]["description"], "Original profile")
        self.manager.delete_profile("custom")
        wanted = self.manager.project_files(self.project, "custom", "pinned", self.release)
        self.assertEqual(json.loads(wanted["project.json"])["profile_snapshot"]["description"], "Original profile")
        path = self.project / ".rigsmith" / "project.json"
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings["local_note"] = "Modified after pinning"
        path.write_text(json.dumps(settings), encoding="utf-8")
        wanted = self.manager.project_files(self.project, "custom", "pinned", self.release)
        self.assertEqual(json.loads(wanted["project.json"])["profile_snapshot"]["description"], "Original profile")
        plan = self.manager.plan_project(self.project, wanted)
        self.assertEqual(next(action for action in plan if action["path"] == "project.json")["status"], "CONFLICT")
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        preview = subprocess.run([*cli, "plan", "--project", str(self.project)], capture_output=True, text=True,
                                 encoding="utf-8", check=True, timeout=30)
        self.assertIn("Profile: custom", preview.stdout)
        self.assertIn("CONFLICT", preview.stdout)

    def test_unowned_project_snapshot_requires_review_without_becoming_profile(self):
        profile = self.manager.profiles()["default"].copy()
        profile["description"] = "Unowned snapshot"
        settings = {"schema_version": 1, "profile": "default", "policy": "pinned", "release": self.release,
                    "profile_snapshot": profile}
        folder = self.project / ".rigsmith"
        folder.mkdir()
        (folder / "project.json").write_text(json.dumps(settings), encoding="utf-8")
        wanted = self.manager.project_files(self.project, "default", "pinned", self.release)
        self.assertNotEqual(json.loads(wanted["project.json"])["profile_snapshot"]["description"], "Unowned snapshot")
        plan = self.manager.plan_project(self.project, wanted)
        self.assertEqual(next(action for action in plan if action["path"] == "project.json")["status"], "CONFLICT")

    def test_project_views_and_reinstall_use_current_settings(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom-view"
        self.manager.save_profile(profile)
        self.install()
        initial_view = self.manager.project_views()[0]
        self.assertEqual(initial_view["current_release"], self.release)
        self.assertFalse(initial_view["settings_modified"])
        path = self.project / ".rigsmith" / "project.json"
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings["release"] = "stale-value"
        path.write_text(json.dumps(settings), encoding="utf-8")
        view = self.manager.project_views()[0]
        self.assertEqual(view["policy"], "follow")
        self.assertIsNone(view["release"])
        self.assertEqual(view["current_release"], self.release)
        settings.update({"profile": "custom-view", "policy": "pinned", "release": self.release,
                         "profile_snapshot": profile})
        path.write_text(json.dumps(settings), encoding="utf-8")
        original = path.read_bytes()
        self.assertEqual(self.manager.projects()[0]["profile"], "default")
        view = self.manager.project_views()[0]
        self.assertEqual((view["profile"], view["policy"], view["release"]), ("custom-view", "pinned", self.release))
        self.assertEqual(view["current_release"], self.release)
        self.assertTrue(view["settings_modified"])
        self.assertNotIn("profile_snapshot", view)

        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        preview = subprocess.run([*cli, "plan", "--project", str(self.project)], capture_output=True, text=True,
                                 encoding="utf-8", check=True, timeout=30)
        self.assertIn("Profile: custom-view", preview.stdout)
        self.assertIn(self.release, preview.stdout)
        self.assertIn("CONFLICT", preview.stdout)
        self.assertEqual(path.read_bytes(), original)
        listed = json.loads(subprocess.run([*cli, "projects", "list"], capture_output=True, text=True,
                                           encoding="utf-8", check=True, timeout=30).stdout)
        self.assertEqual(listed[0]["profile"], "custom-view")

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        self.assertEqual(json.loads(opener.open(base + "/api/projects").read())[0]["profile"], "custom-view")
        lookup = urllib.request.Request(base + "/api/project/lookup", data=json.dumps({"project": str(self.project)}).encode(),
                                        headers={"Content-Type": "application/json", "Origin": base})
        self.assertEqual(json.loads(opener.open(lookup).read())["project"]["release"], self.release)

        healthy = self.root / "z-healthy"
        healthy.mkdir()
        wanted = self.manager.project_files(healthy, "default")
        self.manager.apply_project(healthy, wanted, self.manager.plan_project(healthy, wanted), set())
        path.write_text("invalid JSON", encoding="utf-8")
        views = json.loads(opener.open(base + "/api/projects").read())
        damaged = next(item for item in views if item["path"] == str(self.project))
        other = next(item for item in views if item["path"] == str(healthy))
        self.assertIn("settings_error", damaged)
        self.assertEqual(damaged["profile"], "default")
        self.assertNotIn("settings_error", other)
        self.assertEqual(other["current_release"], self.release)
        preview = subprocess.run([*cli, "plan", "--project", str(self.project)], capture_output=True, text=True,
                                 encoding="utf-8", check=True, timeout=30)
        self.assertIn("Current project settings unavailable", preview.stdout)
        self.assertIn("CONFLICT", preview.stdout)
        self.assertEqual(path.read_text(encoding="utf-8"), "invalid JSON")
        request = urllib.request.Request(base + "/api/plan", data=json.dumps({"operation": "uninstall", "project": str(self.project)}).encode(),
                                         headers={"Content-Type": "application/json", "Origin": base})
        self.assertTrue(json.loads(opener.open(request).read())["actions"])

    def test_profile_deletion_checks_current_project_settings(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom"
        self.manager.save_profile(profile)
        self.install()
        path = self.project / ".rigsmith" / "project.json"
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings["profile"] = "custom"
        path.write_text(json.dumps(settings), encoding="utf-8")
        original = path.read_bytes()
        self.assertEqual(self.manager.projects()[0]["profile"], "default")

        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        result = subprocess.run([*cli, "profiles", "delete", "custom"], capture_output=True, text=True,
                                encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn(str(self.project), result.stderr)
        self.assertIn("Profile: custom", self.manager.context(self.project))
        self.assertEqual(path.read_bytes(), original)

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def delete_profile():
            request = urllib.request.Request(base + "/api/profile/delete", data=json.dumps({"name": "custom"}).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        with self.assertRaises(urllib.error.HTTPError) as error:
            delete_profile()
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        settings.update({"policy": "pinned", "release": self.release, "profile_snapshot": profile})
        path.write_text(json.dumps(settings), encoding="utf-8")
        original = path.read_bytes()
        self.assertTrue(delete_profile()["deleted"])
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("Profile: custom", self.manager.context(self.project))

        self.manager.save_profile(profile)
        settings["profile_snapshot"] = None
        path.write_text(json.dumps(settings), encoding="utf-8")
        result = subprocess.run([*cli, "profiles", "delete", "custom"], capture_output=True, text=True,
                                encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn(str(self.project), result.stderr)
        self.assertIn("Profile: custom", self.manager.context(self.project))

    def test_repin_uses_selected_release_profile_in_cli_and_web(self):
        self.install(policy="pinned", release=self.release)
        second = self.root / "web-project"
        second.mkdir()
        wanted = self.manager.project_files(second, "default", "pinned", self.release)
        self.manager.apply_project(second, wanted, self.manager.plan_project(second, wanted), set())

        files = distribution_files(SOURCE_ROOT)
        profile = json.loads(files["profiles/default.json"])
        profile["description"] = "Profile from the newly selected release"
        files["profiles/default.json"] = json.dumps(profile).encode()
        archived = release_manifest(files)
        folder = self.manager.root / "releases" / archived["version_hash"]
        for name, content in files.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (folder / "release.json").write_text(json.dumps(archived), encoding="utf-8")
        self.manager.verify_release(archived["version_hash"])

        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        subprocess.run([*cli, "pin", archived["version_hash"], "--project", str(self.project), "--overwrite-all"],
                       check=True, capture_output=True, text=True, encoding="utf-8", timeout=30)
        settings = self.manager.project_status(self.project)["settings"]
        self.assertEqual(settings["release"], archived["version_hash"])
        self.assertEqual(settings["profile_snapshot"]["description"], profile["description"])

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        plan = post("/api/plan", {"operation": "install", "project": str(second), "profile": "default",
                                  "policy": "pinned", "release": archived["version_hash"]})
        self.assertTrue(post("/api/apply", {"id": plan["id"], "preserve": []})["complete"])
        settings = self.manager.project_status(second)["settings"]
        self.assertEqual(settings["release"], archived["version_hash"])
        self.assertEqual(settings["profile_snapshot"]["description"], profile["description"])

    def test_cli_project_commands_find_existing_project_from_subdirectory(self):
        self.install()
        nested = self.project / "src" / "nested"
        nested.mkdir(parents=True)
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        result = subprocess.run([*cli, "status"], cwd=nested, check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout)["project"], str(self.project))
        subprocess.run([*cli, "uninstall", "--apply"], cwd=nested, check=True, capture_output=True, text=True)
        self.assertFalse((self.project / ".rigsmith" / "project.json").exists())
        self.assertFalse((nested / ".rigsmith").exists())

    def test_cli_reinstall_preserves_pinned_release_and_profile(self):
        self.install(profile="advisory", policy="pinned", release=self.release)
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        subprocess.run([*cli, "install", "--apply"], cwd=self.project, check=True, capture_output=True, text=True)
        settings = self.manager.project_status(self.project)["settings"]
        self.assertEqual(settings["policy"], "pinned")
        self.assertEqual(settings["release"], self.release)
        self.assertEqual(settings["profile"], "advisory")

    def test_cli_pin_and_unpin_require_review_for_managed_updates(self):
        self.install()
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        pin = [*cli, "pin", self.release, "--project", str(self.project)]
        refused = subprocess.run(pin, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("non-interactive", refused.stderr)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["policy"], "follow")
        subprocess.run([*pin, "--overwrite-all"], check=True, capture_output=True, text=True)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["policy"], "pinned")
        unpin = [*cli, "unpin", "--project", str(self.project)]
        preserved = subprocess.run([*unpin, "--preserve-conflicts"], capture_output=True, text=True)
        self.assertEqual(preserved.returncode, 2)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["policy"], "pinned")
        subprocess.run([*unpin, "--overwrite-all"], check=True, capture_output=True, text=True)
        self.assertEqual(self.manager.project_status(self.project)["settings"]["policy"], "follow")

    def test_cli_rejects_profile_change_after_preview(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom"
        self.manager.save_profile(profile)
        args = parser().parse_args(["--home", str(self.manager.home), "install", "--project", str(self.project),
                                    "--profile", "custom", "--apply"])

        def change_profile(plan, options, *, path_prefix=""):
            self.assertEqual(path_prefix, ".rigsmith/")
            profile["description"] = "Changed during review"
            self.manager.save_profile(profile)
            return set()

        with patch("rigsmith.cli.choose_conflicts", side_effect=change_profile):
            with self.assertRaises(RigsmithError):
                run(args)
        self.assertFalse((self.project / ".rigsmith").exists())

    def test_cli_finds_repository_root_for_initial_install(self):
        (self.project / ".git").mkdir()
        nested = self.project / "src"
        nested.mkdir()
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        subprocess.run([*cli, "install", "--apply"], cwd=nested, check=True, capture_output=True, text=True)
        self.assertTrue((self.project / ".rigsmith" / "project.json").is_file())

    def test_cli_forgets_only_missing_registered_projects(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "project-specific"
        self.manager.save_profile(profile)
        self.install(profile="project-specific")
        backup_id = self.manager.backup(self.project / ".rigsmith" / "RIGSMITH.md")
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        refused = subprocess.run([*cli, "projects", "forget", "--project", str(self.project)],
                                 capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2)
        self.assertTrue(self.manager.projects())
        moved = self.root / "moved-project"
        self.project.rename(moved)
        listed = json.loads(subprocess.run([*cli, "projects", "list"], check=True, capture_output=True, text=True).stdout)
        self.assertFalse(listed[0]["exists"])
        subprocess.run([*cli, "projects", "forget", "--project", str(self.project)],
                       check=True, capture_output=True, text=True)
        self.assertFalse(self.manager.projects())
        self.assertTrue((moved / ".rigsmith" / "project.json").is_file())
        self.assertIn(backup_id, {item["id"] for item in self.manager.backups()})
        self.manager.delete_profile("project-specific")
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(self.project),)).fetchone())

    def test_web_forgets_missing_project_without_changing_moved_files(self):
        self.install()
        moved = self.root / "moved-project"
        self.project.rename(moved)
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        projects = json.loads(opener.open(base + "/api/projects").read())
        self.assertFalse(projects[0]["exists"])
        request = urllib.request.Request(base + "/api/project/forget", data=json.dumps({"project": str(self.project)}).encode(),
                                         headers={"Content-Type": "application/json", "Origin": base})
        self.assertTrue(json.loads(opener.open(request).read())["forgotten"])
        self.assertFalse(self.manager.projects())
        self.assertTrue((moved / ".rigsmith" / "RIGSMITH.md").is_file())

    def test_web_install_with_profile_from_archived_release(self):
        files = distribution_files(SOURCE_ROOT)
        archived_profile = json.loads(files["profiles/default.json"])
        archived_profile["id"] = "archived-only"
        files["profiles/archived-only.json"] = json.dumps(archived_profile).encode()
        archived = release_manifest(files)
        folder = self.manager.root / "releases" / archived["version_hash"]
        for name, content in files.items():
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (folder / "release.json").write_text(json.dumps(archived), encoding="utf-8")
        self.assertNotIn("archived-only", self.manager.profiles())

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        profiles = json.loads(opener.open(base + "/api/release-profiles?release=" + archived["version_hash"]).read())
        self.assertIn("archived-only", profiles)
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(base + "/api/release-profiles?release=invalid")
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        instructions = post("/api/instructions", {"profile": "archived-only", "release": archived["version_hash"]})["context"]
        self.assertIn("Profile: archived-only", instructions)
        self.assertIn(archived["version_hash"], instructions)
        plan = post("/api/plan", {"operation": "install", "project": str(self.project),
                                  "profile": "archived-only", "policy": "pinned", "release": archived["version_hash"]})
        self.assertTrue(post("/api/apply", {"id": plan["id"], "preserve": []})["complete"])
        self.assertIn("archived-only", self.manager.context(self.project))
        self.assertIn(archived["version_hash"], self.manager.context(self.project))

    def test_web_preview_apply_and_origin_validation(self):
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        self.assertEqual(json.loads(opener.open(base + "/api/validate").read())["version_hash"], self.release)
        result = subprocess.run([sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"),
                                 "--home", str(self.manager.home), "validate"],
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["version_hash"], self.release)

        original_state = self.manager.router_state

        def unavailable_client(target):
            if target == "gemini":
                raise RigsmithError("Client path is unavailable")
            return original_state(target)

        with patch.object(self.manager, "router_state", side_effect=unavailable_client):
            integrations = json.loads(opener.open(base + "/api/integrations").read())
        self.assertEqual(next(item for item in integrations if item["target"] == "gemini")["error"],
                         "Client path is unavailable")
        self.assertTrue(any(item["target"] == "codex" and "path" in item for item in integrations))

        def post(path, payload, origin=base):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": origin})
            return json.loads(opener.open(request).read())

        for endpoint in ("/api/plan", "/api/context", "/api/project/status", "/api/project/forget", "/api/project/lookup"):
            for invalid in ("", "   ", "relative-project", None):
                with self.subTest(endpoint=endpoint, project=invalid):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        post(endpoint, {"operation": "uninstall", "project": invalid})
                    self.assertEqual(error.exception.code, 400)
                    self.assertIn("absolute project directory", error.exception.read().decode())
                    error.exception.close()

        result = post("/api/plan", {"operation": "install", "project": str(self.project), "profile": "default"})
        self.assertTrue(any(item["status"] == "CREATE" for item in result["actions"]))
        post("/api/apply", {"id": result["id"], "preserve": []})
        self.assertTrue((self.project / ".rigsmith" / "project.json").is_file())
        details = post("/api/context", {"project": str(self.project), "workflow": "feature-development"})
        self.assertEqual(details, self.manager.workflow_details(self.project, "feature-development"))
        alternate_path = str(self.project / ".." / self.project.name)
        if os.name == "nt":
            alternate_path = alternate_path.swapcase().replace("\\", "/")
        match = post("/api/project/lookup", {"project": alternate_path})["project"]
        self.assertEqual(match["path"], str(self.project.resolve()))
        self.assertEqual(match["profile"], "default")
        original_settings = (self.project / ".rigsmith" / "project.json").read_bytes()
        selection = {"operation": "install", "project": str(self.project), "profile": "advisory",
                     "policy": "pinned", "release": self.release}
        update = post("/api/plan", selection)
        action = next(item for item in update["actions"] if item["path"] == "project.json")
        self.assertEqual(action["status"], "UPDATE")
        self.assertTrue(action["review"])
        preserved = post("/api/apply", {"id": update["id"], "preserve": ["project.json"]})
        self.assertFalse(preserved["complete"])
        self.assertEqual(self.manager.project_status(self.project)["settings"]["profile"], "default")
        update = post("/api/plan", selection)
        self.assertTrue(post("/api/apply", {"id": update["id"], "preserve": []})["complete"])
        self.assertTrue(any(Path(item["stored"]).read_bytes() == original_settings for item in self.manager.backups()))
        match = post("/api/project/lookup", {"project": alternate_path})["project"]
        self.assertEqual((match["profile"], match["policy"], match["release"]),
                         ("advisory", "pinned", self.release))
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "web-profile"
        post("/api/profile/save", {"profile": profile})
        profiles = json.loads(opener.open(base + "/api/profiles").read())
        self.assertIn("web-profile", profiles)
        instructions = post("/api/instructions", {"profile": "web-profile"})
        self.assertIn("Shared AI operating guidance", instructions["context"])
        post("/api/profile/delete", {"name": "web-profile"})
        status = post("/api/project/status", {"project": str(self.project)})
        self.assertEqual(status["release"]["version_hash"], self.release)
        state = self.manager.router_state("codex")
        post("/api/router", {"target": "codex", "enabled": True, "before": state["hash"], "path": state["path"]})
        self.assertTrue((self.manager.home / ".codex" / "AGENTS.md").is_file())
        post("/api/router", {"target": "codex", "enabled": False})
        state = self.manager.router_state("codex")
        override = self.manager.home / ".codex" / "AGENTS.override.md"
        override.write_text("New instructions", encoding="utf-8")
        with self.assertRaises(urllib.error.HTTPError) as error:
            post("/api/router", {"target": "codex", "enabled": True, "before": state["hash"], "path": state["path"]})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertEqual(override.read_text(encoding="utf-8"), "New instructions")
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        router.write_text("Project customization", encoding="utf-8")
        removal = post("/api/plan", {"operation": "uninstall", "project": str(self.project)})
        result = post("/api/apply", {"id": removal["id"], "preserve": ["RIGSMITH.md"]})
        self.assertTrue(result["complete"])
        self.assertEqual(router.read_text(encoding="utf-8"), "Project customization")
        self.assertFalse(self.manager.projects())
        with self.assertRaises(urllib.error.HTTPError) as error:
            post("/api/plan", {"project": str(self.project)}, "http://example.com")
        self.assertEqual(error.exception.code, 403)
        error.exception.close()

    def test_web_rejects_preview_if_release_or_profile_changes(self):
        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request).read())

        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom"
        self.manager.save_profile(profile)
        preview = post("/api/plan", {"project": str(self.project), "profile": "custom"})
        profile["description"] = "Changed since preview"
        self.manager.save_profile(profile)
        with self.assertRaises(urllib.error.HTTPError) as error:
            post("/api/apply", {"id": preview["id"], "preserve": []})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertFalse((self.project / ".rigsmith").exists())

        preview = post("/api/plan", {"project": str(self.project), "profile": "default"})
        source = self.root / "updated-source"
        shutil.copytree(self.manager.release(self.release), source)
        (source / "HARNESS.md").write_text("Updated release", encoding="utf-8")
        updated = self.manager.stage_release(source)
        self.manager.activate_release(updated["version_hash"])
        with self.assertRaises(urllib.error.HTTPError) as error:
            post("/api/apply", {"id": preview["id"], "preserve": []})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertFalse((self.project / ".rigsmith").exists())

    def test_web_install_update_pin_and_uninstall_workflow(self):
        project = self.project
        (project / "AGENTS.md").write_text("Project guidance", encoding="utf-8")
        (project / ".agents").mkdir()
        (project / ".agents" / "keep.txt").write_text("Keep this", encoding="utf-8")
        (project / ".rigsmith").mkdir()
        router = project / ".rigsmith" / "RIGSMITH.md"
        router.write_text("Existing wrapper", encoding="utf-8")
        following = self.root / "web-following"
        following.mkdir()
        servers = []

        def start_server():
            server = make_server(self.manager, 0)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            servers.append((server, worker))
            base = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            opener.open(base + "/").read()
            return base, opener

        def stop_server():
            server, worker = servers.pop()
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request, timeout=30).read())

        try:
            base, opener = start_server()
            install = {"operation": "install", "project": str(project), "profile": "default"}
            preview = post("/api/plan", install)
            action = next(item for item in preview["actions"] if item["path"] == "RIGSMITH.md")
            self.assertTrue(action["review"])
            self.assertFalse(post("/api/apply", {"id": preview["id"], "preserve": ["RIGSMITH.md"]})["complete"])
            self.assertEqual(router.read_text(encoding="utf-8"), "Existing wrapper")
            preview = post("/api/plan", install)
            self.assertTrue(post("/api/apply", {"id": preview["id"], "preserve": []})["complete"])

            pin = {**install, "policy": "pinned", "release": self.release}
            preview = post("/api/plan", pin)
            self.assertTrue(next(item for item in preview["actions"] if item["path"] == "project.json")["review"])
            self.assertTrue(post("/api/apply", {"id": preview["id"], "preserve": []})["complete"])
            preview = post("/api/plan", {**install, "project": str(following)})
            self.assertTrue(post("/api/apply", {"id": preview["id"], "preserve": []})["complete"])

            upstream = self.root / "u"
            shutil.copytree(self.manager.release(self.release), upstream)
            (upstream / "HARNESS.md").write_text("Web update guidance", encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(upstream)], check=True)
            subprocess.run(["git", "-C", str(upstream), "-c", "core.autocrlf=false", "add", "."], check=True)
            subprocess.run(["git", "-C", str(upstream), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", "Update"], check=True)
            updated = post("/api/update", {"upstream": str(upstream)})["version_hash"]
            self.assertNotEqual(updated, self.release)
            self.assertTrue(json.loads(opener.open(base + "/api/runtime").read())["restart_required"])
            with self.assertRaises(urllib.error.HTTPError) as error:
                post("/api/project/status", {"project": str(project)})
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
            stop_server()
            base, opener = start_server()
            self.assertEqual(post("/api/project/status", {"project": str(project)})["release"]["version_hash"], self.release)
            self.assertEqual(post("/api/project/status", {"project": str(following)})["release"]["version_hash"], updated)

            router.write_text("Modified wrapper", encoding="utf-8")
            preview = post("/api/plan", {"operation": "uninstall", "project": str(project)})
            action = next(item for item in preview["actions"] if item["path"] == "RIGSMITH.md")
            self.assertEqual(action["status"], "CONFLICT_REMOVE")
            self.assertTrue(action["review"])
            self.assertTrue(post("/api/apply", {"id": preview["id"], "preserve": []})["complete"])
            self.assertEqual(router.read_text(encoding="utf-8"), "Existing wrapper")
            saved = {Path(item["stored"]).read_bytes() for item in self.manager.backups()}
            self.assertIn(b"Existing wrapper", saved)
            self.assertIn(b"Modified wrapper", saved)
            self.assertEqual((project / "AGENTS.md").read_text(encoding="utf-8"), "Project guidance")
            self.assertEqual((project / ".agents" / "keep.txt").read_text(encoding="utf-8"), "Keep this")
        finally:
            while servers:
                stop_server()

    def test_web_can_roll_back_when_an_archive_is_damaged(self):
        source = self.root / "healthy-source"
        shutil.copytree(self.manager.release(self.release), source)
        (source / "HARNESS.md").write_text("Another release", encoding="utf-8")
        healthy = self.manager.stage_release(source)
        (self.manager.release(self.release) / "harness.json").write_text("[]", encoding="utf-8")

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(base + "/api/status")
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        releases = json.loads(opener.open(base + "/api/releases").read())
        self.assertFalse(next(item for item in releases if item["version_hash"] == self.release)["valid"])
        self.assertTrue(next(item for item in releases if item["version_hash"] == healthy["version_hash"])["valid"])
        request = urllib.request.Request(base + "/api/rollback", data=json.dumps({"release": healthy["version_hash"]}).encode(),
                                         headers={"Content-Type": "application/json", "Origin": base})
        self.assertEqual(json.loads(opener.open(request).read())["version_hash"], healthy["version_hash"])
        self.assertEqual(self.manager.active()["release"], healthy["version_hash"])

    def test_dashboard_restarts_on_new_release_and_blocks_stale_mutations(self):
        manager = Manager(self.root / "h x")
        first = manager.stage_release(SOURCE_ROOT)
        manager.activate_release(first["version_hash"])
        launcher(manager)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        process = subprocess.Popen([sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(manager.home),
                                    "serve", "--port", str(port), "--no-browser"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def wait_for_runtime(expected=None):
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    opener.open(base + "/", timeout=1).read()
                    state = json.loads(opener.open(base + "/api/runtime", timeout=1).read())
                    if expected is None or (state["server_release"] == expected and not state["restart_required"]):
                        return state
                except (OSError, ValueError):
                    pass
                time.sleep(0.1)
            self.fail("Dashboard did not start with the expected release")

        def cleanup():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    opener.open(base + "/", timeout=1).read()
                    state = json.loads(opener.open(base + "/api/runtime", timeout=1).read())
                    os.kill(state["pid"], signal.SIGTERM)
                    break
                except (OSError, ValueError):
                    time.sleep(0.1)
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

        self.addCleanup(cleanup)
        wait_for_runtime(first["version_hash"])
        source = self.root / "updated-release"
        shutil.copytree(manager.release(first["version_hash"]), source)
        (source / "HARNESS.md").write_text("New release", encoding="utf-8")
        second = manager.stage_release(source)
        manager.activate_release(second["version_hash"])
        state = json.loads(opener.open(base + "/api/runtime", timeout=1).read())
        self.assertTrue(state["restart_required"])
        def post(path, payload):
            request = urllib.request.Request(base + path, data=json.dumps(payload).encode(),
                                             headers={"Content-Type": "application/json", "Origin": base})
            return json.loads(opener.open(request, timeout=2).read())

        with self.assertRaises(urllib.error.HTTPError) as error:
            post("/api/plan", {"project": str(self.project), "profile": "default"})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        self.assertTrue(post("/api/restart", {})["restarting"])
        self.assertEqual(wait_for_runtime(second["version_hash"])["server_release"], second["version_hash"])
        self.assertTrue(post("/api/plan", {"project": str(self.project), "profile": "default"})["actions"])

        older_source = self.root / "older-compatible-release"
        shutil.copytree(manager.release(second["version_hash"]), older_source)
        cli_path = older_source / "rigsmith" / "cli.py"
        cli = cli_path.read_text(encoding="utf-8")
        cli = cli.replace('    serve.add_argument("--no-browser", action="store_true", help="start the server without opening a browser")\n', "")
        cli = cli.replace('serve(manager, args.port, open_browser=not args.no_browser)',
                          'serve(manager, args.port, open_browser=False)')
        cli_path.write_text(cli, encoding="utf-8")
        older = manager.stage_release(older_source)
        manager.activate_release(older["version_hash"])
        self.assertTrue(post("/api/restart", {})["restarting"])
        self.assertEqual(wait_for_runtime(older["version_hash"])["server_release"], older["version_hash"])

    def test_release_activation_checks_edited_project_settings(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom-follow"
        profile["skills"] = [skill for skill in profile["skills"] if skill != "harness-ai-plans"]
        self.manager.save_profile(profile)
        self.install()

        source = self.root / "updated-source"
        shutil.copytree(self.manager.release(self.release), source)
        agent_path = source / "agents" / "developer" / "agent.json"
        agent = json.loads(agent_path.read_text(encoding="utf-8"))
        agent["skills"].append("harness-ai-plans")
        agent_path.write_text(json.dumps(agent), encoding="utf-8")
        updated = self.manager.stage_release(source)
        path = self.project / ".rigsmith" / "project.json"

        def change_to_custom_follow():
            settings = json.loads(path.read_text(encoding="utf-8"))
            settings.update({"profile": "custom-follow", "policy": "follow", "release": None, "profile_snapshot": None})
            path.write_text(json.dumps(settings), encoding="utf-8")
            return path.read_bytes()

        original = change_to_custom_follow()
        self.assertEqual(self.manager.projects()[0]["profile"], "default")
        self.assertIn("Profile: custom-follow", self.manager.context(self.project))
        with self.assertRaisesRegex(RigsmithError, "custom-follow.*harness-ai-plans"):
            self.manager.activate_release(updated["version_hash"], check_following_components=True)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.manager.active()["release"], self.release)

        wanted = self.manager.project_files(self.project, "default", "pinned", self.release)
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        self.assertEqual(self.manager.projects()[0]["policy"], "pinned")
        original = change_to_custom_follow()
        with self.assertRaisesRegex(RigsmithError, "custom-follow.*harness-ai-plans"):
            self.manager.activate_release(updated["version_hash"], check_following_components=True)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.manager.active()["release"], self.release)

        wanted = self.manager.project_files(self.project, "default", "follow")
        self.manager.apply_project(self.project, wanted, self.manager.plan_project(self.project, wanted), set())
        settings = json.loads(path.read_text(encoding="utf-8"))
        settings.update({"profile": "custom-follow", "policy": "pinned", "release": self.release,
                         "profile_snapshot": profile})
        path.write_text(json.dumps(settings), encoding="utf-8")
        original = path.read_bytes()
        self.assertEqual(self.manager.projects()[0]["policy"], "follow")
        self.manager.activate_release(updated["version_hash"], check_following_components=True)
        self.assertEqual(self.manager.active()["release"], updated["version_hash"])
        self.assertIn(self.release, self.manager.context(self.project))
        self.assertEqual(path.read_bytes(), original)

    def test_update_cleanup_failure_does_not_activate_release(self):
        source = self.root / "cleanup-upstream"
        shutil.copytree(self.manager.release(self.release), source)
        (source / "HARNESS.md").write_text("Staged but not activated", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "core.autocrlf=false", "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "Cleanup failure"], check=True)
        temporary_root = self.root / "cleanup-temp"
        temporary_root.mkdir()
        try:
            with patch("rigsmith.core.tempfile.tempdir", str(temporary_root)), patch("rigsmith.core.shutil.rmtree", side_effect=OSError("cleanup failed")):
                with self.assertRaisesRegex(OSError, "cleanup failed"):
                    self.manager.update(str(source))
            self.assertEqual(self.manager.active()["release"], self.release)
            self.assertTrue(any(item["valid"] and item["version_hash"] != self.release for item in self.manager.releases()))
        finally:
            for child in temporary_root.iterdir():
                self.assertEqual(child.resolve().parent, temporary_root.resolve())
                self.assertTrue(child.name.startswith("rigsmith-update-"))
                target = Path("\\\\?\\" + str(child.resolve())) if os.name == "nt" else child

                def clear_read_only(function, path, error):
                    if not isinstance(error[1], PermissionError):
                        raise error[1]
                    os.chmod(path, 0o700)
                    function(path)

                shutil.rmtree(target, onerror=clear_read_only)

    @unittest.skipUnless(os.name == "nt", "Windows long checkout paths are Windows-specific")
    def test_git_update_handles_long_temporary_checkout_paths(self):
        source = self.root / "upstream"
        shutil.copytree(self.manager.release(self.release), source)
        (source / "HARNESS.md").write_text("Long checkout update", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "core.autocrlf=false", "add", "."], check=True)
        subprocess.run(["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "Long checkout"], check=True)
        temporary_root = self.root / ("long-temp-" * 8)
        temporary_root.mkdir()
        checkout = temporary_root / "rigsmith-update-12345678" / "source"
        self.assertGreater(max(len(str(checkout / name)) for name in distribution_files(source)), 260)
        try:
            with patch("rigsmith.core.tempfile.tempdir", str(temporary_root)), patch.dict(os.environ, {
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.longpaths", "GIT_CONFIG_VALUE_0": "false",
            }):
                updated = self.manager.update(str(source))
            self.assertEqual(self.manager.active()["release"], updated["version_hash"])
            self.assertNotEqual(updated["version_hash"], self.release)
            self.assertEqual(list(temporary_root.iterdir()), [])
        finally:
            if temporary_root.exists():
                self.assertEqual(temporary_root.resolve().parent, self.root.resolve())
                shutil.rmtree(Path("\\\\?\\" + str(temporary_root.resolve())))

    def test_git_update_rejects_incompatible_following_custom_profile(self):
        profile = self.manager.profiles()["default"].copy()
        profile["id"] = "custom-follow"
        profile["skills"] = [skill for skill in profile["skills"] if skill != "harness-ai-plans"]
        self.manager.save_profile(profile)
        self.install(profile="custom-follow")
        pinned = self.root / "pinned-project"
        pinned.mkdir()
        wanted = self.manager.project_files(pinned, "custom-follow", "pinned", self.release)
        self.manager.apply_project(pinned, wanted, self.manager.plan_project(pinned, wanted), set())

        upstream = self.root / "changed-upstream"
        shutil.copytree(self.manager.release(self.release), upstream)
        agent_path = upstream / "agents" / "developer" / "agent.json"
        agent = json.loads(agent_path.read_text(encoding="utf-8"))
        agent["skills"].append("harness-ai-plans")
        agent_path.write_text(json.dumps(agent), encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(upstream)], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "core.autocrlf=false", "add", "."], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "Require another skill"], check=True)

        with self.assertRaisesRegex(RigsmithError, "custom-follow.*harness-ai-plans"):
            self.manager.update(str(upstream))
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertIn(self.release, self.manager.context(self.project))
        self.assertIn(self.release, self.manager.context(pinned))

        server = make_server(self.manager, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        opener.open(base + "/").read()
        request = urllib.request.Request(base + "/api/update", data=json.dumps({"upstream": str(upstream)}).encode(),
                                         headers={"Content-Type": "application/json", "Origin": base})
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(request)
        self.assertEqual(error.exception.code, 400)
        detail = json.loads(error.exception.read())["error"]
        error.exception.close()
        self.assertIn("custom-follow", detail)
        self.assertIn("harness-ai-plans", detail)
        self.assertIn(str(self.project), detail)
        self.assertEqual(self.manager.active()["release"], self.release)
        self.assertFalse(json.loads(opener.open(base + "/api/runtime").read())["restart_required"])

        candidate = next(item["version_hash"] for item in self.manager.releases()
                         if item["valid"] and item["version_hash"] != self.release)
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home)]
        result = subprocess.run([*cli, "rollback", candidate], capture_output=True, text=True,
                                encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 2)
        self.assertIn("custom-follow", result.stderr)
        rollback = urllib.request.Request(base + "/api/rollback", data=json.dumps({"release": candidate}).encode(),
                                          headers={"Content-Type": "application/json", "Origin": base})
        with self.assertRaises(urllib.error.HTTPError) as error:
            opener.open(rollback)
        self.assertEqual(error.exception.code, 400)
        self.assertIn("harness-ai-plans", error.exception.read().decode())
        error.exception.close()
        self.assertEqual(self.manager.active()["release"], self.release)

        self.manager.apply_project(self.project, None, self.manager.plan_project(self.project, None), set())
        updated = self.manager.update(str(upstream))
        self.assertNotEqual(updated["version_hash"], self.release)
        self.assertEqual(self.manager.active()["release"], updated["version_hash"])
        self.assertIn(self.release, self.manager.context(pinned))

    def test_git_update_keeps_pinned_release_and_moves_following_project(self):
        self.install(policy="pinned", release=self.release)
        following = self.root / "following"
        following.mkdir()
        wanted = self.manager.project_files(following, "default")
        self.manager.apply_project(following, wanted, self.manager.plan_project(following, wanted), set())
        upstream = self.root / "upstream"
        shutil.copytree(self.manager.release(self.release), upstream)
        (upstream / "HARNESS.md").write_text("Updated guidance", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(upstream)], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "core.autocrlf=false", "add", "."], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Update"], check=True)
        branch = subprocess.run(["git", "-C", str(upstream), "branch", "--show-current"], check=True,
                                capture_output=True, text=True).stdout.strip()
        updated = self.manager.update(str(upstream), branch)
        self.assertEqual(self.manager.active()["branch"], branch)
        self.assertFalse(self.manager.check_update()["update_available"])
        self.assertNotEqual(updated["version_hash"], self.release)
        self.assertEqual(self.manager.project_status(self.project)["release"]["version_hash"], self.release)
        self.assertEqual(self.manager.project_status(following)["release"]["version_hash"], updated["version_hash"])
        self.assertIn("Updated guidance", self.manager.context(following))

    def test_cli_activation_install_update_pin_and_uninstall_workflow(self):
        upstream = self.root / "workflow-upstream"
        shutil.copytree(self.manager.release(self.release), upstream)
        (upstream / "HARNESS.md").write_text("First workflow guidance", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(upstream)], check=True)
        subprocess.run(["git", "-C", str(upstream), "-c", "core.autocrlf=false", "add", "."], check=True)
        git_commit = ["git", "-C", str(upstream), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm"]
        subprocess.run([*git_commit, "Initial"], check=True)

        home = self.root / "h"
        activate = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(home),
                    "activate", "--source", str(upstream), "--upstream", str(upstream), "--client", "codex"]
        subprocess.run(activate, cwd=self.root, check=True, capture_output=True, text=True)
        manager = Manager(home)
        first = manager.active()["release"]
        cli = [sys.executable, str(home / ".rigsmith" / "bin" / "rigsmith.py")]

        project = self.root / "workflow-project"
        project.mkdir()
        (project / "AGENTS.md").write_text("Project guidance", encoding="utf-8")
        (project / ".agents").mkdir()
        (project / ".agents" / "keep.txt").write_text("Keep this", encoding="utf-8")
        (project / ".rigsmith").mkdir()
        router = project / ".rigsmith" / "RIGSMITH.md"
        router.write_text("Existing wrapper", encoding="utf-8")
        preview = subprocess.run([*cli, "plan", "--project", str(project)], cwd=self.root,
                                 check=True, capture_output=True, text=True)
        self.assertIn(f"Project: {project.resolve()}", preview.stdout)
        self.assertIn(".rigsmith/RIGSMITH.md", preview.stdout)
        self.assertEqual(router.read_text(encoding="utf-8"), "Existing wrapper")
        install = [*cli, "install", "--project", str(project), "--apply"]
        refused = subprocess.run(install, cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(f"Project: {project.resolve()}", refused.stdout)
        self.assertIn(".rigsmith/RIGSMITH.md", refused.stdout)
        self.assertEqual(router.read_text(encoding="utf-8"), "Existing wrapper")
        subprocess.run([*install, "--overwrite-all"], cwd=self.root, check=True, capture_output=True, text=True)
        (project / ".rigsmith" / "context.md").write_text("Pinned project notes", encoding="utf-8")
        subprocess.run([*cli, "pin", first, "--project", str(project), "--overwrite-all"],
                       cwd=self.root, check=True, capture_output=True, text=True)

        following = self.root / "workflow-following"
        following.mkdir()
        subprocess.run([*cli, "install", "--project", str(following), "--apply"],
                       cwd=self.root, check=True, capture_output=True, text=True)
        (upstream / "HARNESS.md").write_text("Updated workflow guidance", encoding="utf-8")
        subprocess.run(["git", "-C", str(upstream), "-c", "core.autocrlf=false", "add", "HARNESS.md"], check=True)
        subprocess.run([*git_commit, "Update"], check=True)
        subprocess.run([*cli, "update"], cwd=self.root, check=True, capture_output=True, text=True)
        second = manager.active()["release"]
        self.assertNotEqual(first, second)
        self.assertEqual(manager.project_status(project)["release"]["version_hash"], first)
        self.assertEqual(manager.project_status(following)["release"]["version_hash"], second)
        self.assertEqual(manager.verify_release(first)["version_hash"], first)
        nested = project / "nested"
        nested.mkdir()
        environment = os.environ.copy()
        environment["PATH"] = str(home / ".rigsmith" / "bin") + os.pathsep + environment.get("PATH", "")
        if os.name == "nt":
            context_command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "rigsmith", "context"]
        else:
            context_command = ["rigsmith", "context"]
        pinned_context = subprocess.run(context_command, cwd=nested, env=environment, check=True,
                                        capture_output=True, text=True, encoding="utf-8", timeout=30).stdout
        following_context = subprocess.run(context_command, cwd=following, env=environment, check=True,
                                           capture_output=True, text=True, encoding="utf-8", timeout=30).stdout
        self.assertIn("First workflow guidance", pinned_context)
        self.assertIn("Pinned project notes", pinned_context)
        self.assertNotIn("Updated workflow guidance", pinned_context)
        self.assertIn("Updated workflow guidance", following_context)
        self.assertNotIn("Pinned project notes", following_context)

        router.write_text("Modified wrapper", encoding="utf-8")
        uninstall = [*cli, "uninstall", "--project", str(project), "--apply"]
        refused = subprocess.run(uninstall, cwd=self.root, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(router.read_text(encoding="utf-8"), "Modified wrapper")
        subprocess.run([*uninstall, "--overwrite-all"], cwd=self.root, check=True, capture_output=True, text=True)
        self.assertEqual(router.read_text(encoding="utf-8"), "Existing wrapper")
        self.assertEqual((project / ".rigsmith" / "context.md").read_text(encoding="utf-8"), "Pinned project notes")
        saved = {Path(item["stored"]).read_bytes() for item in manager.backups()}
        self.assertIn(b"Existing wrapper", saved)
        self.assertIn(b"Modified wrapper", saved)
        self.assertEqual((project / "AGENTS.md").read_text(encoding="utf-8"), "Project guidance")
        self.assertEqual((project / ".agents" / "keep.txt").read_text(encoding="utf-8"), "Keep this")

    def test_changing_upstream_uses_its_default_branch(self):
        def make_repository(name, branch):
            path = self.root / name
            shutil.copytree(self.manager.release(self.release), path)
            (path / "HARNESS.md").write_text(name, encoding="utf-8")
            subprocess.run(["git", "init", "-q", str(path)], check=True)
            subprocess.run(["git", "-C", str(path), "checkout", "-qb", branch], check=True)
            subprocess.run(["git", "-C", str(path), "-c", "core.autocrlf=false", "add", "."], check=True)
            subprocess.run(["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", name], check=True)
            return path

        first = make_repository("first", "first-branch")
        second = make_repository("second", "second-branch")
        self.manager.update(str(first), "first-branch")
        self.assertEqual(self.manager.active()["branch"], "first-branch")
        self.assertEqual(self.manager.check_update(str(second))["reference"], "HEAD")
        self.manager.update(str(second))
        self.assertEqual(self.manager.active()["upstream"], str(second))
        self.assertIsNone(self.manager.active()["branch"])
        self.assertEqual(self.manager.check_update()["reference"], "HEAD")
        repeated = self.manager.update()
        self.assertEqual(repeated["version_hash"], self.manager.active()["release"])

    def test_recover_preserves_journal_when_project_has_moved(self):
        self.install()
        with self.manager.connect() as db:
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("interrupted-move", str(self.project), "RIGSMITH.md", "CREATE", None,
                        digest(b"new"), None, "prepared"))
        moved = self.root / "moved-project"
        self.project.rename(moved)
        with self.assertRaisesRegex(RigsmithError, "Project directory is unavailable"):
            self.manager.recover()
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM operations WHERE id=?", ("interrupted-move",)).fetchone(),
                             ("prepared",))
        self.assertTrue((moved / ".rigsmith" / "RIGSMITH.md").is_file())

    def test_recover_completes_receipt_after_interrupted_write(self):
        wanted = self.manager.project_files(self.project, "default")
        self.manager.plan_project(self.project, wanted)
        path = self.project / ".rigsmith" / "RIGSMITH.md"
        path.parent.mkdir()
        path.write_bytes(wanted["RIGSMITH.md"])
        with self.manager.connect() as db:
            db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ("interrupted", str(self.project), "RIGSMITH.md", "CREATE", None,
                        digest(wanted["RIGSMITH.md"]), None, "prepared"))
        with self.assertRaises(RigsmithError):
            self.manager.plan_project(self.project, wanted)
        self.assertEqual(self.manager.recover()[0]["state"], "completed")
        actions = self.manager.plan_project(self.project, wanted)
        self.assertEqual(next(item for item in actions if item["path"] == "RIGSMITH.md")["status"], "KEEP")

    def test_web_launchers_accept_options_outside_checkout(self):
        checkout = self.root / "checkout with spaces"
        (checkout / "webui").mkdir(parents=True)
        (checkout / "scripts").mkdir()
        shutil.copytree(SOURCE_ROOT / "rigsmith", checkout / "rigsmith", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(SOURCE_ROOT / "scripts" / "harness.py", checkout / "scripts" / "harness.py")
        for name in ("serve.bat", "serve.sh"):
            shutil.copy2(SOURCE_ROOT / "webui" / name, checkout / "webui" / name)
        commands = []
        if os.name == "nt":
            commands.append([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "call",
                             str(checkout / "webui" / "serve.bat"), "--help"])
            git_bash = Path("C:/Program Files/Git/bin/bash.exe")
            if git_bash.is_file():
                commands.append([str(git_bash), str(checkout / "webui" / "serve.sh"), "--help"])
        else:
            commands.append(["sh", str(checkout / "webui" / "serve.sh"), "--help"])
        for command in commands:
            with self.subTest(command=command[0]):
                result = subprocess.run(command, cwd=self.root, capture_output=True, text=True,
                                        encoding="utf-8", timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--port", result.stdout)
                self.assertIn("--no-browser", result.stdout)

    def test_launcher_upgrade_and_selection(self):
        self.install(policy="pinned", release=self.release)
        script = self.manager.root / "bin/rigsmith.py"
        script.parent.mkdir(exist_ok=True)
        script.write_bytes(b"# older launcher")
        launcher(self.manager)
        self.assertIn(b"# older launcher", [Path(row["stored"]).read_bytes() for row in self.manager.backups()])
        active = self.manager.root / "active.json"
        other = "a" * 64
        shutil.copytree(self.manager.root / "releases" / self.release, self.manager.root / "releases" / other)
        active.write_text(json.dumps({"release": other}))
        if os.name == "nt":
            wrapped = subprocess.run([str(script.with_suffix(".cmd")), "context"], cwd=self.project,
                                     capture_output=True, text=True, timeout=30)
            self.assertEqual(wrapped.returncode, 0, wrapped.stderr)
            self.assertIn(self.release, wrapped.stdout)
        for options in ([], ["--home", str(self.manager.home)], [f"--home={self.manager.home}"]):
            result = subprocess.run([sys.executable, str(script), *options, "context"], cwd=self.project,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(self.release, result.stdout)
        journal = self.manager.root / "native-release-operation.json"
        journal.write_text(json.dumps({"preview": {"release": self.release}}))
        active.write_text(json.dumps({"release": "invalid"}))
        result = subprocess.run([sys.executable, str(script), "recover", "--help"], cwd=self.project,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_launcher_requires_selected_package(self):
        launcher(self.manager)
        script = self.manager.root / "bin/rigsmith.py"
        error = subprocess.run([sys.executable, "-B", str(script), "--unknown-launcher-option"],
                               cwd=self.project, capture_output=True, text=True, timeout=15)
        self.assertEqual(error.returncode, 2)
        self.assertIn("usage:", error.stderr)
        archive = self.manager.root / "releases" / self.release
        package = archive / "rigsmith"
        extra = self.root / "extra"
        extra.mkdir()
        env = dict(os.environ, PYTHONPATH=str(extra))
        (self.project / "rigsmith.py").write_text("raise SystemExit('decoy')")
        (extra / "rigsmith.py").write_text("raise SystemExit('path decoy')")
        hook = extra / "sitecustomize.py"
        original = (package / "__main__.py").read_bytes()
        initializer = (package / "__init__.py").read_bytes()
        if os.name == "nt":
            moved = archive.with_name("redirected")
            archive.rename(moved)
            try:
                subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(archive), str(moved)],
                               check=True, capture_output=True, timeout=15)
                rejected = subprocess.run([sys.executable, "-B", str(script), "context"], cwd=self.project,
                                          env=env, capture_output=True, text=True, timeout=15)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("invalid directory", rejected.stderr)
                self.assertEqual(len(rejected.stderr.splitlines()), 1)
            finally:
                if archive.exists() and archive.lstat().st_file_attributes & 0x400:
                    archive.rmdir()
                moved.rename(archive)
        active = self.manager.root / "active.json"
        for case, cause in [("spec", "invalid package origin"), ("scandir", "denied"), ("loader", "denied"),
                            ("origin", "invalid entry point origin"), ("directory", "invalid package file"), ("open", "denied"),
                            ("main", "__main__.py"), ("init", "__init__.py"),
                            ("archive", "missing"), ("invalid", "Invalid Rigsmith release")]:
            with self.subTest(case=case):
                if case == "spec":
                    hook.write_text("import importlib.util\n"
                                    "importlib.util.spec_from_file_location = lambda *a, **kw: None\n")
                elif case == "origin":
                    hook.write_text("""import importlib.util
factory = importlib.util.spec_from_file_location
def redirect(name, *args, **kwargs):
    spec = factory(name, *args, **kwargs)
    if name == 'rigsmith.__main__':
        spec.origin = 'decoy'
    return spec
importlib.util.spec_from_file_location = redirect
""")
                elif case == "loader":
                    hook.write_text("""from importlib.machinery import SourceFileLoader
original = SourceFileLoader.get_data
def read(self, path):
    if self.name == 'rigsmith' and path.endswith('.py'):
        raise PermissionError('loader denied')
    return original(self, path)
SourceFileLoader.get_data = read
""")
                elif case == "directory":
                    (package / "__main__.py").unlink()
                    (package / "__main__.py").mkdir()
                elif case in ("scandir", "open"):
                    hook.write_text(
                        "import sys\n"
                        "def deny(event, args):\n"
                        f"    if event == 'os.scandir' and str(args[0]) == {str(archive)!r}:\n"
                        "        raise PermissionError('access denied')\n"
                        if case == "scandir" else
                        "import sys\ndef deny(event, args):\n"
                        f"    if event == 'open' and args[0] == {str(package / '__main__.py')!r}:\n"
                        "        raise PermissionError('access denied')\n")
                    with hook.open("a") as stream:
                        stream.write("sys.addaudithook(deny)\n")
                elif case == "main":
                    (package / "__main__.py").unlink()
                elif case == "init":
                    (package / "__init__.py").unlink()
                elif case == "archive":
                    archive.rename(archive.with_name("offline"))
                else:
                    active.write_text(json.dumps({"release": "../bad"}))
                before = active.read_bytes()
                result = subprocess.run([sys.executable, "-B", str(script), "context"],
                                        cwd=self.project, env=env, capture_output=True, text=True, timeout=15)
                hook.unlink(missing_ok=True)
                if case == "archive":
                    archive.with_name("offline").rename(archive)
                elif case == "directory":
                    (package / "__main__.py").rmdir()
                    (package / "__main__.py").write_bytes(original)
                elif case in ("init", "main"):
                    (package / f"__{case}__.py").write_bytes(initializer if case == "init" else original)
                self.assertEqual(result.stdout, "")
                self.assertLess(len(result.stderr), 1024)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(active.read_bytes(), before)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr[-160:])
                self.assertIn(cause, result.stderr)
                if case != "invalid":
                    self.assertIn(self.release, result.stderr)

    def test_activation_launcher_runs_from_another_directory(self):
        other_home = self.root / "h x"
        project = self.root / "p x"
        project.mkdir()
        command = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(other_home)]
        subprocess.run([*command, "activate", "--client", "codex"], check=True, capture_output=True, text=True)
        launcher = other_home / ".rigsmith" / "bin" / "rigsmith.py"
        result = subprocess.run([sys.executable, str(launcher), "install", "--project", str(project), "--apply"],
                                cwd=self.root, check=True, capture_output=True, text=True)
        self.assertIn("Applied", result.stdout)
        self.assertTrue((other_home / ".codex" / "AGENTS.md").is_file())
        self.assertTrue((project / ".rigsmith" / "project.json").is_file())
        environment = os.environ.copy()
        environment["PATH"] = str(other_home / ".rigsmith" / "bin") + os.pathsep + environment.get("PATH", "")
        if os.name == "nt":
            path_command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "rigsmith", "projects"]
        else:
            path_command = ["rigsmith", "projects"]
        status = subprocess.run(path_command, cwd=self.root, env=environment,
                                capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(Path(json.loads(status.stdout)[0]["path"]).resolve(), project.resolve())
        alternate = subprocess.run([sys.executable, str(launcher), "--home", str(self.manager.home), "projects"],
                                   cwd=self.root, check=True, capture_output=True, text=True)
        self.assertEqual(json.loads(alternate.stdout), [])
        subprocess.run([sys.executable, str(launcher), "deactivate"],
                       cwd=self.root, check=True, capture_output=True, text=True)
        self.assertFalse((other_home / ".codex" / "AGENTS.md").exists())
        self.assertFalse((other_home / ".rigsmith" / "active.json").exists())
        self.assertTrue((project / ".rigsmith" / "project.json").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows user PATH registration is Windows-specific")
    def test_windows_path_registration_preserves_preexisting_entry(self):
        import winreg

        bin_path = str(self.manager.root / "bin")
        existing = r"C:\Tools"
        environment = {"path": existing + ";" + bin_path}
        key = MagicMock()
        def query(_key, _name):
            if "path" not in environment:
                raise FileNotFoundError()
            return environment["path"], winreg.REG_EXPAND_SZ
        def update(_key, _name, _reserved, _kind, value):
            environment["path"] = value
        def delete(_key, _name):
            del environment["path"]

        with (patch.object(Path, "home", return_value=self.manager.home),
              patch.object(winreg, "CreateKey", return_value=key),
              patch.object(winreg, "OpenKey", return_value=key),
              patch.object(winreg, "QueryValueEx", side_effect=query),
              patch.object(winreg, "SetValueEx", side_effect=update),
              patch.object(winreg, "DeleteValue", side_effect=delete),
              patch("rigsmith.cli.notify_windows_environment") as notify):
            register_path(self.manager)
            unregister_path(self.manager)
            self.assertEqual(environment["path"], existing + ";" + bin_path)
            notify.assert_not_called()

            environment["path"] = existing
            register_path(self.manager)
            register_path(self.manager)
            self.assertEqual(environment["path"], existing + ";" + bin_path)
            unregister_path(self.manager)
            self.assertEqual(environment["path"], existing)
            self.assertEqual(notify.call_count, 2)

            with patch("rigsmith.cli.atomic_write", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(RigsmithError, "previous PATH was restored"):
                    register_path(self.manager)
            self.assertEqual(environment["path"], existing)
            self.assertEqual(notify.call_count, 2)

            del environment["path"]
            with patch("rigsmith.cli.atomic_write", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(RigsmithError, "previous PATH was restored"):
                    register_path(self.manager)
            self.assertNotIn("path", environment)
            environment["path"] = existing

            def fail_restore(_key, _name, _reserved, _kind, value):
                if value == existing:
                    raise OSError("registry unavailable")
                environment["path"] = value

            with (patch.object(winreg, "SetValueEx", side_effect=fail_restore),
                  patch("rigsmith.cli.atomic_write", side_effect=OSError("disk full"))):
                with self.assertRaisesRegex(RigsmithError, "review the user PATH manually"):
                    register_path(self.manager)
            self.assertEqual(environment["path"], existing + ";" + bin_path)

    def test_unix_shell_registration_preserves_startup_files(self):
        for shell, names in (("bash", [".profile", ".bashrc", ".bash_profile"]),
                             ("zsh", [".profile", ".zprofile", ".zshrc"]),
                             ("fish", [".profile", ".config/fish/config.fish"])):
            with self.subTest(shell=shell):
                home = self.root / ("shell " + shell)
                home.mkdir()
                manager = Manager(home)
                for name in names:
                    path = home / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("user settings\n", encoding="utf-8")
                register_unix_path(manager, "/bin/" + shell)
                first = {name: (home / name).read_text(encoding="utf-8") for name in names}
                self.assertTrue(all("# Rigsmith" in value for value in first.values()))
                self.assertEqual(len(manager.backups()), len(names))
                register_unix_path(manager, "/bin/" + shell)
                self.assertEqual(first, {name: (home / name).read_text(encoding="utf-8") for name in names})
                unregister_unix_path(manager)
                self.assertTrue(all((home / name).read_text(encoding="utf-8") == "user settings\n" for name in names))

    def test_posix_path_line_handles_spaces_and_quotes(self):
        bash = shutil.which("bash")
        if not bash and os.name == "nt":
            candidate = Path("C:/Program Files/Git/bin/bash.exe")
            bash = str(candidate) if candidate.exists() else None
        if not bash:
            self.skipTest("Bash is unavailable")
        directory = "/tmp/rigsmith ' space"
        _, guarded, _ = unix_path_lines(directory)
        script = f"PATH=/usr/bin\n{guarded}\n{guarded}\nprintf '%s' \"$PATH\""
        result = subprocess.run([bash, "-c", script], check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.stdout, directory + ":/usr/bin")

    def test_unix_shell_registration_rejects_changes_during_backup(self):
        home = self.root / "shell-race"
        home.mkdir()
        manager = Manager(home)
        profile = home / ".profile"
        profile.write_text("original\n", encoding="utf-8")

        def edit_during_backup(path):
            path.write_text("newer user settings\n", encoding="utf-8")

        with patch.object(manager, "backup", side_effect=edit_during_backup):
            with self.assertRaisesRegex(RigsmithError, "changed during backup"):
                register_unix_path(manager, "")
        self.assertEqual(profile.read_text(encoding="utf-8"), "newer user settings\n")
        register_unix_path(manager, "")
        with patch.object(manager, "backup", side_effect=edit_during_backup):
            with self.assertRaisesRegex(RigsmithError, "changed during backup"):
                unregister_unix_path(manager)
        self.assertEqual(profile.read_text(encoding="utf-8"), "newer user settings\n")

    def test_unix_shell_registration_preserves_unowned_and_duplicate_lines(self):
        home = self.root / "shell-ownership"
        home.mkdir()
        manager = Manager(home)
        legacy, guarded, _ = unix_path_lines(str(manager.root / "bin"))
        profile = home / ".profile"
        profile.write_text(legacy + "\n", encoding="utf-8")
        register_unix_path(manager, "/bin/bash")
        bashrc = home / ".bashrc"
        with bashrc.open("a", encoding="utf-8") as output:
            output.write(guarded + "\n")
        unregister_unix_path(manager)
        self.assertEqual(profile.read_text(encoding="utf-8"), legacy + "\n")
        self.assertEqual(bashrc.read_text(encoding="utf-8"), guarded + "\n")

    def test_unix_shell_registration_restores_file_if_ownership_record_fails(self):
        home = self.root / "shell-record-failure"
        home.mkdir()
        manager = Manager(home)
        profile = home / ".profile"
        original = b"first\r\nsecond"
        profile.write_bytes(original)
        with patch("rigsmith.cli.save_unix_path_record", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RigsmithError, "was restored"):
                register_unix_path(manager, "")
        self.assertEqual(profile.read_bytes(), original)

        profile.unlink()
        with patch("rigsmith.cli.save_unix_path_record", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RigsmithError, "was restored"):
                register_unix_path(manager, "")
        self.assertFalse(profile.exists())

        profile.write_bytes(original)
        def change_then_fail(_manager, _record):
            profile.write_bytes(b"newer settings\r\n")
            raise OSError("disk full")
        with patch("rigsmith.cli.save_unix_path_record", side_effect=change_then_fail):
            with self.assertRaisesRegex(RigsmithError, "review .* manually"):
                register_unix_path(manager, "")
        self.assertEqual(profile.read_bytes(), b"newer settings\r\n")
        original_with_crlf = b"first\r\nsecond\r\n"
        profile.write_bytes(original_with_crlf)
        register_unix_path(manager, "")
        self.assertTrue(profile.read_bytes().startswith(original_with_crlf))
        unregister_unix_path(manager)
        self.assertEqual(profile.read_bytes(), original_with_crlf)

    def test_failed_backup_does_not_overwrite_conflict(self):
        router = self.project / ".rigsmith" / "RIGSMITH.md"
        router.parent.mkdir()
        router.write_text("User content", encoding="utf-8")
        wanted = self.manager.project_files(self.project, "default")
        plan = self.manager.plan_project(self.project, wanted)
        with patch.object(self.manager, "backup", side_effect=OSError("backup failed")):
            with self.assertRaises(OSError):
                self.manager.apply_project(self.project, wanted, plan, set())
        self.assertEqual(router.read_text(encoding="utf-8"), "User content")

    def test_restore_rejects_destination_changed_during_backup(self):
        path = self.project / "example.txt"
        path.write_text("Original", encoding="utf-8")
        backup_id = self.manager.backup(path)
        path.write_text("Current", encoding="utf-8")
        backup = self.manager.backup

        def change_during_backup(target):
            result = backup(target)
            path.write_text("Newer change", encoding="utf-8")
            return result

        with patch.object(self.manager, "backup", side_effect=change_during_backup):
            with self.assertRaises(RigsmithError):
                self.manager.restore_backup(backup_id)
        self.assertEqual(path.read_text(encoding="utf-8"), "Newer change")

    def test_restore_backs_up_replaced_bytes_and_can_create_missing_file(self):
        path = self.project / "example.txt"
        path.write_text("Original", encoding="utf-8")
        backup_id = self.manager.backup(path)
        path.write_text("Current", encoding="utf-8")
        self.manager.restore_backup(backup_id)
        self.assertEqual(path.read_text(encoding="utf-8"), "Original")
        self.assertTrue(any(Path(item["stored"]).read_text(encoding="utf-8") == "Current"
                            for item in self.manager.backups()))
        path.unlink()
        self.manager.restore_backup(backup_id)
        self.assertEqual(path.read_text(encoding="utf-8"), "Original")

    def test_restore_does_not_overwrite_a_file_created_after_review(self):
        path = self.project / "example.txt"
        path.write_text("Original", encoding="utf-8")
        backup_id = self.manager.backup(path)
        path.unlink()

        def create_before_write(destination, data):
            destination.write_text("Concurrent file", encoding="utf-8")
            exclusive_write(destination, data)

        with patch("rigsmith.core.exclusive_write", side_effect=create_before_write):
            with self.assertRaises(FileExistsError):
                self.manager.restore_backup(backup_id)
        self.assertEqual(path.read_text(encoding="utf-8"), "Concurrent file")

    def test_legacy_cleanup_preserves_selected_modifications(self):
        subprocess.run([sys.executable, str(SOURCE_ROOT / "scripts" / "legacy_installer.py"), "install",
                        "--target", "codex", "--home", str(self.manager.home), "--apply"],
                       check=True, capture_output=True, text=True)
        path = self.manager.home / ".codex" / "agents" / "harness-developer.toml"
        path.write_text("Modified agent", encoding="utf-8")
        plan = self.manager.legacy_plan()
        self.assertTrue(any(item["status"] == "CONFLICT_REMOVE" for item in plan))
        self.manager.apply_legacy(plan, {"codex:.codex/agents/harness-developer.toml"})
        self.assertEqual(path.read_text(encoding="utf-8"), "Modified agent")
        remaining = self.manager.legacy_plan()
        self.assertEqual(len(remaining), 1)
        self.assertTrue(self.manager.backups())

    def test_client_home_override_and_codex_override_file(self):
        custom = self.root / "codex-config"
        custom.mkdir()
        override = custom / "AGENTS.override.md"
        override.write_text("Personal", encoding="utf-8")
        with patch("rigsmith.core.Path.home", return_value=self.manager.home), patch.dict("os.environ", {"CODEX_HOME": str(custom)}):
            self.assertEqual(self.manager.router_path("codex"), override)
            self.manager.install_router("codex")
            self.manager.remove_router("codex")
        self.assertEqual(override.read_text(encoding="utf-8"), "Personal")

    def test_codex_loads_global_router_in_prompt(self):
        codex = shutil.which("codex")
        if codex is None:
            self.skipTest("Codex CLI is unavailable")
        help_result = subprocess.run([codex, "debug", "prompt-input", "--help"], capture_output=True, timeout=30)
        if help_result.returncode:
            self.skipTest("Codex CLI does not support prompt inspection")
        self.manager.install_router("codex")
        self.install()
        environment = os.environ.copy()
        environment["CODEX_HOME"] = str(self.manager.home / ".codex")
        result = subprocess.run([codex, "-C", str(self.project), "debug", "prompt-input", "Inspect Rigsmith discovery"],
                                env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rigsmith router begin", result.stdout)
        self.assertIn(".rigsmith/RIGSMITH.md", result.stdout)

    def test_numbered_conflict_choices_select_files_to_preserve(self):
        plan = [{"path": name, "status": "CONFLICT"} for name in ("one", "two", "three")]
        plan.append({"path": "managed-update", "status": "UPDATE"})
        args = Namespace(overwrite_all=False, preserve_conflicts=False)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="1,3,4"), patch("builtins.print") as output:
            self.assertEqual(choose_conflicts(plan, args, path_prefix=".rigsmith/"), {"one", "three", "managed-update"})
            output.assert_any_call("1. .rigsmith/one")
            output.assert_any_call("4. .rigsmith/managed-update")
        with patch("sys.stdin.isatty", return_value=False):
            with self.assertRaises(RigsmithError):
                choose_conflicts([plan[-1]], args)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=EOFError):
            with self.assertRaisesRegex(RigsmithError, "non-interactive"):
                choose_conflicts(plan, args)
            with self.assertRaisesRegex(RigsmithError, "input ended"):
                choose_clients()
        self.assertEqual(choose_conflicts([plan[-1]], Namespace(overwrite_all=True, preserve_conflicts=False)), set())


if __name__ == "__main__":
    unittest.main()
