"""Focused tests for the developing Windows junction inspection template."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "skills/user-tempfolder-mgmt/assets/recover-junction.ps1.template"
MARKER = "__EVIDENCE_BASE64__"


def interrupt_first_backup(template, boundary):
    """Stop a disposable PowerShell child at a real write, before its checkpoint."""
    # Keep the injection entirely in the test copy. A fresh process must replay
    # the same script digest, so the stop is unconditional if copying is retried.
    sites = {
        "security": (b"securityRecord = GuardedWriteSecurityRecord(securityParent, securityPath, sourceSecurity);",
                     b""),
        "partial": (b"input.CopyTo(output);",
                    b"output.WriteByte(checked((byte)input.ReadByte())); output.Flush(true); "),
        "unpublished": (b"byte[] payload = PreservationPayload(ordinal, item.Volume, item.FileId, item.Size,",
                        b""),
    }
    site, prefix = sites[boundary]
    if template.count(site) != 1:
        raise ValueError(f"Expected one backup boundary for {boundary}")
    stop = b"System.Environment.Exit(73);"
    if boundary == "security":
        return template.replace(site, site + b" " + stop)
    # A runtime condition keeps the code after the exit reachable to the C# compiler.
    guard = b"ordinal == 1" if boundary == "unpublished" else b"securityParent != null"
    return template.replace(site, b"if (" + guard + b") { " + prefix + stop + b" } " + site)


def detach_test_junction(path):
    """Detach a test-owned junction so its fixture contents can be removed."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.HANDLE]
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x02200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if os.lstat(path).st_file_attributes & 0x400:
            header = ctypes.create_string_buffer(b"\x03\x00\x00\xa0\x00\x00\x00\x00")
            returned = wintypes.DWORD()
            if not kernel.DeviceIoControl(handle, 0x900ac, header, 8, None, 0,
                                          ctypes.byref(returned), None):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)

def create_hidden_junction_file(path):
    """Create a test-only file relative to the opened junction itself."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")

    class UnicodeString(ctypes.Structure):
        _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT),
                    ("buffer", wintypes.LPWSTR)]

    class ObjectAttributes(ctypes.Structure):
        _fields_ = [("length", wintypes.ULONG), ("root", wintypes.HANDLE),
                    ("name", ctypes.POINTER(UnicodeString)), ("attributes", wintypes.ULONG),
                    ("security", wintypes.LPVOID), ("qos", wintypes.LPVOID)]

    class IoStatus(ctypes.Structure):
        _fields_ = [("status", ctypes.c_void_p), ("information", ctypes.c_size_t)]

    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID]
    ntdll.NtCreateFile.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.ULONG,
        ctypes.POINTER(ObjectAttributes), ctypes.POINTER(IoStatus), wintypes.LPVOID,
        wintypes.ULONG, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG,
        wintypes.LPVOID, wintypes.ULONG]
    directory = kernel.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x02200000, None)
    if directory == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # Keep a handle opened while the directory is ordinary, then restore its
        # reparse data before opening the child relative to the retained handle.
        data = ctypes.create_string_buffer(16384)
        count = wintypes.DWORD()
        if not kernel.DeviceIoControl(directory, 0x900a8, None, 0, data, len(data),
                                      ctypes.byref(count), None):
            raise ctypes.WinError(ctypes.get_last_error())
        header = ctypes.create_string_buffer(b"\x03\x00\x00\xa0\x00\x00\x00\x00")
        returned = wintypes.DWORD()
        if not kernel.DeviceIoControl(directory, 0x900ac, header, 8, None, 0,
                                      ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        plain = kernel.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x02000000, None)
        try:
            if not kernel.DeviceIoControl(directory, 0x900a4, data, count.value, None, 0,
                                          ctypes.byref(returned), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if plain == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            kernel.CloseHandle(directory)
            directory = plain
            plain = None
        finally:
            if plain and plain != wintypes.HANDLE(-1).value:
                kernel.CloseHandle(plain)
        name_buffer = ctypes.create_unicode_buffer("sentinel")
        name = UnicodeString(16, 18, ctypes.cast(name_buffer, wintypes.LPWSTR))
        attributes = ObjectAttributes(ctypes.sizeof(ObjectAttributes), directory,
                                      ctypes.pointer(name), 0x40, None, None)
        status = IoStatus()
        child = wintypes.HANDLE()
        result = ntdll.NtCreateFile(ctypes.byref(child), 0x40100000,
            ctypes.byref(attributes), ctypes.byref(status), None, 0x80, 7, 2, 0x60, None, 0)
        if result != 0:
            raise OSError("NtCreateFile failed with status 0x%08x" % (result & 0xffffffff))
        try:
            written = wintypes.DWORD()
            data = ctypes.create_string_buffer(b"sentinel")
            if not kernel.WriteFile(child, data, 8, ctypes.byref(written), None):
                raise ctypes.WinError(ctypes.get_last_error())
            if written.value != 8:
                raise OSError("incomplete fixture write")
        finally:
            kernel.CloseHandle(child)
    finally:
        kernel.CloseHandle(directory)


def handle_junction_creation_error(error, injected):
    if injected and getattr(error, "winerror", None) == 145:
        raise unittest.SkipTest("DeviceIoControl(FSCTL_SET_REPARSE_POINT) rejected nonempty directory (WinError 145)")
    raise error


class JunctionInspectionTests(unittest.TestCase):
    def assert_powershell_error(self, expected, stderr):
        # Windows PowerShell wraps diagnostics according to the host width.
        self.assertIn(expected, " ".join(stderr.split()), stderr)

    def test_selected_volume_creation_error_classification(self):
        error = OSError("fixture creation")
        error.winerror = 145
        with self.assertRaisesRegex(unittest.SkipTest, "FSCTL_SET_REPARSE_POINT.*145"):
            handle_junction_creation_error(error, True)
        with self.assertRaises(OSError):
            handle_junction_creation_error(error, False)
        error.winerror = 5
        with self.assertRaises(OSError):
            handle_junction_creation_error(error, True)

    def test_template_requires_rendered_evidence(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(text.count(MARKER), 2)
        self.assertIn("Recovery is not implemented", text)

    def stage_recovery_package(self, private_root):
        from rigsmith.core import Manager
        from rigsmith.native_skills import verified_packages

        manager = Manager(private_root / "m")
        release = manager.stage_release(ROOT)["version_hash"]
        package = verified_packages(manager, release)["packages"]["user-tempfolder-mgmt"]
        candidate = private_root / "candidate" / "skills" / "user-tempfolder-mgmt"
        for resource in ("SKILL.md", "references/windows-junction-recovery.md",
                         "assets/recover-junction.ps1.template", "assets/render-recovery.ps1"):
            staged = candidate / resource
            staged.parent.mkdir(parents=True, exist_ok=True)
            self.assertEqual(package[resource], (TEMPLATE.parents[1] / resource).read_bytes(), resource)
            staged.write_bytes(package[resource])
            self.assertEqual(staged.read_bytes(), package[resource], resource)
        for document in (candidate / "SKILL.md", candidate / "references/windows-junction-recovery.md"):
            for href in re.findall(r"\]\(([^)]+)\)", document.read_text(encoding="utf-8")):
                if href.startswith(("https://", "http://", "#")):
                    continue
                linked = (document.parent / href.split("#", 1)[0]).resolve()
                self.assertTrue(linked.is_relative_to(candidate) and linked.is_file(), href)
        return candidate / "assets/render-recovery.ps1"

    def test_release_stages_all_recovery_resources_without_changing_bytes(self):
        with tempfile.TemporaryDirectory(prefix="j") as work:
            renderer = self.stage_recovery_package(Path(work))
            if os.name == "nt":
                # Reach the staged validator with actual reviewed byte digests before any filesystem mutation.
                output = Path(work) / "refused.ps1"
                probe = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                     $ErrorActionPreference='Stop'
                     $bytes=[Text.Encoding]::UTF8.GetBytes('{}')
                     & $env:RS_PACKAGE_RENDERER -EvidenceBytes $bytes -ExpectedEvidenceSha256 $env:RS_EMPTY_HASH -OutputPath $env:RS_PROBE_OUTPUT -ExpectedTemplateSha256 $env:RS_TEMPLATE_HASH
                    """], capture_output=True, text=True, env=dict(
                        os.environ, RS_PACKAGE_RENDERER=str(renderer), RS_PROBE_OUTPUT=str(output),
                        RS_EMPTY_HASH=hashlib.sha256(b"{}").hexdigest(),
                        RS_TEMPLATE_HASH=hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()))
                self.assertNotEqual(probe.returncode, 0)
                self.assertIn("junction_path", " ".join(probe.stderr.split()))
                self.assertFalse(output.exists())

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_status_failure_preserves_native_code_before_verified_checkpoint(self):
        operation = """
            $ErrorActionPreference='Stop'
            $errors=$null; $tokens=$null
            $ast=[Management.Automation.Language.Parser]::ParseFile($env:RS_TEMPLATE_PATH,[ref]$tokens,[ref]$errors)
            if ($errors.Count) { throw $errors[0] }
            $functionNode=$ast.Find({param($node)
                $node -is [Management.Automation.Language.FunctionDefinitionAst] -and
                $node.Name -ceq 'Get-RecoveryHistory'
            },$true)
            . ([scriptblock]::Create($functionNode.Extent.Text))
            $evidence=[pscustomobject]@{preview=[pscustomobject]@{backup_path='private-backup'}}
            function Get-ReviewedManifest {
                throw [InvalidOperationException]::new('Source inspection failed',[ComponentModel.Win32Exception]::new(32))
            }
            try { Get-RecoveryHistory; throw 'Unexpected successful history' }
            catch {
                if ($_.Exception.GetBaseException().NativeErrorCode -ne 32) { throw }
                $_.Exception.Message
            }
        """
        probed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", operation],
            capture_output=True, text=True, env=dict(os.environ, RS_TEMPLATE_PATH=str(TEMPLATE)))
        self.assertEqual(probed.returncode, 0, probed.stderr)
        self.assertEqual(probed.stdout.strip(), "Source inspection failed | Operation=validate reviewed manifest | "
                         "NativeCode=32 | LastVerified=unverified | Backup=private-backup")

    @unittest.skipUnless(os.name == "nt", "requires Windows checkpoint handles")
    def test_completion_binds_final_directory_record_in_a_fresh_process(self):
        # Model terminal journal replay only. No fixture mutation or trusted ancestor exception.
        with tempfile.TemporaryDirectory(prefix="jr-log-") as work:
            folder = Path(work)
            subject = folder / "retained"
            subject.mkdir()
            chain = list(reversed([subject, *subject.parents]))
            encoded = json.dumps({
                "paths": [str(path) for path in chain],
                "volumes": [str(path.stat().st_dev & 0xffffffff) for path in chain],
                "ids": [str(path.stat().st_ino) for path in chain],
            })
            prefix = """
                $ErrorActionPreference='Stop'
                $folder=$env:RS_LOG_DIR
                $data=$env:RS_LOG_CHAIN | ConvertFrom-Json
                $volume=[uint32]$data.volumes[-1]
                $id=[uint64]$data.ids[-1]
                $bytes=[Text.Encoding]::UTF8.GetBytes('reviewed empty fixture')
                $run='11111111111111111111111111111111'
                $root=New-Object 'RigsmithJunctionInspection+ApprovedDirectory'
                $root.Path=Join-Path $env:RS_LOG_PARENT 'fixture'
                $root.Volume=$volume; $root.FileId=7
                $root.ParentVolume=$volume; $root.ParentId=[uint64]$data.ids[-2]
                $guard=[RigsmithJunctionInspection]::GuardDirectoryChain(
                   [string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                try {
            """
            def invoke(body):
                operation = prefix + body + " } finally { $guard.Dispose() }"
                driver = """
                    $ErrorActionPreference='Stop'
                    $source=[IO.File]::ReadAllText($env:RS_LOG_TEMPLATE)
                    $helper=[regex]::Match($source,"(?s)Add-Type -TypeDefinition @'\\r?\\n(.*?)\\r?\\n'@")
                    if (!$helper.Success) { throw 'Helper missing' }
                    Add-Type -TypeDefinition $helper.Groups[1].Value
                    & ([scriptblock]::Create($env:RS_LOG_OPERATION))
                """
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", driver],
                    env=dict(os.environ, RS_LOG_DIR=str(subject), RS_LOG_PARENT=str(folder), RS_LOG_CHAIN=encoded,
                             RS_LOG_TEMPLATE=str(TEMPLATE), RS_LOG_OPERATION=operation),
                    capture_output=True, text=True)
            acl = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                 $ErrorActionPreference='Stop'
                 $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
                 $access=[Security.AccessControl.AccessControlSections]::Access
                 $acl=[IO.Directory]::GetAccessControl($env:RS_LOG_DIR,$access)
                 $acl.SetSecurityDescriptorSddlForm("D:P(A;OICI;FA;;;${sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)",$access)
                 [IO.Directory]::SetAccessControl($env:RS_LOG_DIR,$acl)
                """], capture_output=True, text=True, env=dict(os.environ, RS_LOG_DIR=str(subject)))
            self.assertEqual(acl.returncode, 0, acl.stderr)
            publish = invoke("""
                $header=New-Object 'RigsmithJunctionInspection+CheckpointHeader'
                $header.SchemaVersion=1; $header.RunId=$run; $header.Phase='prepared'
                $header.FixtureVolume=$volume; $header.FixtureId=7
                $header.BackupVolume=$volume; $header.BackupId=$id; $header.PreviousDigest=''
                $sha=[Security.Cryptography.SHA256]::Create()
                try { $header.PayloadDigest=[BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-','').ToLowerInvariant() }
                finally { $sha.Dispose() }
                $path=Join-Path $folder 'prepared-anchor'
                $first=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($guard,$path,$null,$header,$null)
                $next=[RigsmithJunctionInspection]::ParseCheckpointHeader($first.Content)
                $next.Sequence=1; $next.Phase='detached'; $next.PreviousDigest=$first.Digest; $next.PayloadDigest='0'*64
                $tail=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($guard,($path+'.000001'),$header,$next,$first.Digest)
                $prior=$tail.Digest
                $step=1
                $phase=if ($step -eq 1) { 'intent' } else { 'removed' }
                $name=Join-Path $folder ('directory.00000'+$step)
                $encoded=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($root.Path))
                $body="directory-v1:${prior}:${step}:${phase}:${volume}:7:${volume}:$($root.ParentId):$encoded"
                $entry=[RigsmithJunctionInspection]::GuardedWriteSelfAnchored($guard,$name,$body)
            """)
            self.assertEqual(publish.returncode, 0, publish.stderr)
            read_tree = """
                $result=[RigsmithJunctionInspection]::GuardedReplayTree($guard,$folder,$volume,7,$volume,$id,$run,$bytes,@(),@($root))
            """
            awaiting = invoke(read_tree + """
                if ($result.DirectoryStep -ne 1) { throw 'Directory intent missing' }
                if ([RigsmithJunctionInspection]::ParseCheckpointHeader($result.Last.Content).Phase -ne 'detached') {
                    throw 'Directory intent displaced the detached checkpoint'
                }
            """)
            self.assertEqual(awaiting.returncode, 0, awaiting.stderr)
            self.assertFalse((subject / "directory.000002").exists())
            removed = invoke(read_tree + """
                $prior=$result.DirectoryTail.Digest
                $step=2
                $phase='removed'
                $name=Join-Path $folder ('directory.00000'+$step)
                $encoded=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($root.Path))
                $body="directory-v1:${prior}:${step}:${phase}:${volume}:7:${volume}:$($root.ParentId):$encoded"
                $entry=[RigsmithJunctionInspection]::GuardedWriteSelfAnchored($guard,$name,$body)
            """)
            self.assertEqual(removed.returncode, 0, removed.stderr)
            # Crash after the root removal record, before publishing completion.
            # Keep the intent outside the journal while checking for a gap.
            intent = subject / "directory.000001"
            retained_intent = folder / "retained-intent"
            intent_id = intent.stat().st_ino
            intent.rename(retained_intent)
            gap = invoke(read_tree)
            self.assertNotEqual(gap.returncode, 0, gap.stdout)
            self.assertIn("Unexpected recovery artifact or gap", " ".join(gap.stderr.split()))
            self.assertFalse(os.path.lexists(intent))
            self.assertEqual(retained_intent.stat().st_ino, intent_id)
            retained_intent.rename(intent)
            self.assertFalse(os.path.lexists(subject / "prepared-anchor.000002"))
            finish = invoke(read_tree + """
                if ($result.DirectoryStep -ne 2) { throw 'Missing removal checkpoint' }
                $tail=$result.Last
                $next=[RigsmithJunctionInspection]::ParseCheckpointHeader($tail.Content)
                if ($next.Phase -cne 'detached') { throw 'Premature completion' }
                $path=Join-Path $folder 'prepared-anchor'
                $terminal=[RigsmithJunctionInspection]::ParseCheckpointHeader($tail.Content)
                $terminal.Phase='completed'; $terminal.Sequence=2
                $terminal.PreviousDigest=$tail.Digest; $terminal.PayloadDigest=$result.DirectoryTail.Digest
                $null=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($guard,($path+'.000002'),$next,$terminal,$tail.Digest)
            """)
            self.assertEqual(finish.returncode, 0, finish.stderr)
            replay = read_tree + """
                if ($result.DirectoryStep -ne 2) { throw 'Missing root history' }
            """
            intact = invoke(replay)
            self.assertEqual(intact.returncode, 0, intact.stderr)
            partial = invoke("""
                $null=[RigsmithJunctionInspection]::GuardedReplayPrefix($guard,(Join-Path $folder 'prepared-anchor'),
                    $volume,7,$volume,$id,$run,0,$bytes,2)
            """)
            self.assertNotEqual(partial.returncode, 0)
            self.assertIn("Completion requires full directory replay", " ".join(partial.stderr.split()))
            latest = subject / "directory.000002"
            saved = folder / "prior-tail"
            latest.rename(saved)
            replaced = invoke("""
                $content=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(
                    [IO.File]::ReadAllText((Join-Path $env:RS_LOG_PARENT 'prior-tail')).Split([char]10)[4]))
                $null=[RigsmithJunctionInspection]::GuardedWriteSelfAnchored($guard,(Join-Path $folder 'directory.000002'),$content)
            """)
            self.assertEqual(replaced.returncode, 0, replaced.stderr)
            self.assertNotEqual(latest.stat().st_ino, saved.stat().st_ino)
            self.assertEqual(latest.read_bytes().splitlines()[4], saved.read_bytes().splitlines()[4])
            rejected = invoke(replay)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("Completion directory binding changed", " ".join(rejected.stderr.split()))

    @unittest.skipUnless(os.name == "nt" and os.environ.get("RS_JUNCTION_TEST_PARENT"),
                         "requires an explicitly selected Windows fixture volume")
    def test_late_file_junction_fixture_on_selected_volume(self):
        from contextlib import contextmanager
        from unittest.mock import patch
        from rigsmith.core import RigsmithError
        from rigsmith.native_paths import (guard_existing_directory, create_directory_exclusive,
                                           set_directory_junction)

        parent = Path(os.environ["RS_JUNCTION_TEST_PARENT"]).resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="rs-junction-race-", dir=parent) as work:
            root = Path(work)
            target, link = root / "target", root / "probe"
            target.mkdir()
            before = None
            injected = False
            original_scandir = os.scandir
            try:
                with guard_existing_directory(root, allow_create=True) as held:
                    with create_directory_exclusive(held, "probe") as child:
                        before = link.lstat().st_ino

                        @contextmanager
                        def inject_after_check(path):
                            nonlocal injected
                            with original_scandir(path) as entries:
                                yield entries
                            (link / "user-file").write_bytes(b"preserve")
                            injected = True

                        try:
                            with patch("rigsmith.native_paths.os.scandir", side_effect=inject_after_check):
                                set_directory_junction(child, target)
                        except OSError as error:
                            handle_junction_creation_error(error, injected)
                        except RigsmithError as error:
                            if not (injected and "identity changed during creation" in str(error)
                                    and link.lstat().st_file_attributes & 0x400
                                    and link.lstat().st_ino == before):
                                raise
                self.assertTrue(injected)
                self.assertEqual(link.lstat().st_ino, before)
                target.rmdir()
                with self.assertRaises(OSError) as error:
                    os.rmdir(link)
                self.assertEqual(error.exception.winerror, 145)
                payload = base64.b64encode(json.dumps({"junction_path": str(link)}).encode()).decode()
                source = TEMPLATE.read_text(encoding="utf-8")
                script = root / "inspect.ps1"
                script.write_text(source.replace("$payload = '" + MARKER + "'",
                                  "$payload = '" + payload + "'"), encoding="utf-8")
                env = dict(os.environ, RS_TEST_SCRIPT=str(script))
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "& $env:RS_TEST_SCRIPT | ConvertTo-Json -Depth 5"],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([(item["Name"], item["Size"])
                                  for item in json.loads(result.stdout)["Entries"]],
                                 [("user-file", 8)])
                inspected = json.loads(result.stdout)
                preview_home = tempfile.TemporaryDirectory(prefix="rs-h-preview-", dir=Path.home())
                self.addCleanup(preview_home.cleanup)
                preview_root = Path(preview_home.name)
                preview_env = dict(os.environ, RS_PREVIEW_ROOT=str(preview_root))
                private = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     """$ErrorActionPreference='Stop'
                     $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
                     $access = [Security.AccessControl.AccessControlSections]::Access
                     $acl = [IO.Directory]::GetAccessControl($env:RS_PREVIEW_ROOT, $access)
                     $acl.SetSecurityDescriptorSddlForm("D:P(A;OICI;FA;;;${sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", $access)
                     [IO.Directory]::SetAccessControl($env:RS_PREVIEW_ROOT, $acl)"""],
                    env=preview_env, capture_output=True, text=True,
                )
                self.assertEqual(private.returncode, 0, private.stderr)
                def chain_data(folder):
                    paths = list(reversed([folder, *folder.parents]))
                    return {"paths": [str(path) for path in paths],
                            "volumes": [str(path.stat().st_dev & 0xffffffff) for path in paths],
                            "ids": [str(path.stat().st_ino) for path in paths]}
                fixture_entries = []
                with os.scandir(root) as children:
                    for child in children:
                        child_path = Path(child.path)
                        info = child_path.lstat()
                        fixture_entries.append({
                            "relative_path": child_path.name,
                            "volume": str(info.st_dev & 0xffffffff),
                            "file_id": str(info.st_ino), "attributes": str(info.st_file_attributes),
                            "size": str(0 if info.st_file_attributes & 0x10 else info.st_size),
                        })
                junction_entries = [
                    {"name": item["Name"], "file_id": str(item["FileId"]),
                     "attributes": str(item["Attributes"]), "size": str(item["Size"])}
                    for item in inspected["Entries"]
                ]
                fixture_chain = chain_data(root)
                preview_data = {
                    "junction_path": str(link),
                    "approved": {"volume": str(inspected["Volume"]), "file_id": str(inspected["FileId"]),
                                 "target": inspected["SubstituteName"], "entries": junction_entries},
                    "preview": {"fixture_path": str(root), "target_path": str(target),
                                "backup_path": str(preview_root / "backup"),
                                "fixture_entries": fixture_entries, "fixture_chain": fixture_chain,
                                "junction_parent_chain": fixture_chain, "target_parent_chain": fixture_chain,
                                "backup_parent_chain": chain_data(preview_root)},
                }
                preview_payload = base64.b64encode(json.dumps(preview_data).encode()).decode()
                preview_script = preview_root / "preview.ps1"
                preview_script.write_text(source.replace("$payload = '" + MARKER + "'",
                                          "$payload = '" + preview_payload + "'"), encoding="utf-8")
                preview_env["RS_TEST_SCRIPT"] = str(preview_script)
                preview_result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "& $env:RS_TEST_SCRIPT -WhatIf | ConvertTo-Json -Depth 8"],
                    env=preview_env, capture_output=True, text=True,
                )
                if (preview_result.returncode != 0 and
                        "Ancestor ACL grants untrusted" in " ".join(preview_result.stderr.split())):
                    self.skipTest("selected fixture volume has untrusted ancestor rights")
                self.assertEqual(preview_result.returncode, 0, preview_result.stderr)
                preview_output = json.loads(preview_result.stdout)
                self.assertEqual(preview_output["FileCount"], 2)
                self.assertEqual(int(preview_output["TotalBytes"]), script.stat().st_size + 8)
                manifest = preview_output["FileManifest"]
                self.assertEqual([item["RelativePath"] for item in manifest],
                                 ["inspect.ps1", "probe/user-file"])
                self.assertEqual([item["BackupName"] for item in manifest],
                                 ["file-000001.bin", "file-000002.bin"])
                self.assertEqual(manifest[1]["FileId"], str(inspected["Entries"][0]["FileId"]))
                self.assertEqual(manifest[1]["ParentChain"]["paths"][-1], str(link))
                self.assertEqual(str(manifest[1]["ParentChain"]["ids"][-1]), str(inspected["FileId"]))
                self.assertEqual([item["RelativePath"] for item in preview_output["DirectoryManifest"]],
                                 ["probe", ""])
                self.assertEqual(preview_output["DirectoryManifest"][-1]["ParentChain"]["paths"][-1], str(root.parent))
                self.assertFalse((preview_root / "backup").exists())
                env["RS_TEST_LINK"] = str(link)
                env["RS_TEST_MANIFEST"] = json.dumps(manifest)
                env["RS_TEST_TARGET"] = str(target)
                env["RS_TEST_BACKUP_DIR"] = str(root / "private-backup")
                env["RS_TEST_BACKUP"] = str(root / "private-backup" / "backup")
                env["RS_TEST_RECORD"] = str(root / "private-backup" / "security-record")
                env["RS_TEST_CHECKPOINT"] = str(root / "private-backup" / "checkpoint")
                outside = root / "outside-sentinel"
                outside.write_bytes(b"untouched")
                root_chain = list(reversed([root, *root.parents]))
                env["RS_TEST_CHAIN"] = json.dumps({
                    "paths": [str(path) for path in root_chain],
                    "volumes": [str(path.stat().st_dev & 0xffffffff) for path in root_chain],
                    "ids": [str(path.stat().st_ino) for path in root_chain],
                })
                recover = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     """$ErrorActionPreference='Stop'
                     $r = & $env:RS_TEST_SCRIPT
                     $chain = $env:RS_TEST_CHAIN | ConvertFrom-Json
                     $parent = [RigsmithJunctionInspection]::GuardDirectoryChainForCreate([string[]]$chain.paths,[uint32[]]$chain.volumes,[uint64[]]$chain.ids)
                     $child = $null
                     $created = $null
                     $backupParent = $null
                     try {
                       $created = [RigsmithJunctionInspection]::GuardedCreatePrivateDirectory($parent,$env:RS_TEST_BACKUP_DIR)
                       $backupParent = [RigsmithJunctionInspection]::GuardDirectoryChain(
                           [string[]](@($chain.paths)+@($env:RS_TEST_BACKUP_DIR)),
                           [uint32[]](@($chain.volumes)+@($created.Volume)),
                           [uint64[]](@($chain.ids)+@($created.FileId)))
                       $backupDirectoryVolume = [uint32]$created.Volume
                       $backupDirectoryId = [uint64]$created.FileId
                       $created.Dispose()
                       $created = $null
                       $runId = [guid]::NewGuid().ToString('N')
                       function New-FixtureHeader([string]$phase,[long]$sequence,[int]$index,[string]$previous) {
                         $h = New-Object 'RigsmithJunctionInspection+CheckpointHeader'
                         $h.SchemaVersion=1
                         $h.RunId=$runId
                         $h.Sequence=$sequence
                         $h.Phase=$phase
                         $h.ItemIndex=$index
                         $h.ItemCount=1
                         $h.FixtureVolume=[uint32]$r.Volume
                         $h.FixtureId=[uint64]$r.FileId
                         $h.BackupVolume=$backupDirectoryVolume
                         $h.BackupId=$backupDirectoryId
                         $h.PreviousDigest=$previous
                         $h.PayloadDigest='0'*64
                         return $h
                       }
                       function Write-FixtureCheckpoint($previous,$next,$previousDigest,[string]$name) {
                         $path=Join-Path $env:RS_TEST_BACKUP_DIR $name
                         $text=[RigsmithJunctionInspection]::SerializeCheckpointHeader($next)
                         $saved=[RigsmithJunctionInspection]::GuardedWriteHeaderCheckpoint($backupParent,$path,$previous,$next,$previousDigest)
                         $verified=[RigsmithJunctionInspection]::GuardedReadHeaderCheckpoint($backupParent,$path,
                           [uint32]$saved.Volume,[uint64]$saved.FileId,[long]$saved.Size,$saved.Digest)
                         if ([RigsmithJunctionInspection]::SerializeCheckpointHeader($verified) -cne $text) { throw 'Phase checkpoint readback changed' }
                         return $saved
                       }
                       $preparedHeader=New-FixtureHeader 'prepared' 0 0 ''
                       $preparedRecord=Write-FixtureCheckpoint $null $preparedHeader $null 'prepared'
                       [RigsmithJunctionInspection]::GuardedDetach($parent,$parent,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,$r.SubstituteName,$r.Entries)
                       $detachedHeader=New-FixtureHeader 'detached' 1 0 $preparedRecord.Digest
                       $detachedRecord=Write-FixtureCheckpoint $preparedHeader $detachedHeader $preparedRecord.Digest 'detached'
                       $manifest = $env:RS_TEST_MANIFEST | ConvertFrom-Json
                       $hidden = @($manifest | Where-Object { $_.RelativePath -ceq 'probe/user-file' })
                       if ($hidden.Count -ne 1) { throw 'Hidden file manifest is ambiguous' }
                       $hiddenChain = $hidden[0].ParentChain
                       $child = [RigsmithJunctionInspection]::GuardDirectoryChain(
                           [string[]]$hiddenChain.paths,[uint32[]]$hiddenChain.volumes,[uint64[]]$hiddenChain.ids)
                       [RigsmithJunctionInspection]::GuardedRequireOutside($child,$backupParent)
                       $original = Join-Path $env:RS_TEST_LINK 'user-file'
                       $security = [RigsmithJunctionInspection]::GuardedReadSecurity($child,$original,
                           [uint32]$r.Volume,[uint64]$r.Entries[0].FileId)
                       $inspectedSecurity = [RigsmithJunctionInspection]::GuardedInspectFile($child,$original,
                           [uint32]$hidden[0].Volume,[uint64]$hidden[0].FileId,[long]$hidden[0].Size,
                           [uint32]$hidden[0].Attributes,$false)
                       if ($inspectedSecurity -cne $security) { throw 'Exposed file security differs' }
                       try {
                         [RigsmithJunctionInspection]::GuardedInspectFile($child,$original,
                           [uint32]$hidden[0].Volume,[uint64]$hidden[0].FileId,([long]$hidden[0].Size + 1),
                           [uint32]$hidden[0].Attributes,$false)
                         throw 'Changed exposed file size was accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'identity, type, links, attributes or size') { throw }
                       }
                       $record = [RigsmithJunctionInspection]::GuardedWriteSecurityRecord($backupParent,$env:RS_TEST_RECORD,$security)
                       try {
                         [RigsmithJunctionInspection]::GuardedWriteSecurityRecord($backupParent,$env:RS_TEST_RECORD,$security)
                         throw 'Existing security record overwritten'
                       } catch {
                         if ($_.Exception.Message -notmatch 'already exists') { throw }
                       }
                       try {
                         [RigsmithJunctionInspection]::GuardedReadSecurityRecord($backupParent,$env:RS_TEST_RECORD,
                           [uint32]$record.Volume,[uint64]0,[long]$record.Size,$record.Digest)
                         throw 'Incorrect record identity accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Security record identity or size changed') { throw }
                       }
                       try {
                         [RigsmithJunctionInspection]::GuardedReadSecurityRecord($backupParent,$env:RS_TEST_RECORD,
                           [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,('0'*64))
                         throw 'Incorrect record digest accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Security record digest changed') { throw }
                       }
                       $recordBytes = [IO.File]::ReadAllBytes($env:RS_TEST_RECORD)
                       $changedBytes = [byte[]]$recordBytes.Clone()
                       $changedBytes[0] = $changedBytes[0] -bxor 1
                       try {
                         [IO.File]::WriteAllBytes($env:RS_TEST_RECORD,$changedBytes)
                         try {
                           [RigsmithJunctionInspection]::GuardedReadSecurityRecord($backupParent,$env:RS_TEST_RECORD,
                             [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,$record.Digest)
                           throw 'Changed security record accepted'
                         } catch {
                           if ($_.Exception.Message -notmatch 'Security record digest changed') { throw }
                         }
                         if (-not (Test-Path -LiteralPath $original)) { throw 'Original missing after rejected record' }
                       } finally { [IO.File]::WriteAllBytes($env:RS_TEST_RECORD,$recordBytes) }
                       $security = [RigsmithJunctionInspection]::GuardedReadSecurityRecord($backupParent,$env:RS_TEST_RECORD,
                           [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,$record.Digest)
                       try {
                         [RigsmithJunctionInspection]::GuardedBackupRecord($parent,$child,$backupParent,$original,$env:RS_TEST_BACKUP,
                           [uint32]$r.Volume,[uint64]$r.Entries[0].FileId,[long]$r.Entries[0].Size)
                         throw 'Inside fixture backup was accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'within the fixture') { throw }
                       }
                       if (Test-Path -LiteralPath $env:RS_TEST_BACKUP) { throw 'Rejected backup was created' }
                       try {
                         [RigsmithJunctionInspection]::GuardedBackupRecord($child,$child,$backupParent,$original,$env:RS_TEST_BACKUP,
                           [uint32]$r.Volume,[uint64]0,[long]$r.Entries[0].Size)
                         throw 'Changed source identity was accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Source identity, type or size changed') { throw }
                       }
                       if (Test-Path -LiteralPath $env:RS_TEST_BACKUP) { throw 'Backup created after identity mismatch' }
                       $copy = [RigsmithJunctionInspection]::GuardedBackupRecord($child,$child,$backupParent,$original,$env:RS_TEST_BACKUP,
                           [uint32]$r.Volume,[uint64]$r.Entries[0].FileId,[long]$r.Entries[0].Size)
                       $digest = $copy.Digest
                       $observedCopy = [RigsmithJunctionInspection]::InspectFile($backupParent,$env:RS_TEST_BACKUP)
                       if ($observedCopy.Volume -ne $copy.Volume -or $observedCopy.FileId -ne $copy.FileId -or
                           $observedCopy.Size -ne $copy.Size) { throw 'Backup identity changed after verification' }
                       $backupHeader=New-FixtureHeader 'backup-verified' 2 1 $detachedRecord.Digest
                       $checkpointJson = [ordered]@{
                           schema_version = 1
                           phase = 'backup-verified'
                           fixture_volume = [string]$r.Volume
                           fixture_id = [string]$r.FileId
                           backup_volume = [string]$copy.Volume
                           backup_id = [string]$copy.FileId
                           backup_digest = $digest
                           security_volume = [string]$record.Volume
                           security_id = [string]$record.FileId
                           security_size = [string]$record.Size
                           security_digest = $record.Digest
                       } | ConvertTo-Json -Compress -Depth 5
                       $checkpoint = [RigsmithJunctionInspection]::GuardedWriteCheckpoint($backupParent,$env:RS_TEST_CHECKPOINT,$checkpointJson)
                       try {
                         [RigsmithJunctionInspection]::GuardedWriteCheckpoint($backupParent,$env:RS_TEST_CHECKPOINT,$checkpointJson)
                         throw 'Existing checkpoint was overwritten'
                       } catch {
                         if ($_.Exception.Message -notmatch 'already exists') { throw }
                       }
                       try {
                         [RigsmithJunctionInspection]::GuardedReadCheckpoint($backupParent,$env:RS_TEST_CHECKPOINT,
                           [uint32]$checkpoint.Volume,[uint64]0,[long]$checkpoint.Size,$checkpoint.Digest)
                         throw 'Incorrect checkpoint identity accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Checkpoint identity or size changed') { throw }
                       }
                       try {
                         [RigsmithJunctionInspection]::GuardedReadCheckpoint($backupParent,$env:RS_TEST_CHECKPOINT,
                           [uint32]$checkpoint.Volume,[uint64]$checkpoint.FileId,[long]$checkpoint.Size,('0'*64))
                         throw 'Incorrect checkpoint digest accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Checkpoint digest changed') { throw }
                       }
                       $checkpointBytes = [IO.File]::ReadAllBytes($env:RS_TEST_CHECKPOINT)
                       $badCheckpoint = [byte[]]$checkpointBytes.Clone()
                       $badCheckpoint[0] = $badCheckpoint[0] -bxor 1
                       try {
                         [IO.File]::WriteAllBytes($env:RS_TEST_CHECKPOINT,$badCheckpoint)
                         try {
                           [RigsmithJunctionInspection]::GuardedReadCheckpoint($backupParent,$env:RS_TEST_CHECKPOINT,
                             [uint32]$checkpoint.Volume,[uint64]$checkpoint.FileId,[long]$checkpoint.Size,$checkpoint.Digest)
                           throw 'Changed checkpoint accepted'
                         } catch {
                           if ($_.Exception.Message -notmatch 'Checkpoint digest changed') { throw }
                         }
                         if (-not (Test-Path -LiteralPath $original)) { throw 'Original missing after checkpoint rejection' }
                       } finally { [IO.File]::WriteAllBytes($env:RS_TEST_CHECKPOINT,$checkpointBytes) }
                       $checkpointAgain = [RigsmithJunctionInspection]::GuardedReadCheckpoint($backupParent,$env:RS_TEST_CHECKPOINT,
                           [uint32]$checkpoint.Volume,[uint64]$checkpoint.FileId,[long]$checkpoint.Size,$checkpoint.Digest)
                       if ($checkpointAgain -cne $checkpointJson) { throw 'Checkpoint content changed' }
                       $backupHeader.PayloadDigest=$checkpoint.Digest
                       try {
                         [RigsmithJunctionInspection]::ValidateCheckpointPayload($backupHeader,[Text.Encoding]::UTF8.GetBytes('different payload'))
                         throw 'Changed checkpoint payload accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Checkpoint payload digest changed') { throw }
                       }
                       [RigsmithJunctionInspection]::ValidateCheckpointPayload($backupHeader,[Text.Encoding]::UTF8.GetBytes($checkpointAgain))
                       $backupHeaderRecord=Write-FixtureCheckpoint $detachedHeader $backupHeader $detachedRecord.Digest 'backup-header'
                       try {
                         [RigsmithJunctionInspection]::GuardedRemoveWithRecordedSecurity(
                           $child,$parent,$backupParent,$backupParent,$original,[uint32]$r.Volume,
                           [uint64]$r.Entries[0].FileId,$env:RS_TEST_BACKUP,[uint32]$copy.Volume,
                           [uint64]$copy.FileId,[long]$r.Entries[0].Size,$digest,$env:RS_TEST_RECORD,
                           [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,$record.Digest)
                         throw 'Source outside fixture accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Source directory is outside the fixture') { throw }
                       }
                       try {
                         [RigsmithJunctionInspection]::GuardedRemoveWithRecordedSecurity(
                           $child,$child,$child,$backupParent,$original,[uint32]$r.Volume,
                           [uint64]$r.Entries[0].FileId,$env:RS_TEST_BACKUP,[uint32]$copy.Volume,
                           [uint64]$copy.FileId,[long]$r.Entries[0].Size,$digest,$env:RS_TEST_RECORD,
                           [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,$record.Digest)
                         throw 'Backup inside fixture accepted'
                       } catch {
                         if ($_.Exception.Message -notmatch 'within the fixture') { throw }
                       }
                       try {
                         [RigsmithJunctionInspection]::GuardedRemoveWithRecordedSecurity(
                           $child,$child,$backupParent,$backupParent,$original,[uint32]$r.Volume,
                           [uint64]$r.Entries[0].FileId,$env:RS_TEST_BACKUP,[uint32]$copy.Volume,
                           [uint64]$copy.FileId,[long]$r.Entries[0].Size,$digest,$env:RS_TEST_RECORD,
                           [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,('0'*64))
                         throw 'Incorrect record digest permitted removal'
                       } catch {
                         if ($_.Exception.Message -notmatch 'Security record digest changed') { throw }
                       }
                       if (-not (Test-Path -LiteralPath $original)) { throw 'Original missing after record rejection' }
                       $auditDenied = $false
                       try {
                         $null = [RigsmithJunctionInspection]::GuardedReadFullSecurity($child,$original,
                           [uint32]$r.Volume,[uint64]$r.Entries[0].FileId)
                       } catch {
                         if ($_.Exception.InnerException.NativeErrorCode -notin @(5,1314)) { throw }
                         $auditDenied = $true
                       }
                       if ($auditDenied) {
                         try {
                           [RigsmithJunctionInspection]::GuardedRemoveWithRecordedSecurity(
                             $child,$child,$backupParent,$backupParent,$original,[uint32]$r.Volume,
                             [uint64]$r.Entries[0].FileId,$env:RS_TEST_BACKUP,[uint32]$copy.Volume,
                             [uint64]$copy.FileId,[long]$r.Entries[0].Size,$digest,$env:RS_TEST_RECORD,
                             [uint32]$record.Volume,[uint64]$record.FileId,[long]$record.Size,$record.Digest)
                           throw 'Removal without audit access was accepted'
                         } catch {
                           if ($_.Exception.InnerException.NativeErrorCode -notin @(5,1314)) { throw }
                         }
                         if (-not (Test-Path -LiteralPath $original)) { throw 'Original missing after audit rejection' }
                       }
                       $intent=New-FixtureHeader 'removal-intent' 3 1 $backupHeaderRecord.Digest
                       $intentRecord=Write-FixtureCheckpoint $backupHeader $intent $backupHeaderRecord.Digest 'intent'
                       [RigsmithJunctionInspection]::GuardedRemove($child,$backupParent,$original,[uint32]$r.Volume,
                           [uint64]$r.Entries[0].FileId,$env:RS_TEST_BACKUP,[uint32]$copy.Volume,
                           [uint64]$copy.FileId,[long]$r.Entries[0].Size,$digest,$security)
                       $removedHeader=New-FixtureHeader 'original-removed' 4 1 $intentRecord.Digest
                       $removedRecord=Write-FixtureCheckpoint $intent $removedHeader $intentRecord.Digest 'removed'
                       $child.Dispose()
                       $child = $null
                       [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($parent,$env:RS_TEST_LINK,
                           [uint32]$r.Volume,[uint64]$r.FileId)
                       $completedHeader=New-FixtureHeader 'completed' 5 1 $removedRecord.Digest
                       $completedRecord=Write-FixtureCheckpoint $removedHeader $completedHeader $removedRecord.Digest 'completed'
                       function Record-Anchor([string]$name,$item) {
                         return [pscustomobject]@{ name=$name; volume=[string]$item.Volume;
                           id=[string]$item.FileId; size=[string]$item.Size; digest=$item.Digest }
                       }
                       [ordered]@{
                         backup_volume=[string]$backupDirectoryVolume
                         backup_id=[string]$backupDirectoryId
                         headers=@((Record-Anchor 'prepared' $preparedRecord),
                                   (Record-Anchor 'detached' $detachedRecord),
                                   (Record-Anchor 'backup-header' $backupHeaderRecord),
                                   (Record-Anchor 'intent' $intentRecord),
                                   (Record-Anchor 'removed' $removedRecord),
                                   (Record-Anchor 'completed' $completedRecord))
                         payload=(Record-Anchor 'checkpoint' $checkpoint)
                         security=(Record-Anchor 'security-record' $record)
                       } | ConvertTo-Json -Depth 5 -Compress
                     } finally {
                       if ($child) { $child.Dispose() }
                       if ($backupParent) { $backupParent.Dispose() }
                       if ($created) { $created.Dispose() }
                       $parent.Dispose()
                     }"""],
                    env=env, capture_output=True, text=True,
                )
                if recover.returncode:
                    self.assertIn("Post-detachment identity or tag mismatch", recover.stderr)
                    self.assertEqual((link / "user-file").read_bytes(), b"preserve")
                    self.assertFalse((root / "private-backup" / "backup").exists())
                    details = recover.stderr.split('Post-detachment identity or tag mismatch.', 1)[1].split('"', 1)[0].strip()
                    self.fail("Selected filesystem post-detachment check failed. " + details)
                anchors = json.loads(recover.stdout)
                env["RS_TEST_ANCHORS"] = json.dumps(anchors)
                csharp = source.split("Add-Type -TypeDefinition @'\n", 1)[1].split("\n'@", 1)[0]
                restart_script = root / "restart-check.ps1"
                restart_script.write_text(
                    "Add-Type -TypeDefinition @'\n" + csharp + "\n'@\n" +
                    """$ErrorActionPreference='Stop'
                    $chain=$env:RS_TEST_CHAIN | ConvertFrom-Json
                    $anchors=$env:RS_TEST_ANCHORS | ConvertFrom-Json
                    $g=[RigsmithJunctionInspection]::GuardDirectoryChain(
                      [string[]](@($chain.paths)+@($env:RS_TEST_BACKUP_DIR)),
                      [uint32[]](@($chain.volumes)+@($anchors.backup_volume)),
                      [uint64[]](@($chain.ids)+@($anchors.backup_id)))
                    try {
                      $previous=$null
                      $previousDigest=$null
                      foreach($item in $anchors.headers) {
                        $path=Join-Path $env:RS_TEST_BACKUP_DIR $item.name
                        $current=[RigsmithJunctionInspection]::GuardedReadHeaderCheckpoint(
                          $g,$path,[uint32]$item.volume,[uint64]$item.id,[long]$item.size,$item.digest)
                        [RigsmithJunctionInspection]::ValidateCheckpointTransition($previous,$current,$previousDigest)
                        if ($current.Phase -eq 'backup-verified') {
                          $p=$anchors.payload
                          $text=[RigsmithJunctionInspection]::GuardedReadCheckpoint($g,$env:RS_TEST_CHECKPOINT,
                            [uint32]$p.volume,[uint64]$p.id,[long]$p.size,$p.digest)
                          [RigsmithJunctionInspection]::ValidateCheckpointPayload($current,[Text.Encoding]::UTF8.GetBytes($text))
                        } else {
                          [RigsmithJunctionInspection]::ValidateCheckpointPayload($current,$null)
                        }
                        $previous=$current
                        $previousDigest=$item.digest
                      }
                      if ($previous.Phase -cne 'completed') { throw 'Final phase mismatch' }
                      $s=$anchors.security
                      $null=[RigsmithJunctionInspection]::GuardedReadSecurityRecord($g,$env:RS_TEST_RECORD,
                        [uint32]$s.volume,[uint64]$s.id,[long]$s.size,$s.digest)
                    } finally { $g.Dispose() }
                    'verified'\n""",
                    encoding="utf-8",
                )
                restart = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(restart_script)],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(restart.returncode, 0, (restart.stdout, restart.stderr))
                self.assertEqual(restart.stdout.strip(), "verified")
                final_record = root / "private-backup" / "completed"
                original_final = final_record.read_bytes()
                try:
                    final_record.write_bytes(original_final[:-1] + b"X")
                    changed = subprocess.run(
                        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(restart_script)],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertNotEqual(changed.returncode, 0)
                    self.assert_powershell_error("Checkpoint digest changed", changed.stderr)
                finally:
                    final_record.write_bytes(original_final)
                held_record = final_record.with_name("completed-held")
                final_record.rename(held_record)
                try:
                    final_record.write_bytes(original_final)
                    replaced = subprocess.run(
                        ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(restart_script)],
                        env=env, capture_output=True, text=True,
                    )
                    self.assertNotEqual(replaced.returncode, 0)
                    self.assert_powershell_error("Checkpoint identity or size changed", replaced.stderr)
                finally:
                    if final_record.exists():
                        final_record.unlink()
                    held_record.rename(final_record)
                self.assertEqual((root / "private-backup" / "backup").read_bytes(), b"preserve")
                self.assertTrue((root / "private-backup" / "security-record").is_file())
                self.assertEqual(json.loads((root / "private-backup" / "checkpoint").read_text(encoding="utf-8"))["phase"],
                                 "backup-verified")
                checkpoint_root = root / "private-backup"
                expected_headers = [
                    ("prepared", "prepared"), ("detached", "detached"),
                    ("backup-header", "backup-verified"), ("intent", "removal-intent"),
                    ("removed", "original-removed"), ("completed", "completed"),
                ]
                checkpoint_paths = [checkpoint_root / name for name, _ in expected_headers]
                headers = [dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines()[1:])
                           for path in checkpoint_paths]
                self.assertEqual([item["phase"] for item in headers], [phase for _, phase in expected_headers])
                self.assertEqual([int(item["sequence"]) for item in headers], list(range(len(expected_headers))))
                for index in range(1, len(headers)):
                    prior_digest = hashlib.sha256(checkpoint_paths[index - 1].read_bytes()).hexdigest()
                    self.assertEqual(headers[index]["previous"], prior_digest)
                    self.assertEqual(headers[index]["run"], headers[0]["run"])
                    self.assertEqual(headers[index]["fixture-id"], headers[0]["fixture-id"])
                self.assertEqual(headers[2]["payload"], hashlib.sha256(
                    (checkpoint_root / "checkpoint").read_bytes()).hexdigest())
                self.assertFalse(os.path.lexists(link))
                self.assertEqual(outside.read_bytes(), b"untouched")
            finally:
                if before is not None and os.path.lexists(link):
                    if link.lstat().st_ino != before:
                        raise RuntimeError("Fixture identity changed; manual inspection required")
                    if link.lstat().st_file_attributes & 0x400:
                        detach_test_junction(link)
                    fixture_file = link / "user-file"
                    if fixture_file.exists():
                        fixture_file.unlink()
                    link.rmdir()

    @unittest.skipUnless(os.name == "nt", "requires Windows junctions")
    def test_inspect_underlying_file_in_dangling_junction(self):
        import ctypes
        from ctypes import wintypes

        with tempfile.TemporaryDirectory(prefix="rs-junction-hidden-") as work:
            directory = Path(work)
            target, link = directory / "target", directory / "link"
            target.mkdir()
            env = dict(os.environ, RS_TEST_LINK=str(link), RS_TEST_TARGET=str(target))
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:RS_TEST_LINK -Target $env:RS_TEST_TARGET | Out-Null"],
                env=env, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            target.rmdir()
            try:
                try:
                    create_hidden_junction_file(link)
                except OSError as error:
                    if "0xc0000280" in str(error):
                        self.skipTest("Windows rejected relative creation under a junction (0xc0000280)")
                    raise
                with self.assertRaises(OSError) as error:
                    os.rmdir(link)
                self.assertEqual(error.exception.winerror, 145)
                payload = base64.b64encode(json.dumps({"junction_path": str(link)}).encode()).decode()
                source = TEMPLATE.read_text(encoding="utf-8")
                script = directory / "inspect.ps1"
                script.write_text(source.replace("$payload = '" + MARKER + "'",
                                  "$payload = '" + payload + "'"), encoding="utf-8")
                env["RS_TEST_SCRIPT"] = str(script)
                inspected = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "& $env:RS_TEST_SCRIPT | ConvertTo-Json -Depth 5"],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(inspected.returncode, 0, inspected.stderr)
                entries = json.loads(inspected.stdout)["Entries"]
                self.assertEqual([(entry["Name"], entry["Size"]) for entry in entries],
                                 [("sentinel", 8)])
                self.assertFalse(target.exists())
            finally:
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.CreateFileW.restype = wintypes.HANDLE
                kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                               wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                               wintypes.HANDLE]
                kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                    wintypes.LPVOID, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                    ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
                kernel.CloseHandle.argtypes = [wintypes.HANDLE]
                handle = kernel.CreateFileW(str(link), 0x40000000, 7, None, 3, 0x02200000, None)
                if handle == wintypes.HANDLE(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
                try:
                    if os.lstat(link).st_file_attributes & 0x400:
                        header = ctypes.create_string_buffer(b"\x03\x00\x00\xa0\x00\x00\x00\x00")
                        returned = wintypes.DWORD()
                        if not kernel.DeviceIoControl(handle, 0x900ac, header, 8, None, 0,
                                                      ctypes.byref(returned), None):
                            raise ctypes.WinError(ctypes.get_last_error())
                finally:
                    kernel.CloseHandle(handle)
                hidden = link / "sentinel"
                if hidden.exists():
                    hidden.unlink()
                link.rmdir()

    @unittest.skipUnless(os.name == "nt", "requires Windows junctions")
    def test_inspect_empty_dangling_junction_without_following_it(self):
        initial_template_hash = hashlib.sha256(TEMPLATE.read_bytes()).hexdigest()
        initial_test_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        # The ordinary TEMP directory may grant other users replacement rights.
        # Use isolated children of the user profile for this trusted-chain test.
        with tempfile.TemporaryDirectory(prefix="rs-junction-", dir=Path.home()) as work:
            directory = Path(work)
            target = directory / "target"
            target.mkdir()
            link = directory / "link"
            env = dict(os.environ, RS_TEST_LINK=str(link), RS_TEST_TARGET=str(target))
            created = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:RS_TEST_LINK -Target $env:RS_TEST_TARGET | Out-Null"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            target.rmdir()
            payload = base64.b64encode(json.dumps({"junction_path": str(link)}).encode()).decode()
            template = TEMPLATE.read_text(encoding="utf-8")
            rendered = template.replace("$payload = '" + MARKER + "'",
                                        "$payload = '" + payload + "'")
            script = directory / "inspect.ps1"
            script.write_text(rendered + "\n", encoding="utf-8")
            env["RS_TEST_SCRIPT"] = str(script)
            run = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "& $env:RS_TEST_SCRIPT | ConvertTo-Json -Depth 5"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            result = json.loads(run.stdout)
            self.assertTrue(result["Attributes"] & 0x400)
            self.assertNotEqual(result["FileId"], 0)
            self.assertEqual(result["ReparseTag"], 0xA0000003)
            self.assertEqual(result["SubstituteName"], "\\??\\" + str(target))
            self.assertEqual(result["Entries"], [])
            self.assertFalse(target.exists())
            chain = list(reversed([directory, *directory.parents]))
            chain_evidence = {
                "paths": [str(path) for path in chain],
                "volumes": [str(path.stat().st_dev & 0xffffffff) for path in chain],
                "ids": [str(path.stat().st_ino) for path in chain],
            }
            guard_env = dict(env, RS_TEST_CHAIN=json.dumps(chain_evidence),
                             RS_TEST_PROTECTED=str(directory))
            guarded = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $junction = & $env:RS_TEST_SCRIPT
                 function New-TestHeader([string]$phase,[long]$sequence,[int]$index,[int]$count,[string]$previous) {
                   $h = New-Object 'RigsmithJunctionInspection+CheckpointHeader'
                   $h.SchemaVersion=1
                   $h.RunId='0123456789abcdef0123456789abcdef'
                   $h.Sequence=$sequence
                   $h.Phase=$phase
                   $h.ItemIndex=$index
                   $h.ItemCount=$count
                   $h.FixtureVolume=11
                   $h.FixtureId=12
                   $h.BackupVolume=13
                   $h.BackupId=14
                   $h.PreviousDigest=$previous
                   $h.PayloadDigest=if ($phase -eq 'backup-verified') { 'c'*64 } else { '0'*64 }
                   return $h
                 }
                 $digest = 'a'*64
                 $prepared=New-TestHeader 'prepared' 0 0 2 ''
                 $encodedHeader=[RigsmithJunctionInspection]::SerializeCheckpointHeader($prepared)
                 $parsedHeader=[RigsmithJunctionInspection]::ParseCheckpointHeader($encodedHeader)
                 if ([RigsmithJunctionInspection]::SerializeCheckpointHeader($parsedHeader) -cne $encodedHeader) {
                   throw 'Header did not round-trip'
                 }
                 $malformedHeaders=@(
                   ($encodedHeader.Replace('sequence=0', 'sequence=00')),
                   ($encodedHeader + "extra`n"),
                   ($encodedHeader.Replace(('payload=' + ('0'*64)), 'payload=bad')),
                   ($encodedHeader.Replace('phase=prepared', 'phase=unknown'))
                 )
                 foreach ($malformed in $malformedHeaders) {
                   try {
                     [RigsmithJunctionInspection]::ParseCheckpointHeader($malformed)
                     throw 'Invalid checkpoint format accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Invalid checkpoint|Noncanonical checkpoint') { throw }
                   }
                 }
                 $detached=New-TestHeader 'detached' 1 0 2 $digest
                 $backup1=New-TestHeader 'backup-verified' 2 1 2 $digest
                 $backup2=New-TestHeader 'backup-verified' 3 2 2 $digest
                 $intent1=New-TestHeader 'removal-intent' 4 1 2 $digest
                 $intent2=New-TestHeader 'removal-intent' 6 2 2 $digest
                 $remove1=New-TestHeader 'original-removed' 5 1 2 $digest
                 $remove2=New-TestHeader 'original-removed' 7 2 2 $digest
                 $done=New-TestHeader 'completed' 8 2 2 $digest
                 [RigsmithJunctionInspection]::ValidateCheckpointTransition($null,$prepared,$null)
                 $sequence=@($prepared,$detached,$backup1,$backup2,$intent1,$remove1,$intent2,$remove2,$done)
                 for($i=1; $i -lt $sequence.Count; $i++) {
                   [RigsmithJunctionInspection]::ValidateCheckpointTransition($sequence[$i-1],$sequence[$i],$digest)
                 }
                 try {
                   $skipIntent=New-TestHeader 'original-removed' 4 1 2 $digest
                   [RigsmithJunctionInspection]::ValidateCheckpointTransition($backup2,$skipIntent,$digest)
                   throw 'Removal without durable intent accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Invalid checkpoint transition') { throw }
                 }
                 $emptyStart=New-TestHeader 'prepared' 0 0 0 ''
                 $emptyDetached=New-TestHeader 'detached' 1 0 0 $digest
                 $emptyDone=New-TestHeader 'completed' 2 0 0 $digest
                 [RigsmithJunctionInspection]::ValidateCheckpointTransition($null,$emptyStart,$null)
                 [RigsmithJunctionInspection]::ValidateCheckpointTransition($emptyStart,$emptyDetached,$digest)
                 [RigsmithJunctionInspection]::ValidateCheckpointTransition($emptyDetached,$emptyDone,$digest)
                 $invalids=@(
                   (New-TestHeader 'original-removed' 2 1 2 $digest),
                   (New-TestHeader 'backup-verified' 3 1 2 $digest),
                   (New-TestHeader 'backup-verified' 2 2 2 $digest),
                   (New-TestHeader 'backup-verified' 2 1 2 ('b'*64))
                 )
                 $wrongFixture=New-TestHeader 'backup-verified' 2 1 2 $digest
                 $wrongFixture.FixtureId=99
                 $invalids += $wrongFixture
                 foreach($bad in $invalids) {
                   try {
                     [RigsmithJunctionInspection]::ValidateCheckpointTransition($detached,$bad,$digest)
                     throw 'Invalid checkpoint was accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Invalid checkpoint transition|Checkpoint chain or identity changed') { throw }
                   }
                 }
                 $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                 $ids = [uint64[]]$data.ids
                 $wrong = $ids.Clone()
                 $wrong[$wrong.Length-1] = 0
                 try {
                   [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,$wrong)
                   throw 'Incorrect directory identity accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Directory identity or type changed') { throw }
                 }
                 $broken = [string[]]$data.paths.Clone()
                 $broken[1] = $broken[2]
                 try {
                   [RigsmithJunctionInspection]::GuardDirectoryChain($broken,[uint32[]]$data.volumes,$ids)
                   throw 'Directory chain gap accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Directory chain has a gap') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardDirectoryChain(
                     [string[]](@($data.paths)+@($env:RS_TEST_LINK)),
                     [uint32[]](@($data.volumes)+@($junction.Volume)),
                     [uint64[]](@($data.ids)+@($junction.FileId)))
                   throw 'Junction ancestor accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Directory identity or type changed') { throw }
                 }
                 $held = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,$ids)
                 try {
                   [RigsmithJunctionInspection]::GuardedRequireAbsent($held,$env:RS_TEST_TARGET)
                   [IO.Directory]::CreateDirectory($env:RS_TEST_TARGET) | Out-Null
                   try {
                     [RigsmithJunctionInspection]::GuardedRequireAbsent($held,$env:RS_TEST_TARGET)
                     throw 'Reappeared destination accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Destination is present') { throw }
                   } finally { [IO.Directory]::Delete($env:RS_TEST_TARGET,$false) }
                   [RigsmithJunctionInspection]::GuardedRequireAbsent($held,$env:RS_TEST_TARGET)
                   try {
                     [RigsmithJunctionInspection]::GuardedRequireAbsent($held,$env:RS_TEST_LINK)
                     throw 'Dangling junction accepted as absent'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Destination is present') { throw }
                   }
                   try {
                     [IO.Directory]::Move($env:RS_TEST_PROTECTED,($env:RS_TEST_PROTECTED + '-moved'))
                     [IO.Directory]::Move(($env:RS_TEST_PROTECTED + '-moved'),$env:RS_TEST_PROTECTED)
                     throw 'Guard allowed directory rename'
                   } catch {
                     if ($_.Exception.Message -eq 'Guard allowed directory rename') { throw }
                     if (($_.Exception.InnerException.HResult -band 0xffff) -ne 32) { throw }
                   }
                 } finally { $held.Dispose() }
                 $readOnlyGuard = [RigsmithJunctionInspection]::GuardDirectoryChainDenyWriteSharing([string[]]$data.paths,[uint32[]]$data.volumes,$ids)
                 $newFile = Join-Path $env:RS_TEST_PROTECTED 'guard-probe'
                 try {
                   [IO.File]::WriteAllText($newFile,'probe')
                   $snapshot = [RigsmithJunctionInspection]::GuardedInventory($readOnlyGuard,$env:RS_TEST_PROTECTED)
                   if (@($snapshot | Where-Object { $_.RelativePath -ceq 'guard-probe' }).Count -ne 1) {
                     throw 'Inventory missed a child created while the guard was held'
                   }
                 } finally {
                   $readOnlyGuard.Dispose()
                   if (Test-Path -LiteralPath $newFile) { [IO.File]::Delete($newFile) }
                 }
                 exit 0"""],
                capture_output=True, text=True, env=guard_env,
            )
            self.assertEqual(guarded.returncode, 0, (guarded.stdout, guarded.stderr))
            self.assertTrue(directory.is_dir())
            private = directory / "private-backup"
            private.mkdir()
            private_env = dict(guard_env, RS_TEST_PRIVATE=str(private))
            setup_private = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
                 $access = [Security.AccessControl.AccessControlSections]::Access
                 $acl = [IO.Directory]::GetAccessControl($env:RS_TEST_PRIVATE, $access)
                 $acl.SetSecurityDescriptorSddlForm("D:P(A;OICI;FA;;;${sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", $access)
                 [IO.Directory]::SetAccessControl($env:RS_TEST_PRIVATE, $acl)"""],
                capture_output=True, text=True, env=private_env,
            )
            self.assertEqual(setup_private.returncode, 0, setup_private.stderr)
            private_chain = list(reversed([private, *private.parents]))
            private_env["RS_TEST_CHAIN"] = json.dumps({
                "paths": [str(path) for path in private_chain],
                "volumes": [str(path.stat().st_dev & 0xffffffff) for path in private_chain],
                "ids": [str(path.stat().st_ino) for path in private_chain],
            })
            private_env["RS_TEST_ROOT_CHAIN"] = guard_env["RS_TEST_CHAIN"]
            private_check = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $null = & $env:RS_TEST_SCRIPT
                 $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                 $g = [RigsmithJunctionInspection]::GuardDirectoryChainForCreate([string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                 $rootData = $env:RS_TEST_ROOT_CHAIN | ConvertFrom-Json
                 $rootGuard = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$rootData.paths,[uint32[]]$rootData.volumes,[uint64[]]$rootData.ids)
                 try {
                   [RigsmithJunctionInspection]::GuardedRequirePrivate($g)
                   [RigsmithJunctionInspection]::GuardedRequireOutside($g,$rootGuard)
                   $forbiddenPath = Join-Path $env:RS_TEST_PROTECTED 'forbidden-creation'
                   try {
                     [RigsmithJunctionInspection]::GuardedCreatePrivateDirectory($rootGuard,$forbiddenPath)
                     throw 'Creation without permission accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'does not permit creation') { throw }
                   }
                   if (Test-Path -LiteralPath $forbiddenPath) { throw 'Unexpected directory was created' }
                   $createdPath = Join-Path $env:RS_TEST_PRIVATE 'created'
                   try {
                     [RigsmithJunctionInspection]::GuardedCreatePrivateDirectory($g,(Join-Path $env:RS_TEST_PRIVATE 'CON'))
                     throw 'Reserved name accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Invalid private directory name|Unsupported or ambiguous path name') { throw }
                   }
                   $created = [RigsmithJunctionInspection]::GuardedCreatePrivateDirectory($g,$createdPath)
                   try {
                     try {
                       [IO.Directory]::Move($createdPath,($createdPath+'-moved'))
                       [IO.Directory]::Move(($createdPath+'-moved'),$createdPath)
                       throw 'Created directory guard allowed rename'
                     } catch {
                       if (($_.Exception.InnerException.HResult -band 0xffff) -ne 32) { throw }
                     }
                     try {
                       [RigsmithJunctionInspection]::GuardedCreatePrivateDirectory($g,$createdPath)
                       throw 'Existing private directory accepted'
                     } catch {
                       if ($_.Exception.InnerException.NativeErrorCode -ne 183) { throw }
                     }
                     $newGuard = [RigsmithJunctionInspection]::GuardDirectoryChain(
                       [string[]](@($data.paths)+@($createdPath)),
                       [uint32[]](@($data.volumes)+@($created.Volume)),
                       [uint64[]](@($data.ids)+@($created.FileId)))
                     try { [RigsmithJunctionInspection]::GuardedRequirePrivate($newGuard) }
                     finally { $newGuard.Dispose() }
                   } finally { $created.Dispose() }
                   foreach ($candidate in @($g,$rootGuard)) {
                     try {
                       [RigsmithJunctionInspection]::GuardedRequireOutside($rootGuard,$candidate)
                       throw 'Backup inside fixture accepted'
                     } catch {
                       if ($_.Exception.Message -notmatch 'within the fixture') { throw }
                     }
                   }
                   $privateSource = Join-Path $env:RS_TEST_PRIVATE 'source'
                   $privateBackup = Join-Path $env:RS_TEST_PRIVATE 'backup'
                   [IO.File]::WriteAllText($privateSource,'preserve')
                   $recordPath = Join-Path $env:RS_TEST_PRIVATE 'retained-security'
                   $descriptor = 'D:P(A;;FA;;;SY)'
                   $pair = New-Object 'RigsmithJunctionInspection+FullBackupEvidence'
                   $pair.Security = [RigsmithJunctionInspection]::GuardedWriteSecurityRecord($g,$recordPath,$descriptor)
                   $pair.Backup = [RigsmithJunctionInspection]::GuardedInspectPrivateFile($g,$privateSource)
                   $retained = [RigsmithJunctionInspection]::GuardedVerifyRetained($g,$privateSource,$recordPath,8,$pair)
                   if ($retained -cne $descriptor) { throw 'Retained descriptor differs' }
                   $header = New-Object 'RigsmithJunctionInspection+CheckpointHeader'
                   $header.SchemaVersion = 1
                   $header.RunId = [Guid]::NewGuid().ToString('N')
                   $header.Sequence = 2
                   $header.Phase = 'backup-verified'
                   $header.ItemCount = $header.ItemIndex = 1
                   $header.FixtureVolume = $rootData.volumes[-1]
                   $header.FixtureId = $rootData.ids[-1]
                   $header.BackupVolume = $data.volumes[-1]
                   $header.BackupId = $data.ids[-1]
                   $header.PreviousDigest = 'a' * 64
                   $bytes = [RigsmithJunctionInspection]::PreservationPayload(1,1,7,8,32,$pair,$privateSource)
                   $sha = [Security.Cryptography.SHA256]::Create()
                   try {
                     $header.PayloadDigest = [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-','').ToLowerInvariant()
                   } finally { $sha.Dispose() }
                   $again = [RigsmithJunctionInspection]::GuardedReplayBackup($g,$privateSource,$recordPath,$header,1,1,7,8,32,$privateSource)
                   if ($again.Security.FileId -ne $pair.Security.FileId) { throw 'Record identity differs' }
                   try {
                     [RigsmithJunctionInspection]::GuardedReplayBackup($g,$privateSource,$recordPath,$header,1,1,9,8,32,$privateSource)
                     throw 'Different original accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Checkpoint payload digest changed') { throw }
                   }
                   [IO.File]::WriteAllText($privateSource,'modified')
                   try {
                     [RigsmithJunctionInspection]::GuardedVerifyRetained($g,$privateSource,$recordPath,8,$pair)
                     throw 'Same-length backup change accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'Retained backup changed') { throw }
                   }
                   $access = [Security.AccessControl.AccessControlSections]::Access
                   $fixturePath = $env:RS_TEST_PRIVATE
                   $fixtureAcl = [IO.Directory]::GetAccessControl($fixturePath, $access)
                   $savedRules = $fixtureAcl.GetSecurityDescriptorBinaryForm()
                   $changed = $fixtureAcl
                   $world = New-Object Security.Principal.SecurityIdentifier('S-1-1-0')
                   $rule = New-Object Security.AccessControl.FileSystemAccessRule($world,
                     [Security.AccessControl.FileSystemRights]::Read,
                     [Security.AccessControl.AccessControlType]::Allow)
                   $changed.AddAccessRule($rule)
                   try {
                     [IO.Directory]::SetAccessControl($env:RS_TEST_PRIVATE, $changed)
                     try {
                       [RigsmithJunctionInspection]::GuardedRequirePrivate($g)
                       throw 'Untrusted access was accepted'
                     } catch {
                       if ($_.Exception.Message -notmatch 'untrusted or unsupported access') { throw }
                     }
                     try {
                       [RigsmithJunctionInspection]::GuardedBackup($g,$g,$privateSource,$privateBackup,[uint32]0,[uint64]0,[long]0)
                       throw 'Backup in exposed directory was accepted'
                     } catch {
                       if ($_.Exception.Message -notmatch 'untrusted or unsupported access') { throw }
                     }
                     if (Test-Path -LiteralPath $privateBackup) { throw 'Unexpected backup was created' }
                     try {
                       [RigsmithJunctionInspection]::GuardedCreatePrivateDirectory($g,(Join-Path $env:RS_TEST_PRIVATE 'unsafe-child'))
                       throw 'Creation in exposed directory accepted'
                     } catch {
                       if ($_.Exception.Message -notmatch 'untrusted or unsupported access') { throw }
                     }
                   } finally {
                     $fixtureAcl.SetSecurityDescriptorBinaryForm($savedRules, $access)
                     [IO.Directory]::SetAccessControl($fixturePath, $fixtureAcl)
                     $restored = [IO.Directory]::GetAccessControl($fixturePath, $access)
                     if ($restored.AccessToString -cne $fixtureAcl.AccessToString -or
                         $restored.AreAccessRulesProtected -ne $fixtureAcl.AreAccessRulesProtected) {
                       throw "Fixture access rules were not restored"
                     }
                   }
                 } finally { $g.Dispose(); $rootGuard.Dispose() }
                 try {
                   [RigsmithJunctionInspection]::GuardedRequirePrivate($g)
                   throw 'Disposed guard was accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'guard is no longer held') { throw }
                 }
                 exit 0"""],
                capture_output=True, text=True, env=private_env,
            )
            self.assertEqual(private_check.returncode, 0, (private_check.stdout, private_check.stderr))
            # Keep the staged release's long resource paths below legacy Windows limits.
            external = tempfile.TemporaryDirectory(prefix="b-", dir=Path.home())
            self.addCleanup(external.cleanup)
            external_path = Path(external.name)
            external_env = dict(private_env, RS_TEST_PRIVATE=str(external_path))
            external_acl = subprocess.run(setup_private.args, capture_output=True, text=True, env=external_env)
            self.assertEqual(external_acl.returncode, 0, external_acl.stderr)
            external_chain = list(reversed([external_path, *external_path.parents]))
            backup_chain = {
                "paths": [str(path) for path in external_chain],
                "volumes": [str(path.stat().st_dev & 0xffffffff) for path in external_chain],
                "ids": [str(path.stat().st_ino) for path in external_chain],
            }
            anchor_path = external_path / "self-anchor"
            anchor_env = dict(env, RS_TEST_CHAIN=json.dumps(backup_chain), RS_TEST_ANCHOR=str(anchor_path))
            anchor_prefix = """$ErrorActionPreference='Stop'
                $null = & $env:RS_TEST_SCRIPT
                $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                $guard = [RigsmithJunctionInspection]::GuardDirectoryChain(
                    [string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                try { """
            anchor_suffix = " } finally { $guard.Dispose() }"
            def anchor_run(operation):
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     anchor_prefix + operation + anchor_suffix],
                    capture_output=True, text=True, env=anchor_env,
                )
            anchor_env["RS_TEST_BAD_JSON"] = json.dumps([
                '{"a":1,"a":2}', r'{"a":1,"\u0061":2}', '{"obj":{"x":1,"X":2}}',
                '{"a":01}', '{"a":1,}', '{"a":[true,]}', '{"a":NaN}',
                r'{"a":"\ud800"}', '{"a":1}x', '[]',
                '{"x":' + '[' * 130 + '0' + ']' * 130 + '}',
            ])
            anchor_env["RS_TEST_GOOD_JSON"] = json.dumps([
                '{"a":[-1,0,1.25,2e3,true,false,null],"b":{"a":1}}',
                r'{"unicode":"\ud83d\ude00","escaped":"a\\b\"c"}',
            ])
            json_check = anchor_run("""
                $goodSamples=$env:RS_TEST_GOOD_JSON | ConvertFrom-Json
                foreach ($sample in $goodSamples) {
                  [RigsmithJunctionInspection]::ValidateEvidenceJson([string]$sample)
                }
                $badSamples=$env:RS_TEST_BAD_JSON | ConvertFrom-Json
                foreach ($sample in $badSamples) {
                  $rejected=$false
                  try { [RigsmithJunctionInspection]::ValidateEvidenceJson([string]$sample) }
                  catch { $rejected=$true }
                  if (-not $rejected) { throw 'Invalid JSON was accepted' }
                }
            """)
            self.assertEqual(json_check.returncode, 0, json_check.stderr)
            anchor_env["RS_TEST_BAD_NAMES"] = json.dumps([
                '', '.', '..', 'CON.txt', 'NUL', 'NUL .txt', 'COM\u00b9', 'LPT\u00b3.txt',
                'CLOCK$', 'trailing.', 'trailing ', 'file:stream',
            ])
            names_check = anchor_run("""
                [RigsmithJunctionInspection]::ValidateFileName('ordinary file.txt')
                [RigsmithJunctionInspection]::ValidateFileName('CONcert.txt')
                $badNames=$env:RS_TEST_BAD_NAMES | ConvertFrom-Json
                foreach ($name in $badNames) {
                  $rejected=$false
                  try { [RigsmithJunctionInspection]::ValidateFileName([string]$name) }
                  catch { $rejected=$true }
                  if (-not $rejected) { throw 'Unsupported path name was accepted' }
                }
            """)
            self.assertEqual(names_check.returncode, 0, names_check.stderr)
            trust_child = external_path / "trust-ancestor"
            trust_child.mkdir()
            trust_stat = trust_child.stat()
            anchor_env.update(RS_TEST_TRUST_CHILD=str(trust_child),
                              RS_TRUST_VOLUME=str(trust_stat.st_dev & 0xffffffff),
                              RS_TRUST_ID=str(trust_stat.st_ino))
            trust_check = anchor_run("""
                $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
                $access = [Security.AccessControl.AccessControlSections]::Access
                $fixturePath = $env:RS_TEST_TRUST_CHILD
                $fixtureAcl = [IO.Directory]::GetAccessControl($fixturePath, $access)
                $savedRules = $fixtureAcl.GetSecurityDescriptorBinaryForm()
                function Check-Trust([string]$mask,[bool]$expected) {
                  $acl = [IO.Directory]::GetAccessControl($fixturePath, $access)
                  $acl.SetSecurityDescriptorSddlForm(
                    "D:P(A;OICI;FA;;;${sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;;$mask;;;WD)", $access)
                  [IO.Directory]::SetAccessControl($fixturePath, $acl)
                  $held=[RigsmithJunctionInspection]::GuardDirectoryChain(
                    [string[]](@($data.paths)+@($env:RS_TEST_TRUST_CHILD)),
                    [uint32[]](@($data.volumes)+@([uint32]$env:RS_TRUST_VOLUME)),
                    [uint64[]](@($data.ids)+@([uint64]$env:RS_TRUST_ID)))
                  try {
                    $accepted=$true
                    try { [RigsmithJunctionInspection]::GuardedRequireTrustedAncestors($held) }
                    catch {
                      if ($_.Exception.Message -notmatch 'Ancestor ACL grants untrusted') { throw }
                      $accepted=$false
                    }
                    if ($accepted -ne $expected) { throw 'Ancestor rights were misclassified' }
                  } finally { $held.Dispose() }
                }
                try {
                  Check-Trust '0x00000006' $true
                  foreach ($mask in @('0x00000040','0x00010000','0x00040000','0x00000100','0x40000000','0x10000000')) {
                    Check-Trust $mask $false
                  }
                } finally {
                  $fixtureAcl.SetSecurityDescriptorBinaryForm($savedRules, $access)
                  [IO.Directory]::SetAccessControl($fixturePath, $fixtureAcl)
                  $restored = [IO.Directory]::GetAccessControl($fixturePath, $access)
                  if ($restored.AccessToString -cne $fixtureAcl.AccessToString -or
                      $restored.AreAccessRulesProtected -ne $fixtureAcl.AreAccessRulesProtected) {
                    throw "Fixture access rules were not restored"
                  }
                }
            """)
            self.assertEqual(trust_check.returncode, 0, trust_check.stderr)
            anchor_write = anchor_run(
                "[RigsmithJunctionInspection]::GuardedWriteSelfAnchored($guard,$env:RS_TEST_ANCHOR,'checkpoint fixture') | ConvertTo-Json")
            self.assertEqual(anchor_write.returncode, 0, anchor_write.stderr)
            anchor_info = json.loads(anchor_write.stdout)
            self.assertEqual(anchor_info["FileId"], anchor_path.stat().st_ino)
            anchor_bytes = anchor_path.read_bytes()
            self.assertEqual(anchor_info["Digest"], hashlib.sha256(anchor_bytes).hexdigest())
            anchor_read_command = "[RigsmithJunctionInspection]::GuardedReadSelfAnchored($guard,$env:RS_TEST_ANCHOR) | ConvertTo-Json"
            anchor_read = anchor_run(anchor_read_command)
            self.assertEqual(anchor_read.returncode, 0, anchor_read.stderr)
            self.assertEqual(json.loads(anchor_read.stdout)["Content"], "checkpoint fixture")
            anchor_collision = anchor_run(
                "[RigsmithJunctionInspection]::GuardedWriteSelfAnchored($guard,$env:RS_TEST_ANCHOR,'different')")
            self.assertNotEqual(anchor_collision.returncode, 0)
            self.assertEqual(anchor_path.read_bytes(), anchor_bytes)
            lines = anchor_bytes.split(b"\n")
            lines[4] = (b"A" if lines[4][:1] != b"A" else b"B") + lines[4][1:]
            anchor_path.write_bytes(b"\n".join(lines))
            altered_anchor = anchor_run(anchor_read_command)
            self.assertNotEqual(altered_anchor.returncode, 0)
            self.assert_powershell_error("payload digest changed", altered_anchor.stderr)
            anchor_path.write_bytes(anchor_bytes[:20])
            truncated_anchor = anchor_run(anchor_read_command)
            self.assertNotEqual(truncated_anchor.returncode, 0)
            self.assert_powershell_error("header or identity changed", truncated_anchor.stderr)
            anchor_path.write_bytes(anchor_bytes)
            saved_anchor = external_path / "saved-self-anchor"
            anchor_path.rename(saved_anchor)
            anchor_path.write_bytes(anchor_bytes)
            replaced_anchor = anchor_run(anchor_read_command)
            self.assertNotEqual(replaced_anchor.returncode, 0)
            self.assert_powershell_error("header or identity changed", replaced_anchor.stderr)
            anchor_env["RS_TEST_PREPARED"] = str(external_path / "anchored-prepared")
            anchor_env["RS_TEST_DETACHED"] = str(external_path / "anchored-detached")
            prepared = anchor_run("""
                $header=New-Object 'RigsmithJunctionInspection+CheckpointHeader'
                $header.SchemaVersion=1; $header.RunId=[guid]::NewGuid().ToString('N')
                $header.Sequence=0; $header.Phase='prepared'; $header.ItemIndex=0; $header.ItemCount=1
                $header.FixtureVolume=[uint32]$data.volumes[-1]; $header.FixtureId=[uint64]$data.ids[-1]
                $header.BackupVolume=[uint32]$data.volumes[-1]; $header.BackupId=[uint64]$data.ids[-1]
                $header.PreviousDigest=''; $header.PayloadDigest='0'*64
                [RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($guard,$env:RS_TEST_PREPARED,$null,$header,$null) | ConvertTo-Json
            """)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            detached = anchor_run("""
                $previousRecord=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($guard,$env:RS_TEST_PREPARED)
                $previous=[RigsmithJunctionInspection]::ParseCheckpointHeader($previousRecord.Content)
                [RigsmithJunctionInspection]::ValidateCheckpointTransition($null,$previous,$null)
                $next=[RigsmithJunctionInspection]::ParseCheckpointHeader($previousRecord.Content)
                $next.Sequence=1; $next.Phase='detached'; $next.PreviousDigest=$previousRecord.Digest
                [RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($guard,$env:RS_TEST_DETACHED,$previous,$next,$previousRecord.Digest) | ConvertTo-Json
            """)
            self.assertEqual(detached.returncode, 0, detached.stderr)
            anchor_chain = anchor_run("""
                $firstRecord=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($guard,$env:RS_TEST_PREPARED)
                $secondRecord=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($guard,$env:RS_TEST_DETACHED)
                $first=[RigsmithJunctionInspection]::ParseCheckpointHeader($firstRecord.Content)
                $second=[RigsmithJunctionInspection]::ParseCheckpointHeader($secondRecord.Content)
                [RigsmithJunctionInspection]::ValidateCheckpointTransition($null,$first,$null)
                [RigsmithJunctionInspection]::ValidateCheckpointTransition($first,$second,$firstRecord.Digest)
                try {
                  [RigsmithJunctionInspection]::ValidateCheckpointTransition($first,$second,('0'*64))
                  throw 'Wrong previous digest accepted'
                } catch {
                  if ($_.Exception.Message -notmatch 'Checkpoint chain or identity changed') { throw }
                }
            """)
            self.assertEqual(anchor_chain.returncode, 0, anchor_chain.stderr)
            private_child = external_path / "private-child"
            private_child.mkdir()
            child_acl = subprocess.run(
                setup_private.args, capture_output=True, text=True,
                env=dict(private_env, RS_TEST_PRIVATE=str(private_child)),
            )
            self.assertEqual(child_acl.returncode, 0, child_acl.stderr)
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(private_child)
            opened_child = anchor_run("""
                $held=[RigsmithJunctionInspection]::GuardedOpenPrivateDirectory($guard,$env:RS_TEST_PRIVATE_CHILD)
                try {
                  $chain=[RigsmithJunctionInspection]::GuardDirectoryChain(
                    [string[]](@($data.paths)+@($env:RS_TEST_PRIVATE_CHILD)),
                    [uint32[]](@($data.volumes)+@($held.Volume)),[uint64[]](@($data.ids)+@($held.FileId)))
                  try {
                    $moved=$false; $renamed=$env:RS_TEST_PRIVATE_CHILD+'-moved'
                    try { [IO.Directory]::Move($env:RS_TEST_PRIVATE_CHILD,$renamed); $moved=$true }
                    catch [IO.IOException] {
                      if (($_.Exception.HResult -band 0xffff) -ne 32) { throw }
                    }
                    if ($moved) {
                      [IO.Directory]::Move($renamed,$env:RS_TEST_PRIVATE_CHILD)
                      throw 'Held private directory was renamed'
                    }
                    [pscustomobject]@{ Volume=$held.Volume; FileId=$held.FileId } | ConvertTo-Json
                  } finally { $chain.Dispose() }
                } finally { $held.Dispose() }
            """)
            self.assertEqual(opened_child.returncode, 0, opened_child.stderr)
            self.assertEqual(json.loads(opened_child.stdout)["FileId"], private_child.stat().st_ino)
            private_link = external_path / "private-link"
            private_link_env = dict(anchor_env, RS_TEST_PRIVATE_LINK=str(private_link))
            made_link = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:RS_TEST_PRIVATE_LINK -Target $env:RS_TEST_PRIVATE_CHILD | Out-Null"],
                capture_output=True, text=True, env=private_link_env,
            )
            self.assertEqual(made_link.returncode, 0, made_link.stderr)
            try:
                anchor_env["RS_TEST_PRIVATE_CHILD"] = str(private_link)
                opened_link = anchor_run(
                    "[RigsmithJunctionInspection]::GuardedOpenPrivateDirectory($guard,$env:RS_TEST_PRIVATE_CHILD)")
                self.assertNotEqual(opened_link.returncode, 0)
                self.assertIn("private directory identity or type changed", " ".join(opened_link.stderr.split()))
            finally:
                os.rmdir(private_link)
            fixture_child = external_path / "fixture-child"
            fixture_child.mkdir()
            fixture_stat = fixture_child.stat()
            anchor_env.update(RS_TEST_PRIVATE_CHILD=str(private_child), RS_TEST_FIXTURE=str(fixture_child),
                              RS_FIXTURE_VOLUME=str(fixture_stat.st_dev & 0xffffffff),
                              RS_FIXTURE_ID=str(fixture_stat.st_ino))
            source = fixture_child / "full-security-source"
            source.write_bytes(b"preserve this source")
            source_stat = source.stat()
            anchor_env.update(RS_TEST_SOURCE=str(source),
                              RS_SOURCE_VOLUME=str(source_stat.st_dev & 0xffffffff),
                              RS_SOURCE_ID=str(source_stat.st_ino),
                              RS_SOURCE_SIZE=str(source_stat.st_size),
                              RS_SOURCE_ATTRIBUTES=str(source_stat.st_file_attributes))
            # ERROR_PRIVILEGE_NOT_HELD is independent of the Windows display
            # language. Keep the unexpected-success assertion outside the catch.
            audit_check = """
                function Assert-AuditDenied([scriptblock]$operation, [string]$failure) {
                  try {
                    $null = & $operation
                  } catch {
                    $cause = $_.Exception.GetBaseException()
                    if ($cause -isnot [ComponentModel.Win32Exception] -or $cause.NativeErrorCode -ne 1314) {
                      throw
                    }
                    return
                  }
                  throw $failure
                }
            """
            without_audit = anchor_run(audit_check + """
                $fixture=[RigsmithJunctionInspection]::GuardDirectoryChain(
                  [string[]](@($data.paths)+@($env:RS_TEST_FIXTURE)),
                  [uint32[]](@($data.volumes)+@([uint32]$env:RS_FIXTURE_VOLUME)),
                  [uint64[]](@($data.ids)+@([uint64]$env:RS_FIXTURE_ID)))
                $held=[RigsmithJunctionInspection]::GuardedOpenPrivateDirectory($guard,$env:RS_TEST_PRIVATE_CHILD)
                $backup=[RigsmithJunctionInspection]::GuardDirectoryChain(
                  [string[]](@($data.paths)+@($env:RS_TEST_PRIVATE_CHILD)),
                  [uint32[]](@($data.volumes)+@($held.Volume)),[uint64[]](@($data.ids)+@($held.FileId)))
                try {
                  $destination=Join-Path $env:RS_TEST_PRIVATE_CHILD 'audit-denied-backup'
                  $record=Join-Path $env:RS_TEST_PRIVATE_CHILD 'audit-denied-security'
                  $before=(Get-Acl -LiteralPath $env:RS_TEST_SOURCE).Sddl
                  Assert-AuditDenied {
                    [RigsmithJunctionInspection]::GuardedBackupWithFullSecurity(
                      $fixture,$fixture,$backup,$backup,$env:RS_TEST_SOURCE,$destination,$record,
                      [uint32]$env:RS_SOURCE_VOLUME,[uint64]$env:RS_SOURCE_ID,
                      [long]$env:RS_SOURCE_SIZE,[uint32]$env:RS_SOURCE_ATTRIBUTES)
                  } 'Backup unexpectedly accepted missing audit privilege'
                  if ((Get-Acl -LiteralPath $env:RS_TEST_SOURCE).Sddl -cne $before) { throw 'Source security changed' }
                  if ((Test-Path -LiteralPath $destination) -or (Test-Path -LiteralPath $record)) {
                    throw 'Missing audit privilege created an artifact'
                  }
                } finally { $backup.Dispose(); $held.Dispose(); $fixture.Dispose() }
            """)
            self.assertEqual(without_audit.returncode, 0, without_audit.stderr)
            self.assertEqual(source.read_bytes(), b"preserve this source")
            # This exercises privileged components only when the user starts
            # this test explicitly in an elevated PowerShell session. It does
            # not detach a junction or delete any original.
            privileged_wrapper = audit_check + """
                $fixture=[RigsmithJunctionInspection]::GuardDirectoryChain(
                  [string[]](@($data.paths)+@($env:RS_TEST_FIXTURE)),
                  [uint32[]](@($data.volumes)+@([uint32]$env:RS_FIXTURE_VOLUME)),
                  [uint64[]](@($data.ids)+@([uint64]$env:RS_FIXTURE_ID)))
                $held=[RigsmithJunctionInspection]::GuardedOpenPrivateDirectory($guard,$env:RS_TEST_PRIVATE_CHILD)
                $backup=[RigsmithJunctionInspection]::GuardDirectoryChain(
                  [string[]](@($data.paths)+@($env:RS_TEST_PRIVATE_CHILD)),
                  [uint32[]](@($data.volumes)+@($held.Volume)),[uint64[]](@($data.ids)+@($held.FileId)))
                try {
                  $path=$env:RS_TEST_SOURCE
                  $volume=[uint32]$env:RS_SOURCE_VOLUME; $id=[uint64]$env:RS_SOURCE_ID
                  $size=[long]$env:RS_SOURCE_SIZE; $attributes=[uint32]$env:RS_SOURCE_ATTRIBUTES
                  $scope=[RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                  try {
                    $security=[RigsmithJunctionInspection]::GuardedReadFullSecurity($fixture,$path,$volume,$id)
                    $changedBackup=Join-Path $env:RS_TEST_PRIVATE_CHILD 'changed-attributes.bin'
                    $changedRecord=Join-Path $env:RS_TEST_PRIVATE_CHILD 'changed-attributes.security'
                    try {
                      [RigsmithJunctionInspection]::GuardedBackupWithFullSecurity(
                        $fixture,$fixture,$backup,$backup,$path,$changedBackup,$changedRecord,
                        $volume,$id,$size,($attributes -bxor 1))
                      throw 'Changed attributes were accepted'
                    } catch {
                      if ($_.Exception.Message -notmatch 'Source identity, type or size changed') { throw }
                    }
                    if ((Test-Path -LiteralPath $changedBackup) -or (Test-Path -LiteralPath $changedRecord)) {
                      throw 'Changed attributes created an artifact'
                    }

                    $existingRecord=Join-Path $env:RS_TEST_PRIVATE_CHILD 'existing.security'
                    $recordBackup=Join-Path $env:RS_TEST_PRIVATE_CHILD 'record-collision.bin'
                    [IO.File]::WriteAllText($existingRecord,'sentinel')
                    try {
                      [RigsmithJunctionInspection]::GuardedBackupWithFullSecurity(
                        $fixture,$fixture,$backup,$backup,$path,$recordBackup,$existingRecord,
                        $volume,$id,$size,$attributes)
                      throw 'Security record collision was accepted'
                    } catch {
                      if ($_.Exception.Message -notmatch 'already exists') { throw }
                    }
                    if ([IO.File]::ReadAllText($existingRecord) -cne 'sentinel' -or
                        (Test-Path -LiteralPath $recordBackup)) { throw 'Security record collision changed artifacts' }

                    $existingBackup=Join-Path $env:RS_TEST_PRIVATE_CHILD 'existing.bin'
                    $collisionRecord=Join-Path $env:RS_TEST_PRIVATE_CHILD 'backup-collision.security'
                    [IO.File]::WriteAllText($existingBackup,'sentinel')
                    try {
                      [RigsmithJunctionInspection]::GuardedBackupWithFullSecurity(
                        $fixture,$fixture,$backup,$backup,$path,$existingBackup,$collisionRecord,
                        $volume,$id,$size,$attributes)
                      throw 'Backup collision was accepted'
                    } catch {
                      if ($_.Exception.Message -notmatch 'already exists') { throw }
                    }
                    if ([IO.File]::ReadAllText($existingBackup) -cne 'sentinel' -or
                        -not (Test-Path -LiteralPath $collisionRecord)) { throw 'Backup collision changed artifacts' }

                    $blockedBackup=Join-Path $env:RS_TEST_PRIVATE_CHILD 'blocked.bin'
                    $blockedRecord=Join-Path $env:RS_TEST_PRIVATE_CHILD 'blocked.security'
                    $null=New-Item -ItemType Directory -Path $blockedBackup
                    $failed=$false
                    try {
                      [RigsmithJunctionInspection]::GuardedBackupWithFullSecurity(
                        $fixture,$fixture,$backup,$backup,$path,$blockedBackup,$blockedRecord,
                        $volume,$id,$size,$attributes)
                    } catch { $failed=$true }
                    if (-not $failed -or -not (Test-Path -LiteralPath $blockedRecord -PathType Leaf) -or
                        -not (Test-Path -LiteralPath $blockedBackup -PathType Container)) {
                      throw 'Failed backup did not preserve the recorded security and destination'
                    }
                    if ([IO.File]::ReadAllText($blockedRecord) -cne $security) {
                      throw 'Failed backup security record differs from the original'
                    }

                    $okBackup=Join-Path $env:RS_TEST_PRIVATE_CHILD 'verified.bin'
                    $okRecord=Join-Path $env:RS_TEST_PRIVATE_CHILD 'verified.security'
                    $result=[RigsmithJunctionInspection]::GuardedBackupWithFullSecurity(
                      $fixture,$fixture,$backup,$backup,$path,$okBackup,$okRecord,
                      $volume,$id,$size,$attributes)
                    [RigsmithJunctionInspection]::GuardedVerifyPreservation(
                      $fixture,$fixture,$backup,$path,$okBackup,$okRecord,
                      $volume,$id,$size,$attributes,$result)
                    $priorDigest=$result.Backup.Digest
                    try {
                      $result.Backup.Digest='x'
                      try {
                        [RigsmithJunctionInspection]::GuardedVerifyPreservation(
                          $fixture,$fixture,$backup,$path,$okBackup,$okRecord,
                          $volume,$id,$size,$attributes,$result)
                        throw 'Incorrect retained digest accepted'
                      } catch {
                        if ($_.Exception.Message -notmatch 'Retained backup changed') { throw }
                      }
                    } finally { $result.Backup.Digest=$priorDigest }
                    $saved=[RigsmithJunctionInspection]::GuardedReadSecurityRecord($backup,$okRecord,
                      $result.Security.Volume,$result.Security.FileId,$result.Security.Size,$result.Security.Digest)
                    $observedCopy=[RigsmithJunctionInspection]::InspectFile($backup,$okBackup)
                    $hash=[Security.Cryptography.SHA256]::Create()
                    try {
                      $copyDigest=[BitConverter]::ToString($hash.ComputeHash([IO.File]::ReadAllBytes($okBackup))).Replace('-','').ToLowerInvariant()
                    } finally { $hash.Dispose() }
                    if ($saved -cne $security -or
                        [Convert]::ToBase64String([IO.File]::ReadAllBytes($okBackup)) -cne
                        [Convert]::ToBase64String([IO.File]::ReadAllBytes($path)) -or
                        $observedCopy.Volume -ne $result.Backup.Volume -or
                        $observedCopy.FileId -ne $result.Backup.FileId -or
                        $observedCopy.Size -ne $result.Backup.Size -or $copyDigest -cne $result.Backup.Digest) {
                      throw 'Verified backup or full security differs from the original'
                    }
                    if ([RigsmithJunctionInspection]::GuardedReadFullSecurity($fixture,$path,$volume,$id) -cne $security) {
                      throw 'Source security changed after backup attempts'
                    }
                  } finally { $scope.Dispose() }
                  Assert-AuditDenied {
                    [RigsmithJunctionInspection]::GuardedReadFullSecurity($fixture,$path,$volume,$id)
                  } 'Audit privilege was not restored'
                  try {
                    $failingScope=[RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                    try { throw 'injected scope failure' } finally { $failingScope.Dispose() }
                  } catch {
                    if ($_.Exception.Message -notmatch 'injected scope failure') { throw }
                  }
                  Assert-AuditDenied {
                    [RigsmithJunctionInspection]::GuardedReadFullSecurity($fixture,$path,$volume,$id)
                  } 'Audit privilege was not restored after failure'
                } finally { $backup.Dispose(); $held.Dispose(); $fixture.Dispose() }
            """
            # Always parse the complete user-operated test even when its
            # privileged execution is not selected.
            parse_env = dict(anchor_env, RS_TEST_POWERSHELL=anchor_prefix + privileged_wrapper + anchor_suffix)
            parsed = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$tokens=$null; $errors=$null; "
                 "[void][Management.Automation.Language.Parser]::ParseInput($env:RS_TEST_POWERSHELL,[ref]$tokens,[ref]$errors); "
                 "if ($errors.Count) { $errors | Out-String | Write-Error; exit 1 }"],
                capture_output=True, text=True, env=parse_env,
            )
            self.assertEqual(parsed.returncode, 0, parsed.stderr)
            if os.environ.get("RS_JUNCTION_FULL_SECURITY_USER_TEST") == "1":
                self.assertEqual(hashlib.sha256(TEMPLATE.read_bytes()).hexdigest(), initial_template_hash)
                self.assertEqual(hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), initial_test_hash)
                privileged = anchor_run(privileged_wrapper)
                self.assertEqual(privileged.returncode, 0, (privileged.stdout, privileged.stderr))
                self.assertEqual(source.read_bytes(), b"preserve this source")
                self.assertEqual(hashlib.sha256(TEMPLATE.read_bytes()).hexdigest(), initial_template_hash)
                self.assertEqual(hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), initial_test_hash)
                print(f"RS_USER_PRIVILEGED_TEST=1 TEMPLATE_SHA256={initial_template_hash} "
                      f"TEST_SHA256={initial_test_hash}", flush=True)
            journal = external_path / "journal"
            journal.mkdir()
            journal_acl = subprocess.run(setup_private.args, capture_output=True, text=True,
                                         env=dict(private_env, RS_TEST_PRIVATE=str(journal)))
            self.assertEqual(journal_acl.returncode, 0, journal_acl.stderr)
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(journal)
            bootstrap = """
                $fixture=[RigsmithJunctionInspection]::GuardDirectoryChain(
                  [string[]](@($data.paths)+@($env:RS_TEST_FIXTURE)),
                  [uint32[]](@($data.volumes)+@([uint32]$env:RS_FIXTURE_VOLUME)),
                  [uint64[]](@($data.ids)+@([uint64]$env:RS_FIXTURE_ID)))
                $held=[RigsmithJunctionInspection]::GuardedOpenPrivateDirectory($guard,$env:RS_TEST_PRIVATE_CHILD)
                $backup=[RigsmithJunctionInspection]::GuardDirectoryChain(
                  [string[]](@($data.paths)+@($env:RS_TEST_PRIVATE_CHILD)),
                  [uint32[]](@($data.volumes)+@($held.Volume)),[uint64[]](@($data.ids)+@($held.FileId)))
                try {
                  $path=Join-Path $env:RS_TEST_PRIVATE_CHILD 'prepared-anchor'
                  $evidence=[Text.Encoding]::UTF8.GetBytes('approved fixture evidence')
            """
            bootstrap_end = " } finally { $backup.Dispose(); $held.Dispose(); $fixture.Dispose() }"
            prepare_script = """
                  $hash=[Security.Cryptography.SHA256]::Create()
                  try { $digest=[BitConverter]::ToString($hash.ComputeHash($evidence)).Replace('-','').ToLowerInvariant() }
                  finally { $hash.Dispose() }
                  $header=New-Object 'RigsmithJunctionInspection+CheckpointHeader'
                  $header.SchemaVersion=1; $header.RunId='11111111111111111111111111111111'
                  $header.Sequence=0; $header.Phase='prepared'; $header.ItemIndex=0; $header.ItemCount=1
                  $header.FixtureVolume=[uint32]$env:RS_FIXTURE_VOLUME; $header.FixtureId=[uint64]$env:RS_FIXTURE_ID
                  $header.BackupVolume=$held.Volume; $header.BackupId=$held.FileId
                  $header.PreviousDigest=''; $header.PayloadDigest=$digest
                  $null=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($backup,$path,$null,$header,$null)
            """
            bootstrap_write = anchor_run(bootstrap + prepare_script + bootstrap_end)
            self.assertEqual(bootstrap_write.returncode, 0, bootstrap_write.stderr)
            bootstrap_read = anchor_run(bootstrap + """
                  $null=[RigsmithJunctionInspection]::GuardedReadPreparedAnchor($fixture,$backup,$path,
                    [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,[uint32]$held.Volume,[uint64]$held.FileId,
                    '11111111111111111111111111111111',1,$evidence)
                  try {
                    $wrong=[Text.Encoding]::UTF8.GetBytes('different evidence')
                    [RigsmithJunctionInspection]::GuardedReadPreparedAnchor($fixture,$backup,$path,
                      [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,[uint32]$held.Volume,[uint64]$held.FileId,
                      '11111111111111111111111111111111',1,$wrong)
                    throw 'Changed evidence accepted'
                  } catch {
                    if ($_.Exception.Message -notmatch 'payload digest changed') { throw }
                  }
                  try {
                    [RigsmithJunctionInspection]::GuardedReadPreparedAnchor($fixture,$backup,$path,
                      [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,[uint32]$held.Volume,[uint64]$held.FileId,
                      '22222222222222222222222222222222',1,$evidence)
                    throw 'Changed run accepted'
                  } catch {
                    if ($_.Exception.Message -notmatch 'anchor binding changed') { throw }
                  }
                  try {
                    [RigsmithJunctionInspection]::GuardedReadPreparedAnchor($fixture,$backup,$path,
                      [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,[uint32]$held.Volume,[uint64]0,
                      '11111111111111111111111111111111',1,$evidence)
                    throw 'Changed backup identity accepted'
                  } catch {
                    if ($_.Exception.Message -notmatch 'Guarded directory identity changed') { throw }
                  }
                  try {
                    [RigsmithJunctionInspection]::GuardedReadPreparedAnchor($fixture,$backup,$path,
                      [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,[uint32]$held.Volume,[uint64]$held.FileId,
                      '11111111111111111111111111111111',1,[byte[]]@())
                    throw 'Empty evidence accepted'
                  } catch {
                    if ($_.Exception.Message -notmatch 'Approved evidence is required') { throw }
                  }
            """ + bootstrap_end)
            self.assertEqual(bootstrap_read.returncode, 0, bootstrap_read.stderr)
            detach_script = """
                  $first=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($backup,$path)
                  $prior=[RigsmithJunctionInspection]::ParseCheckpointHeader($first.Content)
                  $next=[RigsmithJunctionInspection]::ParseCheckpointHeader($first.Content)
                  $next.Sequence=1
                  $next.Phase='detached'
                  $next.PayloadDigest='0'*64
                  $next.PreviousDigest=$first.Digest
                  $null=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader(
                    $backup,($path+'.000001'),$prior,$next,$first.Digest)
            """
            # Fail the last destination after the first pair is durable. Keep all artifacts for replay.
            pair_bootstrap = bootstrap + prepare_script.replace("$header.ItemCount=1", "$header.ItemCount=2") + detach_script
            pair_manifest = """
                  $items = New-Object 'System.Collections.Generic.List[RigsmithJunctionInspection+ApprovedOriginal]'
                  foreach ($name in 'first-original','last-original') {
                    $item=New-Object 'RigsmithJunctionInspection+ApprovedOriginal'
                    $item.Source=Join-Path $env:RS_TEST_FIXTURE $name
                    $info=[RigsmithJunctionInspection]::InspectFile($fixture,$item.Source)
                    $item.Volume=$info.Volume
                    $item.FileId=$info.FileId
                    $item.Size=$info.Size
                    $item.Attributes=[uint32][IO.File]::GetAttributes($item.Source)
                    $item.ParentVolume=[uint32]$env:RS_FIXTURE_VOLUME
                    $item.ParentId=[uint64]$env:RS_FIXTURE_ID
                    $items.Add($item)
                  }
                  $collision=Join-Path $env:RS_TEST_PRIVATE_CHILD 'file-000002.bin'
                  $firstCopy=Join-Path $env:RS_TEST_PRIVATE_CHILD 'file-000001.bin'
                  $target=Join-Path $env:RS_TEST_PRIVATE_CHILD 'missing-destination'
            """
            last_copy_script = pair_bootstrap + pair_manifest + """
                  $inject=[Action]{
                    if ([IO.File]::Exists($firstCopy) -and ![IO.File]::Exists($collision)) {
                      $out=[IO.File]::Open($collision,[IO.FileMode]::CreateNew)
                      try { $out.WriteByte(97); $out.Flush($true) } finally { $out.Dispose() }
                    }
                  }
                  $scope=[RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                  try {
                    try {
                      $null=[RigsmithJunctionInspection]::GuardedPreserveAll($fixture,@($fixture,$fixture),$backup,
                        $target,$backup,$env:RS_TEST_PRIVATE_CHILD,[uint32]$env:RS_FIXTURE_VOLUME,
                        [uint64]$env:RS_FIXTURE_ID,$held.Volume,$held.FileId,'11111111111111111111111111111111',
                        $evidence,$items.ToArray(),$inject)
                      throw 'Last backup collision accepted'
                    } catch {
                      if ($_.Exception.Message -notmatch 'already exists') { throw }
                    }
                  } finally { $scope.Dispose() }
                  $tail=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($backup,($path+'.000002'))
                  $header=[RigsmithJunctionInspection]::ParseCheckpointHeader($tail.Content)
                  if ($header.Phase -ne 'backup-verified' -or $header.ItemIndex -ne 1) {
                    throw 'Missing verified first pair'
                  }
                  try {
                    $null=[RigsmithJunctionInspection]::GuardedCommitOriginal($fixture,$fixture,$backup,$target,
                      $backup,$env:RS_TEST_PRIVATE_CHILD,[uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,
                      $held.Volume,$held.FileId,'11111111111111111111111111111111',$evidence,$items.ToArray(),
                      1,$items[0].Source,$false)
                    throw 'Removal accepted after interrupted last backup'
                  } catch {
                    if ($_.Exception.Message -notmatch 'Unexpected recovery artifact') { throw }
                  }
            """ + bootstrap_end
            drift_script = pair_bootstrap + pair_manifest + """
                  $scope=[RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                  try {
                    $tail=[RigsmithJunctionInspection]::GuardedPreserveAll($fixture,@($fixture,$fixture),$backup,
                      $target,$backup,$env:RS_TEST_PRIVATE_CHILD,[uint32]$env:RS_FIXTURE_VOLUME,
                      [uint64]$env:RS_FIXTURE_ID,$held.Volume,$held.FileId,'11111111111111111111111111111111',
                      $evidence,$items.ToArray(),[Action]{})
                    $header=[RigsmithJunctionInspection]::ParseCheckpointHeader($tail.Content)
                    if ($header.ItemIndex -ne 2 -or $header.Phase -ne 'backup-verified') { throw 'Incomplete pair' }
                  } finally { $scope.Dispose() }
            """ + bootstrap_end
            drift_resume = bootstrap + pair_manifest + """
                  $history=[RigsmithJunctionInspection]::GuardedReplayHistory($backup,$env:RS_TEST_PRIVATE_CHILD,
                    [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,$held.Volume,$held.FileId,
                    '11111111111111111111111111111111',$evidence,$items.ToArray())
                  $scope=[RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                  try {
                    try {
                      [RigsmithJunctionInspection]::GuardedVerifyPreservation($fixture,$fixture,$backup,
                        $items[1].Source,$collision,(Join-Path $env:RS_TEST_PRIVATE_CHILD 'file-000002.security'),
                        $items[1].Volume,$items[1].FileId,$items[1].Size,$items[1].Attributes,$history.Verified[1])
                      throw 'Changed last original accepted'
                    } catch {
                      if ($_.Exception.Message -notmatch 'Original bytes changed since backup') { throw }
                    }
                  } finally { $scope.Dispose() }
            """ + bootstrap_end
            parse_pair = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "$parseErrors=$null; $tokens=$null; $null=[Management.Automation.Language.Parser]::ParseInput("
                 "$env:RS_PAIR_SCRIPT,[ref]$tokens,[ref]$parseErrors); if ($parseErrors.Count) { throw $parseErrors[0] }"],
                env=dict(anchor_env, RS_PAIR_SCRIPT=anchor_prefix + last_copy_script + drift_script + drift_resume + anchor_suffix),
                capture_output=True, text=True)
            self.assertEqual(parse_pair.returncode, 0, parse_pair.stderr)
            if os.environ.get("RS_JUNCTION_FULL_SECURITY_USER_TEST") == "1":
                pair_log = external_path / "last-copy-journal"
                pair_log.mkdir()
                pair_acl = subprocess.run(setup_private.args, capture_output=True, text=True,
                                          env=dict(private_env, RS_TEST_PRIVATE=str(pair_log)))
                self.assertEqual(pair_acl.returncode, 0, pair_acl.stderr)
                originals = [fixture_child / name for name in ("first-original", "last-original")]
                for original in originals:
                    original.write_bytes(original.name.encode())
                anchor_env["RS_TEST_PRIVATE_CHILD"] = str(pair_log)
                try:
                    interrupted = anchor_run(last_copy_script)
                finally:
                    anchor_env["RS_TEST_PRIVATE_CHILD"] = str(journal)
                self.assertEqual(interrupted.returncode, 0, interrupted.stderr)
                self.assertEqual([f.read_bytes() for f in originals], [f.name.encode() for f in originals])
                self.assertEqual((pair_log / "file-000001.bin").read_bytes(), originals[0].read_bytes())
                self.assertEqual((pair_log / "file-000002.bin").read_bytes(), b"a")
                self.assertTrue((pair_log / "file-000002.security").is_file())
                self.assertFalse((pair_log / "prepared-anchor.000003").exists())
                print("RS_TWO_ORIGINALS_RETAINED=1", flush=True)
                drift_log = external_path / "verified-pair-restart"
                drift_log.mkdir()
                drift_acl = subprocess.run(setup_private.args, capture_output=True, text=True,
                                           env=dict(private_env, RS_TEST_PRIVATE=str(drift_log)))
                self.assertEqual(drift_acl.returncode, 0, drift_acl.stderr)
                anchor_env["RS_TEST_PRIVATE_CHILD"] = str(drift_log)
                try:
                    complete_pair = anchor_run(drift_script)
                    self.assertEqual(complete_pair.returncode, 0, complete_pair.stderr)
                    second_id = originals[1].stat().st_ino
                    originals[1].write_bytes(b"LAST-original")
                    self.assertEqual(originals[1].stat().st_ino, second_id)
                    self.assertEqual(originals[1].stat().st_size, (drift_log / "file-000002.bin").stat().st_size)
                    rejected_drift = anchor_run(drift_resume)
                    self.assertEqual(rejected_drift.returncode, 0, rejected_drift.stderr)
                    self.assertEqual(originals[0].read_bytes(), b"first-original")
                    self.assertEqual(originals[1].read_bytes(), b"LAST-original")
                    self.assertEqual((drift_log / "file-000002.bin").read_bytes(), b"last-original")
                    self.assertFalse((drift_log / "prepared-anchor.000004").exists())
                    print("RS_RESTART_SOURCE_DRIFT_REJECTED=1", flush=True)
                finally:
                    anchor_env["RS_TEST_PRIVATE_CHILD"] = str(journal)
            publish = anchor_run(bootstrap + detach_script + bootstrap_end)
            self.assertEqual(publish.returncode, 0, publish.stderr)
            replay = anchor_run(bootstrap + """
                  $last=[RigsmithJunctionInspection]::GuardedReplayPrefix($backup,$path,
                    [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,$held.Volume,$held.FileId,
                    '11111111111111111111111111111111',1,$evidence,1)
                  if ([RigsmithJunctionInspection]::ParseCheckpointHeader($last.Content).Phase -ne 'detached') {
                    throw 'Detached checkpoint missing'
                  }
            """ + bootstrap_end)
            self.assertEqual(replay.returncode, 0, replay.stderr)
            history_script = bootstrap + """
                  $item=New-Object 'RigsmithJunctionInspection+ApprovedOriginal'
                  $item.ParentVolume=[uint32]$env:RS_FIXTURE_VOLUME; $item.ParentId=[uint64]$env:RS_FIXTURE_ID
                  $item.Source=Join-Path $env:RS_TEST_FIXTURE 'absent-original'
                  $item.Volume=1; $item.FileId=7; $item.Size=8; $item.Attributes=32
                  $history=[RigsmithJunctionInspection]::GuardedReplayHistory($backup,$env:RS_TEST_PRIVATE_CHILD,
                    [uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,$held.Volume,$held.FileId,
                    '11111111111111111111111111111111',$evidence,@($item))
                  if ($history.Verified.Length -ne 1) { throw 'Retained pair missing' }
            """ + bootstrap_end
            preflight = anchor_run(bootstrap + """
                  $item=New-Object 'RigsmithJunctionInspection+ApprovedOriginal'
                  $item.ParentVolume=[uint32]$env:RS_FIXTURE_VOLUME; $item.ParentId=[uint64]$env:RS_FIXTURE_ID
                  $item.Source=Join-Path $env:RS_TEST_FIXTURE 'invalid-original'
                  $item.Size=-1
                  $target=Join-Path $env:RS_TEST_PRIVATE_CHILD 'absent-target'
                  [RigsmithJunctionInspection]::GuardedPreserveAll($fixture,@($fixture),$backup,$target,
                    $backup,$env:RS_TEST_PRIVATE_CHILD,[uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,
                    $held.Volume,$held.FileId,'11111111111111111111111111111111',$evidence,@($item),[Action]{throw 'Copy started'})
            """ + bootstrap_end)
            self.assertNotEqual(preflight.returncode, 0)
            self.assertIn("Invalid file evidence", " ".join(preflight.stderr.split()))
            self.assertEqual(sorted(entry.name for entry in journal.iterdir()),
                             ["prepared-anchor", "prepared-anchor.000001"])
            pair_paths = """
                  $bin=Join-Path $env:RS_TEST_PRIVATE_CHILD 'file-000001.bin'
                  $sec=Join-Path $env:RS_TEST_PRIVATE_CHILD 'file-000001.security'
            """
            resume_copy = bootstrap + """
                  $item=New-Object 'RigsmithJunctionInspection+ApprovedOriginal'
                  $item.ParentVolume=[uint32]$env:RS_FIXTURE_VOLUME; $item.ParentId=[uint64]$env:RS_FIXTURE_ID
                  $item.Source=$env:RS_TEST_SOURCE
                  $item.Volume=[uint32]$env:RS_SOURCE_VOLUME; $item.FileId=[uint64]$env:RS_SOURCE_ID
                  $item.Size=[int64]$env:RS_SOURCE_SIZE; $item.Attributes=[uint32]$env:RS_SOURCE_ATTRIBUTES
                  $target=Join-Path $env:RS_TEST_PRIVATE_CHILD 'absent-target'
                  [RigsmithJunctionInspection]::GuardedPreserveAll($fixture,@($fixture),$backup,$target,
                    $backup,$env:RS_TEST_PRIVATE_CHILD,[uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,
                    $held.Volume,$held.FileId,'11111111111111111111111111111111',$evidence,@($item),
                    [Action]{throw 'Copy restarted with unpublished artifacts'})
            """ + bootstrap_end

            def reject_unpublished_pair():
                before = {entry.name: (entry.stat().st_ino, entry.stat().st_mtime_ns, entry.read_bytes())
                          for entry in journal.iterdir()}
                for operation in (history_script, resume_copy):
                    interrupted = anchor_run(operation)
                    self.assertNotEqual(interrupted.returncode, 0)
                    self.assertIn("Unexpected recovery artifact", " ".join(interrupted.stderr.split()))
                    self.assertEqual(source.stat().st_ino, source_stat.st_ino)
                self.assertEqual(before, {entry.name: (entry.stat().st_ino, entry.stat().st_mtime_ns, entry.read_bytes())
                                          for entry in journal.iterdir()})
                self.assertEqual(source.read_bytes(), b"preserve this source")

            record_only = anchor_run(bootstrap + pair_paths + """
                  $null=[RigsmithJunctionInspection]::GuardedWriteSecurityRecord($backup,$sec,'D:P(A;;FA;;;SY)')
            """ + bootstrap_end)
            self.assertEqual(record_only.returncode, 0, record_only.stderr)
            anchor_env["RS_CREATED_SECURITY_ID"] = str((journal / "file-000001.security").stat().st_ino)
            reject_unpublished_pair()
            unfinished_copy = journal / "file-000001.bin"
            with unfinished_copy.open("xb") as copy:
                anchor_env["RS_CREATED_COPY_ID"] = str(os.fstat(copy.fileno()).st_ino)
                copy.write(b"pres")
                copy.flush()
                os.fsync(copy.fileno())
            reject_unpublished_pair()
            with unfinished_copy.open("ab") as copy:
                copy.write(b"erve")
                copy.flush()
                os.fsync(copy.fileno())
            reject_unpublished_pair()
            # Publish test evidence using identities retained independently by the fixture creator.
            # Recovery above must reject both artifacts even when their contents look complete.
            commit_copy = anchor_run(bootstrap + pair_paths + """
                  $pair=New-Object 'RigsmithJunctionInspection+FullBackupEvidence'
                  $pair.Backup=[RigsmithJunctionInspection]::GuardedInspectPrivateFile($backup,$bin)
                  $pair.Security=[RigsmithJunctionInspection]::GuardedInspectPrivateFile($backup,$sec)
                  if ($pair.Backup.FileId -ne [uint64]$env:RS_CREATED_COPY_ID -or
                      $pair.Security.FileId -ne [uint64]$env:RS_CREATED_SECURITY_ID) { throw 'Test pair changed' }
                  $priorRecord=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($backup,($path+'.000001'))
                  $prior=[RigsmithJunctionInspection]::ParseCheckpointHeader($priorRecord.Content)
                  $next=[RigsmithJunctionInspection]::ParseCheckpointHeader($priorRecord.Content)
                  $next.Sequence=2; $next.ItemIndex=1; $next.Phase='backup-verified'
                  $next.PreviousDigest=$priorRecord.Digest
                  $payload=[RigsmithJunctionInspection]::PreservationPayload(1,1,7,8,32,$pair,(Join-Path $env:RS_TEST_FIXTURE 'absent-original'))
                  $hash=[Security.Cryptography.SHA256]::Create()
                  try { $next.PayloadDigest=[BitConverter]::ToString($hash.ComputeHash($payload)).Replace('-','').ToLowerInvariant() }
                  finally { $hash.Dispose() }
                  $null=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($backup,($path+'.000002'),$prior,$next,$priorRecord.Digest)
            """ + bootstrap_end)
            self.assertEqual(commit_copy.returncode, 0, commit_copy.stderr)
            recovered = anchor_run(history_script)
            self.assertEqual(recovered.returncode, 0, recovered.stderr)
            reconcile = history_script.removesuffix(bootstrap_end) + """
                  $source=Join-Path $env:RS_TEST_FIXTURE 'absent-original'
                  $target=Join-Path $env:RS_TEST_PRIVATE_CHILD 'absent-target'
                  $null=[RigsmithJunctionInspection]::GuardedCommitOriginal($fixture,$fixture,$backup,$target,
                    $backup,$env:RS_TEST_PRIVATE_CHILD,[uint32]$env:RS_FIXTURE_VOLUME,[uint64]$env:RS_FIXTURE_ID,
                    $held.Volume,$held.FileId,'11111111111111111111111111111111',$evidence,@($item),1,$source,$true)
            """ + bootstrap_end
            no_intent = anchor_run(reconcile)
            self.assertNotEqual(no_intent.returncode, 0)
            self.assertIn("no recorded intent", " ".join(no_intent.stderr.split()))
            intent = anchor_run(bootstrap + """
                  $tail=[RigsmithJunctionInspection]::GuardedReadSelfAnchored($backup,($path+'.000002'))
                  $prior=[RigsmithJunctionInspection]::ParseCheckpointHeader($tail.Content)
                  $next=[RigsmithJunctionInspection]::ParseCheckpointHeader($tail.Content)
                  $next.Sequence=3; $next.Phase='removal-intent'
                  $next.PreviousDigest=$tail.Digest; $next.PayloadDigest='0'*64
                  $null=[RigsmithJunctionInspection]::GuardedWriteAnchoredHeader($backup,($path+'.000003'),$prior,$next,$tail.Digest)
            """ + bootstrap_end)
            self.assertEqual(intent.returncode, 0, intent.stderr)
            substituted = anchor_run(reconcile.replace("$source=Join-Path $env:RS_TEST_FIXTURE 'absent-original'",
                                                        "$source=Join-Path $env:RS_TEST_FIXTURE 'other-original'"))
            self.assertNotEqual(substituted.returncode, 0)
            self.assertIn("Original path differs", " ".join(substituted.stderr.split()))
            self.assertFalse((journal / "prepared-anchor.000004").exists())
            wrong_parent = anchor_run(reconcile.replace("$item.ParentId=[uint64]$env:RS_FIXTURE_ID",
                                                        "$item.ParentId=[uint64]$env:RS_FIXTURE_ID + 1"))
            self.assertNotEqual(wrong_parent.returncode, 0)
            self.assertIn("Guarded directory identity changed", " ".join(wrong_parent.stderr.split()))
            self.assertFalse((journal / "prepared-anchor.000004").exists())
            # A removal intent alone cannot reconcile a missing original. Change
            # one byte without replacing the file or changing its length.
            def retained_snapshot(directory):
                return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                        for p in directory.iterdir()}

            def verify_retained_identity(retained, check_rejection):
                # Park the test-owned artifact outside the journal. A new file
                # at the same path must fail even when its bytes match exactly.
                saved = retained_snapshot(retained.parent)
                parked = retained.parent.parent / (retained.parent.name + "-" + retained.name + ".original")
                retained.rename(parked)
                self.assertEqual(parked.stat().st_ino, saved[retained.name][0])
                check_rejection("Missing retained backup or security record.")
                with retained.open("xb") as substitute:
                    substitute.write(parked.read_bytes())
                self.assertNotEqual(retained.stat().st_ino, parked.stat().st_ino)
                check_rejection("Checkpoint payload digest changed.")
                retained.rename(parked.with_suffix(".substitute"))
                parked.rename(retained)
                self.assertEqual(retained_snapshot(retained.parent), saved)

            def reject_reconciliation(reason):
                before = retained_snapshot(journal)
                refused = anchor_run(reconcile)
                self.assertNotEqual(refused.returncode, 0, refused.stdout)
                self.assertIn(reason, " ".join(refused.stderr.split()))
                self.assertEqual(retained_snapshot(journal), before)
                self.assertEqual(source.read_bytes(), b"preserve this source")

            for retained in (unfinished_copy, journal / "file-000001.security"):
                with self.subTest(retained=retained.name):
                    verify_retained_identity(retained, reject_reconciliation)
                    original = retained.read_bytes()
                    identity = retained.stat()
                    altered = bytes([original[0] ^ 1]) + original[1:]
                    retained.write_bytes(altered)
                    os.utime(retained, ns=(identity.st_atime_ns, identity.st_mtime_ns))
                    self.assertEqual(retained.stat().st_ino, identity.st_ino)
                    reject_reconciliation("Checkpoint payload digest changed")
                    retained.write_bytes(original)
                    os.utime(retained, ns=(identity.st_atime_ns, identity.st_mtime_ns))
            reconciled = anchor_run(reconcile)
            self.assertEqual(reconciled.returncode, 0, reconciled.stderr)
            self.assertTrue((journal / "prepared-anchor.000004").is_file())
            folder_check = history_script.removesuffix(bootstrap_end) + """
                  $root=New-Object 'RigsmithJunctionInspection+ApprovedDirectory'
                  $root.Path=$env:RS_TEST_FIXTURE
                  $root.Volume=[uint32]$env:RS_FIXTURE_VOLUME
                  $root.FileId=[uint64]$env:RS_FIXTURE_ID
                  $child=New-Object 'RigsmithJunctionInspection+ApprovedDirectory'
                  $child.Path=Join-Path $root.Path 'missing-child'
                  $child.Volume=$root.Volume; $child.FileId=17
                  $child.ParentVolume=$root.Volume; $child.ParentId=$root.FileId
                  $target=Join-Path $env:RS_TEST_PRIVATE_CHILD 'absent-target'
                  [RigsmithJunctionInspection]::GuardedCommitDirectory($fixture,$backup,$target,
                    $backup,$env:RS_TEST_PRIVATE_CHILD,$root.Volume,$root.FileId,$held.Volume,$held.FileId,
                    '11111111111111111111111111111111',$evidence,@($item),@($child,$root),0,$true)
            """ + bootstrap_end
            missing_folder = anchor_run(folder_check)
            self.assertNotEqual(missing_folder.returncode, 0)
            self.assertIn("Absent directory has no recorded intent", " ".join(missing_folder.stderr.split()))
            self.assertFalse((journal / "directory.000001").exists())
            (journal / "prepared-anchor.000006").write_bytes(b"torn")
            gap = anchor_run(history_script)
            self.assertNotEqual(gap.returncode, 0)
            self.assertIn("Unexpected recovery artifact", " ".join(gap.stderr.split()))
            empty_root = external_path / "disposable-empty-root"
            empty_root.mkdir()
            empty_log = external_path / "empty-log"
            empty_log.mkdir()
            log_acl = subprocess.run(setup_private.args, capture_output=True, text=True,
                                     env=dict(private_env, RS_TEST_PRIVATE=str(empty_log)))
            self.assertEqual(log_acl.returncode, 0, log_acl.stderr)
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(empty_log)
            anchor_env["RS_EMPTY_ROOT"] = str(empty_root)
            anchor_env["RS_EMPTY_ID"] = str(empty_root.stat().st_ino)
            root_script = bootstrap[bootstrap.index("                $held="):] + """
                  $root=New-Object 'RigsmithJunctionInspection+ApprovedDirectory'
                  $root.Path=$env:RS_EMPTY_ROOT
                  $root.Volume=[uint32]$data.volumes[-1]
                  $root.FileId=[uint64]$env:RS_EMPTY_ID
                  $root.ParentVolume=$root.Volume
                  $root.ParentId=[uint64]$data.ids[-1]
                  $target=Join-Path $env:RS_TEST_PRIVATE_CHILD 'absent-target'
            """
            root_end = " } finally { $backup.Dispose(); $held.Dispose() }"
            empty_prepare = prepare_script.replace("$header.ItemCount=1", "$header.ItemCount=0").replace(
                "[uint64]$env:RS_FIXTURE_ID", "$root.FileId").replace("[uint32]$env:RS_FIXTURE_VOLUME", "$root.Volume")
            disposable_link = empty_root / "disposable-junction"
            disposable_target = external_path / "disposable-target"
            disposable_target.mkdir()
            made = subprocess.run(created.args, capture_output=True, text=True,
                                  env=dict(env, RS_TEST_LINK=str(disposable_link), RS_TEST_TARGET=str(disposable_target)))
            self.assertEqual(made.returncode, 0, made.stderr)
            disposable_target.rmdir()
            anchor_env["RS_DISPOSABLE_LINK"] = str(disposable_link)
            anchor_env["RS_DISPOSABLE_TARGET"] = str(disposable_target)
            reviewed_id = disposable_link.lstat().st_ino
            anchor_env["RS_DETACHED_ID"] = str(reviewed_id)
            interrupt = anchor_run(root_script + """
                  $observed=[RigsmithJunctionInspection]::Inspect($env:RS_DISPOSABLE_LINK)
                  if ($observed.FileId -ne [uint64]$env:RS_DETACHED_ID) { throw 'Reviewed identity changed' }
                  $evidence=[Text.Encoding]::UTF8.GetBytes($env:RS_DETACHED_ID)
            """ + empty_prepare + """
                  $live=[RigsmithJunctionInspection]::GuardDirectoryChain(
                    [string[]](@($data.paths)+@($root.Path)),[uint32[]](@($data.volumes)+@($root.Volume)),
                    [uint64[]](@($data.ids)+@($root.FileId)))
                  try {
                    [RigsmithJunctionInspection]::GuardedDetach($live,$guard,$env:RS_DISPOSABLE_LINK,
                      $env:RS_DISPOSABLE_TARGET,$observed.Volume,$observed.FileId,$observed.SubstituteName,$observed.Entries)
                  } finally { $live.Dispose() }
            """ + root_end)
            self.assertEqual(interrupt.returncode, 0, interrupt.stderr)
            self.assertEqual([f.name for f in empty_log.iterdir()], ["prepared-anchor"])
            self.assertEqual(disposable_link.stat().st_ino, reviewed_id)
            root_script += """
                  $evidence=[Text.Encoding]::UTF8.GetBytes($env:RS_DETACHED_ID)
            """
            resume_script = root_script + r"""
                  $live=[RigsmithJunctionInspection]::GuardDirectoryChain(
                    [string[]](@($data.paths)+@($root.Path)),[uint32[]](@($data.volumes)+@($root.Volume)),
                    [uint64[]](@($data.ids)+@($root.FileId)))
                  try {
                    $null=[RigsmithJunctionInspection]::GuardedCommitDetachment($live,$live,$guard,
                      $env:RS_DISPOSABLE_LINK,$env:RS_DISPOSABLE_TARGET,$root.Volume,[uint64]$env:RS_DETACHED_ID,
                      ('\??\'+$env:RS_DISPOSABLE_TARGET),@(),$backup,$env:RS_TEST_PRIVATE_CHILD,
                      $root.Volume,$root.FileId,$held.Volume,$held.FileId,'11111111111111111111111111111111',
                      $evidence,@(),$true)
                  } finally { $live.Dispose() }
            """ + root_end
            resumed = anchor_run(resume_script)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            duplicate = anchor_run(resume_script)
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertIn("matching prepared record", " ".join(duplicate.stderr.split()))
            self.assertFalse(disposable_target.exists())
            disposable_link.rmdir()
            root_boundary = root_script + """
                  $null=[RigsmithJunctionInspection]::GuardedCommitDirectory($guard,$backup,$target,
                    $backup,$env:RS_TEST_PRIVATE_CHILD,$root.Volume,$root.FileId,$held.Volume,$held.FileId,
                    '11111111111111111111111111111111',$evidence,@(),@($root),0,$false)
            """ + root_end
            root_intent = anchor_run(root_boundary)
            self.assertEqual(root_intent.returncode, 0, root_intent.stderr)
            self.assertTrue(empty_root.is_dir())
            self.assertTrue((empty_log / "directory.000001").is_file())
            self.assertFalse((empty_log / "directory.000002").exists())
            # End the process between the native empty-root mutation and publication of its result.
            remove_root = anchor_run(root_script + """
                  [RigsmithJunctionInspection]::GuardedRequireAbsent($backup,$target)
                  [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($guard,$root.Path,$root.Volume,$root.FileId)
            """ + root_end)
            self.assertEqual(remove_root.returncode, 0, remove_root.stderr)
            self.assertFalse(empty_root.exists())
            self.assertFalse((empty_log / "directory.000002").exists())
            finish_script = root_script + """
                  $terminal=[RigsmithJunctionInspection]::GuardedConfirmCompletion($guard,$backup,$target,
                    $backup,$env:RS_TEST_PRIVATE_CHILD,$root.Volume,$root.FileId,$held.Volume,$held.FileId,
                    '11111111111111111111111111111111',$evidence,@(),@($root))
                  if ([RigsmithJunctionInspection]::ParseCheckpointHeader($terminal.Content).Phase -ne 'completed') {
                    throw 'Completion missing'
                  }
            """ + root_end
            early_completion = anchor_run(finish_script)
            self.assertNotEqual(early_completion.returncode, 0)
            self.assertIn("Root absence lacks complete directory history", " ".join(early_completion.stderr.split()))
            self.assertFalse((empty_log / "prepared-anchor.000002").exists())
            confirm_absent = anchor_run(root_boundary.replace("@($root),0,$false)", "@($root),0,$true)"))
            self.assertEqual(confirm_absent.returncode, 0, confirm_absent.stderr)
            self.assertTrue((empty_log / "directory.000002").is_file())
            self.assertFalse(empty_root.exists())
            finish = anchor_run(finish_script)
            self.assertEqual(finish.returncode, 0, finish.stderr)
            before_repeat = {f.name: (f.stat().st_ino, f.stat().st_mtime_ns, f.read_bytes()) for f in empty_log.iterdir()}
            repeat = anchor_run(finish_script)
            self.assertEqual(repeat.returncode, 0, repeat.stderr)
            self.assertEqual(before_repeat, {f.name: (f.stat().st_ino, f.stat().st_mtime_ns, f.read_bytes())
                                             for f in empty_log.iterdir()})
            empty_root.mkdir()
            recreated = anchor_run(finish_script)
            self.assertNotEqual(recreated.returncode, 0)
            self.assertIn("Directory reappeared", " ".join(recreated.stderr.split()))
            self.assertTrue(empty_root.is_dir())
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(private_child)
            planned_backup = external_path / "planned-backup"
            preview_script = external_path / "preview.ps1"
            preview_env = dict(env, RS_TEST_SCRIPT=str(preview_script))
            def inventory_tree(folder, inventory_root=directory):
                records = []
                with os.scandir(folder) as entries:
                    children = [Path(entry.path) for entry in entries]
                for child in children:
                    info = child.lstat()
                    attributes = info.st_file_attributes
                    records.append({
                        "relative_path": child.relative_to(inventory_root).as_posix(),
                        "volume": str(info.st_dev & 0xffffffff), "file_id": str(info.st_ino),
                        "attributes": str(attributes),
                        "size": str(0 if attributes & 0x10 else info.st_size),
                    })
                    if attributes & 0x10 and not attributes & 0x400:
                        records.extend(inventory_tree(child, inventory_root))
                return records
            preview_data = {
                "junction_path": str(link),
                "approved": {"volume": str(result["Volume"]), "file_id": str(result["FileId"]),
                             "target": result["SubstituteName"], "entries": []},
                "preview": {
                    "fixture_path": str(directory), "target_path": str(target),
                    "backup_path": str(planned_backup), "fixture_chain": chain_evidence,
                    "fixture_entries": inventory_tree(directory),
                    "junction_parent_chain": chain_evidence, "target_parent_chain": chain_evidence,
                    "backup_parent_chain": backup_chain,
                },
            }
            injected_path = external_path / "injected"
            preview_data["preview"]["untrusted_note"] = (
                "');[IO.File]::WriteAllText('" + str(injected_path) + "','bad');#"
            )
            rendered_path = external_path / "rendered-preview.ps1"
            renderer = self.stage_recovery_package(external_path)
            def evidence_variables(data):
                encoded = json.dumps(data, indent=1).encode("utf-8")
                return {"RS_TEST_EVIDENCE": base64.b64encode(encoded).decode(),
                        "RS_EVIDENCE_HASH": hashlib.sha256(encoded).hexdigest()}
            renderer_env = dict(env, RS_TEST_RENDERER=str(renderer),
                                RS_TEST_OUTPUT=str(rendered_path),
                                RS_TEMPLATE_HASH=hashlib.sha256(TEMPLATE.read_bytes()).hexdigest(),
                                **evidence_variables(preview_data))
            render_command = [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                """$ErrorActionPreference='Stop'
                $data=[Convert]::FromBase64String($env:RS_TEST_EVIDENCE)
                & $env:RS_TEST_RENDERER -EvidenceBytes $data -ExpectedEvidenceSha256 $env:RS_EVIDENCE_HASH -OutputPath $env:RS_TEST_OUTPUT -ExpectedTemplateSha256 $env:RS_TEMPLATE_HASH | ConvertTo-Json -Depth 4"""
            ]
            rendered = subprocess.run(render_command, capture_output=True, text=True, env=renderer_env)
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            render_info = json.loads(rendered.stdout)
            self.assertEqual(render_info["Sha256"], hashlib.sha256(rendered_path.read_bytes()).hexdigest())
            self.assertEqual(render_info["FileId"], rendered_path.stat().st_ino)
            payload_match = re.search(rb"\$payload = '([A-Za-z0-9+/=]+)'", rendered_path.read_bytes())
            self.assertIsNotNone(payload_match)
            self.assertEqual(render_info["EvidenceSha256"],
                             hashlib.sha256(base64.b64decode(payload_match.group(1))).hexdigest())
            self.assertEqual(base64.b64decode(payload_match.group(1)),
                             base64.b64decode(renderer_env["RS_TEST_EVIDENCE"]))
            self.assertNotIn(b"WriteAllText", rendered_path.read_bytes())
            self.assertFalse(injected_path.exists())
            rendered_env = dict(env, RS_TEST_SCRIPT=str(rendered_path))
            rendered_preview = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "& $env:RS_TEST_SCRIPT -WhatIf | ConvertTo-Json -Depth 8"],
                capture_output=True, text=True, env=rendered_env,
            )
            self.assertEqual(rendered_preview.returncode, 0, rendered_preview.stderr)
            preview_result = json.loads(rendered_preview.stdout)
            self.assertEqual(preview_result["Junction"], str(link))
            self.assertEqual(preview_result["EvidenceSha256"], render_info["EvidenceSha256"])
            self.assertEqual(preview_result["ScriptSha256"], render_info["Sha256"])
            self.assertEqual(preview_result["ScriptFileId"], render_info["FileId"])
            self.assertEqual(preview_result["ScriptVolume"], render_info["Volume"])
            rendered_default = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "& $env:RS_TEST_SCRIPT | ConvertTo-Json -Depth 8"],
                capture_output=True, text=True, env=rendered_env,
            )
            self.assertEqual(rendered_default.returncode, 0, rendered_default.stderr)
            self.assertEqual(json.loads(rendered_default.stdout), preview_result)
            self.assertFalse(injected_path.exists())
            misplaced_script = private_child / "misplaced-preview.ps1"
            misplaced_script.write_bytes(rendered_path.read_bytes())
            try:
                misplaced = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "& $env:RS_TEST_SCRIPT -WhatIf"],
                    capture_output=True, text=True, env=dict(rendered_env, RS_TEST_SCRIPT=str(misplaced_script)),
                )
                self.assertNotEqual(misplaced.returncode, 0)
                self.assertIn("outside the guarded parent", " ".join(misplaced.stderr.split()))
            finally:
                misplaced_script.unlink()
            acl_check_command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                $ErrorActionPreference='Stop'
                $access = [Security.AccessControl.AccessControlSections]::Access
                $fixturePath = $env:RS_TEST_ACL_PATH
                $fixtureAcl = [IO.Directory]::GetAccessControl($fixturePath, $access)
                $savedRules = $fixtureAcl.GetSecurityDescriptorBinaryForm()
                $changed = $fixtureAcl
                $everyone=New-Object Security.Principal.SecurityIdentifier('S-1-1-0')
                $rule=New-Object Security.AccessControl.FileSystemAccessRule(
                  $everyone,[Security.AccessControl.FileSystemRights][int]$env:RS_TEST_ACL_RIGHT,
                  [Security.AccessControl.AccessControlType]::Allow)
                $changed.AddAccessRule($rule)
                try {
                  [IO.Directory]::SetAccessControl($fixturePath, $changed)
                  $data=[Convert]::FromBase64String($env:RS_TEST_EVIDENCE)
                  & $env:RS_TEST_RENDERER -EvidenceBytes $data -ExpectedEvidenceSha256 $env:RS_EVIDENCE_HASH `
                    -OutputPath $env:RS_TEST_OUTPUT -ExpectedTemplateSha256 $env:RS_TEMPLATE_HASH
                } finally {
                  $fixtureAcl.SetSecurityDescriptorBinaryForm($savedRules, $access)
                  [IO.Directory]::SetAccessControl($fixturePath, $fixtureAcl)
                  $restored = [IO.Directory]::GetAccessControl($fixturePath, $access)
                  if ($restored.AccessToString -cne $fixtureAcl.AccessToString -or
                      $restored.AreAccessRulesProtected -ne $fixtureAcl.AreAccessRulesProtected) {
                    throw "Fixture access rules were not restored"
                  }
                }
                """]
            # DELETE_CHILD permits replacement; ADD_SUBDIRECTORY on the target
            # parent permits the absent target to reappear during recovery.
            for right in (64, 4):
                unsafe_acl_output = external_path / f"unsafe-ancestor-{right}.ps1"
                unsafe_acl_env = dict(renderer_env, RS_TEST_OUTPUT=str(unsafe_acl_output),
                                      RS_TEST_ACL_PATH=str(directory), RS_TEST_ACL_RIGHT=str(right))
                unsafe_acl = subprocess.run(acl_check_command, capture_output=True, text=True,
                                            env=unsafe_acl_env)
                self.assertNotEqual(unsafe_acl.returncode, 0)
                self.assertIn("Ancestor ACL grants untrusted", " ".join(unsafe_acl.stderr.split()))
                self.assertFalse(unsafe_acl_output.exists())
            # /L changes the test junction itself; its target remains absent.
            junction_acl = subprocess.run(
                ["icacls.exe", str(link), "/grant", "*S-1-1-0:(D)", "/L"],
                capture_output=True, text=True,
            )
            self.assertEqual(junction_acl.returncode, 0, junction_acl.stderr)
            try:
                junction_output = external_path / "unsafe-junction.ps1"
                unsafe_junction = subprocess.run(
                    render_command, capture_output=True, text=True,
                    env=dict(renderer_env, RS_TEST_OUTPUT=str(junction_output)),
                )
                self.assertNotEqual(unsafe_junction.returncode, 0)
                self.assertIn("Ancestor ACL grants untrusted", " ".join(unsafe_junction.stderr.split()))
                self.assertFalse(junction_output.exists())
                self.assertTrue(os.path.lexists(link))
                self.assertFalse(target.exists())
            finally:
                restored_acl = subprocess.run(
                    ["icacls.exe", str(link), "/remove:g", "*S-1-1-0", "/L"],
                    capture_output=True, text=True,
                )
                self.assertEqual(restored_acl.returncode, 0, restored_acl.stderr)
            bad_shapes = []
            numeric_id = json.loads(json.dumps(preview_data))
            numeric_id["approved"]["file_id"] = int(result["FileId"])
            bad_shapes.append(numeric_id)
            oversized_id = json.loads(json.dumps(preview_data))
            oversized_id["approved"]["file_id"] = "18446744073709551616"
            bad_shapes.append(oversized_id)
            scalar_chain = json.loads(json.dumps(preview_data))
            scalar_chain["preview"]["fixture_chain"]["paths"] = str(directory)
            bad_shapes.append(scalar_chain)
            duplicate_entry = json.loads(json.dumps(preview_data))
            duplicate_entry["preview"]["fixture_entries"].append(
                dict(duplicate_entry["preview"]["fixture_entries"][0]))
            bad_shapes.append(duplicate_entry)
            for index, bad_shape in enumerate(bad_shapes):
                bad_output = external_path / f"invalid-shape-{index}.ps1"
                bad_env = dict(renderer_env, RS_TEST_OUTPUT=str(bad_output), **evidence_variables(bad_shape))
                bad_render = subprocess.run(render_command, capture_output=True, text=True, env=bad_env)
                self.assertNotEqual(bad_render.returncode, 0)
                self.assertFalse(bad_output.exists())
            bad_preview_path = external_path / "invalid-shape-preview.ps1"
            bad_payload = evidence_variables(numeric_id)["RS_TEST_EVIDENCE"]
            bad_preview_path.write_text(
                template.replace("$payload = '" + MARKER + "'", "$payload = '" + bad_payload + "'"),
                encoding="utf-8",
            )
            bad_preview = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(bad_preview_path), "-WhatIf"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(bad_preview.returncode, 0)
            self.assert_powershell_error("Invalid evidence field", bad_preview.stderr)
            invalid_utf8_script = external_path / "invalid-utf8.ps1"
            invalid_utf8_script.write_text(
                template.replace("$payload = '" + MARKER + "'", "$payload = '/w=='"), encoding="utf-8")
            invalid_utf8 = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(invalid_utf8_script)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(invalid_utf8.returncode, 0)
            self.assert_powershell_error('Evidence is not valid base64 UTF-8 JSON', invalid_utf8.stderr)
            overlapping = subprocess.run(render_command, capture_output=True, text=True,
                                         env=dict(renderer_env, RS_TEST_OUTPUT=str(planned_backup)))
            self.assertNotEqual(overlapping.returncode, 0)
            self.assert_powershell_error('must have distinct paths', overlapping.stderr)
            self.assertFalse(planned_backup.exists())
            changed_evidence = json.loads(json.dumps(preview_data))
            changed_evidence["approved"]["file_id"] = str(int(result["FileId"]) + 1)
            changed_output = external_path / "changed-identity.ps1"
            changed_env = dict(renderer_env, RS_TEST_OUTPUT=str(changed_output), **evidence_variables(changed_evidence))
            changed_render = subprocess.run(render_command, capture_output=True, text=True, env=changed_env)
            self.assertNotEqual(changed_render.returncode, 0)
            self.assert_powershell_error("Junction identity or target changed", changed_render.stderr)
            self.assertFalse(changed_output.exists())
            added_file = directory / "renderer-inventory-drift"
            drift_output = external_path / "changed-inventory.ps1"
            added_file.write_bytes(b"do not remove")
            try:
                drift_render = subprocess.run(render_command, capture_output=True, text=True,
                                              env=dict(renderer_env, RS_TEST_OUTPUT=str(drift_output)))
                self.assertNotEqual(drift_render.returncode, 0)
                self.assert_powershell_error("Fixture inventory changed", drift_render.stderr)
                self.assertFalse(drift_output.exists())
                self.assertEqual(added_file.read_bytes(), b"do not remove")
            finally:
                added_file.unlink()
            target.mkdir()
            try:
                target_output = external_path / "target-returned.ps1"
                returned = subprocess.run(render_command, capture_output=True, text=True,
                                          env=dict(renderer_env, RS_TEST_OUTPUT=str(target_output)))
                self.assertNotEqual(returned.returncode, 0)
                self.assert_powershell_error("Destination is present", returned.stderr)
                self.assertFalse(target_output.exists())
            finally:
                target.rmdir()
            rendered_apply = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(rendered_path), "-Apply"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(rendered_apply.returncode, 0)
            self.assert_powershell_error("Recovery is not implemented", rendered_apply.stderr)
            conflict = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(rendered_path),
                 "-Apply", "-WhatIf"], capture_output=True, text=True,
            )
            self.assertNotEqual(conflict.returncode, 0)
            self.assert_powershell_error("Apply and WhatIf cannot be combined", conflict.stderr)
            preloaded = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 Add-Type -TypeDefinition 'public class RigsmithJunctionInspection {}'
                 & $env:RS_TEST_SCRIPT -WhatIf"""],
                capture_output=True, text=True, env=rendered_env,
            )
            self.assertNotEqual(preloaded.returncode, 0)
            self.assert_powershell_error("helper type is already loaded", preloaded.stderr)
            collision = subprocess.run(render_command, capture_output=True, text=True, env=renderer_env)
            self.assertNotEqual(collision.returncode, 0)
            self.assert_powershell_error("Destination is present", collision.stderr)
            wrong_hash_env = dict(renderer_env, RS_TEMPLATE_HASH="0" * 64,
                                  RS_TEST_OUTPUT=str(external_path / "wrong.ps1"))
            wrong_hash = subprocess.run(render_command, capture_output=True, text=True, env=wrong_hash_env)
            self.assertNotEqual(wrong_hash.returncode, 0)
            self.assert_powershell_error("Template digest does not match", wrong_hash.stderr)
            self.assertFalse((external_path / "wrong.ps1").exists())
            shared_output = renderer.parents[1] / ("must-not-create-" + os.urandom(12).hex() + ".ps1")
            self.assertFalse(shared_output.exists())
            shared = subprocess.run(
                render_command, capture_output=True, text=True,
                env=dict(renderer_env, RS_TEST_OUTPUT=str(shared_output)),
            )
            self.assertNotEqual(shared.returncode, 0)
            self.assert_powershell_error("outside the package source tree", shared.stderr)
            self.assertFalse(shared_output.exists())
            wrong_evidence_path = external_path / "wrong-evidence.ps1"
            wrong_evidence = subprocess.run(
                render_command, capture_output=True, text=True,
                env=dict(renderer_env, RS_EVIDENCE_HASH="0" * 64, RS_TEST_OUTPUT=str(wrong_evidence_path)),
            )
            self.assertNotEqual(wrong_evidence.returncode, 0)
            self.assert_powershell_error("Evidence digest does not match", wrong_evidence.stderr)
            self.assertFalse(wrong_evidence_path.exists())
            compact_bytes = json.dumps(preview_data, separators=(',', ':')).encode("utf-8")
            self.assertNotEqual(compact_bytes, base64.b64decode(renderer_env["RS_TEST_EVIDENCE"]))
            compact_path = external_path / "reformatted-evidence.ps1"
            compact_env = dict(renderer_env, RS_TEST_OUTPUT=str(compact_path),
                               RS_TEST_EVIDENCE=base64.b64encode(compact_bytes).decode())
            compact = subprocess.run(render_command, capture_output=True, text=True, env=compact_env)
            self.assertNotEqual(compact.returncode, 0)
            self.assert_powershell_error("Evidence digest does not match", compact.stderr)
            self.assertFalse(compact_path.exists())
            original_evidence = base64.b64decode(renderer_env["RS_TEST_EVIDENCE"])
            duplicate_bytes = b'{"unused":1,"unused":2,' + original_evidence[1:]
            duplicate_path = external_path / "duplicate-evidence.ps1"
            duplicate_env = dict(renderer_env, RS_TEST_OUTPUT=str(duplicate_path),
                                 RS_TEST_EVIDENCE=base64.b64encode(duplicate_bytes).decode(),
                                 RS_EVIDENCE_HASH=hashlib.sha256(duplicate_bytes).hexdigest())
            duplicate = subprocess.run(render_command, capture_output=True, text=True, env=duplicate_env)
            self.assertNotEqual(duplicate.returncode, 0)
            self.assert_powershell_error("Duplicate evidence JSON key", duplicate.stderr)
            self.assertFalse(duplicate_path.exists())
            duplicate_script = external_path / "duplicate-preview.ps1"
            duplicate_payload = base64.b64encode(duplicate_bytes).decode()
            duplicate_script.write_text(
                template.replace("$payload = '" + MARKER + "'", "$payload = '" + duplicate_payload + "'"),
                encoding="utf-8",
            )
            duplicate_preview = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(duplicate_script), "-WhatIf"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(duplicate_preview.returncode, 0)
            self.assert_powershell_error("Duplicate evidence JSON key", duplicate_preview.stderr)
            unsafe_output = directory / "do-not-create.ps1"
            unsafe_env = dict(renderer_env, RS_TEST_OUTPUT=str(unsafe_output))
            unsafe = subprocess.run(render_command, capture_output=True, text=True, env=unsafe_env)
            self.assertNotEqual(unsafe.returncode, 0)
            self.assertIn("outside the guarded parent", " ".join(unsafe.stderr.split()))
            self.assertFalse(unsafe_output.exists())
            unresolved_data = json.loads(json.dumps(preview_data))
            unresolved_data["preview"]["backup_path"] = "<backup>"
            unresolved_env = dict(renderer_env, RS_TEST_OUTPUT=str(external_path / "unresolved.ps1"),
                                  **evidence_variables(unresolved_data))
            unresolved = subprocess.run(render_command, capture_output=True, text=True, env=unresolved_env)
            self.assertNotEqual(unresolved.returncode, 0)
            self.assert_powershell_error("unresolved path", unresolved.stderr)
            self.assertFalse((external_path / "unresolved.ps1").exists())
            def run_preview(data):
                encoded = base64.b64encode(json.dumps(data).encode()).decode()
                preview_script.write_text(template.replace("$payload = '" + MARKER + "'",
                                          "$payload = '" + encoded + "'"), encoding="utf-8")
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     "& $env:RS_TEST_SCRIPT -WhatIf | ConvertTo-Json -Depth 8"],
                    capture_output=True, text=True, env=preview_env,
                )
            preview_run = run_preview(preview_data)
            self.assertEqual(preview_run.returncode, 0, preview_run.stderr)
            preview_output = json.loads(preview_run.stdout)
            self.assertEqual(preview_output["Junction"], str(link))
            self.assertEqual(preview_output["BackupDirectory"], str(planned_backup))
            self.assertIn("Apply is unavailable", preview_output["Status"])
            self.assertEqual(preview_output["FixtureEntries"], len(preview_data["preview"]["fixture_entries"]))
            ordinary = [entry for entry in preview_data["preview"]["fixture_entries"]
                        if not int(entry["attributes"]) & 0x410]
            self.assertEqual(preview_output["FileCount"], len(ordinary))
            self.assertEqual(int(preview_output["TotalBytes"]), sum(int(entry["size"]) for entry in ordinary))
            self.assertEqual({entry["RelativePath"] for entry in preview_output["FixtureInventory"]},
                             {entry["relative_path"] for entry in preview_data["preview"]["fixture_entries"]})
            self.assertEqual([item["RelativePath"] for item in preview_output["FileManifest"]],
                             sorted(entry["relative_path"] for entry in ordinary))
            self.assertEqual(preview_output["DirectoryManifest"][-1]["RelativePath"], "")
            self.assertIn("link", [item["RelativePath"] for item in preview_output["DirectoryManifest"]])
            for item in preview_output["FileManifest"]:
                self.assertEqual(Path(item["Source"]).parent, Path(item["ParentChain"]["paths"][-1]))
                self.assertEqual(len(item["ParentChain"]["paths"]), len(item["ParentChain"]["ids"]))
            for item in preview_output["DirectoryManifest"]:
                self.assertEqual(Path(item["Path"]).parent, Path(item["ParentChain"]["paths"][-1]))
                self.assertEqual(len(item["ParentChain"]["paths"]), len(item["ParentChain"]["volumes"]))
            self.assertFalse(planned_backup.exists())
            self.assertFalse(target.exists())
            def prepare_rendered(script_digest):
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                     $ErrorActionPreference='Stop'
                     $checked = . $env:RS_TEST_SCRIPT -WhatIf
                     New-PreparedRecovery $env:RS_REVIEW_SCRIPT_HASH $checked.EvidenceSha256 | ConvertTo-Json -Compress
                    """], capture_output=True, text=True,
                    env=dict(preview_env, RS_REVIEW_SCRIPT_HASH=script_digest))
            bad_digest = prepare_rendered("0" * 64)
            self.assertNotEqual(bad_digest.returncode, 0)
            self.assertIn("Reviewed script or evidence digest changed", " ".join(bad_digest.stderr.split()))
            self.assertFalse(planned_backup.exists())
            coordinator_check = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                 $ErrorActionPreference='Stop'
                 try {
                 [Console]::Out.WriteLine('coordinator: preview')
                 $checked = . $env:RS_TEST_SCRIPT -WhatIf
                 [Console]::Out.WriteLine('coordinator: invalid digest')
                 try {
                   Invoke-ReviewedRecovery ('0' * 64) $checked.EvidenceSha256
                   throw 'Unreviewed recovery unexpectedly succeeded'
                 } catch {
                   if ($_.Exception.Message -notmatch 'reviewed script and evidence digests') { throw }
                 }
                 $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
                 [Console]::Out.WriteLine('coordinator: privilege check')
                 if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
                   try {
                     Invoke-ReviewedRecovery $checked.ScriptSha256 $checked.EvidenceSha256
                     throw 'Unelevated recovery unexpectedly succeeded'
                   } catch {
                     if ($_.Exception.Message -notmatch 'elevated Administrator session is required') { throw }
                     [Console]::Out.WriteLine('coordinator: nonadmin rejected')
                   }
                 }
                 # Exercise coordinator control flow with synthetic, in-memory status only.
                 $evidence.preview.backup_path = Split-Path -Parent $env:RS_TEST_SCRIPT
                 $script:mockStep = 0
                 $script:mockStall = $false
                 function Get-RecoveryHistory {
                   param([switch]$Advance, [string]$ReviewedScriptHash, [string]$ReviewedEvidenceHash)
                   if ($Advance -and -not $script:mockStall) { $script:mockStep++ }
                   $phases = @('prepared','detached','backup-verified','removal-intent','original-removed',
                               'original-removed','original-removed','completed')
                   $sequences = @(0,1,2,3,4,4,4,5)
                   $directories = @(0,0,0,0,0,1,2,2)
                   [pscustomobject]@{ Phase=$phases[$script:mockStep]; Sequence=$sequences[$script:mockStep]
                       DirectorySteps=$directories[$script:mockStep]; FileCount=1; DirectoryCount=1
                       ScriptSha256=$checked.ScriptSha256; EvidenceSha256=$checked.EvidenceSha256 }
                 }
                 foreach ($boundary in 0..7) {
                   $script:mockStep = $boundary
                   $synthetic = Invoke-ReviewedRecovery $checked.ScriptSha256 $checked.EvidenceSha256
                   if ($synthetic.Phase -cne 'completed' -or $script:mockStep -ne 7) {
                     throw "Synthetic recovery failed to resume at boundary $boundary"
                   }
                 }
                 $script:mockStep = 0; $script:mockStall = $true
                 try {
                   Invoke-ReviewedRecovery $checked.ScriptSha256 $checked.EvidenceSha256
                   throw 'Stalled recovery unexpectedly succeeded'
                 } catch {
                   if ($_.Exception.Message -notmatch 'did not advance its verified journal') { throw }
                 }
                 [Console]::Out.WriteLine('coordinator: synthetic progress checked')
                 [Console]::Out.WriteLine('coordinator: done')
                 } catch { [Console]::Error.WriteLine($_.Exception.ToString()); exit 1 }
                """], capture_output=True, text=True, env=preview_env)
            self.assertEqual(coordinator_check.returncode, 0, (coordinator_check.stdout, coordinator_check.stderr))
            self.assertIn('coordinator: preview', coordinator_check.stdout)
            self.assertIn('coordinator: invalid digest', coordinator_check.stdout)
            self.assertIn('coordinator: privilege check', coordinator_check.stdout)
            self.assertIn('coordinator: synthetic progress checked', coordinator_check.stdout)
            self.assertIn('coordinator: done', coordinator_check.stdout)
            self.assertFalse(planned_backup.exists())
            self.assertEqual(link.lstat().st_ino, result["FileId"])
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(planned_backup)
            anchor_env["RS_REVIEW_BYTES"] = base64.b64encode(json.dumps(preview_data).encode()).decode()
            anchor_env["RS_REVIEW_COUNT"] = str(preview_output["FileCount"])
            approval = prepare_script.replace("$header.ItemCount=1", "$header.ItemCount=[int]$env:RS_REVIEW_COUNT").replace(
                "'11111111111111111111111111111111'", "$digest.Substring(0,32)").replace(
                "[uint64]$env:RS_FIXTURE_ID", "[uint64]$env:RS_REVIEW_ID").replace(
                "[uint32]$env:RS_FIXTURE_VOLUME", "[uint32]$env:RS_REVIEW_VOLUME")
            anchor_env["RS_REVIEW_ID"] = str(chain_evidence["ids"][-1])
            anchor_env["RS_REVIEW_VOLUME"] = str(chain_evidence["volumes"][-1])
            status_write = prepare_rendered(preview_output["ScriptSha256"])
            self.assertEqual(status_write.returncode, 0, status_write.stderr)
            self.assertEqual(json.loads(status_write.stdout)["Phase"], "prepared")
            def reviewed_status():
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     """try { & $env:RS_TEST_SCRIPT -RecoveryStatus | ConvertTo-Json -Compress }
                     catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 }"""],
                    capture_output=True, text=True, env=preview_env,
                )
            status_run = reviewed_status()
            self.assertEqual(status_run.returncode, 0, status_run.stderr)
            report = json.loads(status_run.stdout)
            self.assertEqual(report["Phase"], "prepared")
            self.assertEqual(report["FileCount"], len(ordinary))
            self.assertEqual(report["EvidenceSha256"], preview_output["EvidenceSha256"])
            self.assertEqual(report["ScriptSha256"], hashlib.sha256(preview_script.read_bytes()).hexdigest())
            self.assertEqual([entry.name for entry in planned_backup.iterdir()], ["prepared-anchor"])
            self.assertEqual(report["FixtureState"], "attached")
            bad_advance = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                 $ErrorActionPreference='Stop'
                 $null = . $env:RS_TEST_SCRIPT -RecoveryStatus
                 Get-RecoveryHistory -Advance -ReviewedScriptHash ('0' * 64) -ReviewedEvidenceHash $env:RS_REVIEW_HASH
                """], capture_output=True, text=True,
                env=dict(preview_env, RS_REVIEW_HASH=preview_output["EvidenceSha256"]))
            self.assertNotEqual(bad_advance.returncode, 0)
            self.assertIn("requires reviewed script and evidence digests", " ".join(bad_advance.stderr.split()))
            self.assertEqual([entry.name for entry in planned_backup.iterdir()], ["prepared-anchor"])
            self.assertEqual(link.lstat().st_ino, result["FileId"])
            unelevated_advance = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                 $ErrorActionPreference='Stop'
                 $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
                 if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
                   Write-Output 'SKIPPED_ELEVATED'
                   return
                 }
                 $null = . $env:RS_TEST_SCRIPT -RecoveryStatus
                 try {
                   Get-RecoveryHistory -Advance -ReviewedScriptHash $env:RS_SCRIPT_HASH -ReviewedEvidenceHash $env:RS_REVIEW_HASH
                   throw 'Unelevated advancement unexpectedly succeeded'
                 } catch {
                   if ($_.Exception.Message -notmatch 'elevated Administrator session is required') { throw }
                   Write-Output 'REJECTED_UNELEVATED'
                 }
                """], capture_output=True, text=True,
                env=dict(preview_env, RS_SCRIPT_HASH=preview_output["ScriptSha256"],
                         RS_REVIEW_HASH=preview_output["EvidenceSha256"]))
            self.assertEqual(unelevated_advance.returncode, 0, unelevated_advance.stderr)
            self.assertIn(unelevated_advance.stdout.strip(), ("SKIPPED_ELEVATED", "REJECTED_UNELEVATED"))
            self.assertEqual([entry.name for entry in planned_backup.iterdir()], ["prepared-anchor"])
            self.assertEqual(link.lstat().st_ino, result["FileId"])
            # A restart must not trust an empty or torn preparation directory.
            prepared_anchor = planned_backup / "prepared-anchor"
            saved_anchor = external_path / "saved-prepared-anchor"
            prepared_identity = prepared_anchor.stat().st_ino
            prepared_bytes = prepared_anchor.read_bytes()
            junction_identity = link.lstat().st_ino
            prepared_anchor.rename(saved_anchor)
            try:
                missing_status = reviewed_status()
                self.assertNotEqual(missing_status.returncode, 0)
                self.assertIn("Operation=replay recovery journal", " ".join(missing_status.stderr.split()))
                self.assertEqual(list(planned_backup.iterdir()), [])
                self.assertEqual(link.lstat().st_ino, junction_identity)
                prepared_anchor.write_bytes(b"torn")
                torn_status = reviewed_status()
                self.assertNotEqual(torn_status.returncode, 0)
                self.assertIn("Operation=replay recovery journal", " ".join(torn_status.stderr.split()))
                self.assertEqual(prepared_anchor.read_bytes(), b"torn")
                self.assertEqual(link.lstat().st_ino, junction_identity)
            finally:
                if prepared_anchor.exists():
                    prepared_anchor.unlink()
                saved_anchor.rename(prepared_anchor)
            self.assertEqual(prepared_anchor.stat().st_ino, prepared_identity)
            self.assertEqual(prepared_anchor.read_bytes(), prepared_bytes)
            self.assertEqual(reviewed_status().returncode, 0)
            unexpected_backup = planned_backup / "file-000001.bin"
            unexpected_backup.write_bytes(b"unverified backup")
            try:
                unexpected_status = reviewed_status()
                self.assertNotEqual(unexpected_status.returncode, 0)
                self.assertIn("Unexpected recovery artifact", " ".join(unexpected_status.stderr.split()))
                self.assertEqual(unexpected_backup.read_bytes(), b"unverified backup")
                self.assertEqual(prepared_anchor.stat().st_ino, prepared_identity)
                self.assertEqual(prepared_anchor.read_bytes(), prepared_bytes)
                self.assertEqual(link.lstat().st_ino, junction_identity)
            finally:
                unexpected_backup.unlink()
            self.assertEqual(reviewed_status().returncode, 0)
            late_entry = directory / "unexpected-restart-entry"
            late_entry.write_bytes(b"retain this")
            try:
                changed_status = reviewed_status()
                self.assertNotEqual(changed_status.returncode, 0)
                self.assertIn("Recovery inventory changed", " ".join(changed_status.stderr.split()))
                diagnostic = " ".join(changed_status.stderr.split())
                self.assertIn("Operation=check remaining fixture inventory", diagnostic)
                self.assertIn("LastVerified=prepared, sequence 0, directory steps 0", diagnostic)
                self.assertIn("NativeCode=unavailable", diagnostic)
                self.assertIn("Backup=" + str(planned_backup), diagnostic)
                self.assertNotIn("retain this", diagnostic)
                self.assertEqual(late_entry.read_bytes(), b"retain this")
            finally:
                late_entry.unlink()
            planned_backup.rename(external_path / "reviewed-status-log")
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(private_child)
            target.mkdir()
            try:
                reappeared = run_preview(preview_data)
                self.assertNotEqual(reappeared.returncode, 0)
                self.assert_powershell_error("Destination is present", reappeared.stderr)
            finally:
                target.rmdir()
            preview_data["preview"]["backup_path"] = str(directory / "inside-backup")
            preview_data["preview"]["backup_parent_chain"] = chain_evidence
            inside_preview = run_preview(preview_data)
            self.assertNotEqual(inside_preview.returncode, 0)
            self.assert_powershell_error("within the fixture", inside_preview.stderr)
            self.assertFalse((directory / "inside-backup").exists())
            preview_data["preview"]["backup_path"] = str(planned_backup)
            preview_data["preview"]["backup_parent_chain"] = backup_chain
            preview_data["approved"]["file_id"] = str(int(result["FileId"]) + 1)
            replaced_preview = run_preview(preview_data)
            self.assertNotEqual(replaced_preview.returncode, 0)
            self.assert_powershell_error("identity or target changed", replaced_preview.stderr)
            preview_data["approved"]["file_id"] = str(result["FileId"])
            preview_data["preview"]["target_path"] = str(directory / "different-target")
            wrong_target_preview = run_preview(preview_data)
            self.assertNotEqual(wrong_target_preview.returncode, 0)
            self.assert_powershell_error("target does not match recorded destination", wrong_target_preview.stderr)
            self.assertTrue(os.path.lexists(link))
            self.assertFalse(planned_backup.exists())
            preview_data["preview"]["target_path"] = str(target)
            added = directory / "unexpected-file"
            added.write_bytes(b"leave untouched")
            try:
                added_preview = run_preview(preview_data)
                self.assertNotEqual(added_preview.returncode, 0)
                self.assert_powershell_error("Fixture inventory changed", added_preview.stderr)
                self.assertEqual(added.read_bytes(), b"leave untouched")
            finally:
                added.unlink()
            first_inventory_entry = preview_data["preview"]["fixture_entries"][0]
            original_id = first_inventory_entry["file_id"]
            first_inventory_entry["file_id"] = str(int(original_id) + 1)
            drifted_preview = run_preview(preview_data)
            self.assertNotEqual(drifted_preview.returncode, 0)
            self.assert_powershell_error("Fixture inventory changed", drifted_preview.stderr)
            first_inventory_entry["file_id"] = original_id
            extra_link = directory / "extra-link"
            extra_env = dict(env, RS_EXTRA_LINK=str(extra_link), RS_EXTRA_TARGET=str(external_path))
            created_extra = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:RS_EXTRA_LINK -Target $env:RS_EXTRA_TARGET | Out-Null"],
                capture_output=True, text=True, env=extra_env,
            )
            self.assertEqual(created_extra.returncode, 0, created_extra.stderr)
            try:
                preview_data["preview"]["fixture_entries"] = inventory_tree(directory)
                extra_preview = run_preview(preview_data)
                self.assertNotEqual(extra_preview.returncode, 0)
                self.assert_powershell_error("Additional or unexpected reparse point", extra_preview.stderr)
                self.assertTrue(rendered_path.is_file())
            finally:
                os.rmdir(extra_link)
            import ctypes
            unsupported_file = directory / "unsupported-file"
            unsupported_file.write_bytes(b"retain")
            self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(str(unsupported_file), 0x120))
            try:
                preview_data["preview"]["fixture_entries"] = inventory_tree(directory)
                unsupported_preview = run_preview(preview_data)
                self.assertNotEqual(unsupported_preview.returncode, 0)
                self.assert_powershell_error("Unsupported fixture file", unsupported_preview.stderr)
                self.assertEqual(unsupported_file.read_bytes(), b"retain")
            finally:
                ctypes.windll.kernel32.SetFileAttributesW(str(unsupported_file), 0x80)
                unsupported_file.unlink()
            checked_file = directory / "preflight-file"
            checked_file.write_bytes(b"preserve preflight bytes")
            hardlink = external_path / "preflight-hardlink"
            stream = str(checked_file) + ":extra"
            try:
                preview_data["preview"]["fixture_entries"] = inventory_tree(directory)
                checked = run_preview(preview_data)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                os.link(checked_file, hardlink)
                hardlinked = run_preview(preview_data)
                self.assertNotEqual(hardlinked.returncode, 0)
                self.assert_powershell_error("links, attributes or size changed or unsupported", hardlinked.stderr)
                hardlink.unlink()
                with open(stream, "wb") as extra_stream:
                    extra_stream.write(b"retain stream")
                streamed = run_preview(preview_data)
                self.assertNotEqual(streamed.returncode, 0)
                self.assert_powershell_error("Unsupported or invalid file streams", streamed.stderr)
                self.assertEqual(checked_file.read_bytes(), b"preserve preflight bytes")
                self.assertFalse(planned_backup.exists())
            finally:
                if os.path.exists(stream):
                    os.remove(stream)
                if hardlink.exists():
                    hardlink.unlink()
                checked_file.unlink()
            empty = directory / "empty-directory"
            nonempty = directory / "nonempty-directory"
            empty.mkdir()
            nonempty.mkdir()
            sentinel = nonempty / "sentinel"
            sentinel.write_bytes(b"leave this file")
            empty_stat, nonempty_stat = empty.stat(), nonempty.stat()
            delete_env = dict(guard_env, RS_TEST_EMPTY=str(empty), RS_TEST_NONEMPTY=str(nonempty),
                              RS_EMPTY_VOLUME=str(empty_stat.st_dev & 0xffffffff),
                              RS_EMPTY_ID=str(empty_stat.st_ino),
                              RS_NONEMPTY_VOLUME=str(nonempty_stat.st_dev & 0xffffffff),
                              RS_NONEMPTY_ID=str(nonempty_stat.st_ino))
            empty_delete = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $junction = & $env:RS_TEST_SCRIPT
                 $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                 $g = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                 try {
                   [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($g,$env:RS_TEST_LINK,[uint32]$junction.Volume,[uint64]$junction.FileId)
                   throw 'Junction accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Directory identity or type changed') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($g,$env:RS_TEST_EMPTY,[uint32]$env:RS_EMPTY_VOLUME,[uint64]0)
                   throw 'Incorrect identity accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Directory identity or type changed') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($g,$env:RS_TEST_NONEMPTY,[uint32]$env:RS_NONEMPTY_VOLUME,[uint64]$env:RS_NONEMPTY_ID)
                   throw 'Nonempty directory accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Directory is not empty') { throw }
                 }
                 [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($g,$env:RS_TEST_EMPTY,[uint32]$env:RS_EMPTY_VOLUME,[uint64]$env:RS_EMPTY_ID)
                 $g.Dispose()
                 exit 0"""],
                capture_output=True, text=True, env=delete_env,
            )
            self.assertEqual(empty_delete.returncode, 0, (empty_delete.stdout, empty_delete.stderr))
            self.assertFalse(empty.exists())
            self.assertEqual(sentinel.read_bytes(), b"leave this file")
            evidence = {"junction_path": str(link), "approved": {
                "volume": str(result["Volume"]), "file_id": str(result["FileId"]),
                "target": result["SubstituteName"], "entries": [],
            }}
            def run_with_evidence(data):
                encoded = base64.b64encode(json.dumps(data).encode()).decode()
                script.write_text(template.replace("$payload = '" + MARKER + "'",
                                  "$payload = '" + encoded + "'"), encoding="utf-8")
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script)],
                    capture_output=True, text=True,
                )
            self.assertEqual(run_with_evidence(evidence).returncode, 0)
            evidence["approved"]["file_id"] = str(int(result["FileId"]) + 1)
            changed = run_with_evidence(evidence)
            self.assertNotEqual(changed.returncode, 0)
            self.assert_powershell_error("identity or target changed", changed.stderr)
            evidence["approved"]["file_id"] = str(result["FileId"])
            evidence["approved"]["entries"] = [
                {"name": "unexpected", "file_id": "1", "attributes": "32", "size": "8"}
            ]
            changed = run_with_evidence(evidence)
            self.assertNotEqual(changed.returncode, 0)
            self.assert_powershell_error("contents changed", changed.stderr)
            incomplete = {"junction_path": str(link), "approved": {"volume": "1"}}
            rejected = run_with_evidence(incomplete)
            self.assertNotEqual(rejected.returncode, 0)
            self.assert_powershell_error("evidence is incomplete", rejected.stderr)
            noncanonical = {"junction_path": str(directory / "other" / ".." / "link")}
            rejected = run_with_evidence(noncanonical)
            self.assertNotEqual(rejected.returncode, 0)
            self.assert_powershell_error("must be canonical", rejected.stderr)
            self.assertFalse(target.exists())
            env["RS_TEST_LINK"] = str(target)
            target.mkdir()
            plain_payload = base64.b64encode(
                json.dumps({"junction_path": str(target)}).encode()
            ).decode()
            script.write_text(template.replace("$payload = '" + MARKER + "'",
                              "$payload = '" + plain_payload + "'"), encoding="utf-8")
            plain = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script)],
                capture_output=True, text=True,
            )
            self.assertNotEqual(plain.returncode, 0)
            self.assertIn("not a directory reparse point", " ".join(plain.stderr.split()))
            apply = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                 str(script), "-Apply"],
                capture_output=True, text=True,
            )
            self.assertNotEqual(apply.returncode, 0)
            self.assert_powershell_error("Recovery is not implemented", apply.stderr)
            self.assertTrue(target.is_dir())
            target.rmdir()
            original_payload = base64.b64encode(
                json.dumps({"junction_path": str(link)}).encode()
            ).decode()
            script.write_text(template.replace("$payload = '" + MARKER + "'",
                              "$payload = '" + original_payload + "'"), encoding="utf-8")
            source = directory / "original"
            source.write_bytes(b"backup fixture contents")
            os.utime(source, (1600000000, 1600000123))
            import ctypes
            self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(str(source), 0x22))
            destination = directory / "saved"
            stat = source.stat()
            backup_env = dict(guard_env, RS_TEST_SOURCE=str(source), RS_TEST_BACKUP=str(destination),
                              RS_TEST_VOLUME=str(stat.st_dev & 0xffffffff), RS_TEST_FILEID=str(stat.st_ino),
                              RS_TEST_SIZE=str(stat.st_size))
            backup = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $null = & $env:RS_TEST_SCRIPT
                 $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                 $g = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                 try {
                   [RigsmithJunctionInspection]::GuardedBackup($g,$g,$env:RS_TEST_SOURCE,($env:RS_TEST_SOURCE + '\\..\\wrong'),[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)
                   throw 'Noncanonical destination accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Noncanonical operation path') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedBackup($g,$g,$env:RS_TEST_SOURCE,($env:RS_TEST_PROTECTED + '\\other\\saved'),[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)
                   throw 'Wrong parent accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'outside the guarded parent') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedBackup($g,$g,$env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]0,[long]$env:RS_TEST_SIZE)
                   throw 'Incorrect identity was accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Source identity, type or size changed') { throw }
                 }
                 if (Test-Path -LiteralPath $env:RS_TEST_BACKUP) { throw 'Unexpected backup' }
                 [RigsmithJunctionInspection]::GuardedBackup($g,$g,$env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)
                 try {
                   [RigsmithJunctionInspection]::GuardedBackup($g,$g,$env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)
                   throw 'Existing backup was overwritten'
                 } catch {
                   if ($_.Exception.Message -notmatch 'already exists') { throw }
                 }
                 $g.Dispose()
                 try {
                   [RigsmithJunctionInspection]::GuardedBackup($g,$g,$env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)
                   throw 'Disposed guard accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'guard is no longer held') { throw }
                 }
                 exit 0"""],
                capture_output=True, text=True, env=backup_env,
            )
            self.assertEqual(backup.returncode, 0, (backup.returncode, backup.stdout, backup.stderr))
            copied_stat = destination.stat()
            self.assertEqual(copied_stat.st_file_attributes, stat.st_file_attributes)
            self.assertEqual(copied_stat.st_ctime_ns, stat.st_ctime_ns)
            self.assertEqual(copied_stat.st_mtime_ns, stat.st_mtime_ns)
            self.assertEqual(copied_stat.st_atime_ns, stat.st_atime_ns)
            self.assertEqual(source.read_bytes(), b"backup fixture contents")
            self.assertEqual(destination.read_bytes(), source.read_bytes())
            self.assertEqual(backup.stdout.strip(), hashlib.sha256(source.read_bytes()).hexdigest())
            hardlink = directory / "hardlink"
            os.link(source, hardlink)
            reject_env = dict(backup_env, RS_TEST_BACKUP=str(directory / "hardlink-backup"))
            hardlink_check = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $null = & $env:RS_TEST_SCRIPT
                 [RigsmithJunctionInspection]::BackupVerified($env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)"""],
                capture_output=True, text=True, env=reject_env,
            )
            self.assertNotEqual(hardlink_check.returncode, 0)
            self.assert_powershell_error("Source identity, type or size changed", hardlink_check.stderr)
            self.assertFalse((directory / "hardlink-backup").exists())
            self.assertEqual(source.read_bytes(), b"backup fixture contents")
            hardlink.unlink()
            stream = str(source) + ":private-test-stream"
            with open(stream, "wb") as alternate:
                alternate.write(b"alternate data")
            stream_env = dict(backup_env, RS_TEST_BACKUP=str(directory / "stream-backup"))
            stream_check = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $null = & $env:RS_TEST_SCRIPT
                 [RigsmithJunctionInspection]::BackupVerified($env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)"""],
                capture_output=True, text=True, env=stream_env,
            )
            self.assertNotEqual(stream_check.returncode, 0)
            self.assert_powershell_error("Unsupported or invalid file streams", stream_check.stderr)
            self.assertFalse((directory / "stream-backup").exists())
            with open(stream, "rb") as alternate:
                self.assertEqual(alternate.read(), b"alternate data")
            self.assertEqual(source.read_bytes(), b"backup fixture contents")
            os.remove(stream)
            locked_env = dict(backup_env, RS_TEST_BACKUP=str(directory / "locked-backup"))
            with source.open("rb"):
                locked = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                     """$ErrorActionPreference='Stop'
                     $null = & $env:RS_TEST_SCRIPT
                     try {
                       [RigsmithJunctionInspection]::BackupVerified($env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)
                     } catch {
                       [Console]::Error.WriteLine($_.Exception.InnerException.NativeErrorCode)
                       exit 1
                     }"""],
                    capture_output=True, text=True, env=locked_env,
                )
            self.assertNotEqual(locked.returncode, 0)
            self.assertEqual(locked.stderr.strip(), "32")
            self.assertFalse((directory / "locked-backup").exists())
            self.assertEqual(source.read_bytes(), b"backup fixture contents")
            self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(str(source), 0x122))
            self.assertTrue(source.stat().st_file_attributes & 0x100)
            unsupported_env = dict(backup_env, RS_TEST_BACKUP=str(directory / "unsupported-backup"))
            unsupported = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $null = & $env:RS_TEST_SCRIPT
                 [RigsmithJunctionInspection]::BackupVerified($env:RS_TEST_SOURCE,$env:RS_TEST_BACKUP,[uint32]$env:RS_TEST_VOLUME,[uint64]$env:RS_TEST_FILEID,[long]$env:RS_TEST_SIZE)"""],
                capture_output=True, text=True, env=unsupported_env,
            )
            self.assertNotEqual(unsupported.returncode, 0)
            self.assert_powershell_error("Unsupported file attributes", unsupported.stderr)
            self.assertFalse((directory / "unsupported-backup").exists())
            self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(str(source), 0x22))
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            backup_stat = destination.stat()
            remove_env = dict(backup_env, RS_TEST_BACKUP_VOLUME=str(backup_stat.st_dev & 0xffffffff),
                              RS_TEST_BACKUP_ID=str(backup_stat.st_ino),
                              RS_TEST_DIGEST=hashlib.sha256(source.read_bytes()).hexdigest())
            removal = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $null = & $env:RS_TEST_SCRIPT
                 $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                 $g = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                 $sourceVolume=[uint32]$env:RS_TEST_VOLUME
                 $sourceId=[uint64]$env:RS_TEST_FILEID
                 $backupVolume=[uint32]$env:RS_TEST_BACKUP_VOLUME
                 $backupId=[uint64]$env:RS_TEST_BACKUP_ID
                 $length=[long]$env:RS_TEST_SIZE
                 $security=[RigsmithJunctionInspection]::GuardedReadSecurity($g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId)
                 $auditDenied=$false
                 try {
                   $fullSecurity=[RigsmithJunctionInspection]::GuardedReadFullSecurity($g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId)
                   $null=New-Object System.Security.AccessControl.RawSecurityDescriptor($fullSecurity)
                   Write-Output 'Audit metadata available'
                 } catch {
                   if ($_.Exception.InnerException.NativeErrorCode -notin @(5,1314)) { throw }
                   $auditDenied=$true
                   Write-Output 'Audit metadata access denied'
                 }
                 if ($auditDenied) {
                   try {
                     $attributes = [uint32][IO.File]::GetAttributes($env:RS_TEST_SOURCE)
                     [RigsmithJunctionInspection]::GuardedInspectFile($g,$env:RS_TEST_SOURCE,
                       $sourceVolume,$sourceId,$length,$attributes,$true)
                     throw 'Preflight without audit access was accepted'
                   } catch {
                     if ($_.Exception.InnerException.NativeErrorCode -notin @(5,1314)) { throw }
                   }
                   try {
                     [RigsmithJunctionInspection]::GuardedRemoveWithFullSecurity($g,$g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId,$env:RS_TEST_BACKUP,$backupVolume,$backupId,$length,$env:RS_TEST_DIGEST,$security)
                     throw 'Removal without audit access was accepted'
                   } catch {
                     if ($_.Exception.InnerException.NativeErrorCode -notin @(5,1314)) { throw }
                   }
                   if (-not (Test-Path -LiteralPath $env:RS_TEST_SOURCE)) { throw 'Original missing after audit denial' }
                   if (-not (Test-Path -LiteralPath $env:RS_TEST_BACKUP)) { throw 'Backup missing after audit denial' }
                 }
                 $reference=(Get-Acl -LiteralPath $env:RS_TEST_SOURCE).GetSecurityDescriptorSddlForm(
                   [System.Security.AccessControl.AccessControlSections]'Owner,Group,Access')
                 if ($security -cne $reference) { throw 'Security record differs from Get-Acl' }
                 $originalAcl = Get-Acl -LiteralPath $env:RS_TEST_SOURCE
                 $alteredAcl = Get-Acl -LiteralPath $env:RS_TEST_SOURCE
                 $world = New-Object System.Security.Principal.SecurityIdentifier('S-1-1-0')
                 $rule = New-Object System.Security.AccessControl.FileSystemAccessRule(
                     $world,[System.Security.AccessControl.FileSystemRights]::Read,
                     [System.Security.AccessControl.AccessControlType]::Allow)
                 $alteredAcl.AddAccessRule($rule)
                 try {
                   Set-Acl -LiteralPath $env:RS_TEST_SOURCE -AclObject $alteredAcl
                   try {
                     [RigsmithJunctionInspection]::GuardedRemove($g,$g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId,$env:RS_TEST_BACKUP,$backupVolume,$backupId,$length,$env:RS_TEST_DIGEST,$security)
                     throw 'Changed ACL accepted'
                   } catch {
                     if ($_.Exception.Message -notmatch 'security descriptor changed') { throw }
                   }
                 } finally { Set-Acl -LiteralPath $env:RS_TEST_SOURCE -AclObject $originalAcl }
                 $security=[RigsmithJunctionInspection]::GuardedReadSecurity($g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId)
                 try {
                   [RigsmithJunctionInspection]::GuardedRemove($g,$g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId,$env:RS_TEST_BACKUP,$backupVolume,$backupId,$length,('0'*64),$security)
                   throw 'Incorrect digest accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'digest changed') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedRemove($g,$g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId,$env:RS_TEST_BACKUP,$backupVolume,[uint64]0,$length,$env:RS_TEST_DIGEST,$security)
                   throw 'Incorrect backup identity accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'identity, type or size changed') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedRemove($g,$g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId,$env:RS_TEST_BACKUP,$backupVolume,$backupId,$length,$env:RS_TEST_DIGEST,($security+'changed'))
                   throw 'Incorrect security descriptor accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'security descriptor changed') { throw }
                 }
                 if (-not (Test-Path -LiteralPath $env:RS_TEST_SOURCE)) { throw 'Original disappeared early' }
                 [RigsmithJunctionInspection]::GuardedRemove($g,$g,$env:RS_TEST_SOURCE,$sourceVolume,$sourceId,$env:RS_TEST_BACKUP,$backupVolume,$backupId,$length,$env:RS_TEST_DIGEST,$security)
                 $g.Dispose()
                 exit 0"""],
                capture_output=True, text=True, env=remove_env,
            )
            self.assertEqual(removal.returncode, 0, (removal.stdout, removal.stderr))
            self.assertIn(removal.stdout.strip(),
                          ("Audit metadata available", "Audit metadata access denied"))
            if os.environ.get("RS_REPORT_AUDIT_TEST") == "1":
                print(removal.stdout.strip())
            self.assertFalse(source.exists())
            self.assertEqual(destination.read_bytes(), b"backup fixture contents")
            detach = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 """$ErrorActionPreference='Stop'
                 $r = & $env:RS_TEST_SCRIPT
                 $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                 $g = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                 try {
                   [RigsmithJunctionInspection]::GuardedDetach($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]0,$r.SubstituteName,$r.Entries)
                   throw 'Incorrect identity was accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Identity, target or entries changed') { throw }
                 }
                 try {
                   [RigsmithJunctionInspection]::GuardedDetach($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,'wrong-target',$r.Entries)
                   throw 'Incorrect target was accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'target does not match recorded destination') { throw }
                 }
                 $extra = New-Object 'RigsmithJunctionInspection+Entry'
                 $extra.Name = 'unexpected'
                 try {
                   [RigsmithJunctionInspection]::GuardedDetach($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,$r.SubstituteName,[RigsmithJunctionInspection+Entry[]]@($extra))
                   throw 'Incorrect inventory was accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Identity, target or entries changed') { throw }
                 }
                 [IO.Directory]::CreateDirectory($env:RS_TEST_TARGET) | Out-Null
                 try {
                   [RigsmithJunctionInspection]::GuardedDetach($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,$r.SubstituteName,$r.Entries)
                   throw 'Reappeared destination was accepted'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Destination is present') { throw }
                 } finally { [IO.Directory]::Delete($env:RS_TEST_TARGET,$false) }
                 if (-not ((Get-Item -LiteralPath $env:RS_TEST_LINK -Force).Attributes -band 1024)) { throw 'Junction changed' }
                 try {
                   [RigsmithJunctionInspection]::GuardedVerifyDetached($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,$r.Entries)
                   throw 'Attached junction accepted as detached'
                 } catch {
                   if ($_.Exception.Message -notmatch 'Detached directory identity or type changed') { throw }
                 }
                 [RigsmithJunctionInspection]::GuardedDetach($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,$r.SubstituteName,$r.Entries)
                 if ((Get-Item -LiteralPath $env:RS_TEST_LINK -Force).Attributes -band 1024) { throw 'Junction remains' }
                 [RigsmithJunctionInspection]::GuardedVerifyDetached($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,[uint32]$r.Volume,[uint64]$r.FileId,$r.Entries)
                 $g.Dispose()"""],
                capture_output=True, text=True, env=dict(guard_env, RS_TEST_LINK=str(link)),
            )
            self.assertEqual(detach.returncode, 0, detach.stderr)
            self.assertFalse(target.exists())
            # Rebuild the reviewed evidence while a new disposable junction is still attached.
            link.rmdir()
            target.mkdir()
            restart_env = dict(env, RS_TEST_LINK=str(link), RS_TEST_TARGET=str(target))
            remade = subprocess.run(created.args, capture_output=True, text=True, env=restart_env)
            self.assertEqual(remade.returncode, 0, remade.stderr)
            target.rmdir()
            reviewed_link = subprocess.run(run.args, capture_output=True, text=True, env=restart_env)
            self.assertEqual(reviewed_link.returncode, 0, reviewed_link.stderr)
            observed_link = json.loads(reviewed_link.stdout)
            restart_data = {
                "junction_path": str(link),
                "approved": {"volume": str(observed_link["Volume"]), "file_id": str(observed_link["FileId"]),
                             "target": observed_link["SubstituteName"], "entries": []},
                "preview": {
                    "fixture_path": str(directory), "target_path": str(target),
                    "backup_path": str(planned_backup), "fixture_chain": chain_evidence,
                    "fixture_entries": inventory_tree(directory),
                    "junction_parent_chain": chain_evidence, "target_parent_chain": chain_evidence,
                    "backup_parent_chain": backup_chain,
                },
            }
            before_detach = run_preview(restart_data)
            self.assertEqual(before_detach.returncode, 0, before_detach.stderr)
            planned_backup.mkdir()
            restart_acl = subprocess.run(setup_private.args, capture_output=True, text=True,
                                         env=dict(private_env, RS_TEST_PRIVATE=str(planned_backup)))
            self.assertEqual(restart_acl.returncode, 0, restart_acl.stderr)
            anchor_env["RS_TEST_PRIVATE_CHILD"] = str(planned_backup)
            anchor_env["RS_REVIEW_BYTES"] = base64.b64encode(json.dumps(restart_data).encode()).decode()
            anchor_env["RS_REVIEW_COUNT"] = str(json.loads(before_detach.stdout)["FileCount"])
            restarted_write = anchor_run(root_script + """
                  $evidence=[Convert]::FromBase64String($env:RS_REVIEW_BYTES)
            """ + approval + root_end)
            self.assertEqual(restarted_write.returncode, 0, restarted_write.stderr)
            detached_once = subprocess.run(detach.args[:4] + ["""
                $ErrorActionPreference='Stop'
                $r = & $env:RS_TEST_SCRIPT
                $data = $env:RS_TEST_CHAIN | ConvertFrom-Json
                $g = [RigsmithJunctionInspection]::GuardDirectoryChain([string[]]$data.paths,[uint32[]]$data.volumes,[uint64[]]$data.ids)
                try {
                  if ($r.FileId -ne [uint64]$env:RS_REVIEWED_LINK) { throw 'Link changed' }
                  [RigsmithJunctionInspection]::GuardedDetach($g,$g,$env:RS_TEST_LINK,$env:RS_TEST_TARGET,
                    $r.Volume,$r.FileId,$r.SubstituteName,$r.Entries)
                } finally { $g.Dispose() }
            """], capture_output=True, text=True, env=dict(guard_env, RS_TEST_LINK=str(link),
                                                         RS_REVIEWED_LINK=str(observed_link["FileId"])))
            self.assertEqual(detached_once.returncode, 0, detached_once.stderr)
            detached_report = reviewed_status()
            self.assertEqual(detached_report.returncode, 0, detached_report.stderr)
            self.assertEqual(json.loads(detached_report.stdout)["FixtureState"], "detached")
            self.assertEqual(json.loads(detached_report.stdout)["Phase"], "prepared")
            unexpected = link / "post-detachment.txt"
            unexpected.write_bytes(b"retain on drift")
            try:
                drifted = reviewed_status()
                self.assertNotEqual(drifted.returncode, 0)
                self.assertEqual(unexpected.read_bytes(), b"retain on drift")
                self.assertEqual([f.name for f in planned_backup.iterdir()], ["prepared-anchor"])
            finally:
                unexpected.unlink()
            reconcile_rendered = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                 $ErrorActionPreference='Stop'
                 $observed = . $env:RS_TEST_SCRIPT -RecoveryStatus
                 Get-RecoveryHistory -ReconcileDetached -ReviewedScriptHash $env:RS_SCRIPT_DIGEST -ReviewedEvidenceHash $env:RS_EVIDENCE_DIGEST |
                   ConvertTo-Json -Compress
                """], capture_output=True, text=True, env=dict(
                    preview_env, RS_SCRIPT_DIGEST=hashlib.sha256(preview_script.read_bytes()).hexdigest(),
                    RS_EVIDENCE_DIGEST=hashlib.sha256(json.dumps(restart_data).encode()).hexdigest()))
            self.assertEqual(reconcile_rendered.returncode, 0, reconcile_rendered.stderr)
            self.assertEqual(json.loads(reconcile_rendered.stdout)["Phase"], "detached")
            persisted = reviewed_status()
            self.assertEqual(persisted.returncode, 0, persisted.stderr)
            self.assertEqual(json.loads(persisted.stdout)["Phase"], "detached")
            self.assertEqual(json.loads(persisted.stdout)["Sequence"], 1)
            # Simulate both sides of the removal boundary using a present original.
            def check_removal_phase(phase):
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", """
                     $ErrorActionPreference='Stop'
                     $null = . $env:RS_TEST_SCRIPT -RecoveryStatus
                     $review = Get-ReviewedManifest
                     if ($review.Files.Length -lt 1) {
                        throw 'Expected a reviewed original'
                     }
                     $chain=$evidence.preview.backup_parent_chain
                     $guard=[RigsmithJunctionInspection]::GuardDirectoryChain(
                       [string[]]$chain.paths,[uint32[]]$chain.volumes,[uint64[]]$chain.ids)
                     try {
                        $last=[pscustomobject]@{Phase=$env:RS_REPLAY_PHASE; ItemIndex=1}
                        $progress=[pscustomobject]@{DirectoryStep=0}
                        Test-RecoveryInventory $review $guard $last $progress
                     } finally { $guard.Dispose() }
                    """], capture_output=True, text=True, env=dict(preview_env, RS_REPLAY_PHASE=phase))
            pending = check_removal_phase("removal-intent")
            self.assertEqual(pending.returncode, 0, pending.stderr)
            self.assertEqual(pending.stdout.strip(), "detached")
            premature = check_removal_phase("original-removed")
            self.assertNotEqual(premature.returncode, 0)
            self.assertIn("Recovery inventory changed", " ".join(premature.stderr.split()))
            # Only the new disposable sibling is included in the reviewed removal manifest.
            outside_sentinel = external_path / "integrated-outside-sentinel"
            with outside_sentinel.open("xb") as retained:
                retained.write(os.urandom(64))

            def read_sentinel():
                info = outside_sentinel.lstat()
                self.assertFalse(info.st_file_attributes & 0x410)
                return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_file_attributes, outside_sentinel.read_bytes())

            sentinel_snapshot = read_sentinel()
            temporary_root = external_path / "integrated-fixture"
            temporary_root.mkdir()
            temporary_target = external_path / "integrated-target"
            temporary_target.mkdir()
            temporary_link = temporary_root / "link"
            temporary_log = external_path / "integrated-backup"
            fixture_env = dict(env, RS_TEST_LINK=str(temporary_link), RS_TEST_TARGET=str(temporary_target))
            made_fixture = subprocess.run(created.args, capture_output=True, text=True, env=fixture_env)
            self.assertEqual(made_fixture.returncode, 0, made_fixture.stderr)
            temporary_target.rmdir()
            probe_path = external_path / "integrated-inspect.ps1"
            probe_payload = base64.b64encode(json.dumps({"junction_path": str(temporary_link)}).encode()).decode()
            probe_path.write_text(template.replace("$payload = '" + MARKER + "'",
                                                   "$payload = '" + probe_payload + "'"), encoding="utf-8")
            fixture_inspection = subprocess.run(run.args, capture_output=True, text=True,
                                                env=dict(fixture_env, RS_TEST_SCRIPT=str(probe_path)))
            self.assertEqual(fixture_inspection.returncode, 0, fixture_inspection.stderr)
            snapshot = json.loads(fixture_inspection.stdout)
            nested = temporary_root / "nested"
            nested.mkdir()
            file_bytes = {"alpha.txt": b"first preserved file", "nested/beta.txt": b"second preserved file"}
            for relative, content in file_bytes.items():
                (temporary_root / relative).write_bytes(content)
            root_info = temporary_root.stat()
            fixture_chain = {
                "paths": backup_chain["paths"] + [str(temporary_root)],
                "volumes": backup_chain["volumes"] + [str(root_info.st_dev & 0xffffffff)],
                "ids": backup_chain["ids"] + [str(root_info.st_ino)],
            }
            integrated_data = {
                "junction_path": str(temporary_link),
                "approved": {"volume": str(snapshot["Volume"]), "file_id": str(snapshot["FileId"]),
                             "target": snapshot["SubstituteName"], "entries": []},
                "preview": {
                    "fixture_path": str(temporary_root), "target_path": str(temporary_target),
                    "backup_path": str(temporary_log), "fixture_chain": fixture_chain,
                    "fixture_entries": inventory_tree(temporary_root, temporary_root),
                    "junction_parent_chain": fixture_chain, "target_parent_chain": backup_chain,
                    "backup_parent_chain": backup_chain,
                },
            }
            # Use the unmodified package renderer and freeze the reviewed bytes for every process.
            preview_script = external_path / "integrated-preview.ps1"
            preview_env = dict(preview_env, RS_TEST_SCRIPT=str(preview_script))
            integrated_env = dict(renderer_env, RS_TEST_OUTPUT=str(preview_script), **evidence_variables(integrated_data))
            staged_render = subprocess.run(render_command, capture_output=True, text=True, env=integrated_env)
            self.assertEqual(staged_render.returncode, 0, staged_render.stderr)
            staged_info = json.loads(staged_render.stdout)
            candidate_hash = hashlib.sha256(preview_script.read_bytes()).hexdigest()
            self.assertEqual(staged_info["Sha256"], candidate_hash)
            self.assertEqual(staged_info["EvidenceSha256"], integrated_env["RS_EVIDENCE_HASH"])
            verified = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "& $env:RS_TEST_SCRIPT -WhatIf | ConvertTo-Json -Depth 8"],
                capture_output=True, text=True, env=preview_env)
            self.assertEqual(verified.returncode, 0, verified.stderr)
            approved = json.loads(verified.stdout)
            self.assertEqual(approved["ScriptSha256"], candidate_hash)
            self.assertEqual(approved["EvidenceSha256"], staged_info["EvidenceSha256"])
            self.assertEqual([m["RelativePath"] for m in approved["FileManifest"]], sorted(file_bytes))
            self.assertEqual(Path(approved["Fixture"]), temporary_root)
            self.assertEqual(Path(approved["BackupDirectory"]), temporary_log)
            stage_env = dict(preview_env, RS_TEST_SHA=candidate_hash, RS_REVIEW_SHA=approved["EvidenceSha256"],
                             RS_ISOLATED_ROOT=str(temporary_root), RS_ISOLATED_LOG=str(temporary_log))
            # The test driver is kept out of the staged script. It can advance only this disposable run.
            stage_command = """
                $ErrorActionPreference='Stop'
                $path=$env:RS_TEST_SCRIPT
                if ((Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash -ine $env:RS_TEST_SHA) {
                    throw 'Disposable script digest changed'
                }
                $status = . $path -RecoveryStatus
                if ($status.ScriptSha256 -cne $env:RS_TEST_SHA -or $status.EvidenceSha256 -cne $env:RS_REVIEW_SHA -or
                    $evidence.preview.fixture_path -cne $env:RS_ISOLATED_ROOT -or
                    $evidence.preview.backup_path -cne $env:RS_ISOLATED_LOG) {
                    throw 'Disposable candidate binding changed'
                }
                if ($env:RS_TEST_STAGE -ceq 'advance') {
                    $next = Get-RecoveryHistory -Advance -ReviewedScriptHash $env:RS_TEST_SHA `
                        -ReviewedEvidenceHash $env:RS_REVIEW_SHA
                    $saved = Get-RecoveryHistory
                    if ($next.Phase -cne $saved.Phase -or $next.Sequence -ne $saved.Sequence) {
                        throw 'Published stage differs from verified status'
                    }
                    [pscustomobject]@{Phase=$saved.Phase; Sequence=$saved.Sequence
                                     DirectorySteps=$saved.DirectorySteps} | ConvertTo-Json -Compress
                    return
                }
                $review = Get-ReviewedManifest
                $preview = $evidence.preview
                $directory = $env:RS_ISOLATED_LOG
                $leases = New-Object 'System.Collections.Generic.List[System.IDisposable]'
                try {
                    $parent = Open-ReviewedChain $preview.backup_parent_chain $leases
                    [RigsmithJunctionInspection]::GuardedRequirePrivate($parent)
                    $held = [RigsmithJunctionInspection]::GuardedOpenPrivateDirectory($parent,$directory)
                    $leases.Add($held)
                    $chain = $preview.backup_parent_chain
                    $backup = [RigsmithJunctionInspection]::GuardDirectoryChain(
                        [string[]](@($chain.paths)+@($directory)),[uint32[]](@($chain.volumes)+@($held.Volume)),
                        [uint64[]](@($chain.ids)+@($held.FileId)))
                    $leases.Add($backup)
                    $history = [RigsmithJunctionInspection]::GuardedReplayTree($backup,$directory,
                        [uint32]$preview.fixture_chain.volumes[-1],[uint64]$preview.fixture_chain.ids[-1],
                        $held.Volume,$held.FileId,$evidenceSha256.Substring(0,32),$evidenceBytes,
                        $review.Originals,$review.Folders)
                    $last = [RigsmithJunctionInspection]::ParseCheckpointHeader($history.Last.Content)
                    $live = Test-RecoveryInventory $review $backup $last $history
                    if ($env:RS_TEST_STAGE -ceq 'inspect') {
                        [pscustomobject]@{Phase=$last.Phase; Sequence=$last.Sequence} | ConvertTo-Json -Compress
                        return
                    }
                    # Simulate a process exit after the native mutation and before its journal acknowledgement.
                    if ($env:RS_TEST_STAGE -ceq 'remove-original-only') {
                        if ($last.Phase -cne 'removal-intent' -or $live -cne 'detached' -or
                            $history.Verified.Length -ne $review.Files.Length) {
                            throw 'Original interruption requires a verified pending removal.'
                        }
                        $index = [int]$last.ItemIndex - 1
                        $file = $review.Files[$index]
                        $pair = $history.Verified[$index]
                        $fixture = Open-ReviewedChain $preview.fixture_chain $leases
                        $sourceParent = Open-ReviewedChain $file.ParentChain $leases
                        $targetParent = Open-ReviewedChain $preview.target_parent_chain $leases
                        [RigsmithJunctionInspection]::GuardedRequireAbsent($targetParent,[string]$preview.target_path)
                        $copy = Join-Path $directory $file.BackupName
                        $security = Join-Path $directory $file.SecurityRecordName
                        $audit = [RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                        try {
                            [RigsmithJunctionInspection]::GuardedVerifyPreservation($fixture,$sourceParent,$backup,
                                $file.Source,$copy,$security,$file.Volume,$file.FileId,$file.Size,$file.Attributes,$pair)
                            [RigsmithJunctionInspection]::GuardedRemoveWithRecordedSecurity($fixture,$sourceParent,
                                $backup,$backup,$file.Source,$file.Volume,$file.FileId,$copy,$pair.Backup.Volume,
                                $pair.Backup.FileId,$file.Size,$pair.Backup.Digest,$security,$pair.Security.Volume,
                                $pair.Security.FileId,$pair.Security.Size,$pair.Security.Digest)
                        } finally { $audit.Dispose() }
                        return
                    }
                    if ($env:RS_TEST_STAGE -ceq 'remove-directory-only') {
                        if (($history.DirectoryStep % 2) -ne 1 -or $live -cne 'detached') {
                            throw 'Directory interruption requires a verified pending removal.'
                        }
                        $index = [int][Math]::Floor($history.DirectoryStep / 2)
                        $folder = $review.Folders[$index]
                        $folderParent = Open-ReviewedChain $review.Directories[$index].ParentChain $leases
                        $targetParent = Open-ReviewedChain $preview.target_parent_chain $leases
                        [RigsmithJunctionInspection]::GuardedRequireAbsent($targetParent,[string]$preview.target_path)
                        [RigsmithJunctionInspection]::GuardedRemoveEmptyDirectory($folderParent,$folder.Path,
                            $folder.Volume,$folder.FileId)
                        return
                    }
                    throw 'Unknown test operation'
                } finally {
                    for ($n=$leases.Count-1; $n -ge 0; $n--) { $leases[$n].Dispose() }
                }
            """
            initialized = prepare_rendered(candidate_hash)
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            def stage_process(mode):
                self.assertEqual(hashlib.sha256(preview_script.read_bytes()).hexdigest(), candidate_hash)
                return subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", stage_command],
                    capture_output=True, text=True, env=dict(stage_env, RS_TEST_STAGE=mode))

            inspected = stage_process("inspect")
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            self.assertEqual(json.loads(inspected.stdout), {"Phase": "prepared", "Sequence": 0})

            def next_boundary():
                self.assertEqual(read_sentinel(), sentinel_snapshot)
                self.assertFalse(os.path.lexists(temporary_target))
                result = stage_process("advance")
                self.assertEqual(read_sentinel(), sentinel_snapshot)
                self.assertFalse(os.path.lexists(temporary_target))
                self.assertEqual(result.returncode, 0, result.stderr)
                current = reviewed_status()
                self.assertEqual(current.returncode, 0, current.stderr)
                durable = json.loads(current.stdout)
                published = json.loads(result.stdout)
                for field in ("Phase", "Sequence", "DirectorySteps"):
                    self.assertEqual(published[field], durable[field], field)
                self.assertEqual(durable["ScriptSha256"], candidate_hash)
                self.assertEqual(durable["EvidenceSha256"], approved["EvidenceSha256"])
                return durable
            inspected_stage = reviewed_status()
            self.assertEqual(inspected_stage.returncode, 0, inspected_stage.stderr)
            self.assertEqual(json.loads(inspected_stage.stdout)["FixtureState"], "attached")
            if os.environ.get("RS_JUNCTION_INTEGRATED_USER_TEST") == "1":
                self.assertEqual(next_boundary()["Phase"], "detached")
                copied = next_boundary()
                self.assertEqual(copied["VerifiedCopies"], 2)
                for item in approved["FileManifest"]:
                    self.assertEqual(Path(item["Source"]).read_bytes(), file_bytes[item["RelativePath"]])
                    self.assertEqual((temporary_log / item["BackupName"]).read_bytes(), file_bytes[item["RelativePath"]])
                    self.assertTrue((temporary_log / item["SecurityRecordName"]).is_file())
                for ordinal, item in enumerate(approved["FileManifest"], 1):
                    intent = next_boundary()
                    self.assertEqual(intent["Phase"], "removal-intent")
                    self.assertEqual(intent["Sequence"], copied["Sequence"] + 2 * ordinal - 1)
                    self.assertEqual(Path(item["Source"]).read_bytes(), file_bytes[item["RelativePath"]])
                    interrupted = stage_process("remove-original-only")
                    self.assertEqual(interrupted.returncode, 0, interrupted.stderr)
                    self.assertFalse(Path(item["Source"]).exists())
                    pending = reviewed_status()
                    self.assertEqual(pending.returncode, 0, pending.stderr)
                    self.assertEqual(json.loads(pending.stdout)["FixtureState"], "absent with recorded intent")
                    removed = next_boundary()
                    self.assertEqual(removed["Phase"], "original-removed")
                    self.assertEqual(removed["Sequence"], intent["Sequence"] + 1)
                    self.assertFalse(Path(item["Source"]).exists())
                for index, folder in enumerate(approved["DirectoryManifest"]):
                    intent = next_boundary()
                    self.assertEqual(intent["DirectorySteps"], 2 * index + 1)
                    self.assertTrue(Path(folder["Path"]).is_dir())
                    interrupted = stage_process("remove-directory-only")
                    self.assertEqual(interrupted.returncode, 0, interrupted.stderr)
                    self.assertFalse(Path(folder["Path"]).exists())
                    pending = reviewed_status()
                    self.assertEqual(pending.returncode, 0, pending.stderr)
                    expected_state = ("root absent with recorded intent" if index == len(approved["DirectoryManifest"]) - 1
                                      else "absent with recorded intent")
                    self.assertEqual(json.loads(pending.stdout)["FixtureState"], expected_state)
                    boundary = next_boundary()
                    self.assertEqual(boundary["DirectorySteps"], 2 * (index + 1))
                    self.assertFalse(Path(folder["Path"]).exists())
                self.assertFalse(temporary_root.exists())
                self.assertFalse(temporary_target.exists())
                self.assertEqual(next_boundary()["Phase"], "completed")
                frozen = {f.name: (f.stat().st_ino, f.stat().st_mtime_ns, f.read_bytes()) for f in temporary_log.iterdir()}
                self.assertEqual(next_boundary()["Phase"], "completed")
                self.assertEqual(frozen, {f.name: (f.stat().st_ino, f.stat().st_mtime_ns, f.read_bytes())
                                          for f in temporary_log.iterdir()})
                print(f"RS_INTEGRATED_RECOVERY=1 CANDIDATE_SHA256={candidate_hash} "
                      f"EVIDENCE_SHA256={approved['EvidenceSha256']}", flush=True)
                print("RS_INTERRUPTED_REMOVALS_RECONCILED=1", flush=True)
                def render_coordinator(prefix, render_env=renderer_env):
                    coordinator_root = external_path / f"{prefix}-fixture"
                    coordinator_root.mkdir()
                    coordinator_target = external_path / f"{prefix}-target"
                    coordinator_target.mkdir()
                    coordinator_link = coordinator_root / "link"
                    coordinator_backup = external_path / f"{prefix}-backup"
                    coordinator_fixture_env = dict(env, RS_TEST_LINK=str(coordinator_link),
                                                   RS_TEST_TARGET=str(coordinator_target))
                    made_coordinator = subprocess.run(created.args, capture_output=True, text=True,
                                                      env=coordinator_fixture_env)
                    self.assertEqual(made_coordinator.returncode, 0, made_coordinator.stderr)
                    coordinator_target.rmdir()
                    coordinator_probe = external_path / f"{prefix}-inspect.ps1"
                    coordinator_payload = base64.b64encode(json.dumps({"junction_path": str(coordinator_link)}).encode()).decode()
                    coordinator_probe.write_text(template.replace("$payload = '" + MARKER + "'",
                                                                  "$payload = '" + coordinator_payload + "'"), encoding="utf-8")
                    inspected_coordinator = subprocess.run(run.args, capture_output=True, text=True,
                                                           env=dict(coordinator_fixture_env, RS_TEST_SCRIPT=str(coordinator_probe)))
                    self.assertEqual(inspected_coordinator.returncode, 0, inspected_coordinator.stderr)
                    coordinator_observed = json.loads(inspected_coordinator.stdout)
                    (coordinator_root / "nested").mkdir()
                    for relative, content in file_bytes.items():
                        (coordinator_root / relative).write_bytes(content)
                    coordinator_info = coordinator_root.stat()
                    coordinator_chain = {
                        "paths": backup_chain["paths"] + [str(coordinator_root)],
                        "volumes": backup_chain["volumes"] + [str(coordinator_info.st_dev & 0xffffffff)],
                        "ids": backup_chain["ids"] + [str(coordinator_info.st_ino)],
                    }
                    coordinator_data = {
                        "junction_path": str(coordinator_link),
                        "approved": {"volume": str(coordinator_observed["Volume"]),
                                     "file_id": str(coordinator_observed["FileId"]),
                                     "target": coordinator_observed["SubstituteName"], "entries": []},
                        "preview": {"fixture_path": str(coordinator_root), "target_path": str(coordinator_target),
                                    "backup_path": str(coordinator_backup), "fixture_chain": coordinator_chain,
                                    "fixture_entries": inventory_tree(coordinator_root, coordinator_root),
                                    "junction_parent_chain": coordinator_chain, "target_parent_chain": backup_chain,
                                    "backup_parent_chain": backup_chain},
                    }
                    coordinator_script = external_path / f"{prefix}-preview.ps1"
                    coordinator_render_env = dict(render_env, RS_TEST_OUTPUT=str(coordinator_script),
                                                  **evidence_variables(coordinator_data))
                    coordinator_render = subprocess.run(render_command, capture_output=True, text=True,
                                                        env=coordinator_render_env)
                    self.assertEqual(coordinator_render.returncode, 0, coordinator_render.stderr)
                    coordinator_info = json.loads(coordinator_render.stdout)
                    coordinator_env = dict(preview_env, RS_TEST_SCRIPT=str(coordinator_script),
                                           RS_SCRIPT_HASH=coordinator_info["Sha256"],
                                           RS_EVIDENCE_HASH=coordinator_info["EvidenceSha256"])
                    return coordinator_root, coordinator_target, coordinator_backup, coordinator_env

                def anchored_content(path):
                    lines = path.read_bytes().splitlines()
                    self.assertEqual(lines[0], b"RSJUNCTION-ANCHOR-1")
                    payload = base64.b64decode(lines[4], validate=True)
                    self.assertEqual(hashlib.sha256(payload).hexdigest(), lines[3].decode())
                    return payload.decode("utf-8")

                ordered_files = sorted(file_bytes)
                fresh_root, fresh_target, fresh_backup, fresh_env = render_coordinator("uninterrupted")
                # The detached junction is an ordinary sibling of nested.
                # Equal depths sort by relative path before the fixture root.
                removal_order = (fresh_root / "link", fresh_root / "nested", fresh_root)
                self.assertFalse(os.path.lexists(fresh_backup))
                security_probe = """
                    $ErrorActionPreference='Stop'
                    $null = . $env:RS_TEST_SCRIPT -WhatIf
                    $audit = [RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                    try {
                        foreach ($path in (ConvertFrom-Json $env:RS_EXPECTED_FILES)) {
                            (Get-Acl -LiteralPath $path -Audit).GetSecurityDescriptorSddlForm(
                                [System.Security.AccessControl.AccessControlSections]::All)
                        }
                    } finally { $audit.Dispose() }
                """
                expected = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", security_probe],
                    env=dict(fresh_env, RS_EXPECTED_FILES=json.dumps([str(fresh_root / f) for f in ordered_files])),
                    capture_output=True, text=True,
                )
                self.assertEqual(expected.returncode, 0, expected.stderr)
                descriptors = expected.stdout.splitlines()
                self.assertEqual(len(descriptors), len(ordered_files))
                def recovery_command(mode):
                    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"""
                        $ErrorActionPreference='Stop'
                        $null = . $env:RS_TEST_SCRIPT {mode}
                        Invoke-ReviewedRecovery $env:RS_SCRIPT_HASH $env:RS_EVIDENCE_HASH | ConvertTo-Json -Compress
                    """]

                def invoke_coordinator(environment, mode):
                    result = subprocess.run(recovery_command(mode), env=environment, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(report["ScriptSha256"], environment["RS_SCRIPT_HASH"])
                    self.assertEqual(report["EvidenceSha256"], environment["RS_EVIDENCE_HASH"])
                    return report

                self.assertFalse(os.path.lexists(fresh_backup))
                for mode in ("-WhatIf", "-RecoveryStatus"):
                    report = invoke_coordinator(fresh_env, mode)
                    self.assertEqual(report["Phase"], "completed")
                    self.assertEqual(report["VerifiedCopies"], len(ordered_files))
                    self.assertEqual(report["Sequence"], 8)
                    self.assertEqual(report["DirectoryCount"], len(removal_order))
                    self.assertEqual(report["DirectorySteps"], 2 * len(removal_order))
                    self.assertFalse(os.path.lexists(fresh_root))
                    self.assertNotIn(fresh_root.name, os.listdir(external_path))
                    self.assertFalse(os.path.lexists(fresh_target))
                    self.assertEqual(read_sentinel(), sentinel_snapshot)
                    phases = ["prepared", "detached", "backup-verified", "backup-verified",
                              "removal-intent", "original-removed", "removal-intent", "original-removed", "completed"]
                    for sequence, phase in enumerate(phases):
                        name = "prepared-anchor" + (f".{sequence:06d}" if sequence else "")
                        header = anchored_content(fresh_backup / name).splitlines()
                        self.assertEqual(header[2:4], [f"sequence={sequence}", f"phase={phase}"])
                    for index, relative in enumerate(ordered_files, 1):
                        artifact = fresh_backup / f"file-{index:06d}.bin"
                        self.assertEqual(artifact.read_bytes(), file_bytes[relative])
                        security = artifact.with_suffix(".security")
                        self.assertEqual(security.read_bytes(), descriptors[index - 1].encode("utf-8"))
                    for step in range(1, 2 * len(removal_order) + 1):
                        fields = anchored_content(fresh_backup / f"directory.{step:06d}").split(":")
                        action = "intent" if step % 2 else "removed"
                        self.assertEqual(fields[2:4], [str(step), action])
                        self.assertEqual(base64.b64decode(fields[-1]).decode(), str(removal_order[(step - 1) // 2]))
                    if mode == "-WhatIf":
                        saved_artifacts = retained_snapshot(fresh_backup)
                    else:
                        self.assertEqual(saved_artifacts, retained_snapshot(fresh_backup))
                print("RS_UNINTERRUPTED_RECOVERY=1", flush=True)

                coordinator_root, coordinator_target, coordinator_backup, coordinator_env = render_coordinator("coordinator")
                coordinator_link = coordinator_root / "link"
                coordinator_command = recovery_command("-RecoveryStatus")
                # End the first process immediately after preparation. The next
                # process must recover identities from the durable records alone.
                prepare_command = coordinator_command[:-1] + ["""
                  $ErrorActionPreference='Stop'
                  $null = . $env:RS_TEST_SCRIPT -WhatIf
                  $audit = [RigsmithJunctionInspection]::BeginAuditPrivilegeScope()
                  try { $null = New-PreparedRecovery $env:RS_SCRIPT_HASH $env:RS_EVIDENCE_HASH }
                  finally { $audit.Dispose() }
                  Get-RecoveryHistory | ConvertTo-Json -Compress
                """]
                prepared = subprocess.run(prepare_command, capture_output=True, text=True, env=coordinator_env)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                status = json.loads(prepared.stdout)
                self.assertEqual((status["Phase"], status["FixtureState"]), ("prepared", "attached"))
                self.assertTrue(coordinator_link.is_junction())
                self.assertEqual(read_sentinel(), sentinel_snapshot)

                # Each launch receives only the script and reviewed hashes. Stop
                # at the first durable removal intent before resuming the loop.
                advance_command = coordinator_command[:-1] + ["""
                  $ErrorActionPreference='Stop'
                  $null = . $env:RS_TEST_SCRIPT -RecoveryStatus
                  $null = Get-RecoveryHistory -Advance -ReviewedScriptHash $env:RS_SCRIPT_HASH -ReviewedEvidenceHash $env:RS_EVIDENCE_HASH
                  Get-RecoveryHistory | ConvertTo-Json -Compress
                """]
                checkpoints = [
                    ("detached", 0, 1),
                    ("backup-verified", len(file_bytes), len(file_bytes)),
                    ("removal-intent", len(file_bytes), 1),
                ]
                for phase, copies, records in checkpoints:
                    with self.subTest(phase=phase, copies=copies):
                        advanced = subprocess.run(advance_command, capture_output=True, text=True, env=coordinator_env)
                        self.assertEqual(advanced.returncode, 0, advanced.stderr)
                        previous = status
                        status = json.loads(advanced.stdout)
                        self.assertEqual(status["Sequence"], previous["Sequence"] + records)
                        self.assertEqual((status["Phase"], status["VerifiedCopies"]), (phase, copies))
                        self.assertFalse(coordinator_link.is_junction())
                        self.assertFalse(coordinator_target.exists())
                        for relative, content in file_bytes.items():
                            self.assertEqual((coordinator_root / relative).read_bytes(), content)
                        self.assertEqual(read_sentinel(), sentinel_snapshot)
                # A removal intent authorizes exactly one original. Check the
                # remaining inventory before launching the next process.
                for removed in range(1, len(ordered_files) + 1):
                    if removed > 1:
                        intent = subprocess.run(advance_command, capture_output=True, text=True, env=coordinator_env)
                        self.assertEqual(intent.returncode, 0, intent.stderr)
                        self.assertEqual(json.loads(intent.stdout)["Phase"], "removal-intent")
                    removal = subprocess.run(advance_command, capture_output=True, text=True, env=coordinator_env)
                    self.assertEqual(removal.returncode, 0, removal.stderr)
                    status = json.loads(removal.stdout)
                    self.assertEqual(status["Phase"], "original-removed")
                    self.assertEqual(status["DirectorySteps"], 0)
                    for index, relative in enumerate(ordered_files, 1):
                        source = coordinator_root / relative
                        if index <= removed:
                            self.assertFalse(os.path.lexists(source))
                        else:
                            self.assertEqual(source.read_bytes(), file_bytes[relative])
                        copy = coordinator_backup / f"file-{index:06d}.bin"
                        self.assertEqual(copy.read_bytes(), file_bytes[relative])
                    self.assertEqual(read_sentinel(), sentinel_snapshot)

                # Directory records have their own counter. Restart after both
                # intent and removal, including the gap before final completion.
                directory_steps = 2 * status["DirectoryCount"]
                self.assertGreaterEqual(directory_steps, 4)
                file_sequence = status["Sequence"]
                for step in range(1, directory_steps + 1):
                    directory_run = subprocess.run(advance_command, capture_output=True, text=True, env=coordinator_env)
                    self.assertEqual(directory_run.returncode, 0, directory_run.stderr)
                    status = json.loads(directory_run.stdout)
                    self.assertEqual(status["Sequence"], file_sequence)
                    self.assertEqual(status["DirectorySteps"], step)
                    self.assertEqual(os.path.lexists(coordinator_root), step < directory_steps)
                    self.assertFalse(os.path.lexists(coordinator_target))
                    self.assertEqual(read_sentinel(), sentinel_snapshot)
                self.assertEqual(status["Phase"], "original-removed")
                coordinator_run = subprocess.run(coordinator_command, capture_output=True, text=True, env=coordinator_env)
                self.assertEqual(coordinator_run.returncode, 0, coordinator_run.stderr)
                self.assertEqual(json.loads(coordinator_run.stdout)["Phase"], "completed")
                self.assertFalse(coordinator_root.exists())
                self.assertFalse(coordinator_target.exists())
                for index, relative in enumerate(sorted(file_bytes), 1):
                    self.assertEqual((coordinator_backup / f"file-{index:06d}.bin").read_bytes(), file_bytes[relative])
                    self.assertTrue((coordinator_backup / f"file-{index:06d}.security").is_file())
                coordinator_saved = retained_snapshot(coordinator_backup)
                # Completed replay uses status only because the fixture no longer exists.
                coordinator_repeat = subprocess.run(coordinator_command, capture_output=True, text=True,
                                                    env=coordinator_env)
                self.assertEqual(coordinator_repeat.returncode, 0, coordinator_repeat.stderr)
                self.assertEqual(json.loads(coordinator_repeat.stdout)["Phase"], "completed")
                self.assertEqual(coordinator_saved, retained_snapshot(coordinator_backup))
                self.assertEqual(read_sentinel(), sentinel_snapshot)
                # Once the root is gone, never accept an absent record or an
                # identical copy with a new identity as evidence of completion.
                def reject_incomplete_replay(reason):
                    before = retained_snapshot(coordinator_backup)
                    refused = subprocess.run(coordinator_command, capture_output=True, text=True, env=coordinator_env)
                    self.assertNotEqual(refused.returncode, 0, refused.stdout)
                    diagnostic = " ".join(refused.stderr.split())
                    self.assertIn(reason, diagnostic)
                    self.assertIn("LastVerified=unverified", diagnostic)
                    self.assertEqual(retained_snapshot(coordinator_backup), before)
                    self.assertFalse(os.path.lexists(coordinator_root))
                    self.assertFalse(os.path.lexists(coordinator_target))
                    self.assertEqual(read_sentinel(), sentinel_snapshot)

                for name in ("file-000001.bin", "file-000002.security"):
                    verify_retained_identity(coordinator_backup / name, reject_incomplete_replay)
                coordinator_root.mkdir()
                replacement_id = coordinator_root.stat().st_ino
                replacement_file = coordinator_root / "replacement.txt"
                replacement_file.write_bytes(b"unrelated replacement")
                recreated = subprocess.run(coordinator_command, capture_output=True, text=True, env=coordinator_env)
                self.assertNotEqual(recreated.returncode, 0, recreated.stdout)
                diagnostic = " ".join(recreated.stderr.split())
                self.assertIn("Removed fixture reappeared.", diagnostic)
                self.assertIn("LastVerified=completed", diagnostic)
                self.assertEqual(coordinator_root.stat().st_ino, replacement_id)
                self.assertEqual(replacement_file.read_bytes(), b"unrelated replacement")
                self.assertEqual(coordinator_saved, retained_snapshot(coordinator_backup))
                self.assertEqual(read_sentinel(), sentinel_snapshot)
                print("RS_COORDINATED_RECOVERY=1", flush=True)

                # The recovery children exit without unwinding the helper or
                # acknowledging the first backup. Never modify a released script.
                for boundary in ("security", "partial", "unpublished"):
                    with self.subTest(backup_interruption=boundary):
                        tools = external_path / boundary
                        tools.mkdir()
                        private_renderer = tools / renderer.name
                        private_renderer.write_bytes(renderer.read_bytes())
                        instrumented = interrupt_first_backup(TEMPLATE.read_bytes(), boundary)
                        (tools / TEMPLATE.name).write_bytes(instrumented)
                        render_env = dict(renderer_env, RS_TEST_RENDERER=str(private_renderer),
                                          RS_TEMPLATE_HASH=hashlib.sha256(instrumented).hexdigest())
                        root, target, backup, launch = render_coordinator(boundary, render_env)
                        original_ids = {name: (root / name).stat().st_ino for name in ordered_files}
                        interrupted = subprocess.run(recovery_command("-WhatIf"), capture_output=True,
                                                     text=True, env=launch)
                        self.assertEqual(interrupted.returncode, 73, (interrupted.stdout, interrupted.stderr))
                        saved = retained_snapshot(backup)
                        names = {"prepared-anchor", "prepared-anchor.000001", "file-000001.security"}
                        self.assertTrue(saved["file-000001.security"][2])
                        if boundary != "security":
                            names.add("file-000001.bin")
                            content = file_bytes[ordered_files[0]]
                            expected_copy = content[:1] if boundary == "partial" else content
                            self.assertEqual(saved["file-000001.bin"][2], expected_copy)
                        self.assertEqual(set(saved), names)
                        self.assertIn("phase=detached", anchored_content(backup / "prepared-anchor.000001").splitlines())
                        refused = subprocess.run(coordinator_command, capture_output=True, text=True, env=launch)
                        self.assertNotEqual(refused.returncode, 0, refused.stdout)
                        self.assert_powershell_error("Unexpected recovery artifact or gap", refused.stderr)
                        self.assertEqual(retained_snapshot(backup), saved)
                        for relative, data in file_bytes.items():
                            self.assertEqual((root / relative).stat().st_ino, original_ids[relative])
                            self.assertEqual((root / relative).read_bytes(), data)
                        self.assertTrue((root / "link").is_dir())
                        self.assertFalse((root / "link").is_junction())
                        self.assertFalse(os.path.lexists(target))
                        self.assertEqual(read_sentinel(), sentinel_snapshot)
                print("RS_UNPUBLISHED_BACKUPS_REJECTED=1", flush=True)
            else:
                self.assertTrue(temporary_link.lstat().st_file_attributes & 0x400)
                self.assertEqual(sorted(f.name for f in temporary_log.iterdir()), ["prepared-anchor"])
                temporary_link.rmdir()
            link.rmdir()


if __name__ == "__main__":
    unittest.main()
