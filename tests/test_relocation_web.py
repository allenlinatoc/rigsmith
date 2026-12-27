import http.cookiejar
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from rigsmith.core import Manager, SOURCE_ROOT
from webui.server import make_server


class RelocationWebTests(unittest.TestCase):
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
        self.server = make_server(self.manager, 0)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.opener.open(self.base + "/").read()

    def post(self, path, payload, *, origin=None, opener=None):
        request = urllib.request.Request(self.base + path, data=json.dumps(payload).encode("utf-8"),
                                         headers={"Content-Type": "application/json", "Origin": origin or self.base})
        return json.loads((opener or self.opener).open(request).read())

    def error(self, path, payload, code=400, **kwargs):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post(path, payload, **kwargs)
        self.assertEqual(error.exception.code, code)
        error.exception.close()

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for dashboard behavior tests")
    def test_dashboard_relocation_state_and_races(self):
        result = subprocess.run([shutil.which("node"), str(SOURCE_ROOT / "tests" / "dashboard_relocation.js")],
                                capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_authentication_origin_and_invalid_input_are_enforced(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(self.base + "/api/project/relocation/preference")
        self.assertEqual(error.exception.code, 403)
        error.exception.close()
        endpoint = "/api/project/relocation/plan"
        self.error(endpoint, {"old": str(self.project), "new": str(self.project)}, 403,
                   opener=urllib.request.build_opener())
        self.error(endpoint, {"old": str(self.project), "new": str(self.project)}, 403, origin="http://example.invalid")
        self.error(endpoint, {"old": "relative", "new": str(self.project)})
        self.error("/api/project/relocation/discover", {"search_roots": "not-a-list"})
        self.error("/api/project/relocation/preference", {"enabled": "true"})
        self.error("/api/project/relocation/reconcile", {"automatic": "true"})

    def test_malformed_relocation_requests_are_rejected(self):
        endpoint = self.base + "/api/project/relocation/discover"
        for body in (b"{", b"[]", b"\xff", b" " * (1048576 + 1)):
            with self.subTest(length=len(body), prefix=body[:1]):
                request = urllib.request.Request(endpoint, data=body,
                                                 headers={"Content-Type": "application/json", "Origin": self.base})
                with self.assertRaises(urllib.error.HTTPError) as error:
                    self.opener.open(request)
                self.assertEqual(error.exception.code, 400)
                error.exception.close()
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    def test_inspection_and_discovery_do_not_change_registry_even_when_enabled(self):
        with self.manager.lock():
            self.manager.set_auto_relocate(True)
        moved = self.root / "moved"
        self.project.rename(moved)
        tables = ("projects", "receipts", "operations", "backups", "project_identities",
                  "project_backup_links", "relocation_history", "relocation_retained_backups",
                  "relocation_preferences")
        def snapshot():
            with self.manager.connect() as db:
                return {table: sorted(db.execute(f"SELECT * FROM {table}").fetchall()) for table in tables}
        before = snapshot()
        projects = json.loads(self.opener.open(self.base + "/api/projects").read())
        self.assertEqual(projects[0]["path"], str(self.project))
        self.assertTrue(json.loads(self.opener.open(self.base + "/api/project/relocation/preference").read())["enabled"])
        discovered = self.post("/api/project/relocation/discover", {"old": str(self.project), "candidate": str(moved)})
        self.assertEqual(discovered["candidates"][0]["new"], str(moved))
        self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        self.assertEqual(snapshot(), before)

    def test_preview_is_read_only_typed_single_use_and_revalidated(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        discovery = self.post("/api/project/relocation/discover", {"old": str(self.project), "candidate": str(moved)})
        self.assertEqual(discovery["candidates"][0]["new"], str(moved))
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        self.error("/api/apply", {"id": plan["id"], "preserve": []})
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": "true"})
        result = self.post("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        self.assertEqual(result["new"], str(moved))
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))

    def test_install_plan_cannot_be_used_as_a_relocation_plan(self):
        plan = self.post("/api/plan", {"operation": "install", "project": str(self.project), "profile": "default"})
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        self.assertTrue(self.post("/api/apply", {"id": plan["id"], "preserve": []})["complete"])

    def test_move_preserves_pinned_status_receipts_and_backup_through_http(self):
        project = self.root / "pinned"
        config = project / ".rigsmith"
        config.mkdir(parents=True)
        (config / "RIGSMITH.md").write_bytes(b"original router")
        release = self.manager.active()["release"]
        wanted = self.manager.project_files(project, "default", "pinned", release)
        self.manager.apply_project(project, wanted, self.manager.plan_project(project, wanted), set())
        settings = config / "project.json"
        settings.write_bytes(settings.read_bytes() + b" \n")
        settings_bytes = settings.read_bytes()
        with self.manager.connect() as db:
            receipts = db.execute("SELECT path, hash, backup FROM receipts WHERE scope=? ORDER BY path",
                                  (str(project),)).fetchall()
        backup_id = next(row[2] for row in receipts if row[0] == "RIGSMITH.md")
        self.assertIsNotNone(backup_id)
        moved = self.root / "pinned moved"
        project.rename(moved)
        plan = self.post("/api/project/relocation/plan", {"old": str(project), "new": str(moved)})
        self.assertTrue(next(item for item in plan["preview"]["backups"] if item["id"] == backup_id)["associated"])
        self.post("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        status = self.post("/api/project/status", {"project": str(moved)})
        self.assertEqual(status["settings"]["policy"], "pinned")
        self.assertEqual(status["settings"]["release"], release)
        self.assertEqual(status["release"]["version_hash"], release)
        self.assertEqual({item["path"]: item["status"] for item in status["files"]},
                         {"RIGSMITH.md": "unchanged", "project.json": "modified"})
        self.assertEqual((moved / ".rigsmith" / "project.json").read_bytes(), settings_bytes)
        with self.manager.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(project),)).fetchone())
            self.assertEqual(db.execute("SELECT path, hash, backup FROM receipts WHERE scope=? ORDER BY path",
                                        (str(moved),)).fetchall(), receipts)
        backups = json.loads(self.opener.open(self.base + "/api/backups").read())
        backup = next(item for item in backups if item["id"] == backup_id)
        self.assertEqual(backup["original"], str(moved / ".rigsmith" / "RIGSMITH.md"))
        self.assertEqual(backup["origin"], str(config / "RIGSMITH.md"))
        unrelated = self.post("/api/project/status", {"project": str(self.project)})
        self.assertTrue(all(item["status"] == "unchanged" for item in unrelated["files"]))
        uninstall = self.post("/api/plan", {"operation": "uninstall", "project": str(moved)})
        self.assertTrue(self.post("/api/apply", {"id": uninstall["id"], "preserve": []})["complete"])
        self.assertEqual((moved / ".rigsmith" / "RIGSMITH.md").read_bytes(), b"original router")
        self.assertFalse(project.exists())

    def test_stale_plan_and_external_cli_move_are_rejected(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        settings = moved / ".rigsmith" / "project.json"
        original = settings.read_bytes()
        settings.write_bytes(original + b" ")
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        settings.write_bytes(original)
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        cli = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home),
               "projects", "relocate", "--from", str(self.project), "--to", str(moved), "--apply"]
        result = subprocess.run(cli, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        # A stale HTTP plan must not perform a second mutation.
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM relocation_history").fetchone()[0], 1)
        projects = json.loads(self.opener.open(self.base + "/api/projects").read())
        self.assertIn(str(self.project), projects[0]["relocated_from"])
        self.project.mkdir()
        projects = json.loads(self.opener.open(self.base + "/api/projects").read())
        self.assertNotIn("relocated_from", projects[0])

    def test_concurrent_cli_and_dashboard_apply_one_registration(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        outcomes = []
        started = threading.Event()
        def apply_web():
            started.set()
            try:
                outcomes.append(self.post("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True}))
            except urllib.error.HTTPError as exc:
                outcomes.append(exc.code)
                exc.close()
        command = [sys.executable, str(SOURCE_ROOT / "scripts" / "harness.py"), "--home", str(self.manager.home),
                   "projects", "relocate", "--from", str(self.project), "--to", str(moved), "--apply"]
        with self.manager.lock():
            worker = threading.Thread(target=apply_web, daemon=True)
            worker.start()
            self.assertTrue(started.wait(5))
            child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            stdout, stderr = child.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=10)
            raise
        worker.join(timeout=15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(child.returncode, 0, stderr)
        self.assertEqual(len(outcomes), 1)
        self.assertTrue(isinstance(outcomes[0], dict) or outcomes[0] == 400)
        self.assertEqual(json.loads(stdout)["new"], str(moved))
        with self.manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM projects").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM relocation_history").fetchone()[0], 1)

    def test_alias_cannot_trigger_automatic_or_manual_web_transfer(self):
        self.post("/api/project/relocation/preference", {"enabled": True})
        moved = self.root / "moved"
        self.project.rename(moved)
        alias = self.root / "alias"
        try:
            alias.symlink_to(moved, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Creating directory symlinks is unavailable: {exc}")
        self.error("/api/project/relocation/plan", {"old": str(self.project), "new": str(alias)})
        self.error("/api/plan", {"operation": "install", "project": str(alias), "profile": "default"})
        result = self.post("/api/project/relocation/reconcile", {"candidate": str(alias), "automatic": True})
        self.assertTrue(result["incomplete"])
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    @unittest.skipUnless(os.name == "nt", "automatic identity matching is verified on Windows NTFS")
    def test_preference_is_shared_and_automatic_post_requires_opt_in(self):
        preference = json.loads(self.opener.open(self.base + "/api/project/relocation/preference").read())
        self.assertFalse(preference["enabled"])
        moved = self.root / "moved"
        self.project.rename(moved)
        self.opener.open(self.base + "/api/projects").read()
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))
        self.error("/api/project/relocation/reconcile", {"candidate": str(moved), "automatic": True})
        enabled = self.post("/api/project/relocation/preference", {"enabled": True})
        self.assertTrue(enabled["enabled"])
        result = self.post("/api/project/relocation/reconcile", {"candidate": str(moved), "automatic": True})
        self.assertEqual(result["results"][0]["status"], "relocated")
        self.assertEqual(self.manager.projects()[0]["path"], str(moved))
        self.post("/api/project/relocation/preference", {"enabled": False})
        self.assertFalse(self.manager.auto_relocate_enabled())

    def test_automatic_request_cannot_transfer_a_weak_legacy_match(self):
        with self.manager.connect() as db:
            db.execute("DELETE FROM project_identities")
        moved = self.root / "moved"
        self.project.rename(moved)
        self.post("/api/project/relocation/preference", {"enabled": True})
        result = self.post("/api/project/relocation/reconcile", {"candidate": str(moved), "automatic": True})
        self.assertFalse(result["results"])
        self.assertIn("No recorded identity", result["unmatched"][0]["reason"])
        self.assertEqual(self.manager.projects()[0]["path"], str(self.project))

    def test_outstanding_plans_are_bounded(self):
        moved = self.root / "moved"
        self.project.rename(moved)
        payload = {"old": str(self.project), "new": str(moved)}
        first = self.post("/api/project/relocation/plan", payload)
        for _ in range(128):
            last = self.post("/api/project/relocation/plan", payload)
        self.error("/api/project/relocation/apply", {"id": first["id"], "confirmed": True})
        self.assertEqual(self.post("/api/project/relocation/apply", {"id": last["id"], "confirmed": True})["new"], str(moved))

    @unittest.skipUnless(os.name == "nt", "case-only rename test requires Windows path semantics")
    def test_case_only_rename_is_available_for_review(self):
        moved = self.root / "PROJECT"
        self.project.rename(moved)
        projects = json.loads(self.opener.open(self.base + "/api/projects").read())
        self.assertEqual(projects[0]["path_state"], "case-changed")
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        result = self.post("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        self.assertEqual(result["new"], str(moved.resolve()))

    def test_restart_guard_and_review_choices(self):
        extra = self.project / ".rigsmith" / "custom.txt"
        extra.write_text("backup", encoding="utf-8")
        backup_id = self.manager.backup(extra)
        moved = self.root / "moved"
        self.project.rename(moved)
        with patch.object(self.manager, "active", return_value={"release": "0" * 64}):
            self.error("/api/project/relocation/preference", {"enabled": True})
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        self.error("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True})
        plan = self.post("/api/project/relocation/plan", {"old": str(self.project), "new": str(moved)})
        result = self.post("/api/project/relocation/apply", {"id": plan["id"], "confirmed": True,
                                                            "backup_decisions": {backup_id: "retain"}})
        self.assertEqual(result["new"], str(moved))
        self.error("/api/restore", {"id": backup_id})
        self.assertTrue(self.post("/api/restore", {"id": backup_id, "confirm_historical": True})["restored"])


if __name__ == "__main__":
    unittest.main()
