"""Disposable-project checks for the plan management tools."""

import base64
from contextlib import contextmanager
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "harness-ai-plans" / "scripts" / "manage-plans.py"
POWERSHELL_SCRIPT = SCRIPT.with_suffix(".ps1")
ROOT = SCRIPT.parents[3]


class PlanManagementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name)
        self.plans = self.project / ".rigsmith" / "plans"
        self.plans.mkdir(parents=True)
        self.today = dt.date.today()

    def plan(self, days, status="Pending"):
        date = self.today - dt.timedelta(days=days)
        folder = self.plans / f"{date:%Y%m%d}-example-abcd1234"
        folder.mkdir()
        (folder / "README.md").write_text(
            f"# Example\nStatus: {status}\nCreated: {date.isoformat()}\n\n## Checkpoint\nStatus: In progress\n",
            encoding="utf-8",
        )
        return folder

    def run_tool(self, *arguments):
        return subprocess.run([sys.executable, str(SCRIPT), "--project-root", str(self.project), *arguments],
                              capture_output=True, text=True, encoding="utf-8")

    def run_powershell(self, *arguments):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        return subprocess.run([runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT),
                               "-ProjectRoot", str(self.project), *arguments],
                              capture_output=True, text=True, encoding="utf-8")

    def test_legacy_inspect_uses_current_header_not_historical_checkpoint(self):
        folder = self.plan(0, "Complete")
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(result.stdout)["plans"][0]
        self.assertEqual(record["id"], folder.name)
        self.assertEqual(record["manifest"]["status"], "complete")
        self.assertTrue(record["migration_needed"])
        self.assertFalse((folder / "plan.json").exists())

    def test_unsupported_python_is_rejected_before_any_plan_mutation(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("version_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        folder = self.plan(0)
        diagnostics = io.StringIO()
        with patch.object(manager.sys, "version_info", (3, 10)), patch.object(manager.sys, "stderr", diagnostics):
            self.assertEqual(manager.main(), 2)
        self.assertIn("Python 3.11 or later is required", diagnostics.getvalue())
        self.assertFalse((folder / "plan.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound scanned-file reads")
    def test_python_tree_summary_rejects_replacement_before_read(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("scanned_file_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        folder = self.plan(0)
        victim = folder / "artifact.txt"
        victim.write_bytes(b"reviewed contents")
        outside = self.project / "outside.txt"
        outside.write_bytes(b"outside sentinel")
        inventory = manager.inventory_tree

        def replace_after_scan(root):
            entries = inventory(root)
            victim.unlink()
            os.link(outside, victim)
            return entries

        with patch.object(manager, "inventory_tree", replace_after_scan):
            with self.assertRaises(manager.UnsafePath):
                manager.tree_summary(folder)
        self.assertEqual(outside.read_bytes(), b"outside sentinel")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound scanned-file reads")
    def test_python_completion_fingerprint_rejects_replaced_markdown(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("completion_scan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        folder = self.plan(0)
        victim = folder / "README.md"
        outside = self.project / "outside.txt"
        outside.write_bytes(b"outside sentinel")
        entries = manager.inventory_tree(folder)
        victim.unlink()
        os.link(outside, victim)
        with self.assertRaises(manager.UnsafePath):
            manager.completion_fingerprint(entries)
        self.assertEqual(outside.read_bytes(), b"outside sentinel")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound scanned-file reads")
    def test_powershell_completion_rejects_replaced_markdown(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        master = folder / "PLAN.md"
        (folder / "README.md").rename(master)
        line = base64.b64encode(b"PLAN.md") + b" " + hashlib.sha256(master.read_bytes()).hexdigest().encode() + b"\n"
        manifest = {"schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
                    "status": "complete", "overarching_plan": "PLAN.md",
                    "completion_fingerprint": hashlib.sha256(line).hexdigest()}
        (folder / "plan.json").write_text(json.dumps(manifest), encoding="utf-8")
        outside = self.project / "outside.txt"
        outside.write_bytes(b"outside sentinel")
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            shutil.copytree(SCRIPT.parent.parent, skill, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            script = skill / "scripts" / "manage-plans.ps1"
            source = script.read_text(encoding="utf-8")
            marker = "function Get-CompletionFingerprint([object[]]$Entries) {"
            self.assertEqual(source.count(marker), 1)
            injection = ("\n    $victim = ($Entries | Where-Object { $_.Relative -ceq 'PLAN.md' }).Path\n"
                         "    [IO.File]::Delete($victim)\n"
                         "    New-Item -ItemType HardLink -Path $victim -Target $env:RIGSMITH_TEST_SENTINEL | Out-Null\n")
            script.write_text(source.replace(marker, marker + injection), encoding="utf-8")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "cleanup", "-Mode", "completed"],
                                    capture_output=True, text=True, encoding="utf-8",
                                    env={**os.environ, "RIGSMITH_TEST_SENTINEL": str(outside)})
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["skipped"][0]["id"], folder.name)
        self.assertEqual(outside.read_bytes(), b"outside sentinel")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound scanned-file reads")
    def test_migration_snapshot_rejects_replacement_in_both_runtimes(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("migration_scan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        outside = self.project / "outside.txt"
        outside.write_bytes(b"outside sentinel")
        folder = self.plan(0)
        victim = folder / "artifact.md"
        victim.write_bytes(b"reviewed contents")
        read = manager.read_scanned_file
        count = 0

        def replace_on_snapshot(path, info):
            nonlocal count
            if path == victim:
                count += 1
                if count == 3:
                    victim.unlink()
                    os.link(outside, victim)
            return read(path, info)

        with patch.object(manager, "read_scanned_file", replace_on_snapshot):
            with self.assertRaises(manager.UnsafePath):
                manager.migration_preview(self.project, self.plans, "config", folder.name)
        self.assertEqual(count, 3)
        victim.unlink()
        victim.write_bytes(b"reviewed contents")
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            shutil.copytree(SCRIPT.parent.parent, skill, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            script = skill / "scripts" / "manage-plans.ps1"
            source = script.read_text(encoding="utf-8")
            marker = "$original = Read-ScannedEntry $entry"
            self.assertEqual(source.count(marker), 1)
            injection = ("if ($entry.Relative -ceq 'artifact.md') { [IO.File]::Delete($entry.Path); "
                         "New-Item -ItemType HardLink -Path $entry.Path -Target $env:RIGSMITH_TEST_SENTINEL | Out-Null }\n            ")
            script.write_text(source.replace(marker, injection + marker), encoding="utf-8")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "migrate", "-PlanId", folder.name],
                                    capture_output=True, text=True, encoding="utf-8",
                                    env={**os.environ, "RIGSMITH_TEST_SENTINEL": str(outside)})
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(outside.read_bytes(), b"outside sentinel")

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound scanned-file reads")
    def test_discovery_rejects_scanned_file_replacement_in_both_runtimes(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("discovery_scan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        outside = self.project / "outside.txt"
        outside.write_bytes(b"outside sentinel")
        folder = self.plan(0)
        for filename in ("README.md", "plan.json"):
            with self.subTest(filename=filename):
                victim = folder / filename
                if filename == "plan.json":
                    victim.write_text(json.dumps({"schema_version": 1, "id": folder.name,
                        "created": self.today.isoformat(), "status": "pending", "overarching_plan": "README.md",
                        "completion_fingerprint": None}), encoding="utf-8")
                original = victim.read_bytes()
                inventory = manager.inventory_tree

                def replace_after_scan(root):
                    entries = inventory(root)
                    victim.unlink()
                    os.link(outside, victim)
                    return entries

                with patch.object(manager, "inventory_tree", replace_after_scan):
                    with self.assertRaises(manager.Invalid):
                        manager.inspect_one(folder)
                victim.unlink()
                victim.write_bytes(original)
                with tempfile.TemporaryDirectory() as temporary:
                    skill = Path(temporary) / "skill"
                    shutil.copytree(SCRIPT.parent.parent, skill, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                    script = skill / "scripts" / "manage-plans.ps1"
                    source = script.read_text(encoding="utf-8")
                    marker = "function Read-ScannedEntry($Entry) {"
                    self.assertEqual(source.count(marker), 1)
                    injection = ("\n    if ($Entry.Relative -ceq $env:RIGSMITH_TEST_VICTIM) { "
                                 "[IO.File]::Delete($Entry.Path); New-Item -ItemType HardLink "
                                 "-Path $Entry.Path -Target $env:RIGSMITH_TEST_SENTINEL | Out-Null }\n")
                    script.write_text(source.replace(marker, marker + injection), encoding="utf-8")
                    result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                             "-Operation", "inspect", "-PlanId", folder.name],
                                            capture_output=True, text=True, encoding="utf-8",
                                            env={**os.environ, "RIGSMITH_TEST_SENTINEL": str(outside),
                                                 "RIGSMITH_TEST_VICTIM": filename})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["plans"], [])
                self.assertEqual(outside.read_bytes(), b"outside sentinel")
                victim.unlink()
                victim.write_bytes(original)

    @unittest.skipUnless(os.name == "nt", "Windows handle-bound scanned-file reads")
    def test_powershell_tree_summary_rejects_replacement_before_read(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        victim = folder / "artifact.txt"
        victim.write_bytes(b"reviewed contents")
        outside = self.project / "outside.txt"
        outside.write_bytes(b"outside sentinel")
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            shutil.copytree(SCRIPT.parent.parent, skill, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            script = skill / "scripts" / "manage-plans.ps1"
            source = script.read_text(encoding="utf-8")
            marker = "$identity = [RigsmithWindowsIdentity]::Read($entry.Path)"
            self.assertEqual(source.count(marker), 1)
            injection = ("\n        if ($entry.Relative -ceq 'artifact.txt') { "
                         "[IO.File]::Delete($entry.Path); New-Item -ItemType HardLink "
                         "-Path $entry.Path -Target $env:RIGSMITH_TEST_SENTINEL | Out-Null }")
            script.write_text(source.replace(marker, marker + injection), encoding="utf-8")
            environment = {**os.environ, "RIGSMITH_TEST_SENTINEL": str(outside)}
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "cleanup", "-Mode", "age", "-Days", "0"],
                                    capture_output=True, text=True, encoding="utf-8", env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["candidates"], [])
        self.assertEqual(report["skipped"][0]["id"], folder.name)
        self.assertEqual(outside.read_bytes(), b"outside sentinel")

    def test_json_date_like_marker_remains_a_string_across_runtimes(self):
        config_dir = self.project / ".rigsmith" / "config"
        config_dir.mkdir()
        for marker in ("2026-12-23T00:00:00Z", 'quoted "value" \\ path', "marker\u0001", "marker\u0002", "è¨ˆç”»", "\U0001f680"):
            with self.subTest(marker=marker):
                (config_dir / "ai-plans.json").write_text(json.dumps({"ai_friendly_marker": marker}), encoding="utf-8")
                python = self.run_tool("--operation", "inspect")
                shell = self.run_powershell("-Operation", "inspect")
                self.assertEqual(python.returncode, 0, python.stderr)
                self.assertEqual(shell.returncode, 0, shell.stderr)
                self.assertEqual(json.loads(python.stdout)["config_fingerprint"], json.loads(shell.stdout)["config_fingerprint"])

    def test_unpaired_json_surrogates_are_rejected_across_runtimes(self):
        config_dir = self.project / ".rigsmith" / "config"
        config_dir.mkdir()
        for config in ({"ai_friendly_marker": "\ud800"}, {"ai_friendly_marker": "\udfff"}, {"\ud800": True}):
            with self.subTest(config=repr(config)):
                (config_dir / "ai-plans.json").write_text(json.dumps(config), encoding="utf-8")
                for result in (self.run_tool("--operation", "inspect"), self.run_powershell("-Operation", "inspect")):
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertIn("error", json.loads(result.stderr))

    def test_large_integer_configuration_is_equivalent_across_runtimes(self):
        config_dir = self.project / ".rigsmith" / "config"
        config_dir.mkdir()
        for value in (2**31, 2**63, 10**80):
            with self.subTest(value=value):
                (config_dir / "ai-plans.json").write_text(json.dumps({"sequence_increment": value, "max_stalled_attempts": value}), encoding="utf-8")
                python = self.run_tool("--operation", "inspect")
                shell = self.run_powershell("-Operation", "inspect")
                self.assertEqual(python.returncode, 0, python.stderr)
                self.assertEqual(shell.returncode, 0, shell.stderr)
                self.assertEqual(json.loads(python.stdout)["config_fingerprint"], json.loads(shell.stdout)["config_fingerprint"])
        for invalid in (True, 1.0, -1, 0):
            with self.subTest(invalid=invalid):
                (config_dir / "ai-plans.json").write_text(json.dumps({"sequence_increment": invalid}), encoding="utf-8")
                self.assertEqual(self.run_tool("--operation", "inspect").returncode, 2)
                self.assertEqual(self.run_powershell("-Operation", "inspect").returncode, 2)
        enormous = "1" + "0" * 5000
        (config_dir / "ai-plans.json").write_text('{"sequence_increment":' + enormous + '}', encoding="utf-8")
        python = self.run_tool("--operation", "inspect")
        shell = self.run_powershell("-Operation", "inspect")
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(json.loads(python.stdout)["config_fingerprint"], json.loads(shell.stdout)["config_fingerprint"])

    def test_large_age_threshold_and_noninteger_inputs_match_across_runtimes(self):
        folder = self.plan(0, "Complete")
        for value in (str(2**31), str(2**63), str(10**80)):
            with self.subTest(days=value):
                python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", value)
                shell = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", value)
                self.assertEqual(python.returncode, 0, python.stderr)
                self.assertEqual(shell.returncode, 0, shell.stderr)
                for result in (python, shell):
                    report = json.loads(result.stdout)
                    self.assertEqual(report["days"], int(value))
                    self.assertEqual(report["candidates"], [])
                    self.assertEqual(report["skipped"][0]["reason"], "below_threshold")
        enormous = "1" + "0" * 5000
        python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", enormous)
        shell = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", enormous)
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        for result in (python, shell):
            report = json.loads(result.stdout, parse_int=lambda value: value)
            self.assertEqual(report["days"], enormous)
            self.assertEqual(report["candidates"], [])
        for value in ("1.0", "1_0", "-1"):
            with self.subTest(invalid=value):
                python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", value)
                shell = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", value)
                self.assertEqual(python.returncode, 2, python.stderr or python.stdout)
                self.assertEqual(shell.returncode, 2, shell.stderr or shell.stdout)
        self.assertTrue((folder / "README.md").is_file())

    def test_python_extreme_age_threshold_without_interpreter_limit_changes(self):
        folder = self.plan(0, "Complete")
        enormous = "1" + "0" * 5000
        result = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", enormous)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout, parse_int=lambda value: value)
        self.assertEqual(report["days"], enormous)
        self.assertEqual(report["candidates"], [])
        self.assertTrue((folder / "README.md").is_file())
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("integer_limit_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        limit = sys.get_int_max_str_digits()
        self.assertEqual(manager.canonical_json(manager.parse_days(enormous)), enormous)
        self.assertEqual(sys.get_int_max_str_digits(), limit)

    def test_powershell_typed_age_threshold_accepts_integers_only(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0, "Complete")
        env = {**os.environ, "RIGSMITH_TEST_SCRIPT": str(POWERSHELL_SCRIPT), "RIGSMITH_TEST_PROJECT": str(self.project)}
        for expression, expected in (("([uint64]::MaxValue)", 0), ("([double]1.0)", 2), ("$true", 2)):
            with self.subTest(expression=expression):
                command = ("& $env:RIGSMITH_TEST_SCRIPT -ProjectRoot $env:RIGSMITH_TEST_PROJECT "
                           "-Operation cleanup -Mode age -Days " + expression + "; exit $LASTEXITCODE")
                result = subprocess.run([runtime, "-NoProfile", "-Command", command], env=env,
                                        capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, expected, result.stderr or result.stdout)
                if expected == 0:
                    self.assertEqual(json.loads(result.stdout)["days"], 2**64 - 1)
        self.assertTrue((folder / "README.md").is_file())

    def test_owner_confirmed_completion_and_conflicting_status(self):
        folder = self.plan(0, "Complete (owner-confirmed on 2026-12-21). Owner accepted limits.")
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(json.loads(result.stdout)["plans"][0]["manifest"]["status"], "complete")
        master = folder / "README.md"
        master.write_text(master.read_text(encoding="utf-8").replace("Created:", "Status: In progress\nCreated:"), encoding="utf-8")
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(json.loads(result.stdout)["plans"][0]["manifest"]["status"], "unknown")

    def test_legacy_created_date_with_period_and_owner_accepted_limits(self):
        folder = self.plan(1)
        date = (self.today - dt.timedelta(days=1)).isoformat()
        master = folder / "README.md"
        master.write_text(
            "# Example\n"
            f"Status: Complete as of {date}, with owner-accepted verification limitations. "
            "All subplans are closed.\n"
            f"Created: {date}.\n\n"
            "## Historical checkpoint\nStatus: In progress\n",
            encoding="utf-8",
        )
        for result in (self.run_tool("--operation", "cleanup", "--mode", "completed"),
                       self.run_powershell("-Operation", "cleanup", "-Mode", "completed")):
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual([candidate["id"] for candidate in report["candidates"]], [folder.name])
            self.assertEqual(report["candidates"][0]["status"], "complete")

    def test_indented_status_examples_do_not_complete_a_legacy_plan(self):
        folder = self.plan(0)
        master = folder / "README.md"
        master.write_text(f"# Example\n    Status: Complete\n  \tStatus: Complete\nCreated: {self.today.isoformat()}\n",
                          encoding="utf-8")
        for result in (self.run_tool("--operation", "cleanup", "--mode", "completed"),
                       self.run_powershell("-Operation", "cleanup", "-Mode", "completed")):
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["candidates"], [])
            self.assertEqual(report["skipped"][0]["reason"], "unknown_status")

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_declined_legacy_layout_keeps_discovery_and_existing_manifest_current(self):
        no_manifest = self.plan(0)
        legacy_master = no_manifest / "README.md"
        legacy_master.write_text(legacy_master.read_text(encoding="utf-8").replace("Status: Pending", "Status: In progress", 1),
                                 encoding="utf-8")
        backed = self.plan(1)
        original = (backed / "README.md").read_bytes()
        initialized = self.run_tool("--operation", "init", "--plan-id", backed.name, "--master", "README.md")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        fingerprint = json.loads(initialized.stdout)["manifest_fingerprint"]
        started = self.run_powershell("-Operation", "set-status", "-PlanId", backed.name, "-Status", "in_progress",
                                      "-ExpectedStatus", "pending", "-ExpectedManifestFingerprint", fingerprint)
        self.assertEqual(started.returncode, 0, started.stderr or started.stdout)
        self.assertEqual((backed / "README.md").read_bytes(), original)
        self.assertFalse((backed / "PLAN.md").exists())
        self.assertFalse((no_manifest / "plan.json").exists())
        for result in (self.run_tool("--operation", "inspect"), self.run_powershell("-Operation", "inspect")):
            self.assertEqual(result.returncode, 0, result.stderr)
            records = {record["id"]: record for record in json.loads(result.stdout)["plans"]}
            self.assertEqual(records[no_manifest.name]["metadata_source"], "legacy")
            self.assertEqual(records[no_manifest.name]["manifest"]["status"], "in_progress")
            self.assertTrue(records[no_manifest.name]["migration_needed"])
            self.assertEqual(records[backed.name]["metadata_source"], "manifest")
            self.assertEqual(records[backed.name]["manifest"]["status"], "in_progress")
            self.assertTrue(records[backed.name]["migration_needed"])

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_migration_preserves_indented_status_and_link_examples(self):
        for days, runtime in ((0, "python"), (1, "powershell")):
            with self.subTest(runtime=runtime):
                folder = self.plan(days)
                date = (self.today - dt.timedelta(days=days)).isoformat()
                master = folder / "README.md"
                master.write_text(f"# Example\nStatus: Pending\nCreated: {date}\n"
                                  "    Status: Complete\n  \t[Example](README.md)\n"
                                  "    ## Example heading\n[Actual](README.md#scope)\n", encoding="utf-8")
                if runtime == "python":
                    preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
                else:
                    preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
                self.assertEqual(preview.returncode, 0, preview.stderr)
                candidate = json.loads(preview.stdout)["candidates"][0]
                self.assertEqual(candidate["status"], "pending")
                self.assertEqual(len(candidate["link_rewrites"]), 1)
                path = self.project / "indented-review.json"
                path.write_text(preview.stdout, encoding="utf-8")
                if runtime == "python":
                    applied = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", folder.name)
                else:
                    applied = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
                self.assertEqual(applied.returncode, 0, applied.stderr or applied.stdout)
                result = (folder / "PLAN.md").read_text(encoding="utf-8")
                self.assertIn("    Status: Complete\n", result)
                self.assertIn("  \t[Example](README.md)\n", result)
                self.assertIn("    ## Example heading\n", result)
                self.assertIn("[Actual](PLAN.md#scope)", result)
                self.assertIn("Legacy status (before migration): Pending", result)

    def test_legacy_unrecognized_status_and_invalid_created_are_not_cleanup_candidates(self):
        folder = self.plan(0, "Complete")
        master = folder / "README.md"
        original = master.read_text(encoding="utf-8")
        master.write_text(original.replace("Created:", "Status: Awaiting review\nCreated:"), encoding="utf-8")
        for result in (self.run_tool("--operation", "cleanup", "--mode", "completed"),
                       self.run_powershell("-Operation", "cleanup", "-Mode", "completed")):
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["candidates"], [])
            self.assertEqual(report["skipped"][0]["reason"], "unknown_status")
        for completion in ("Complete as of 9999-01-01", "Complete as of 2026-02-30",
                           f"Complete as of {self.today.isoformat()}, but work is now in progress"):
            master.write_text(original.replace("Status: Complete", "Status: " + completion), encoding="utf-8")
            for result in (self.run_tool("--operation", "cleanup", "--mode", "completed"),
                           self.run_powershell("-Operation", "cleanup", "-Mode", "completed")):
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["candidates"], [])
                self.assertEqual(report["skipped"][0]["reason"], "unknown_status")
        master.write_text(original.replace(self.today.isoformat(), "not-a-date"), encoding="utf-8")
        for result in (self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0"),
                       self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")):
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["candidates"], [])
            self.assertEqual(report["skipped"][0]["reason"], "invalid_plan")
        self.assertTrue(master.is_file())

    def test_custom_master_requires_a_recorded_subplan_link(self):
        folder = self.plan(0)
        (folder / "README.md").unlink()
        (folder / "ROADMAP.md").write_text("# Roadmap\nObjectives: Example\nScope: Example\nStatus: Pending\n", encoding="utf-8")
        subplan = folder / "001-work.md"
        subplan.write_text("# Work\nOverarching plan: [Roadmap](ROADMAP.md)\n", encoding="utf-8")
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(json.loads(result.stdout)["plans"][0]["manifest"]["overarching_plan"], "ROADMAP.md")
        shell = self.run_powershell("-Operation", "inspect")
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(json.loads(result.stdout), json.loads(shell.stdout))
        subplan.unlink()
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(json.loads(result.stdout)["plans"], [])

    def test_age_preview_is_inclusive_and_read_only(self):
        old = self.plan(30)
        recent = self.plan(29)
        before = {p.name: (p / "README.md").read_bytes() for p in (old, recent)}
        result = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "30")
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual([c["id"] for c in preview["candidates"]], [old.name])
        self.assertEqual(preview["skipped"][0]["reason"], "below_threshold")
        self.assertIn("unfinished_or_unknown", preview["candidates"][0]["warnings"])
        self.assertEqual(before, {p.name: (p / "README.md").read_bytes() for p in (old, recent)})

    def test_invalid_manifest_does_not_fall_back_to_legacy(self):
        folder = self.plan(0, "Complete")
        (folder / "plan.json").write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["skipped"][0]["reason"], "invalid_manifest")
        self.assertIn("duplicate JSON field", preview["skipped"][0]["detail"])

    def test_invalid_manifest_status_is_rejected_by_both_runtimes(self):
        folder = self.plan(0, "Complete")
        manifest = {"schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
                    "status": "pending", "overarching_plan": "README.md", "completion_fingerprint": None}
        path = folder / "plan.json"
        for value in ("Complete", " pending", "pending ", "completed", "in-progress", "done", "failed",
                      "cancelled", "blocked", "", "pend\u00ading", None, True, 1, ["pending"], {}):
            with self.subTest(status=value):
                manifest["status"] = value
                path.write_text(json.dumps(manifest), encoding="utf-8")
                before = path.read_bytes()
                for result in (self.run_tool("--operation", "cleanup", "--mode", "completed"),
                               self.run_powershell("-Operation", "cleanup", "-Mode", "completed")):
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(report["candidates"], [])
                    skipped = report["skipped"][0]
                    self.assertEqual(skipped["reason"], "invalid_manifest")
                    self.assertIn(folder.name, skipped["detail"])
                    self.assertIn("pending, in_progress, suspended, complete, unknown", skipped["detail"])
                self.assertEqual(path.read_bytes(), before)

    def test_missing_duplicate_and_malformed_status_never_use_markdown(self):
        folder = self.plan(0, "Complete")
        path = folder / "plan.json"
        base = json.dumps(dict(schema_version=1, id=folder.name, created=self.today.isoformat(),
                               overarching_plan="README.md", completion_fingerprint=None))
        for data in (base, base[:-1] + ', "status":"pending","statu\\u0073":"complete"}', '{"status":'):
            path.write_text(data, encoding="utf-8")
            for result in (self.run_tool("--operation", "cleanup", "--mode", "completed"),
                           self.run_powershell("-Operation", "cleanup", "-Mode", "completed")):
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["candidates"], [])
                skipped = report["skipped"][0]
                self.assertEqual(skipped["reason"], "invalid_manifest")
                if data.endswith("}"):
                    self.assertIn(folder.name, skipped["detail"])
                    self.assertIn("pending, in_progress, suspended, complete, unknown", skipped["detail"])
                self.assertEqual(path.read_text(encoding="utf-8"), data)

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_invalid_lifecycle_arguments_preserve_manifest(self):
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        before = (folder / "plan.json").read_bytes()
        digest = hashlib.sha256(before).hexdigest()
        for status, expected, fp in (("In_progress", "pending", digest), ("in_progress", "pending ", digest),
                                     ("in_progress", "pending", None), ("in_progress", "pending", digest + "\n"),
                                     ("suspended", "pending", "0" * 64)):
            for result in (self.run_tool("--operation", "set-status", "--plan-id", folder.name,
                                         "--status", status, "--expected-status", expected,
                                         *(["--expected-manifest-fingerprint", fp] if fp else [])),
                           self.run_powershell("-Operation", "set-status", "-PlanId", folder.name,
                                               "-Status", status, "-ExpectedStatus", expected,
                                               *(["-ExpectedManifestFingerprint", fp] if fp else []))):
                self.assertEqual(result.returncode, 2, result.stdout or result.stderr)
                self.assertEqual((folder / "plan.json").read_bytes(), before)

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_parent_lifecycle_with_independent_work_and_tracking_disabled(self):
        """Scripted execution of the agent procedure, including a sub-plan entry."""
        config = self.project / ".rigsmith/config"
        config.mkdir()
        (config / "ai-plans.json").write_text('{"track_progress":false,"suspension_scope":"affected-branch"}')
        folder = self.plan(0)
        master = folder / "PLAN.md"
        (folder / "README.md").rename(master)
        master.write_text("[Manifest](plan.json)\n[A](001-a.md)\n[B](002-b.md)\n")
        for name in ("001-a.md", "002-b.md"):
            (folder / name).write_text("[Master](PLAN.md)\n")
        path = folder / "plan.json"

        def inspect(status):
            result = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(result.stdout)["plans"][0]
            self.assertEqual(record["manifest"], json.loads(path.read_bytes()))
            self.assertEqual(record["manifest"]["status"], status)
            self.assertEqual(record["manifest"]["overarching_plan"], master.name)
            self.assertEqual(record["manifest_fingerprint"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertFalse(record["stale_completion"])
            return record["manifest_fingerprint"]

        def change(old, new):
            result = self.run_tool("--operation", "set-status", "--plan-id", folder.name, "--status", new,
                                   "--expected-status", old, "--expected-manifest-fingerprint", inspect(old))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["manifest_fingerprint"], inspect(new))

        init = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", master.name)
        self.assertEqual(init.returncode, 0, init.stderr)
        self.assertIn("(PLAN.md)", (folder / "001-a.md").read_text())
        change("pending", "in_progress")
        master.write_text(master.read_text() + "## Checkpoint\n[A](001-a.md) blocked. B continues.\n")
        inspect("in_progress")
        (folder / "002-b.md").write_text("[Master](PLAN.md)\nHand-off to A.\n")
        master.write_text(master.read_text() + "B finished. Waiting for A input.\n")
        change("in_progress", "suspended")
        change("suspended", "in_progress")
        master.write_text(master.read_text() + "A input received. Verification passed.\n")
        change("in_progress", "complete")
        change("complete", "in_progress")
        self.assertIsNone(json.loads(path.read_bytes())["completion_fingerprint"])
        self.assertIn("[A](001-a.md) blocked", master.read_text())
        master.write_text(master.read_text() + "Reopened and reverified.\n")
        change("in_progress", "complete")

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_status_transition_matrix_in_both_runtimes(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "PLAN.md")
        document = (folder / "PLAN.md").read_bytes()
        line = base64.b64encode(b"PLAN.md") + b" " + hashlib.sha256(document).hexdigest().encode() + b"\n"
        completion = hashlib.sha256(line).hexdigest()
        states = ("pending", "in_progress", "suspended", "complete", "unknown")
        transitions = {"pending": {"in_progress", "suspended"}, "in_progress": {"suspended", "complete"},
                       "suspended": {"in_progress"}, "complete": {"in_progress"},
                       "unknown": {"pending", "in_progress", "suspended", "complete"}}
        path = folder / "plan.json"
        for runtime in ("python", "powershell"):
            for old in states:
                for new in states:
                    with self.subTest(runtime=runtime, old=old, new=new):
                        manifest = {"schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
                                    "status": old, "overarching_plan": "PLAN.md",
                                    "completion_fingerprint": completion if old == "complete" else None}
                        path.write_text(json.dumps(manifest), encoding="utf-8")
                        before = path.read_bytes()
                        fingerprint = hashlib.sha256(before).hexdigest()
                        if runtime == "python":
                            result = self.run_tool("--operation", "set-status", "--plan-id", folder.name,
                                "--status", new, "--expected-status", old, "--expected-manifest-fingerprint", fingerprint)
                        else:
                            result = self.run_powershell("-Operation", "set-status", "-PlanId", folder.name,
                                "-Status", new, "-ExpectedStatus", old, "-ExpectedManifestFingerprint", fingerprint)
                        permitted = old == new or new in transitions[old]
                        self.assertEqual(result.returncode, 0 if permitted else 2, result.stderr or result.stdout)
                        if permitted:
                            saved = json.loads(path.read_bytes())
                            self.assertEqual(saved["status"], new)
                            self.assertEqual(saved["completion_fingerprint"], completion if new == "complete" else None)
                        else:
                            self.assertEqual(path.read_bytes(), before)

    def test_unimplemented_apply_fails_without_removing_a_plan(self):
        folder = self.plan(0, "Complete")
        result = self.run_tool("--operation", "cleanup", "--apply", "--plan-id", folder.name)
        self.assertEqual(result.returncode, 2)
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_applies_only_reviewed_approved_subset(self):
        selected = self.plan(0, "Complete")
        untouched = self.plan(1, "Pending")
        nested = selected / "evidence"
        nested.mkdir()
        (nested / "notes.txt").write_text("supporting artifact", encoding="utf-8")
        sentinel = self.project / "outside.txt"
        sentinel.write_text("preserve", encoding="utf-8")
        preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(preview_file),
                               "--plan-id", selected.name)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "applied")
        self.assertFalse(selected.exists())
        self.assertTrue((untouched / "README.md").is_file())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")
        self.assertFalse(list(self.plans.glob(".rigsmith-cleanup-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_removes_multiple_approved_plans_together(self):
        first = self.plan(0, "Complete")
        second = self.plan(1, "Complete")
        preview = self.run_tool("--operation", "cleanup", "--mode", "completed")
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(preview_file),
                               "--plan-id", first.name, "--plan-id", second.name)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["totals"], {"applied": 2})
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_applies_only_reviewed_subset(self):
        selected = self.plan(0, "Complete")
        untouched = self.plan(1, "Pending")
        nested = selected / "evidence"
        nested.mkdir()
        (nested / "notes.txt").write_text("supporting artifact", encoding="utf-8")
        sentinel = self.project / "outside.txt"
        sentinel.write_text("preserve", encoding="utf-8")
        preview = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        result = subprocess.run([runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT), "-ProjectRoot", str(self.project),
                                 "-Operation", "cleanup", "-Apply", "-PreviewFile", str(preview_file), "-PlanId", selected.name],
                                capture_output=True, text=True, encoding="utf-8", env={**os.environ, "PATH": ""})
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "applied")
        self.assertFalse(selected.exists())
        self.assertTrue((untouched / "README.md").is_file())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_rejects_stale_and_other_runtime_previews(self):
        folder = self.plan(0, "Complete")
        preview_file = self.project / "reviewed-preview.json"
        python = self.run_tool("--operation", "cleanup", "--mode", "completed")
        preview_file.write_text(python.stdout, encoding="utf-8")
        cross = self.run_powershell("-Operation", "cleanup", "-Apply", "-PreviewFile", str(preview_file), "-PlanId", folder.name)
        self.assertEqual(cross.returncode, 2, cross.stderr or cross.stdout)
        self.assertTrue(folder.exists())
        shell = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        preview_file.write_text(shell.stdout, encoding="utf-8")
        (folder / "README.md").write_text("changed after review", encoding="utf-8")
        stale = self.run_powershell("-Operation", "cleanup", "-Apply", "-PreviewFile", str(preview_file), "-PlanId", folder.name)
        self.assertEqual(stale.returncode, 2, stale.stderr or stale.stdout)
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_rejects_review_with_coerced_json_types(self):
        folder = self.plan(0, "Complete")
        previews = ((self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0"), "python"),
                    (self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0"), "powershell"))
        review_file = self.project / "typed-review.json"
        for preview, runtime in previews:
            self.assertEqual(preview.returncode, 0, preview.stderr)
            for field in ("schema_version", "age_days", "totals"):
                with self.subTest(runtime=runtime, field=field):
                    reviewed = json.loads(preview.stdout)
                    if field == "schema_version":
                        reviewed[field] = True
                    elif field == "age_days":
                        reviewed["candidates"][0][field] = False
                    else:
                        reviewed["totals"]["candidates"] = 1.0
                    review_file.write_text(json.dumps(reviewed), encoding="utf-8")
                    if runtime == "python":
                        result = self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(review_file), "--plan-id", folder.name)
                    else:
                        result = self.run_powershell("-Operation", "cleanup", "-Apply", "-PreviewFile", str(review_file), "-PlanId", folder.name)
                    self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
                    self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_rejects_deeply_nested_review_without_mutation(self):
        folder = self.plan(0, "Complete")
        preview = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        original = '"type":"file"'
        self.assertIn(original, preview.stdout)
        nested = '"type":' + '[' * 600 + '0' + ']' * 600
        review = self.project / "nested-review.json"
        review.write_text(preview.stdout.replace(original, nested, 1), encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(review), "--plan-id", folder.name)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("error", json.loads(result.stderr))
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_rejects_deeply_nested_review_without_mutation(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0, "Complete")
        preview = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        original = '"type":"file"'
        self.assertIn(original, preview.stdout)
        nested = '"type":' + '[' * 600 + '0' + ']' * 600
        review = self.project / "nested-review.json"
        review.write_text(preview.stdout.replace(original, nested, 1), encoding="utf-8")
        result = subprocess.run([runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT), "-ProjectRoot", str(self.project),
                                 "-Operation", "cleanup", "-Apply", "-PreviewFile", str(review), "-PlanId", folder.name],
                                capture_output=True, text=True, encoding="utf-8", timeout=45)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertIn("error", json.loads(result.stderr))
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_removes_multiple_approved_plans_together(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        first = self.plan(0, "Complete")
        second = self.plan(1, "Complete")
        preview = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        env = {**os.environ, "RIGSMITH_TEST_SCRIPT": str(POWERSHELL_SCRIPT), "RIGSMITH_TEST_PROJECT": str(self.project),
               "RIGSMITH_TEST_PREVIEW": str(preview_file), "RIGSMITH_TEST_ID_ONE": first.name, "RIGSMITH_TEST_ID_TWO": second.name}
        command = ("& $env:RIGSMITH_TEST_SCRIPT -ProjectRoot $env:RIGSMITH_TEST_PROJECT -Operation cleanup -Apply "
                   "-PreviewFile $env:RIGSMITH_TEST_PREVIEW -PlanId @($env:RIGSMITH_TEST_ID_ONE,$env:RIGSMITH_TEST_ID_TWO); exit $LASTEXITCODE")
        result = subprocess.run([runtime, "-NoProfile", "-Command", command], capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["totals"], {"applied": 2})
        self.assertFalse(first.exists())
        self.assertFalse(second.exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_failures_roll_back_or_retain_recovery(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        before_marker = ('foreach (Entry file in files)\n'
                         '                if (!DeleteFileTransacted(file.Path, transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());')
        before_replacement = ('foreach (Entry file in files) {\n'
                              '                if (!DeleteFileTransacted(file.Path, transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());\n'
                              '                if (DateTime.UtcNow.Ticks > 0) throw new IOException("injected failure");\n'
                              '            }')
        after_marker = 'committed = true;\n        foreach (Plan plan in prepared) {'
        after_replacement = 'committed = true;\n        if (DateTime.UtcNow.Ticks > 0) throw new IOException("injected failure");\n        foreach (Plan plan in prepared) {'
        for days, marker, replacement, after_commit in ((0, before_marker, before_replacement, False),
                                                        (1, after_marker, after_replacement, True)):
            with self.subTest(after_commit=after_commit):
                folder = self.plan(days, "Complete")
                preview = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
                self.assertEqual(preview.returncode, 0, preview.stderr)
                preview_file = self.project / "reviewed-preview.json"
                preview_file.write_text(preview.stdout, encoding="utf-8")
                self.assertEqual(source.count(marker), 1)
                with tempfile.TemporaryDirectory() as temporary:
                    skill = Path(temporary) / "skill"
                    (skill / "scripts").mkdir(parents=True)
                    (skill / "references").mkdir()
                    script = skill / "scripts" / "manage-plans.ps1"
                    script.write_text(source.replace(marker, replacement), encoding="utf-8")
                    shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
                    result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                             "-Operation", "cleanup", "-Apply", "-PreviewFile", str(preview_file),
                                             "-PlanId", folder.name], capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
                if after_commit:
                    self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "partial")
                    self.assertFalse(folder.exists())
                    self.assertEqual(len(list(self.plans.glob(".rigsmith-cleanup-recovery-*"))), 1)
                else:
                    self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "failed")
                    self.assertTrue((folder / "README.md").is_file())
                    self.assertFalse(list(self.plans.glob(".rigsmith-cleanup-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_rechecks_configuration_before_commit(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0, "Complete")
        config_dir = self.project / ".rigsmith" / "config"
        config_dir.mkdir()
        config = config_dir / "ai-plans.json"
        config.write_text('{}', encoding="utf-8")
        preview = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        marker = "$session.Delete($journalName, $journalBytes)"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        fault = "[IO.File]::WriteAllText((Join-Path $Root '.rigsmith/config/ai-plans.json'), '{\"plans_dir\":\"other/plans\"}')"
        injected = source.replace(marker, marker + "; " + fault)
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "cleanup", "-Apply", "-PreviewFile", str(preview_file),
                                     "-PlanId", folder.name], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertTrue((folder / "README.md").is_file())
        self.assertFalse(list(self.plans.glob(".rigsmith-cleanup-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_powershell_cleanup_preserves_late_file(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0, "Complete")
        sentinel = self.project / "outside.txt"
        sentinel.write_bytes(b"preserve")
        preview = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        marker = "if (!RemoveDirectoryTransacted(plan.Root, transaction)) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injection = 'try { File.WriteAllText(Path.Combine(plan.Root, "late.txt"), "preserve"); } catch (Exception) { } '
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(source.replace(marker, injection + marker), encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "cleanup", "-Apply", "-PreviewFile", str(preview_file),
                                     "-PlanId", folder.name], capture_output=True, text=True, encoding="utf-8")
        if folder.exists():
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((folder / "README.md").exists())
            if (folder / "late.txt").exists():
                self.assertEqual((folder / "late.txt").read_text(encoding="utf-8"), "preserve")
        else:
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_rejects_stale_preview_and_unapproved_ids(self):
        folder = self.plan(0, "Complete")
        preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        (folder / "README.md").write_text("changed after review", encoding="utf-8")
        stale = self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(preview_file), "--plan-id", folder.name)
        self.assertEqual(stale.returncode, 2, stale.stderr or stale.stdout)
        self.assertTrue(folder.is_dir())
        fresh = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        preview_file.write_text(fresh.stdout, encoding="utf-8")
        unapproved = self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(preview_file),
                                   "--plan-id", "20261222-other-abcd1234")
        self.assertEqual(unapproved.returncode, 2)
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_failure_rolls_back_all_approved_plans(self):
        first = self.plan(0, "Complete")
        second = self.plan(1, "Complete")
        preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        reviewed = json.loads(preview.stdout)
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.WindowsTransaction.delete_file

        def delete_then_fail(transaction, path):
            original(transaction, path)
            raise OSError("injected removal failure")

        with patch.object(manager.WindowsTransaction, "delete_file", delete_then_fail):
            with self.assertRaises(manager.ReportedFailure) as error:
                manager.apply_cleanup(self.project, self.plans, reviewed["config_fingerprint"], None,
                                      str(preview_file), [first.name, second.name])
        self.assertEqual(error.exception.result["totals"], {"failed": 2})
        self.assertTrue((first / "README.md").is_file())
        self.assertTrue((second / "README.md").is_file())
        self.assertFalse(list(self.plans.glob(".rigsmith-cleanup-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_uncertain_commit_retains_recovery_journal(self):
        folder = self.plan(0, "Complete")
        preview = self.run_tool("--operation", "cleanup", "--mode", "completed")
        reviewed = json.loads(preview.stdout)
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.WindowsTransaction.commit

        def commit_then_fail(transaction):
            original(transaction)
            raise OSError("injected post-commit failure")

        with patch.object(manager.WindowsTransaction, "commit", commit_then_fail):
            with self.assertRaises(manager.PartialFailure) as error:
                manager.apply_cleanup(self.project, self.plans, reviewed["config_fingerprint"], None,
                                      str(preview_file), [folder.name])
        self.assertEqual(error.exception.result["totals"], {"partial": 1})
        self.assertFalse(folder.exists())
        self.assertEqual(len(list(self.plans.glob(".rigsmith-cleanup-recovery-*"))), 1)
        self.assertEqual(self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0").returncode, 2)
        self.assertEqual(self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0").returncode, 2)

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_preserves_a_file_added_during_removal(self):
        folder = self.plan(0, "Complete")
        preview = self.run_tool("--operation", "cleanup", "--mode", "completed")
        reviewed = json.loads(preview.stdout)
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.WindowsTransaction.remove_directory
        added = []

        def insert_then_remove(transaction, path):
            if path == folder:
                try:
                    (folder / "late.txt").write_bytes(b"preserve")
                    added.append(True)
                except OSError:
                    added.append(False)
            original(transaction, path)

        failure = None
        with patch.object(manager.WindowsTransaction, "remove_directory", insert_then_remove):
            try:
                manager.apply_cleanup(self.project, self.plans, reviewed["config_fingerprint"], None,
                                      str(preview_file), [folder.name])
            except manager.ReportedFailure as exc:
                failure = exc
        self.assertTrue(added)
        if added[0]:
            self.assertIsNotNone(failure)
            self.assertEqual((folder / "late.txt").read_bytes(), b"preserve")
            self.assertTrue((folder / "README.md").is_file())
        else:
            self.assertIsNone(failure)
            self.assertFalse(folder.exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional cleanup")
    def test_cleanup_rolls_back_when_configuration_changes_before_commit(self):
        folder = self.plan(0, "Complete")
        config_dir = self.project / ".rigsmith" / "config"
        config_dir.mkdir()
        config = config_dir / "ai-plans.json"
        config.write_text('{}', encoding="utf-8")
        preview = self.run_tool("--operation", "cleanup", "--mode", "completed")
        reviewed = json.loads(preview.stdout)
        preview_file = self.project / "reviewed-preview.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.WindowsTransaction.remove_directory

        def change_config_after_remove(transaction, path):
            original(transaction, path)
            if path == folder:
                config.write_text('{"plans_dir":"other/plans"}', encoding="utf-8")

        with patch.object(manager.WindowsTransaction, "remove_directory", change_config_after_remove):
            with self.assertRaisesRegex(manager.Invalid, "configuration changed"):
                manager.apply_cleanup(self.project, self.plans, reviewed["config_fingerprint"], None,
                                      str(preview_file), [folder.name])
        self.assertTrue((folder / "README.md").is_file())
        self.assertFalse(list(self.plans.glob(".rigsmith-cleanup-recovery-*")))

    def test_migration_preview_shows_link_rewrites_without_writing(self):
        folder = self.plan(0, "Complete")
        subplan = folder / "001-work.md"
        subplan.write_text("# Work\n[Master](README.md#scope)\n`[Example](README.md)`\n", encoding="utf-8")
        before = {path.name: path.read_bytes() for path in folder.iterdir()}
        result = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        candidate = json.loads(result.stdout)["candidates"][0]
        self.assertEqual(candidate["target_master"], "PLAN.md")
        self.assertEqual(candidate["forwarder"], "README.md")
        self.assertEqual(candidate["affected_link_paths"], ["001-work.md"])
        expected = {
            "PLAN.md": before["README.md"].replace(b"Status: Complete", b"Legacy status (before migration): Complete", 1),
            "001-work.md": before["001-work.md"].replace(b"[Master](README.md#scope)", b"[Master](PLAN.md#scope)"),
        }
        payload = b"".join(base64.b64encode(name.encode()) + b" " + hashlib.sha256(data).hexdigest().encode() + b"\n"
                           for name, data in sorted(expected.items()))
        self.assertEqual(candidate["proposed_manifest"]["completion_fingerprint"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(before, {path.name: path.read_bytes() for path in folder.iterdir()})
        shell = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        expected, actual = json.loads(result.stdout), json.loads(shell.stdout)
        for preview in (expected, actual):
            preview.pop("root_identity")
            preview["candidates"][0].pop("identity")
            preview["candidates"][0].pop("tree_fingerprint")
        self.assertEqual(expected, actual)

    def test_migration_preview_reports_master_collision(self):
        folder = self.plan(0)
        (folder / "PLAN.md").write_text("unrelated", encoding="utf-8")
        result = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        # Two plausible legacy masters must be resolved before migration.
        self.assertEqual(result.returncode, 2)
        self.assertEqual((folder / "PLAN.md").read_text(encoding="utf-8"), "unrelated")

    def test_migration_preview_preserves_utf8_bom_across_runtimes(self):
        folder = self.plan(0, "Complete")
        master = folder / "README.md"
        master.write_bytes(b"\xef\xbb\xbf" + master.read_bytes())
        original = master.read_bytes()
        python = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        shell = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        expected, actual = json.loads(python.stdout), json.loads(shell.stdout)
        for preview in (expected, actual):
            preview.pop("root_identity")
            preview["candidates"][0].pop("identity")
            preview["candidates"][0].pop("tree_fingerprint")
        self.assertEqual(expected, actual)
        migrated = original.replace(b"Status: Complete", b"Legacy status (before migration): Complete", 1)
        payload = base64.b64encode(b"PLAN.md") + b" " + hashlib.sha256(migrated).hexdigest().encode() + b"\n"
        self.assertEqual(expected["candidates"][0]["proposed_manifest"]["completion_fingerprint"],
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(master.read_bytes(), original)

    def test_migration_preview_rewrites_reference_links_and_preserves_examples(self):
        folder = self.plan(0, "Complete")
        nested = folder / "details"
        nested.mkdir()
        source = ("# Work\n[Master](<../%52EADME.md?view=1#scope>)\n"
                  "[reference]: ../README.md#top\n"
                  "```md\n[Example](../README.md)\n```\n"
                  "    [Indented example](../README.md)\n")
        (nested / "work.md").write_text(source, encoding="utf-8")
        python = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        shell = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        expected, actual = json.loads(python.stdout), json.loads(shell.stdout)
        for preview in (expected, actual):
            preview.pop("root_identity")
            preview["candidates"][0].pop("identity")
            preview["candidates"][0].pop("tree_fingerprint")
        self.assertEqual(expected, actual)
        self.assertIn("details/work.md", expected["candidates"][0]["affected_link_paths"])
        self.assertEqual(expected["candidates"][0]["link_rewrites"], [
            {"path": "details/work.md", "before": "<../%52EADME.md?view=1#scope>", "after": "<../PLAN.md?view=1#scope>"},
            {"path": "details/work.md", "before": "../README.md#top", "after": "../PLAN.md#top"},
        ])
        original_master = (folder / "README.md").read_bytes()
        original_nested = (nested / "work.md").read_bytes()
        rewritten = {
            "PLAN.md": original_master.replace(b"Status: Complete", b"Legacy status (before migration): Complete", 1),
            "details/work.md": original_nested.replace(b"<../%52EADME.md?view=1#scope>", b"<../PLAN.md?view=1#scope>")
                                              .replace(b"[reference]: ../README.md#top", b"[reference]: ../PLAN.md#top"),
        }
        payload = b"".join(base64.b64encode(name.encode()) + b" " + hashlib.sha256(data).hexdigest().encode() + b"\n"
                           for name, data in sorted(rewritten.items()))
        self.assertEqual(expected["candidates"][0]["proposed_manifest"]["completion_fingerprint"], hashlib.sha256(payload).hexdigest())
        self.assertEqual((nested / "work.md").read_text(encoding="utf-8"), source)

    def test_migration_preview_flags_complex_unrewritten_master_links(self):
        folder = self.plan(0)
        (folder / "001-work.md").write_text("# Work\n[Master](foo(bar)/../README.md#scope)\n", encoding="utf-8")
        python = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        shell = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        expected, actual = json.loads(python.stdout), json.loads(shell.stdout)
        self.assertEqual(expected["candidates"][0]["conflicts"], [{"path": "001-work.md", "reason": "unsupported_master_link"}])
        self.assertEqual(actual["candidates"][0]["conflicts"], expected["candidates"][0]["conflicts"])

    def test_migration_status_relabel_preserves_fenced_examples(self):
        folder = self.plan(0, "Complete")
        master = folder / "README.md"
        master.write_text(f"# Plan\nStatus: Complete\nCreated: {self.today.isoformat()}\n"
                          "```text\nStatus: Pending\n## example\n```\n"
                          "## Checkpoint\nStatus: In progress\n", encoding="utf-8")
        original = master.read_bytes()
        python = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        shell = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(python.returncode, 0, python.stderr)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        expected, actual = json.loads(python.stdout), json.loads(shell.stdout)
        rewritten = original.replace(b"Status: Complete", b"Legacy status (before migration): Complete", 1)
        line = base64.b64encode(b"PLAN.md") + b" " + hashlib.sha256(rewritten).hexdigest().encode() + b"\n"
        digest = hashlib.sha256(line).hexdigest()
        self.assertEqual(expected["candidates"][0]["proposed_manifest"]["completion_fingerprint"], digest)
        self.assertEqual(actual["candidates"][0]["proposed_manifest"]["completion_fingerprint"], digest)

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_applies_and_preserves_old_entry(self):
        folder = self.plan(0, "Complete")
        (folder / "001-work.md").write_text("# Work\n[Master](README.md#scope)\n", encoding="utf-8")
        (folder / "artifact.bin").write_bytes(b"preserve")
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        result = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "applied")
        self.assertIn("Legacy status (before migration): Complete", (folder / "PLAN.md").read_text(encoding="utf-8"))
        self.assertTrue((folder / "README.md").read_text(encoding="utf-8").startswith("<!-- rigsmith-plan-forwarder -->"))
        self.assertIn("[Master](PLAN.md#scope)", (folder / "001-work.md").read_text(encoding="utf-8"))
        self.assertEqual((folder / "artifact.bin").read_bytes(), b"preserve")
        inspection = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        record = json.loads(inspection.stdout)["plans"][0]
        self.assertEqual(record["manifest"]["status"], "complete")
        self.assertFalse(record["stale_completion"])
        self.assertFalse(record["migration_needed"])
        self.assertFalse(list(self.plans.glob(".rigsmith-migration-recovery-*")))
        again_preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path.write_text(again_preview.stdout, encoding="utf-8")
        again = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
        self.assertEqual(again.returncode, 0, again.stderr or again.stdout)
        self.assertEqual(json.loads(again.stdout)["results"][0]["status"], "skipped")

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_rejects_stale_and_conflicting_previews(self):
        folder = self.plan(0)
        path = self.project / "reviewed-migration.json"
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path.write_text(preview.stdout, encoding="utf-8")
        other = self.plan(1)
        unapproved = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", other.name)
        self.assertEqual(unapproved.returncode, 2, unapproved.stderr or unapproved.stdout)
        self.assertFalse((other / "PLAN.md").exists())
        (folder / "extra.txt").write_text("changed", encoding="utf-8")
        result = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertFalse((folder / "plan.json").exists())
        (folder / "001-work.md").write_text("[Master](foo(bar)/../README.md#scope)\n", encoding="utf-8")
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path.write_text(preview.stdout, encoding="utf-8")
        result = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertFalse((folder / "PLAN.md").exists())
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_handles_manifest_and_custom_master_without_python(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        legacy = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", legacy.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        custom = self.plan(1)
        (custom / "README.md").unlink()
        (custom / "ROADMAP.md").write_text("# Plan\nObjectives: Goal\nScope: Work\nStatus: Pending\n", encoding="utf-8")
        (custom / "001-work.md").write_text("# Work\nOverarching plan: [Master](ROADMAP.md)\n", encoding="utf-8")
        for folder, target in ((legacy, "PLAN.md"), (custom, "ROADMAP.md")):
            preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            path = self.project / "reviewed-migration.json"
            path.write_text(preview.stdout, encoding="utf-8")
            env = {**os.environ, "PATH": ""}
            result = subprocess.run([runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT), "-ProjectRoot", str(self.project),
                                     "-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name],
                                    env=env, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(json.loads((folder / "plan.json").read_bytes())["overarching_plan"], target)
            self.assertTrue((folder / target).is_file())
        self.assertFalse((custom / "PLAN.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_preserves_existing_forwarder_for_plan_master(self):
        folder = self.plan(0, "Complete")
        (folder / "README.md").replace(folder / "PLAN.md")
        forwarder = b"<!-- rigsmith-plan-forwarder -->\n\n[Plan](PLAN.md)\n"
        (folder / "README.md").write_bytes(forwarder)
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        result = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual((folder / "README.md").read_bytes(), forwarder)
        inspection = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        record = json.loads(inspection.stdout)["plans"][0]
        self.assertEqual(record["manifest"]["status"], "complete")
        self.assertFalse(record["stale_completion"])

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_rewrites_links_in_non_ascii_literal_paths(self):
        folder = self.plan(0)
        nested = folder / "dÃ©tail [x]"
        nested.mkdir()
        document = nested / "work [Ã©].md"
        document.write_text("# Work\n[Master](../README.md#scope)\n", encoding="utf-8")
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        result = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertIn("[Master](../PLAN.md#scope)", document.read_text(encoding="utf-8"))

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_and_python_migration_produce_equivalent_plan_trees(self):
        folder = self.plan(0, "Complete")
        (folder / "001-work.md").write_text("# Work\n[Master](README.md#scope)\n", encoding="utf-8")
        (folder / "artifact.bin").write_bytes(b"preserve")
        nested = folder / "dÃ©tail [x]"
        nested.mkdir()
        (nested / "work.md").write_text("# Work\n[Master](<../%52EADME.md?view=1#scope>)\n"
                                        "[reference]: ../README.md#top\n", encoding="utf-8")
        with tempfile.TemporaryDirectory() as temporary:
            other_project = Path(temporary)
            other_plans = other_project / ".rigsmith" / "plans"
            other_plans.mkdir(parents=True)
            other_folder = other_plans / folder.name
            shutil.copytree(folder, other_folder)
            python_preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
            python_path = self.project / "preview.json"
            python_path.write_text(python_preview.stdout, encoding="utf-8")
            python_result = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(python_path), "--plan-id", folder.name)
            self.assertEqual(python_result.returncode, 0, python_result.stderr or python_result.stdout)
            runtime = shutil.which("powershell") or shutil.which("pwsh")
            if not runtime:
                self.skipTest("PowerShell unavailable")
            base = [runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT), "-ProjectRoot", str(other_project), "-Operation", "migrate", "-PlanId", folder.name]
            shell_preview = subprocess.run(base, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(shell_preview.returncode, 0, shell_preview.stderr)
            shell_path = other_project / "preview.json"
            shell_path.write_text(shell_preview.stdout, encoding="utf-8")
            shell_result = subprocess.run([*base, "-Apply", "-PreviewFile", str(shell_path)], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(shell_result.returncode, 0, shell_result.stderr or shell_result.stdout)
            self.assertEqual({p.name for p in folder.iterdir()}, {p.name for p in other_folder.iterdir()})
            for name in ("README.md", "PLAN.md", "001-work.md", "artifact.bin", "dÃ©tail [x]/work.md"):
                self.assertEqual((folder / name).read_bytes(), (other_folder / name).read_bytes(), name)
            self.assertEqual(json.loads((folder / "plan.json").read_bytes()), json.loads((other_folder / "plan.json").read_bytes()))
            self.assertEqual(json.loads(python_result.stdout)["results"], json.loads(shell_result.stdout)["results"])

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_failures_roll_back_or_retain_recovery(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        for days, after_commit in ((0, False), (1, True)):
            with self.subTest(after_commit=after_commit):
                folder = self.plan(days, "Complete")
                old_master = (folder / "README.md").read_bytes()
                preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
                path = self.project / "reviewed-migration.json"
                path.write_text(preview.stdout, encoding="utf-8")
                marker = "$session.CommitMigration()" if after_commit else "$session.StageMigration($Id, $outputNames.ToArray(), $outputBytes, $journalName, $journalBytes)"
                self.assertEqual(source.count(marker), 1)
                injected = source.replace(marker, marker + "; throw (New-Object IO.IOException('injected failure'))")
                with tempfile.TemporaryDirectory() as temporary:
                    skill = Path(temporary) / "skill"
                    (skill / "scripts").mkdir(parents=True)
                    (skill / "references").mkdir()
                    script = skill / "scripts" / "manage-plans.ps1"
                    script.write_text(injected, encoding="utf-8")
                    shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
                    result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                             "-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name],
                                            capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
                journals = list(self.plans.glob(f".rigsmith-migration-recovery-{folder.name}-*.json"))
                if after_commit:
                    self.assertEqual(json.loads(result.stdout)["results"][0]["reason"], "recovery_required")
                    self.assertEqual(len(journals), 1)
                    self.assertEqual(base64.b64decode(json.loads(journals[0].read_bytes())["originals_base64"]["README.md"]), old_master)
                else:
                    self.assertEqual(json.loads(result.stdout)["results"][0]["reason"], "rolled_back")
                    self.assertEqual((folder / "README.md").read_bytes(), old_master)
                    self.assertFalse((folder / "PLAN.md").exists())
                    self.assertFalse(journals)

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_rechecks_configuration_before_commit(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        before = (folder / "README.md").read_bytes()
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        marker = "$session.StageMigration($Id, $outputNames.ToArray(), $outputBytes, $journalName, $journalBytes)"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        fault = "[IO.File]::WriteAllText((Join-Path $Root '.rigsmith/config/ai-plans.json'), '{\"plans_dir\":\"other/plans\"}')"
        (self.project / ".rigsmith" / "config").mkdir()
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(source.replace(marker, marker + "; " + fault), encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual((folder / "README.md").read_bytes(), before)
        self.assertFalse((folder / "PLAN.md").exists())
        self.assertFalse(list(self.plans.glob(".rigsmith-migration-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_preserves_late_foreign_entry(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        marker = 'now = Entries(plan.Root);\n        if (now.Count != plan.Entries.Count) throw new InvalidOperationException("plan contents changed before migration commit");'
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injection = 'try { File.WriteAllText(Path.Combine(plan.Root, "late.txt"), "preserve"); } catch (Exception) { } '
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(source.replace(marker, injection + marker), encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name],
                                    capture_output=True, text=True, encoding="utf-8")
        if (folder / "late.txt").exists():
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual((folder / "late.txt").read_text(encoding="utf-8"), "preserve")
            self.assertTrue((folder / "README.md").is_file())
        else:
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_unavailable_transaction_fails_closed(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        before = (folder / "README.md").read_bytes()
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        marker = "transaction = RigsmithWindowsLifecycle.CreateTransaction(IntPtr.Zero, IntPtr.Zero, 0, 0, 0, 0, null);"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injected = source.replace(marker, 'if (DateTime.UtcNow.Ticks > 0) throw new System.ComponentModel.Win32Exception(50); ' + marker)
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertEqual((folder / "README.md").read_bytes(), before)
        self.assertFalse((folder / "PLAN.md").exists())
        self.assertFalse(list(self.plans.glob(".rigsmith-migration-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_migration_reports_unchanged_file_modified_after_commit(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        artifact = folder / "artifact.bin"
        artifact.write_bytes(b"original")
        preview = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        marker = "committed = true;\n        Plan plan = prepared[0];"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injected = source.replace(marker, marker + '\n        File.WriteAllText(Path.Combine(plan.Root, "artifact.bin"), "external change");')
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "migrate", "-Apply", "-PreviewFile", str(path), "-PlanId", folder.name],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["results"][0]["reason"], "recovery_required")
        self.assertEqual(artifact.read_text(encoding="utf-8"), "external change")
        self.assertEqual(len(list(self.plans.glob(f".rigsmith-migration-recovery-{folder.name}-*.json"))), 1)

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_python_multi_migration_review_subset_and_stale_scope(self):
        first, second, third = (self.plan(days) for days in range(3))
        ids = [first.name, second.name, third.name]
        args = [part for plan_id in reversed(ids) for part in ("--plan-id", plan_id)]
        preview = self.run_tool("--operation", "migrate", *args)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        review = json.loads(preview.stdout)
        self.assertEqual([item["id"] for item in review["candidates"]], sorted(ids))
        path = self.project / "batch-review.json"
        path.write_text(preview.stdout, encoding="utf-8")
        malformed = dict(review)
        malformed["schema_version"] = True
        path.write_text(json.dumps(malformed), encoding="utf-8")
        rejected = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", first.name)
        self.assertEqual(rejected.returncode, 2, rejected.stderr or rejected.stdout)
        path.write_text(preview.stdout, encoding="utf-8")
        (third / "late.txt").write_text("change", encoding="utf-8")
        stale = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", first.name)
        self.assertEqual(stale.returncode, 2, stale.stderr or stale.stdout)
        self.assertFalse((first / "PLAN.md").exists())
        (third / "late.txt").unlink()
        preview = self.run_tool("--operation", "migrate", *args)
        path.write_text(preview.stdout, encoding="utf-8")
        unapproved = self.plan(3)
        rejected = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", unapproved.name)
        self.assertEqual(rejected.returncode, 2, rejected.stderr or rejected.stdout)
        applied = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", first.name, "--plan-id", second.name)
        self.assertEqual(applied.returncode, 0, applied.stderr or applied.stdout)
        self.assertEqual([item["status"] for item in json.loads(applied.stdout)["results"]], ["applied", "applied"])
        self.assertTrue((first / "PLAN.md").is_file())
        self.assertTrue((second / "PLAN.md").is_file())
        self.assertFalse((third / "PLAN.md").exists())
        self.assertFalse((unapproved / "PLAN.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_multi_migration_review_subset_without_python(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folders = [self.plan(days) for days in range(3)]
        ids = [folder.name for folder in folders]
        env = os.environ.copy()
        env["PATH"] = str(Path(runtime).parent)

        def quote(value):
            return "'" + str(value).replace("'", "''") + "'"

        def invoke(plan_ids, preview_path=None):
            command = f"& {quote(POWERSHELL_SCRIPT)} -ProjectRoot {quote(self.project)} -Operation migrate"
            command += " -PlanId @(" + ",".join(map(quote, plan_ids)) + ")"
            if preview_path:
                command += f" -Apply -PreviewFile {quote(preview_path)}"
            command += "; exit $LASTEXITCODE"
            return subprocess.run([runtime, "-NoProfile", "-Command", command], env=env,
                                  capture_output=True, text=True, encoding="utf-8")

        preview = invoke(reversed(ids))
        self.assertEqual(preview.returncode, 0, preview.stderr)
        shell_review = json.loads(preview.stdout)
        self.assertEqual([item["id"] for item in shell_review["candidates"]], sorted(ids))
        python_args = [part for plan_id in ids for part in ("--plan-id", plan_id)]
        python_preview = self.run_tool("--operation", "migrate", *python_args)
        self.assertEqual(python_preview.returncode, 0, python_preview.stderr)
        python_review = json.loads(python_preview.stdout)
        for review in (shell_review, python_review):
            review.pop("root_identity")
            for candidate in review["candidates"]:
                candidate.pop("identity")
                candidate.pop("tree_fingerprint")
        self.assertEqual(shell_review, python_review)
        path = self.project / "shell-batch-review.json"
        path.write_text(preview.stdout, encoding="utf-8")
        (folders[2] / "late.txt").write_text("changed", encoding="utf-8")
        stale = invoke([ids[0]], path)
        self.assertEqual(stale.returncode, 2, stale.stderr or stale.stdout)
        self.assertFalse((folders[0] / "PLAN.md").exists())
        (folders[2] / "late.txt").unlink()
        preview = invoke(ids)
        path.write_text(preview.stdout, encoding="utf-8")
        outside = self.plan(3)
        rejected = invoke([outside.name], path)
        self.assertEqual(rejected.returncode, 2, rejected.stderr or rejected.stdout)
        result = invoke(ids[:2], path)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual([item["status"] for item in json.loads(result.stdout)["results"]], ["applied", "applied"])
        self.assertTrue((folders[0] / "PLAN.md").exists())
        self.assertTrue((folders[1] / "PLAN.md").exists())
        self.assertFalse((folders[2] / "PLAN.md").exists())
        self.assertFalse((outside / "PLAN.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_powershell_multi_migration_reports_competing_edit(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folders = sorted((self.plan(days) for days in range(3)), key=lambda folder: folder.name)

        def quote(value):
            return "'" + str(value).replace("'", "''") + "'"

        ids_arg = "@(" + ",".join(quote(folder.name) for folder in folders) + ")"
        preview_cmd = f"& {quote(POWERSHELL_SCRIPT)} -ProjectRoot {quote(self.project)} -Operation migrate -PlanId {ids_arg}; exit $LASTEXITCODE"
        preview = subprocess.run([runtime, "-NoProfile", "-Command", preview_cmd], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        path = self.project / "batch-review.json"
        path.write_text(preview.stdout, encoding="utf-8")
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        marker = "foreach ($item in $applied.Report.results) { $results.Add($item) }"
        self.assertEqual(source.count(marker), 1)
        injected = source.replace(marker, marker + f"; if ($id -ceq {quote(folders[0].name)}) "
                                  + "{ [IO.File]::WriteAllText(" + quote(folders[1] / "late.txt") + ", 'external') }")
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            command = f"& {quote(script)} -ProjectRoot {quote(self.project)} -Operation migrate -PlanId {ids_arg} -Apply -PreviewFile {quote(path)}; exit $LASTEXITCODE"
            result = subprocess.run([runtime, "-NoProfile", "-Command", command], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr or result.stdout)
        self.assertEqual([item["status"] for item in json.loads(result.stdout)["results"]], ["applied", "failed", "skipped"])
        self.assertTrue((folders[0] / "PLAN.md").exists())
        self.assertEqual((folders[1] / "late.txt").read_text(), "external")
        self.assertFalse((folders[1] / "PLAN.md").exists())
        self.assertFalse((folders[2] / "PLAN.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_python_multi_migration_reports_late_failure_and_unattempted(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("batch_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        folders = sorted((self.plan(days) for days in range(3)), key=lambda folder: folder.name)
        args = [part for folder in folders for part in ("--plan-id", folder.name)]
        preview = self.run_tool("--operation", "migrate", *args)
        path = self.project / "batch-review.json"
        path.write_text(preview.stdout, encoding="utf-8")
        original = manager.apply_migration

        def edit_second_after_first(*args):
            result = original(*args)
            if args[5] == folders[0].name:
                (folders[1] / "late.txt").write_text("external", encoding="utf-8")
            return result

        with patch.object(manager, "apply_migration", side_effect=edit_second_after_first):
            with self.assertRaises(manager.ReportedFailure) as error:
                manager.apply_migrations(self.project, self.plans, json.loads(preview.stdout)["config_fingerprint"],
                                         None, str(path), [folder.name for folder in folders])
        self.assertEqual([item["status"] for item in error.exception.result["results"]], ["applied", "failed", "skipped"])
        self.assertTrue((folders[0] / "PLAN.md").exists())
        self.assertEqual((folders[1] / "late.txt").read_text(encoding="utf-8"), "external")
        self.assertFalse((folders[1] / "PLAN.md").exists())
        self.assertFalse((folders[2] / "PLAN.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_migration_applies_reviewed_plan_and_preserves_old_entry(self):
        folder = self.plan(0, "Complete")
        (folder / "001-work.md").write_text("# Work\nOverarching plan: [Master](README.md#scope)\n", encoding="utf-8")
        (folder / "artifact.bin").write_bytes(b"preserve")
        preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        preview_file = self.project / "reviewed-migration.json"
        preview_file.write_text(preview.stdout, encoding="utf-8")
        result = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(preview_file), "--plan-id", folder.name)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "applied")
        self.assertIn("Legacy status (before migration): Complete", (folder / "PLAN.md").read_text(encoding="utf-8"))
        self.assertTrue((folder / "README.md").read_text(encoding="utf-8").startswith("<!-- rigsmith-plan-forwarder -->"))
        self.assertIn("[Master](PLAN.md#scope)", (folder / "001-work.md").read_text(encoding="utf-8"))
        self.assertEqual((folder / "artifact.bin").read_bytes(), b"preserve")
        inspection = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        record = json.loads(inspection.stdout)["plans"][0]
        self.assertEqual(record["manifest"]["status"], "complete")
        self.assertFalse(record["stale_completion"])
        self.assertFalse(record["migration_needed"])
        self.assertFalse(list(self.plans.glob(".rigsmith-migration-recovery-*")))
        again_preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        preview_file.write_text(again_preview.stdout, encoding="utf-8")
        again = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(preview_file), "--plan-id", folder.name)
        self.assertEqual(again.returncode, 0, again.stderr or again.stdout)
        self.assertEqual(json.loads(again.stdout)["results"][0]["status"], "skipped")

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_migration_handles_manifest_readme_and_preserves_custom_master(self):
        legacy = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", legacy.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        custom = self.plan(1)
        (custom / "README.md").unlink()
        (custom / "ROADMAP.md").write_text("# Plan\nObjectives: Goal\nScope: Work\nStatus: Pending\n", encoding="utf-8")
        (custom / "001-work.md").write_text("# Work\nOverarching plan: [Master](ROADMAP.md)\n", encoding="utf-8")
        for folder, target in ((legacy, "PLAN.md"), (custom, "ROADMAP.md")):
            preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
            self.assertEqual(preview.returncode, 0, preview.stderr)
            path = self.project / "reviewed-migration.json"
            path.write_text(preview.stdout, encoding="utf-8")
            result = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", folder.name)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(json.loads((folder / "plan.json").read_bytes())["overarching_plan"], target)
            self.assertTrue((folder / target).is_file())
        self.assertFalse((custom / "PLAN.md").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_migration_rejects_stale_preview_and_unresolved_links(self):
        folder = self.plan(0)
        preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        (folder / "extra.txt").write_text("changed", encoding="utf-8")
        result = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", folder.name)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertFalse((folder / "plan.json").exists())
        (folder / "001-work.md").write_text("[Master](foo(bar)/../README.md#scope)\n", encoding="utf-8")
        preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        path.write_text(preview.stdout, encoding="utf-8")
        result = self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(path), "--plan-id", folder.name)
        self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        self.assertFalse((folder / "PLAN.md").exists())
        self.assertTrue((folder / "README.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_migration_failures_roll_back_or_retain_original_bytes(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original_replace = manager.WindowsTransaction.replace
        original_commit = manager.WindowsTransaction.commit
        for days, after_commit in ((0, False), (1, True)):
            with self.subTest(after_commit=after_commit):
                folder = self.plan(days, "Complete")
                old_master = (folder / "README.md").read_bytes()
                preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
                reviewed = json.loads(preview.stdout)
                path = self.project / "reviewed-migration.json"
                path.write_text(preview.stdout, encoding="utf-8")

                def replace_then_fail(transaction, *args):
                    original_replace(transaction, *args)
                    raise OSError("injected migration failure")

                def commit_then_fail(transaction):
                    original_commit(transaction)
                    raise OSError("injected post-commit failure")

                target = "commit" if after_commit else "replace"
                fault = commit_then_fail if after_commit else replace_then_fail
                with patch.object(manager.WindowsTransaction, target, fault):
                    with self.assertRaises(manager.ReportedFailure) as error:
                        manager.apply_migration(self.project, self.plans, reviewed["config_fingerprint"], None, str(path), folder.name)
                journals = list(self.plans.glob(f".rigsmith-migration-recovery-{folder.name}-*.json"))
                if after_commit:
                    self.assertIsInstance(error.exception, manager.PartialFailure)
                    self.assertEqual(base64.b64decode(json.loads(journals[0].read_bytes())["originals_base64"]["README.md"]), old_master)
                    preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
                    self.assertEqual(json.loads(preview.stdout)["skipped"][0]["reason"], "recovery_required")
                else:
                    self.assertEqual((folder / "README.md").read_bytes(), old_master)
                    self.assertFalse((folder / "PLAN.md").exists())
                    self.assertEqual(journals, [])

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_nested_migration_does_not_overwrite_late_foreign_file(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("nested_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        folder = self.plan(0)
        nested = folder / "detail"
        nested.mkdir()
        (nested / "work.md").write_text("[Master](../README.md)\n", encoding="utf-8")
        preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        reviewed = json.loads(preview.stdout)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        original_write = manager.WindowsTransaction.write_new
        attempted = []

        def add_foreign_file(transaction, destination, data):
            result = original_write(transaction, destination, data)
            if destination.parent == nested and not attempted:
                attempted.append(True)
                try:
                    (nested / "late.txt").write_text("preserve", encoding="utf-8")
                except OSError:
                    pass
            return result

        with patch.object(manager.WindowsTransaction, "write_new", add_foreign_file):
            try:
                result = manager.apply_migration(self.project, self.plans, reviewed["config_fingerprint"], None, str(path), folder.name)
            except (manager.Invalid, manager.ReportedFailure):
                self.assertEqual((nested / "late.txt").read_text(encoding="utf-8"), "preserve")
            else:
                self.assertEqual(result["results"][0]["status"], "applied")
                self.assertFalse((nested / "late.txt").exists())
        self.assertTrue(attempted)

    @unittest.skipUnless(os.name == "nt", "Windows transactional migration")
    def test_python_migration_reports_unchanged_file_modified_after_commit(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("verify_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        folder = self.plan(0)
        artifact = folder / "artifact.bin"
        artifact.write_bytes(b"original")
        preview = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        reviewed = json.loads(preview.stdout)
        path = self.project / "reviewed-migration.json"
        path.write_text(preview.stdout, encoding="utf-8")
        original_commit = manager.WindowsTransaction.commit

        def commit_then_edit(transaction):
            original_commit(transaction)
            artifact.write_bytes(b"external change")

        with patch.object(manager.WindowsTransaction, "commit", commit_then_edit):
            with self.assertRaises(manager.PartialFailure):
                manager.apply_migration(self.project, self.plans, reviewed["config_fingerprint"], None, str(path), folder.name)
        self.assertEqual(artifact.read_bytes(), b"external change")
        self.assertEqual(len(list(self.plans.glob(f".rigsmith-migration-recovery-{folder.name}-*.json"))), 1)

    def test_stale_completed_manifest_is_skipped(self):
        folder = self.plan(0)
        (folder / "plan.json").write_text(json.dumps({
            "schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
            "status": "complete", "overarching_plan": "README.md", "completion_fingerprint": "0" * 64,
        }), encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["skipped"][0]["reason"], "stale_completion")

    def test_manifest_completion_fingerprint_matches_documented_bytes(self):
        folder = self.plan(0)
        master = folder / "README.md"
        inventory = base64.b64encode(b"README.md") + b" " + hashlib.sha256(master.read_bytes()).hexdigest().encode() + b"\n"
        digest = hashlib.sha256(inventory).hexdigest()
        (folder / "plan.json").write_text(json.dumps({
            "schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
            "status": "complete", "overarching_plan": "README.md", "completion_fingerprint": digest,
        }), encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([item["id"] for item in json.loads(result.stdout)["candidates"]], [folder.name])
        (folder / "extra.md").write_text("changed inventory", encoding="utf-8")
        again = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(json.loads(again.stdout)["skipped"][0]["reason"], "stale_completion")

    def test_only_a_recognized_forwarder_is_excluded(self):
        folder = self.plan(0)
        old = folder / "README.md"
        master = folder / "PLAN.md"
        master.write_bytes(old.read_bytes())
        inventory = base64.b64encode(b"PLAN.md") + b" " + hashlib.sha256(master.read_bytes()).hexdigest().encode() + b"\n"
        (folder / "plan.json").write_text(json.dumps({
            "schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
            "status": "complete", "overarching_plan": "PLAN.md",
            "completion_fingerprint": hashlib.sha256(inventory).hexdigest(),
        }), encoding="utf-8")
        old.write_text("<!-- rigsmith-plan-forwarder -->\n\n[Plan](PLAN.md)\n", encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(len(json.loads(result.stdout)["candidates"]), 1)
        old.write_text("<!-- rigsmith-plan-forwarder -->\n\nUnrelated content\n", encoding="utf-8")
        result = self.run_tool("--operation", "cleanup", "--mode", "completed")
        self.assertEqual(json.loads(result.stdout)["skipped"][0]["reason"], "stale_completion")

    def test_age_arguments_and_protected_ids(self):
        folder = self.plan(0)
        for args in (("--mode", "age"), ("--mode", "age", "--days", "-1"),
                     ("--mode", "completed", "--days", "0")):
            result = self.run_tool("--operation", "cleanup", *args)
            self.assertEqual(result.returncode, 2, result.stderr)
        result = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0",
                               "--exclude-plan-id", folder.name)
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["skipped"][0]["reason"], "protected")

    def test_config_precedence_and_invalid_fields(self):
        legacy = self.project / ".ai-harness" / "config"
        legacy.mkdir(parents=True)
        (legacy / "ai-plans.json").write_text('{"plans_dir":"old/plans"}', encoding="utf-8")
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["plans_root"].endswith("/old/plans"))
        modern = self.project / ".rigsmith" / "config"
        modern.mkdir()
        (modern / "ai-plans.json").write_text('{"plans_dir":"new/plans"}', encoding="utf-8")
        result = self.run_tool("--operation", "inspect")
        self.assertTrue(json.loads(result.stdout)["plans_root"].endswith("/new/plans"))
        (modern / "ai-plans.json").write_bytes(b'\xef\xbb\xbf{"plans_dir":"new/plans"}')
        shell = self.run_powershell("-Operation", "inspect")
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(json.loads(result.stdout), json.loads(shell.stdout))
        (modern / "ai-plans.json").write_text('{"unknown": true}', encoding="utf-8")
        result = self.run_tool("--operation", "inspect")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.run_powershell("-Operation", "inspect").returncode, 2)

    def test_missing_plans_root_is_empty_preview(self):
        result = self.run_tool("--plans-dir", "missing/plans", "--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["candidates"], [])
        self.assertIsNone(preview["root_identity"])
        self.assertFalse((self.project / "missing").exists())

    def test_unknown_legacy_status_only_qualifies_by_age(self):
        folder = self.plan(0, "Discovery finished; implementation pending")
        completed = self.run_tool("--operation", "cleanup", "--mode", "completed")
        preview = json.loads(completed.stdout)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["skipped"][0]["reason"], "unknown_status")
        aged = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        candidate = json.loads(aged.stdout)["candidates"][0]
        self.assertEqual(candidate["id"], folder.name)
        self.assertEqual(candidate["status"], "unknown")
        self.assertIn("unfinished_or_unknown", candidate["warnings"])

    def test_symlink_descendant_is_never_a_candidate(self):
        folder = self.plan(0, "Complete")
        external = self.project / "outside.txt"
        external.write_text("sentinel", encoding="utf-8")
        try:
            (folder / "link.txt").symlink_to(external)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symbolic links unavailable: {exc}")
        result = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(preview["candidates"], [])
        self.assertEqual(preview["skipped"][0]["reason"], "unsafe_path")
        self.assertIn("link or reparse", preview["skipped"][0]["detail"])
        self.assertEqual(external.read_text(encoding="utf-8"), "sentinel")

    def test_linux_mountinfo_unavailable_fails_closed(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("mount_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        with patch.object(manager.sys, "platform", "linux"), patch.object(manager.Path, "read_bytes", side_effect=PermissionError("denied")):
            with self.assertRaises(manager.UnsafePath):
                manager.linux_mount_points()

    def test_project_mount_is_rejected_before_configuration_is_read(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("scope_mount_plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        with patch.object(manager, "linux_mount_points", return_value={self.project}), \
                patch.object(manager, "load_json", side_effect=AssertionError("configuration was read")):
            with self.assertRaisesRegex(manager.UnsafePath, "project root is a mount point"):
                manager.scope(str(self.project), None)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux bind mounts")
    def test_linux_same_device_bind_mounts_are_not_candidates(self):
        mount = shutil.which("mount")
        umount = shutil.which("umount")
        if not mount or not umount:
            self.skipTest("mount utilities unavailable")
        first = self.plan(0, "Complete")
        second = self.plan(1, "Complete")
        nested = first / "mounted [space]"
        nested.mkdir()
        source = self.project / "outside-Ã©"
        source.mkdir()
        sentinel = source / "sentinel.txt"
        sentinel.write_text("preserve", encoding="utf-8")
        for target in (nested, second):
            result = subprocess.run([mount, "--bind", str(source), str(target)], capture_output=True, text=True)
            if result.returncode:
                self.skipTest(f"bind mounts unavailable: {result.stderr.strip()}")
            self.addCleanup(subprocess.run, [umount, str(target)], check=True, capture_output=True)
        result = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["candidates"], [])
        self.assertEqual({item["id"]: item["reason"] for item in report["skipped"]},
                         {first.name: "unsafe_path", second.name: "unsafe_path"})
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")
        root_mount = subprocess.run([mount, "--bind", str(source), str(self.plans)], capture_output=True, text=True)
        self.assertEqual(root_mount.returncode, 0, root_mount.stderr)
        self.addCleanup(subprocess.run, [umount, str(self.plans)], check=True, capture_output=True)
        root_result = self.run_tool("--operation", "inspect")
        self.assertEqual(root_result.returncode, 2, root_result.stderr or root_result.stdout)
        self.assertIn("root is a mount point", root_result.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_junction_added_after_review_blocks_both_cleanup_tools(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0, "Complete")
        outside = self.project / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("preserve", encoding="utf-8")
        python_preview = self.run_tool("--operation", "cleanup", "--mode", "completed")
        shell_preview = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        python_migration = self.run_tool("--operation", "migrate", "--plan-id", folder.name)
        shell_migration = self.run_powershell("-Operation", "migrate", "-PlanId", folder.name)
        self.assertEqual(python_preview.returncode, 0, python_preview.stderr)
        self.assertEqual(shell_preview.returncode, 0, shell_preview.stderr)
        self.assertEqual(python_migration.returncode, 0, python_migration.stderr)
        self.assertEqual(shell_migration.returncode, 0, shell_migration.stderr)
        python_review = self.project / "python-review.json"
        shell_review = self.project / "shell-review.json"
        python_migration_review = self.project / "python-migration-review.json"
        shell_migration_review = self.project / "shell-migration-review.json"
        python_review.write_text(python_preview.stdout, encoding="utf-8")
        shell_review.write_text(shell_preview.stdout, encoding="utf-8")
        python_migration_review.write_text(python_migration.stdout, encoding="utf-8")
        shell_migration_review.write_text(shell_migration.stdout, encoding="utf-8")
        junction = folder / "outside-junction"
        environment = os.environ.copy()
        environment["RIGSMITH_TEST_JUNCTION"] = str(junction)
        environment["RIGSMITH_TEST_TARGET"] = str(outside)
        created = subprocess.run([runtime, "-NoProfile", "-Command",
                                  "$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path $env:RIGSMITH_TEST_JUNCTION -Target $env:RIGSMITH_TEST_TARGET | Out-Null"],
                                 env=environment, capture_output=True, text=True, encoding="utf-8")
        if created.returncode != 0:
            self.skipTest(f"junction creation unavailable: {created.stderr}")
        self.addCleanup(os.rmdir, junction)
        for result in (self.run_tool("--operation", "cleanup", "--apply", "--preview-file", str(python_review), "--plan-id", folder.name),
                       self.run_powershell("-Operation", "cleanup", "-Apply", "-PreviewFile", str(shell_review), "-PlanId", folder.name),
                       self.run_tool("--operation", "migrate", "--apply", "--preview-file", str(python_migration_review), "--plan-id", folder.name),
                       self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(shell_migration_review), "-PlanId", folder.name)):
            self.assertEqual(result.returncode, 2, result.stderr or result.stdout)
        for result in (self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0"),
                       self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["skipped"][0]["reason"], "unsafe_path")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")
        self.assertTrue((folder / "README.md").is_file())
        root_id = f"{self.today - dt.timedelta(days=1):%Y%m%d}-example-abcd1234"
        root_junction = self.plans / root_id
        environment["RIGSMITH_TEST_JUNCTION"] = str(root_junction)
        root_created = subprocess.run([runtime, "-NoProfile", "-Command",
                                      "$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path $env:RIGSMITH_TEST_JUNCTION -Target $env:RIGSMITH_TEST_TARGET | Out-Null"],
                                     env=environment, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(root_created.returncode, 0, root_created.stderr)
        self.addCleanup(os.rmdir, root_junction)
        for result in (self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0"),
                       self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")):
            self.assertEqual(result.returncode, 0, result.stderr)
            skipped = {item["id"]: item["reason"] for item in json.loads(result.stdout)["skipped"]}
            self.assertEqual(skipped[root_id], "unsafe_path")
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve")

    def test_hardlinked_descendant_is_not_a_candidate(self):
        folder = self.plan(0, "Complete")
        external = self.project / "outside.txt"
        external.write_text("sentinel", encoding="utf-8")
        try:
            os.link(external, folder / "hardlink.txt")
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"hard links unavailable: {exc}")
        python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        shell = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")
        for result in (python, shell):
            self.assertEqual(result.returncode, 0, result.stderr)
            preview = json.loads(result.stdout)
            self.assertEqual(preview["candidates"], [])
            self.assertEqual(preview["skipped"][0]["reason"], "unsafe_path")
        self.assertEqual(external.read_text(encoding="utf-8"), "sentinel")

    def test_source_resource_enumeration_includes_new_nested_files(self):
        from rigsmith.core import distribution_files
        from scripts.legacy_installer import skill_package

        distribution = distribution_files(ROOT)
        package = skill_package("harness-ai-plans")
        for relative in ("scripts/manage-plans.py", "scripts/manage-plans.ps1", "scripts/_plan_guards.py",
                         "scripts/_windows_transactions.py", "references/plan-manifest.schema.json",
                         "references/plan-operation-report.schema.json"):
            self.assertIn(f"skills/harness-ai-plans/{relative}", distribution)
            self.assertIn(relative, package)

    @unittest.skipUnless(os.name == "nt" and importlib.util.find_spec("jsonschema"), "Windows and optional independent JSON Schema validator required")
    def test_operation_reports_validate_against_published_schema(self):
        import jsonschema
        from referencing import Registry, Resource

        references = SCRIPT.parents[1] / "references"
        schema = json.loads((references / "plan-operation-report.schema.json").read_bytes())
        manifest_schema = json.loads((references / "plan-manifest.schema.json").read_bytes())
        registry = Registry().with_resource(manifest_schema["$id"], Resource.from_contents(manifest_schema))
        validator = jsonschema.Draft202012Validator(schema, registry=registry, format_checker=jsonschema.FormatChecker())
        folder = self.plan(0, "Complete")
        reports = [self.run_tool("--operation", "inspect"),
                   self.run_tool("--operation", "migrate", "--plan-id", folder.name),
                   self.run_tool("--operation", "cleanup", "--mode", "completed"),
                   self.run_powershell("-Operation", "inspect"),
                   self.run_powershell("-Operation", "migrate", "-PlanId", folder.name),
                   self.run_powershell("-Operation", "cleanup", "-Mode", "completed")]
        for report in reports:
            self.assertEqual(report.returncode, 0, report.stderr)
            validator.validate(json.loads(report.stdout))
        huge_age = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", str(2**63))
        self.assertEqual(huge_age.returncode, 0, huge_age.stderr)
        validator.validate(json.loads(huge_age.stdout))
        incomplete_migration = json.loads(reports[1].stdout)
        del incomplete_migration["candidates"][0]["actions"]
        self.assertFalse(validator.is_valid(incomplete_migration))
        invalid_candidate_id = json.loads(reports[1].stdout)
        invalid_candidate_id["candidates"][0]["id"] = "../outside"
        self.assertFalse(validator.is_valid(invalid_candidate_id))
        invalid_migration_root = json.loads(reports[1].stdout)
        invalid_migration_root["root_identity"] = None
        self.assertFalse(validator.is_valid(invalid_migration_root))
        incomplete_cleanup = json.loads(reports[2].stdout)
        del incomplete_cleanup["candidates"][0]["age_days"]
        self.assertFalse(validator.is_valid(incomplete_cleanup))
        wrong_threshold = json.loads(reports[2].stdout)
        wrong_threshold["days"] = 5
        self.assertFalse(validator.is_valid(wrong_threshold))
        mixed_inspection = json.loads(reports[0].stdout)
        mixed_inspection["results"] = []
        mixed_inspection["approved_ids"] = []
        mixed_inspection["totals"] = {}
        self.assertFalse(validator.is_valid(mixed_inspection))
        mixed_cleanup = json.loads(reports[2].stdout)
        mixed_cleanup["manifest_fingerprint"] = "0" * 64
        self.assertFalse(validator.is_valid(mixed_cleanup))
        invalid = json.loads(reports[0].stdout)
        invalid["plans"][0]["manifest"]["unexpected"] = True
        self.assertFalse(validator.is_valid(invalid))
        other = self.plan(1)
        initialized = self.run_tool("--operation", "init", "--plan-id", other.name, "--master", "README.md")
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        initialization = json.loads(initialized.stdout)
        validator.validate(initialization)
        for status in ("in_progress", "unknown", "Pending", "pending ", None, False, 1):
            invalid_init = json.loads(initialized.stdout)
            invalid_init["manifest"]["status"] = status
            self.assertFalse(validator.is_valid(invalid_init))
        transitioned = self.run_tool("--operation", "set-status", "--plan-id", other.name, "--status", "in_progress",
                                     "--expected-status", "pending", "--expected-manifest-fingerprint", initialization["manifest_fingerprint"])
        self.assertEqual(transitioned.returncode, 0, transitioned.stderr or transitioned.stdout)
        transition_report = json.loads(transitioned.stdout)
        validator.validate(transition_report)
        transition_report["outcome"] = "initialized"
        self.assertFalse(validator.is_valid(transition_report))
        initialization["outcome"] = "updated"
        self.assertFalse(validator.is_valid(initialization))
        inspected = self.run_powershell("-Operation", "inspect")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        validator.validate(json.loads(inspected.stdout))
        preview_path = self.project / "migration-preview.json"
        preview_path.write_text(reports[4].stdout, encoding="utf-8")
        migrated = self.run_powershell("-Operation", "migrate", "-Apply", "-PreviewFile", str(preview_path), "-PlanId", folder.name)
        self.assertEqual(migrated.returncode, 0, migrated.stderr or migrated.stdout)
        migrated_report = json.loads(migrated.stdout)
        validator.validate(migrated_report)
        migrated_report["results"][0]["reason"] = "removed"
        self.assertFalse(validator.is_valid(migrated_report))
        migrated_report["results"][0]["reason"] = "not_attempted"
        self.assertFalse(validator.is_valid(migrated_report))
        migrated_report["results"][0]["status"] = "partial"
        migrated_report["results"][0]["reason"] = "recovery_required"
        self.assertFalse(validator.is_valid(migrated_report))

    @unittest.skipUnless(os.name == "nt", "Windows packaged migration")
    def test_packaged_scripts_run_from_an_external_project(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        from rigsmith.core import Manager

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "home"
            manager = Manager(home)
            release = manager.stage_release(ROOT)
            manager.verify_release(release["version_hash"])
            manager.activate_release(release["version_hash"])
            packaged = manager.root / "releases" / release["version_hash"] / "skills" / "harness-ai-plans" / "scripts"
            folder = self.plan(0, "Complete")
            preview = subprocess.run([sys.executable, str(packaged / "manage-plans.py"), "--project-root", str(self.project),
                                      "--operation", "migrate", "--plan-id", folder.name],
                                     cwd=self.project, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)["candidates"][0]["id"], folder.name)
            shell_preview = subprocess.run([runtime, "-NoProfile", "-File", str(packaged / "manage-plans.ps1"),
                                             "-ProjectRoot", str(self.project), "-Operation", "migrate", "-PlanId", folder.name],
                                            cwd=self.project, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(shell_preview.returncode, 0, shell_preview.stderr)
            path = self.project / "reviewed.json"
            path.write_text(shell_preview.stdout, encoding="utf-8")
            applied = subprocess.run([runtime, "-NoProfile", "-File", str(packaged / "manage-plans.ps1"),
                                      "-ProjectRoot", str(self.project), "-Operation", "migrate", "-Apply", "-PreviewFile", str(path),
                                      "-PlanId", folder.name], cwd=self.project, capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(applied.returncode, 0, applied.stderr or applied.stdout)
            self.assertTrue((folder / "PLAN.md").is_file())

    def test_powershell_legacy_inspection_matches_python(self):
        self.plan(0)
        python = self.run_tool("--operation", "inspect")
        shell = self.run_powershell("-Operation", "inspect")
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(json.loads(python.stdout), json.loads(shell.stdout))

    def test_powershell_rejects_duplicate_manifest_fields(self):
        folder = self.plan(0, "Complete")
        (folder / "plan.json").write_text(r'{"schema_version":1,"schema_vers\u0069on":1}', encoding="utf-8")
        shell = self.run_powershell("-Operation", "inspect")
        self.assertEqual(shell.returncode, 0, shell.stderr)
        result = json.loads(shell.stdout)
        self.assertEqual(result["plans"], [])
        self.assertEqual(result["skipped"][0]["reason"], "invalid_manifest")

    def test_powershell_completed_manifest_inspection_matches_python(self):
        folder = self.plan(0)
        master = folder / "README.md"
        line = base64.b64encode(b"README.md") + b" " + hashlib.sha256(master.read_bytes()).hexdigest().encode() + b"\n"
        (folder / "plan.json").write_text(json.dumps({
            "schema_version": 1, "id": folder.name, "created": self.today.isoformat(),
            "status": "complete", "overarching_plan": "README.md",
            "completion_fingerprint": hashlib.sha256(line).hexdigest(),
        }), encoding="utf-8")
        python = self.run_tool("--operation", "inspect")
        shell = self.run_powershell("-Operation", "inspect")
        self.assertEqual(shell.returncode, 0, shell.stderr)
        self.assertEqual(json.loads(python.stdout), json.loads(shell.stdout))

    def test_powershell_age_preview_matches_selection_without_python_on_path(self):
        old = self.plan(30)
        self.plan(29)
        python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "30")
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        env = {**os.environ, "PATH": ""}
        shell = subprocess.run([runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT), "-ProjectRoot", str(self.project),
                                "-Operation", "cleanup", "-Mode", "age", "-Days", "30"],
                               capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(shell.returncode, 0, shell.stderr)
        expected, actual = json.loads(python.stdout), json.loads(shell.stdout)
        self.assertEqual(actual["candidates"][0]["id"], old.name)
        for preview in (expected, actual):
            preview.pop("root_identity")
            for candidate in preview["candidates"]:
                candidate.pop("identity")
                candidate.pop("tree_fingerprint")
        self.assertEqual(expected, actual)

    def test_powershell_cleanup_rejects_invalid_thresholds(self):
        for args in (("-Mode", "age"), ("-Mode", "age", "-Days", "-1"),
                     ("-Mode", "completed", "-Days", "0")):
            result = self.run_powershell("-Operation", "cleanup", *args)
            self.assertEqual(result.returncode, 2, result.stderr)
        result = self.run_powershell("-Operation", "cleanup", "-Mode", "completed")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative guard")
    def test_guarded_creation_is_atomic_and_does_not_replace(self):
        folder = self.plan(0)
        spec = importlib.util.spec_from_file_location("plan_guards", SCRIPT.parent / "_plan_guards.py")
        guards = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guards)
        with guards.guard_existing_directory(folder, allow_create=True) as parent:
            with guards.create_file_guarded(parent, ".stage-one", b"new contents") as staged:
                guards.rename_guarded_file_no_replace(parent, staged, "plan.json")
            self.assertEqual((folder / "plan.json").read_bytes(), b"new contents")
            with guards.create_file_guarded(parent, ".stage-two", b"other contents") as staged:
                with self.assertRaises(OSError):
                    guards.rename_guarded_file_no_replace(parent, staged, "plan.json")
                staged["delete"]()
        self.assertEqual((folder / "plan.json").read_bytes(), b"new contents")
        self.assertFalse((folder / ".stage-two").exists())

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative manifest publication")
    def test_initialize_creates_pending_manifest_once(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "PLAN.md")
        result = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "PLAN.md")
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = json.loads(result.stdout)
        self.assertEqual(outcome["manifest"]["status"], "pending")
        self.assertEqual(outcome["manifest"]["overarching_plan"], "PLAN.md")
        self.assertEqual(hashlib.sha256((folder / "plan.json").read_bytes()).hexdigest(), outcome["manifest_fingerprint"])
        self.assertFalse((folder / ".rigsmith-plan.lock").exists())
        inspected = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        self.assertEqual(json.loads(inspected.stdout)["plans"][0]["metadata_source"], "manifest")
        again = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "PLAN.md")
        self.assertEqual(again.returncode, 2)

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative manifest publication")
    def test_powershell_initialization_creates_pending_manifest_once(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "PLAN.md")
        result = self.run_powershell("-Operation", "init", "-PlanId", folder.name, "-Master", "PLAN.md")
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = json.loads(result.stdout)
        self.assertEqual(outcome["manifest"]["status"], "pending")
        self.assertEqual(hashlib.sha256((folder / "plan.json").read_bytes()).hexdigest(), outcome["manifest_fingerprint"])
        expected_bytes = (json.dumps(outcome["manifest"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.assertEqual((folder / "plan.json").read_bytes(), expected_bytes)
        self.assertFalse((folder / ".rigsmith-plan.lock").exists())
        self.assertFalse(list(folder.glob(".rigsmith-recovery-*")))
        again = self.run_powershell("-Operation", "init", "-PlanId", folder.name, "-Master", "PLAN.md")
        self.assertEqual(again.returncode, 2)
        inspected = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        self.assertEqual(json.loads(inspected.stdout)["plans"][0]["metadata_source"], "manifest")

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative manifest publication")
    def test_powershell_initialization_supports_non_ascii_master(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "è¨ˆç”».md")
        result = self.run_powershell("-Operation", "init", "-PlanId", folder.name, "-Master", "è¨ˆç”».md")
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = json.loads(result.stdout)
        expected_bytes = (json.dumps(outcome["manifest"], ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.assertEqual((folder / "plan.json").read_bytes(), expected_bytes)
        self.assertFalse((folder / ".rigsmith-plan.lock").exists())
        inspected = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        self.assertEqual(json.loads(inspected.stdout)["plans"][0]["metadata_source"], "manifest")

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_python_lifecycle_rejects_stale_updates_and_reopens(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "PLAN.md")
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "PLAN.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        first = json.loads(initial.stdout)

        def update(status, expected, fingerprint):
            return self.run_tool("--operation", "set-status", "--plan-id", folder.name, "--status", status,
                                 "--expected-status", expected, "--expected-manifest-fingerprint", fingerprint)

        started = update("in_progress", "pending", first["manifest_fingerprint"])
        self.assertEqual(started.returncode, 0, started.stderr or started.stdout)
        current = json.loads(started.stdout)
        self.assertEqual(current["manifest"]["status"], "in_progress")
        stale = update("suspended", "pending", first["manifest_fingerprint"])
        self.assertEqual(stale.returncode, 2)
        illegal = update("pending", "in_progress", current["manifest_fingerprint"])
        self.assertEqual(illegal.returncode, 2)
        complete = update("complete", "in_progress", current["manifest_fingerprint"])
        self.assertEqual(complete.returncode, 0, complete.stderr or complete.stdout)
        finished = json.loads(complete.stdout)
        self.assertEqual(len(finished["manifest"]["completion_fingerprint"]), 64)
        with (folder / "PLAN.md").open("a", encoding="utf-8") as document:
            document.write("\nChanged after completion.\n")
        stale_complete = update("complete", "complete", finished["manifest_fingerprint"])
        self.assertEqual(stale_complete.returncode, 2)
        aged = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertIn("stale_completion", json.loads(aged.stdout)["candidates"][0]["warnings"])
        reopened = update("in_progress", "complete", finished["manifest_fingerprint"])
        self.assertEqual(reopened.returncode, 0, reopened.stderr or reopened.stdout)
        self.assertIsNone(json.loads(reopened.stdout)["manifest"]["completion_fingerprint"])
        self.assertFalse(list(folder.glob(".rigsmith-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_powershell_lifecycle_interoperates_with_python(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "PLAN.md")
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "PLAN.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        first = json.loads(initial.stdout)

        def update(status, expected, fingerprint):
            return self.run_powershell("-Operation", "set-status", "-PlanId", folder.name, "-Status", status,
                                       "-ExpectedStatus", expected, "-ExpectedManifestFingerprint", fingerprint)

        started = update("in_progress", "pending", first["manifest_fingerprint"])
        self.assertEqual(started.returncode, 0, started.stderr or started.stdout)
        current = json.loads(started.stdout)
        self.assertEqual(current["manifest"]["status"], "in_progress")
        stale = update("suspended", "pending", first["manifest_fingerprint"])
        self.assertEqual(stale.returncode, 2)
        suspended = update("suspended", "in_progress", current["manifest_fingerprint"])
        self.assertEqual(suspended.returncode, 0, suspended.stderr or suspended.stdout)
        paused = json.loads(suspended.stdout)
        resumed = self.run_tool("--operation", "set-status", "--plan-id", folder.name, "--status", "in_progress",
                                "--expected-status", "suspended", "--expected-manifest-fingerprint", paused["manifest_fingerprint"])
        self.assertEqual(resumed.returncode, 0, resumed.stderr or resumed.stdout)
        current = json.loads(resumed.stdout)
        complete = update("complete", "in_progress", current["manifest_fingerprint"])
        self.assertEqual(complete.returncode, 0, complete.stderr or complete.stdout)
        finished = json.loads(complete.stdout)
        inspect = self.run_tool("--operation", "inspect", "--plan-id", folder.name)
        self.assertFalse(json.loads(inspect.stdout)["plans"][0]["stale_completion"])
        with (folder / "PLAN.md").open("a", encoding="utf-8") as document:
            document.write("\nChanged after completion.\n")
        self.assertEqual(update("complete", "complete", finished["manifest_fingerprint"]).returncode, 2)
        reopened = update("in_progress", "complete", finished["manifest_fingerprint"])
        self.assertEqual(reopened.returncode, 0, reopened.stderr or reopened.stdout)
        self.assertIsNone(json.loads(reopened.stdout)["manifest"]["completion_fingerprint"])

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_competing_lifecycle_updates_cannot_both_commit(self):
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        fingerprint = json.loads(initial.stdout)["manifest_fingerprint"]
        common = [sys.executable, str(SCRIPT), "--project-root", str(self.project), "--operation", "set-status",
                  "--plan-id", folder.name, "--expected-status", "pending", "--expected-manifest-fingerprint", fingerprint]
        processes = [subprocess.Popen([*common, "--status", status], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, encoding="utf-8") for status in ("in_progress", "suspended")]
        results = [process.communicate() for process in processes]
        codes = [process.returncode for process in processes]
        self.assertEqual(sorted(codes), [0, 2], results)
        self.assertIn(json.loads((folder / "plan.json").read_bytes())["status"], ("in_progress", "suspended"))
        self.assertFalse(list(folder.glob(".rigsmith-recovery-*")))

    @unittest.skipUnless(os.name == "nt", "Windows shared plan lock")
    def test_sibling_lock_blocks_other_runtime_and_both_previews(self):
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        fingerprint = json.loads(initial.stdout)["manifest_fingerprint"]
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        with manager.global_plan_lock(self.plans, folder.name):
            shell = self.run_powershell("-Operation", "set-status", "-PlanId", folder.name, "-Status", "in_progress",
                                        "-ExpectedStatus", "pending", "-ExpectedManifestFingerprint", fingerprint)
            self.assertEqual(shell.returncode, 2, shell.stderr)
            python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
            preview = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")
            for result in (python, preview):
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["skipped"][0]["reason"], "locked")
        self.assertFalse((self.plans / (".rigsmith-plan-lock-" + folder.name)).exists())

    @unittest.skipUnless(os.name == "nt", "Windows shared plan lock")
    def test_failed_sibling_lock_cleanup_reports_recovery(self):
        folder = self.plan(0)
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.create_file_guarded

        @contextmanager
        def fail_lock_cleanup(*args, **kwargs):
            with original(*args, **kwargs) as held:
                yield {**held, "delete": lambda: (_ for _ in ()).throw(OSError("injected lock cleanup failure"))}

        with patch.object(manager, "create_file_guarded", fail_lock_cleanup):
            with self.assertRaises(manager.PartialFailure) as error:
                with manager.global_plan_lock(self.plans, folder.name, "init"):
                    pass
        self.assertEqual(error.exception.result["results"][0]["reason"], "recovery_required")
        self.assertTrue((self.plans / (".rigsmith-plan-lock-" + folder.name)).exists())

    @unittest.skipUnless(os.name == "nt", "Windows shared plan lock")
    def test_powershell_sibling_lock_cleanup_failure_reports_partial(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        marker = "if (file != null && !file.IsInvalid && !file.IsClosed) RigsmithWindowsInit.DeleteHeld(file);"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        fault = 'if (DateTime.UtcNow.Ticks > 0) throw new IOException("injected lock cleanup failure"); '
        injected = source.replace(marker, fault + marker)
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "init", "-PlanId", folder.name, "-Master", "README.md"],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["results"][0]["reason"], "recovery_required")
        self.assertTrue((self.plans / (".rigsmith-plan-lock-" + folder.name)).exists())
        self.assertTrue((folder / "plan.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_powershell_status_update_does_not_require_python_on_path(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        fingerprint = json.loads(initial.stdout)["manifest_fingerprint"]
        env = {**os.environ, "PATH": ""}
        result = subprocess.run([runtime, "-NoProfile", "-File", str(POWERSHELL_SCRIPT), "-ProjectRoot", str(self.project),
                                 "-Operation", "set-status", "-PlanId", folder.name, "-Status", "in_progress",
                                 "-ExpectedStatus", "pending", "-ExpectedManifestFingerprint", fingerprint],
                                capture_output=True, text=True, encoding="utf-8", env=env)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        self.assertEqual(json.loads((folder / "plan.json").read_bytes())["status"], "in_progress")

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_completed_status_ignores_only_verified_forwarder(self):
        folder = self.plan(0)
        (folder / "README.md").rename(folder / "PLAN.md")
        (folder / "README.md").write_text("<!-- rigsmith-plan-forwarder -->\n\n[Plan](PLAN.md)\n", encoding="utf-8")
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "PLAN.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        fingerprint = json.loads(initial.stdout)["manifest_fingerprint"]
        started = self.run_powershell("-Operation", "set-status", "-PlanId", folder.name, "-Status", "in_progress",
                                      "-ExpectedStatus", "pending", "-ExpectedManifestFingerprint", fingerprint)
        self.assertEqual(started.returncode, 0, started.stderr or started.stdout)
        fingerprint = json.loads(started.stdout)["manifest_fingerprint"]
        completed = self.run_powershell("-Operation", "set-status", "-PlanId", folder.name, "-Status", "complete",
                                        "-ExpectedStatus", "in_progress", "-ExpectedManifestFingerprint", fingerprint)
        self.assertEqual(completed.returncode, 0, completed.stderr or completed.stdout)
        inspection = self.run_tool("--operation", "inspect")
        self.assertFalse(json.loads(inspection.stdout)["plans"][0]["stale_completion"])

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_lifecycle_failure_before_commit_rolls_back(self):
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        before = (folder / "plan.json").read_bytes()
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        with patch.object(manager.WindowsTransaction, "replace", side_effect=OSError("injected transaction failure")):
            with self.assertRaisesRegex(OSError, "injected transaction failure"):
                manager.set_plan_status(self.plans, folder.name, "in_progress", "pending", hashlib.sha256(before).hexdigest())
        self.assertEqual((folder / "plan.json").read_bytes(), before)
        self.assertFalse(list(folder.glob(".rigsmith-recovery-*")))
        self.assertFalse(list(folder.glob(".rigsmith-tmp-*")))

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_unavailable_transaction_does_not_fall_back_to_unguarded_update(self):
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        before = (folder / "plan.json").read_bytes()
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        unavailable = OSError("transactions unavailable")
        unavailable.winerror = 50
        with patch.object(manager, "WindowsTransaction", side_effect=unavailable):
            with self.assertRaisesRegex(manager.Invalid, "transactions are unavailable"):
                manager.set_plan_status(self.plans, folder.name, "in_progress", "pending", hashlib.sha256(before).hexdigest())
        self.assertEqual((folder / "plan.json").read_bytes(), before)
        self.assertFalse(list(folder.glob(".rigsmith-recovery-*")))
        self.assertFalse((folder / ".rigsmith-plan.lock").exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_process_exit_during_status_commit_preserves_recovery(self):
        probe = """
import os, runpy, sys
sys.path.insert(0, sys.argv.pop(1))
after = sys.argv.pop(1) == 'True'
from _windows_transactions import WindowsTransaction
commit = WindowsTransaction.commit
def interrupt(transaction):
    if after:
        commit(transaction)
    os._exit(77)
WindowsTransaction.commit = interrupt
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""
        for days, after in enumerate((False, True)):
            folder = self.plan(days)
            initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
            self.assertEqual(initial.returncode, 0, initial.stderr)
            path = folder / "plan.json"
            before = path.read_bytes()
            args = ("--operation", "set-status", "--plan-id", folder.name, "--status", "in_progress",
                    "--expected-status", "pending", "--expected-manifest-fingerprint", hashlib.sha256(before).hexdigest())
            result = subprocess.run([sys.executable, "-c", probe, str(SCRIPT.parent), str(after), str(SCRIPT),
                                     "--project-root", str(self.project), *args], capture_output=True)
            self.assertEqual(result.returncode, 77, result.stderr)
            journal, = folder.glob(".rigsmith-recovery-*.json")
            evidence = json.loads(journal.read_bytes())
            self.assertEqual(base64.b64decode(evidence["prior_manifest_base64"]), before)
            persisted = path.read_bytes()
            self.assertEqual(hashlib.sha256(persisted).hexdigest(),
                             evidence["new_fingerprint" if after else "prior_fingerprint"])
            self.assertNotEqual(self.run_tool(*args).returncode, 0)
            self.assertEqual(path.read_bytes(), persisted)

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_lifecycle_failure_after_commit_retains_prior_bytes(self):
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        before = (folder / "plan.json").read_bytes()
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.WindowsTransaction.commit

        def commit_then_fail(transaction):
            original(transaction)
            raise OSError("injected post-commit failure")

        with patch.object(manager.WindowsTransaction, "commit", commit_then_fail):
            with self.assertRaises(manager.PartialFailure):
                manager.set_plan_status(self.plans, folder.name, "in_progress", "pending", hashlib.sha256(before).hexdigest())
        self.assertEqual(json.loads((folder / "plan.json").read_bytes())["status"], "in_progress")
        journal = list(folder.glob(".rigsmith-recovery-*.json"))
        self.assertEqual(len(journal), 1)
        self.assertEqual(base64.b64decode(json.loads(journal[0].read_bytes())["prior_manifest_base64"]), before)
        preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(json.loads(preview.stdout)["skipped"][0]["reason"], "recovery_required")

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_powershell_lifecycle_failures_roll_back_or_preserve_recovery(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        for days, marker, after_commit in (
                (0, "attempted = true;\n            if (!CommitTransaction(transaction))", False),
                (1, "committed = true;\n            if (docNames.Length > 0) VerifyMarkdown", True)):
            with self.subTest(after_commit=after_commit):
                folder = self.plan(days)
                initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
                self.assertEqual(initial.returncode, 0, initial.stderr)
                before = (folder / "plan.json").read_bytes()
                self.assertEqual(source.count(marker), 1)
                fault = 'if (DateTime.UtcNow.Ticks > 0) throw new IOException("injected failure"); '
                if after_commit:
                    injected = source.replace(marker, marker.replace("committed = true;", "committed = true; " + fault, 1))
                else:
                    injected = source.replace(marker, fault + marker)
                with tempfile.TemporaryDirectory() as temporary:
                    skill = Path(temporary) / "skill"
                    (skill / "scripts").mkdir(parents=True)
                    (skill / "references").mkdir()
                    script = skill / "scripts" / "manage-plans.ps1"
                    script.write_text(injected, encoding="utf-8")
                    shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
                    result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                             "-Operation", "set-status", "-PlanId", folder.name, "-Status", "in_progress",
                                             "-ExpectedStatus", "pending", "-ExpectedManifestFingerprint", hashlib.sha256(before).hexdigest()],
                                            capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(result.returncode, 1, result.stderr)
                journals = list(folder.glob(".rigsmith-recovery-*.json"))
                if after_commit:
                    self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "partial")
                    self.assertEqual(json.loads((folder / "plan.json").read_bytes())["status"], "in_progress")
                    self.assertEqual(base64.b64decode(json.loads(journals[0].read_bytes())["prior_manifest_base64"]), before)
                else:
                    self.assertEqual((folder / "plan.json").read_bytes(), before)
                    self.assertEqual(journals, [])

    @unittest.skipUnless(os.name == "nt", "Windows transactional lifecycle")
    def test_powershell_unavailable_transaction_does_not_fall_back(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        initial = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        before = (folder / "plan.json").read_bytes()
        marker = "transaction = CreateTransaction(IntPtr.Zero, IntPtr.Zero, 0, 0, 0, 0, null);"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injected = source.replace(marker, 'if (DateTime.UtcNow.Ticks > 0) throw new System.ComponentModel.Win32Exception(50); ' + marker)
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "set-status", "-PlanId", folder.name, "-Status", "in_progress",
                                     "-ExpectedStatus", "pending", "-ExpectedManifestFingerprint", hashlib.sha256(before).hexdigest()],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual((folder / "plan.json").read_bytes(), before)
        self.assertFalse(list(folder.glob(".rigsmith-recovery-*")))

    def test_held_or_unresolved_lock_is_not_a_cleanup_candidate(self):
        folder = self.plan(0, "Complete")
        lock = folder / ".rigsmith-plan.lock"
        lock.write_text("held or recovery required", encoding="utf-8")
        python = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        shell = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")
        for result in (python, shell):
            self.assertEqual(result.returncode, 0, result.stderr)
            preview = json.loads(result.stdout)
            self.assertEqual(preview["candidates"], [])
            self.assertEqual(preview["skipped"][0]["reason"], "locked")
        self.assertEqual(lock.read_text(encoding="utf-8"), "held or recovery required")

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative manifest publication")
    def test_initialize_refuses_lock_and_preserves_plan(self):
        folder = self.plan(0)
        lock = folder / ".rigsmith-plan.lock"
        lock.write_text("existing lock", encoding="utf-8")
        result = self.run_tool("--operation", "init", "--plan-id", folder.name, "--master", "README.md")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((folder / "plan.json").exists())
        self.assertEqual(lock.read_text(encoding="utf-8"), "existing lock")
        shell = self.run_powershell("-Operation", "init", "-PlanId", folder.name, "-Master", "README.md")
        self.assertEqual(shell.returncode, 2, shell.stderr)
        self.assertFalse((folder / "plan.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows directory handle guards")
    def test_guard_holds_ancestor_against_rename(self):
        folder = self.plan(0)
        spec = importlib.util.spec_from_file_location("plan_guards", SCRIPT.parent / "_plan_guards.py")
        guards = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guards)
        with guards.guard_existing_directory(folder, allow_create=True):
            with self.assertRaises(OSError):
                self.plans.rename(self.project / ".rigsmith" / "moved-plans")
        self.assertTrue(folder.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows handle-relative directory deletion")
    def test_guarded_directory_deletion_preserves_late_file(self):
        folder = self.project / "guarded"
        folder.mkdir()
        spec = importlib.util.spec_from_file_location("plan_guards", SCRIPT.parent / "_plan_guards.py")
        guards = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guards)
        original_delete = guards._windows_mark_delete

        def add_file_then_delete(handle):
            (folder / "foreign.txt").write_text("preserve", encoding="utf-8")
            original_delete(handle)

        with guards.guard_existing_directory(folder, allow_rename=True, allow_create=True) as held:
            with patch.object(guards, "_windows_mark_delete", side_effect=add_file_then_delete):
                with self.assertRaises(OSError):
                    guards.delete_empty_directory(held)
        self.assertEqual((folder / "foreign.txt").read_text(encoding="utf-8"), "preserve")

    @unittest.skipUnless(os.name == "nt", "Windows filesystem transaction probe")
    def test_transactional_replacement_is_isolated_and_rolls_back(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        from _windows_transactions import WindowsTransaction

        target = self.project / "manifest.json"
        stage = self.project / "staged.json"
        target.write_bytes(b"original")
        with WindowsTransaction() as transaction:
            data, _ = transaction.read_for_update(target)
            self.assertEqual(data, b"original")
            with self.assertRaises(OSError):
                target.write_bytes(b"foreign")
            transaction.write_new(stage, b"replacement")
            transaction.replace(stage, target)
        self.assertEqual(target.read_bytes(), b"original")
        self.assertFalse(stage.exists())
        with WindowsTransaction() as transaction:
            transaction.read_for_update(target)
            transaction.write_new(stage, b"replacement")
            transaction.replace(stage, target)
            transaction.commit()
        self.assertEqual(target.read_bytes(), b"replacement")
        self.assertFalse(stage.exists())

    @unittest.skipUnless(os.name == "nt", "Windows transactional directory deletion")
    def test_transactional_directory_lock_prevents_replacement_and_late_entries(self):
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        from _plan_guards import guard_existing_directory
        from _windows_transactions import WindowsTransaction

        folder = self.project / "guarded-plan"
        folder.mkdir()
        child = folder / "owned.txt"
        child.write_bytes(b"owned")
        sentinel = self.project / "outside.txt"
        sentinel.write_bytes(b"preserve")
        with WindowsTransaction() as transaction:
            with guard_existing_directory(folder) as held:
                identity = transaction.lock_directory(folder)
                self.assertEqual(identity, held["identity"])
                held["verify"]()
            with self.assertRaises(OSError):
                folder.rename(self.project / "replaced")
            transaction.read_for_update(child)
            transaction.delete_file(child)
            transaction.remove_directory(folder)
            with self.assertRaises(OSError):
                (folder / "late.txt").write_bytes(b"late")
            transaction.commit()
        self.assertFalse(folder.exists())
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    @unittest.skipUnless(os.name == "nt", "Windows guarded Markdown snapshot")
    def test_frozen_markdown_detects_new_files_and_blocks_edits(self):
        folder = self.plan(0)
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        expected = manager.completion_fingerprint(manager.inventory_tree(folder))
        with manager.guard_existing_directory(folder, allow_create=True) as parent:
            with manager.frozen_markdown(folder, parent) as (fingerprint, verify):
                self.assertEqual(fingerprint, expected)
                with self.assertRaises(OSError):
                    (folder / "README.md").write_text("changed", encoding="utf-8")
                (folder / "new.md").write_text("new", encoding="utf-8")
                with self.assertRaisesRegex(manager.Invalid, "inventory changed"):
                    verify()

    @unittest.skipUnless(os.name == "nt", "Windows guarded initialization")
    def test_failed_init_during_publish_retains_recovery_evidence(self):
        folder = self.plan(0)
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        with patch.object(manager, "rename_guarded_file_no_replace", side_effect=OSError("injected publication failure")):
            with self.assertRaises(manager.PartialFailure) as error:
                manager.initialize_plan(self.plans, folder.name, "README.md")
        self.assertEqual(error.exception.result["results"][0]["reason"], "recovery_required")
        self.assertFalse((folder / "plan.json").exists())
        self.assertEqual(len(list(folder.glob(".rigsmith-recovery-*.json"))), 1)
        self.assertEqual(len(list(folder.glob(".rigsmith-tmp-*"))), 1)

    @unittest.skipUnless(os.name == "nt", "Windows guarded initialization")
    def test_init_rename_error_after_publication_retains_recovery(self):
        folder = self.plan(0)
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager_after_rename", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        rename = manager.rename_guarded_file_no_replace

        def fail_after_rename(*args):
            rename(*args)
            raise OSError("injected post-rename failure")

        with patch.object(manager, "rename_guarded_file_no_replace", fail_after_rename):
            with self.assertRaises(manager.PartialFailure) as error:
                manager.initialize_plan(self.plans, folder.name, "README.md")
        self.assertEqual(error.exception.result["results"][0]["affected_paths"], ["plan.json"])
        self.assertTrue((folder / "plan.json").exists())
        self.assertEqual(len(list(folder.glob(".rigsmith-recovery-*.json"))), 1)

    @unittest.skipUnless(os.name == "nt", "Windows guarded initialization")
    def test_failed_init_after_publish_retains_recovery_evidence(self):
        folder = self.plan(0)
        sys.path.insert(0, str(SCRIPT.parent))
        self.addCleanup(sys.path.remove, str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location("plan_manager", SCRIPT)
        manager = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(manager)
        original = manager.guard_owned_file

        @contextmanager
        def fail_after_publish(*args, **kwargs):
            with original(*args, **kwargs) as held:
                verify = held["verify"]
                calls = 0

                def guarded_verify():
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise OSError("injected post-publication failure")
                    verify()

                yield {**held, "verify": guarded_verify}

        with patch.object(manager, "guard_owned_file", fail_after_publish):
            with self.assertRaises(manager.PartialFailure) as error:
                manager.initialize_plan(self.plans, folder.name, "README.md")
        self.assertEqual(error.exception.result["results"][0]["status"], "partial")
        self.assertTrue((folder / "plan.json").exists())
        self.assertEqual(len(list(folder.glob(".rigsmith-recovery-*.json"))), 1)
        preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(json.loads(preview.stdout)["skipped"][0]["reason"], "recovery_required")
        shell = self.run_powershell("-Operation", "cleanup", "-Mode", "age", "-Days", "0")
        self.assertEqual(json.loads(shell.stdout)["skipped"][0]["reason"], "recovery_required")

    @unittest.skipUnless(os.name == "nt", "Windows guarded initialization")
    def test_powershell_failure_after_publish_retains_recovery_evidence(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        marker = "Publish(parent, temporary); published = true;"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injected = source.replace(marker, marker + ' if (DateTime.UtcNow.Ticks > 0) throw new IOException("injected failure");')
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "init", "-PlanId", folder.name, "-Master", "README.md"],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["results"][0]["status"], "partial")
        self.assertTrue((folder / "plan.json").exists())
        self.assertEqual(len(list(folder.glob(".rigsmith-recovery-*.json"))), 1)
        preview = self.run_tool("--operation", "cleanup", "--mode", "age", "--days", "0")
        self.assertEqual(json.loads(preview.stdout)["skipped"][0]["reason"], "recovery_required")

    @unittest.skipUnless(os.name == "nt", "Windows guarded initialization")
    def test_powershell_failure_before_publish_cleans_owned_staging(self):
        runtime = shutil.which("powershell") or shutil.which("pwsh")
        if not runtime:
            self.skipTest("PowerShell unavailable")
        folder = self.plan(0)
        marker = "Publish(parent, temporary); published = true;"
        source = POWERSHELL_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(source.count(marker), 1)
        injected = source.replace(marker, 'if (DateTime.UtcNow.Ticks > 0) throw new IOException("injected failure"); ' + marker)
        with tempfile.TemporaryDirectory() as temporary:
            skill = Path(temporary) / "skill"
            (skill / "scripts").mkdir(parents=True)
            (skill / "references").mkdir()
            script = skill / "scripts" / "manage-plans.ps1"
            script.write_text(injected, encoding="utf-8")
            shutil.copyfile(SCRIPT.parents[1] / "references" / "defaults.json", skill / "references" / "defaults.json")
            result = subprocess.run([runtime, "-NoProfile", "-File", str(script), "-ProjectRoot", str(self.project),
                                     "-Operation", "init", "-PlanId", folder.name, "-Master", "README.md"],
                                    capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(sorted(item.name for item in folder.iterdir()), ["README.md"])


if __name__ == "__main__":
    unittest.main()
