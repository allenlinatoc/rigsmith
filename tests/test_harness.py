import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/legacy_installer.py"


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "home"

    def call(self, *args, code=0):
        result = subprocess.run([sys.executable, str(CLI), *args], cwd=self.temp.name,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + "\n" + result.stderr)
        return result.stdout + result.stderr

    def install(self, target="codex", *args, code=0):
        return self.call("install", "--target", target, "--home", str(self.home), "--apply", *args, code=code)

    def put(self, relative, content):
        p = self.home / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def receipt(self, target="codex"):
        return self.home / ".portable-ai-harness" / "receipts" / f"{target}.json"

    def test_validate(self):
        self.assertIn("VALID:", self.call("validate"))

    def test_legacy_user_skill_namespace_has_safe_destination_boundaries(self):
        spec = importlib.util.spec_from_file_location("legacy_installer_test", CLI)
        installer = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = installer
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(installer)
        self.assertIn("SKILL.md", installer.skill_package("user-tempfolder-mgmt"))
        self.assertIn("SKILL.md", installer.skill_package("versioning-semantic"))
        with self.assertRaises(installer.HarnessError):
            installer.skill_package("foreign-skill")
        for client, config in installer.TARGETS.items():
            with self.subTest(client=client):
                root = config["skills"]
                self.assertTrue(installer.allowed_destination(client, f"{root}/user-tempfolder-mgmt/SKILL.md"))
                self.assertTrue(installer.allowed_destination(client, f"{root}/versioning-semantic/SKILL.md"))
                self.assertFalse(installer.allowed_destination(client, f"{root}/foreign-skill/SKILL.md"))
                if config["agents"]:
                    self.assertFalse(installer.allowed_destination(client, f"{config['agents']}/user-role.{config['format']}"))

    def test_plan_and_install_without_apply_are_read_only(self):
        for command in ("plan", "install"):
            report = self.call(command, "--target", "codex", "--home", str(self.home))
            self.assertIn("Dry run", report)
            self.assertFalse(self.home.exists())

    def test_default_installs_native_codex_skills_and_roles_without_global_instruction(self):
        self.install()
        skill = self.home / ".agents/skills/harness-code-review/SKILL.md"
        self.assertEqual(skill.read_bytes(), (ROOT / "skills/harness-code-review/SKILL.md").read_bytes())
        semantic = self.home / ".agents/skills/versioning-semantic/SKILL.md"
        self.assertEqual(semantic.read_bytes(), (ROOT / "skills/versioning-semantic/SKILL.md").read_bytes())
        agent = self.home / ".codex/agents/harness-solution-architect.toml"
        meta = tomllib.loads(agent.read_text(encoding="utf-8"))
        self.assertEqual(meta["name"], "harness-solution-architect")
        self.assertIn("behavioral guidance only", meta["developer_instructions"])
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())
        receipt = json.loads(self.receipt().read_text())
        for rel, digest in receipt["files"].items():
            self.assertEqual(hashlib.sha256((self.home / rel).read_bytes()).hexdigest(), digest)

    def test_native_global_instructions_are_opt_in(self):
        self.install("claude", "--include-instructions")
        path = self.home / ".claude/CLAUDE.md"
        self.assertIn("Shared AI operating guidance", path.read_text(encoding="utf-8"))
        agent = self.home / ".claude/agents/harness-code-reviewer.md"
        self.assertTrue(agent.read_text(encoding="utf-8").startswith("---\nname:"))
        self.assertFalse((self.home / ".claude/settings.json").exists())

    def test_existing_project_and_user_files_are_preserved(self):
        project = self.put("projects/demo/AGENTS.md", "Existing project")
        existing = self.put(".codex/AGENTS.md", "Existing user instruction")
        user_skill = self.put(".agents/skills/my-own/SKILL.md", "Existing skill")
        self.install()
        self.assertEqual(project.read_text(), "Existing project")
        self.assertEqual(existing.read_text(), "Existing user instruction")
        self.assertEqual(user_skill.read_text(), "Existing skill")

    def test_conflicting_unmanaged_instruction_blocks_entire_apply(self):
        path = self.put(".codex/AGENTS.md", "My own guidance")
        report = self.install("codex", "--include-instructions", code=2)
        self.assertIn("CONFLICT", report)
        self.assertEqual(path.read_text(), "My own guidance")
        self.assertFalse(self.receipt().exists())
        self.assertFalse((self.home / ".agents").exists())

    def test_unmanaged_matching_bytes_are_not_adopted(self):
        src = ROOT / "skills/harness-code-review/SKILL.md"
        p = self.home / ".agents/skills/harness-code-review/SKILL.md"
        p.parent.mkdir(parents=True)
        p.write_bytes(src.read_bytes())
        self.install(code=2)
        self.assertEqual(p.read_bytes(), src.read_bytes())
        self.assertFalse(self.receipt().exists())

    def test_foreign_leaf_in_matching_skill_package_is_conflict(self):
        p = self.put(".agents/skills/harness-code-review/personal.md", "Personal")
        self.install(code=2)
        self.assertEqual(p.read_text(), "Personal")
        self.assertFalse(self.receipt().exists())

    def test_idempotence_and_preserve_user_modified_file(self):
        self.install()
        first_receipt = self.receipt().read_bytes()
        report = self.install()
        self.assertIn("KEEP", report)
        self.assertEqual(first_receipt, self.receipt().read_bytes())
        changed = self.put(".codex/agents/harness-code-reviewer.toml", "user edit")
        self.install(code=2)
        self.call("uninstall", "--target", "codex", "--home", str(self.home), "--apply", code=2)
        self.assertEqual(changed.read_text(), "user edit")
        self.assertTrue(self.receipt().exists())

    def test_profile_stale_requires_explicit_prune(self):
        self.install("codex", "--profile", "servicenow")
        stale = self.home / ".agents/skills/harness-servicenow-design/SKILL.md"
        self.assertTrue(stale.exists())
        report = self.install("codex", "--profile", "advisory")
        self.assertIn("STALE", report)
        self.assertTrue(stale.exists())
        self.install("codex", "--profile", "advisory", "--prune")
        self.assertFalse(stale.exists())
        self.assertFalse((self.home / ".codex/agents/harness-developer.toml").exists())

    def test_uninstall_preview_and_apply_preserve_unmanaged_artifacts(self):
        self.install()
        unrelated = self.put(".codex/agents/personal.toml", "user content")
        native_skill = self.home / ".agents/skills/harness-code-review/SKILL.md"
        semantic_skill = self.home / ".agents/skills/versioning-semantic/SKILL.md"
        self.assertTrue(semantic_skill.is_file())
        self.call("uninstall", "--target", "codex", "--home", str(self.home))
        self.assertTrue(native_skill.exists())
        self.call("uninstall", "--target", "codex", "--home", str(self.home), "--apply")
        self.assertFalse(native_skill.exists())
        self.assertFalse(semantic_skill.exists())
        self.assertFalse(self.receipt().exists())
        self.assertEqual(unrelated.read_text(), "user content")

    def test_symlink_is_rejected(self):
        self.home.mkdir()
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        try:
            (self.home / ".agents").symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        self.install(code=2)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.receipt().exists())

    def test_invalid_receipt_cannot_target_unrelated_file(self):
        other = self.put("projects/demo/AGENTS.md", "project instruction")
        self.put(".portable-ai-harness/receipts/codex.json",
                 json.dumps({"schema_version": 1, "target": "codex", "files":
                             {"projects/demo/AGENTS.md": hashlib.sha256(other.read_bytes()).hexdigest()}}))
        self.call("uninstall", "--target", "codex", "--home", str(self.home), "--apply", code=2)
        self.assertEqual(other.read_text(), "project instruction")

    def test_copilot_native_filename(self):
        self.install("copilot", "--include-instructions")
        p = self.home / ".copilot/agents/harness-code-reviewer.agent.md"
        self.assertTrue(p.is_file())
        self.assertTrue((self.home / ".copilot/copilot-instructions.md").exists())
        self.assertTrue((self.home / ".copilot/skills/harness-code-review/SKILL.md").exists())

    def test_gemini_explicit_partial_and_alias_reuse(self):
        report = self.install("gemini", code=2)
        self.assertIn("UNSUPPORTED", report)
        self.assertFalse(self.home.exists())
        self.install("codex")
        report = self.install("gemini", "--allow-partial", "--include-instructions")
        self.assertIn("Reusing identical shared skill alias", report)
        self.assertFalse((self.home / ".gemini/skills").exists())
        self.assertTrue((self.home / ".gemini/GEMINI.md").exists())
        self.call("uninstall", "--target", "gemini", "--home", str(self.home), "--apply")
        self.assertTrue((self.home / ".agents/skills/harness-code-review/SKILL.md").exists())

    def test_gemini_standalone_skill_install(self):
        self.install("gemini", "--allow-partial")
        self.assertTrue((self.home / ".gemini/skills/harness-code-review/SKILL.md").exists())
        self.assertFalse((self.home / ".gemini/agents").exists())

    def test_explicit_home_cannot_be_project_repo_root(self):
        self.home.mkdir()
        (self.home / ".git").mkdir()
        self.install(code=2)
        self.assertFalse((self.home / ".agents").exists())
        self.assertFalse(self.receipt().exists())

    def test_render_prints_without_writes(self):
        result = self.call("instructions", "--profile", "servicenow")
        self.assertIn("ServiceNow design considerations", result)
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    unittest.main()
