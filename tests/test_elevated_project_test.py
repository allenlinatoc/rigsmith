"""Exercise the project test picker with inert process doubles and no UAC."""

import base64
import hashlib
import os
import re
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "tools/scripts/Invoke-ProjectTestAsAdmin.ps1"
STARTUP = LAUNCHER.with_name("ProjectTestStartup.txt")
MENU = ROOT / "tests/admin"


PARSER = r"""
$ErrorActionPreference = 'Stop'
$PSModuleAutoLoadingPreference = 'None'
foreach ($source in $env:TEST_STARTUP_PATH, $env:TEST_LAUNCHER_PATH) {
    $tokens = $null
    $errors = $null
    $tree = [Management.Automation.Language.Parser]::ParseFile(
        $source, [ref]$tokens, [ref]$errors)
    if ($errors) { throw ($errors -join "\n") }
    foreach ($statement in $tree.EndBlock.Statements) {
        if ($statement -is [Management.Automation.Language.FunctionDefinitionAst]) {
            . ([scriptblock]::Create($statement.Extent.Text))
        }
        if ($statement -is [Management.Automation.Language.AssignmentStatementAst] -and
            $statement.Left.Extent.Text -match '^\$(script:)?(systemHost|componentHost|hostHash|root|menuIdentity|folder|catalog|pins)$') {
            . ([scriptblock]::Create($statement.Extent.Text))
        }
    }
}
"""


DOUBLES = r"""
function Write-Host {}
function Write-Warning {}
function Write-Error {}
function Assert-Startup {
    if ($scenario -eq 'startup') { throw 'wrong checkout' }
}
function Test-Administrator { return $scenario -notlike 'ordinary*' }
function Invoke-Elevation {
    $script:prompts++
    if ($scenario -eq 'ordinary-decline') { return 124 }
    if ($scenario -eq 'ordinary-error') { return 122 }
    return 32007
}
function Get-VerifiedMenu {
    $script:checks++
    if ($scenario -eq 'empty') { return }
    if ($scenario -eq 'unsafe') { throw 'bad ancestor' }
    $first = [pscustomobject]@{
        Name='01-Success.ps1'; Description='success'; Identity='A'; Bytes=[byte[]](1,2)
    }
    $second = [pscustomobject]@{
        Name='02-Failure.ps1'; Description='failure'; Identity='B'; Bytes=[byte[]](3,4)
    }
    if ($script:checks -gt 1) {
        switch ($scenario) {
            'ancestor' { throw 'ancestor replaced' }
            'target' { $first.Identity = 'C' }
            'bytes' { $first.Bytes[0] = 9 }
            'menu' { return $first }
        }
    }
    return $first, $second
}
function Read-Choice {
    if (++$script:reads -gt 1) { throw 'retried input' }
    return $choice
}
function Invoke-SelectedTest($Entry) {
    if ($scenario -eq 'launch') { throw 'child failed to start' }
    $script:starts += $Entry.Identity
    $script:count = 1
    $script:testExit = $script:expected
    if ($Entry.Identity -eq 'A') { return 0 }
    return 7
}
function Close-Resources {
    $script:closes++
    if ($scenario -eq 'cleanup') { throw 'cleanup failed' }
}
function Check-Run($scenario, $choice, $expected, $requests, $selected, $inputs) {
    $script:prompts = $script:checks = $script:reads = $script:closes = 0
    $script:starts = @()
    $result = Invoke-ProjectTest @args
    if ($result -isnot [int] -or $result -ne $expected -or
        $script:prompts -ne $requests -or $script:reads -ne $inputs -or
        ($script:starts -join ',') -cne $selected -or
        ($inputs -and $script:closes -ne 1)) {
        throw "$scenario [$choice] result=$result requests=$script:prompts reads=$script:reads starts=$script:starts cleanup=$script:closes"
    }
}
"""


@unittest.skipUnless(os.name == "nt", "Windows PowerShell 5.1 required")
class ElevatedProjectTest(unittest.TestCase):
    def require_reviewed_checkout(self) -> None:
        if str(ROOT) != r"C:\vscode\rigsmith":
            self.skipTest("host and file identities belong to the reviewed checkout")

    def test_reviewed_scripts_match_launcher(self) -> None:
        launcher = LAUNCHER.read_text(encoding="utf-8-sig")
        usage = (ROOT / "docs" / "guides" / "windows-test.md").read_text(encoding="utf-8")
        for path in (STARTUP, LAUNCHER):
            digest = hashlib.sha256(path.read_bytes()).hexdigest().upper()
            self.assertIn(f"'{digest}'", usage)
        self.assertIn(hashlib.sha256(STARTUP.read_bytes()).hexdigest(), launcher.lower())
        for name, status in (("01-Success.ps1", 0), ("02-Failure.ps1", 7)):
            with self.subTest(name=name):
                content = (MENU / name).read_bytes()
                self.assertIn(name, launcher)
                self.assertIn(hashlib.sha256(content).hexdigest(), launcher.lower())
                self.assertRegex(content.decode("utf-8-sig"), rf"(?m)^exit {status}\s*$")

    def run_checks(self, checks: str) -> None:
        script = PARSER + checks + "\n[Console]::WriteLine('checks passed')"
        host = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run(
            [str(host), "-NoProfile", "-NonInteractive", "-EncodedCommand",
             base64.b64encode(script.encode("utf-16le")).decode("ascii")],
            env={**os.environ, "TEST_LAUNCHER_PATH": str(LAUNCHER),
                 "TEST_STARTUP_PATH": str(STARTUP), "PSModulePath": ""},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            cwd=ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b"checks passed", result.stdout)

    def test_encoded_startup_refuses_before_picker(self) -> None:
        self.require_reviewed_checkout()
        host = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
        body = STARTUP.read_bytes().decode("ascii")
        self.assertNotEqual(hashlib.sha256(LAUNCHER.read_bytes()).hexdigest(), "0" * 64)
        digest = hashlib.sha256(STARTUP.read_bytes()).hexdigest().upper()
        for suffix, reason in (
            ("", b"Changed file:"),
            (" # extra", b"Unexpected arguments"),
            (" # -File test.ps1", b"Unexpected arguments"),
        ):
            with self.subTest(suffix=suffix):
                header = (
                    f"$reviewedHash='{'0' * 64}';"
                    f"$startupHash='{digest}';$afterConsent=$false;"
                )
                code = (header + body + suffix).encode("utf-16le")
                result = subprocess.run(
                    [str(host), "-NoProfile", "-EncodedCommand",
                     base64.b64encode(code).decode("ascii")],
                    cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                    env={**os.environ, "PSModulePath": ""},
                )
                self.assertEqual(result.returncode, 121, result.stderr)
                self.assertIn(reason, result.stderr)

    def test_consent_directory_is_restored_only_for_known_locations(self) -> None:
        self.require_reviewed_checkout()
        self.run_checks(r"""
            $system = 'C:\Windows\System32'
            foreach ($native in $root, $system) {
                foreach ($shell in $root, $system) {
                    Assert-StartDirectory $true $native $shell
                }
            }
            Assert-StartDirectory $false $root $root
            Assert-StartDirectory $true 'C:\WINDOWS\system32' $root
            Assert-StartDirectory $true $root 'C:\WINDOWS\system32'
            foreach ($other in $system, "$root-copy", "$root\tests", 'C:\', 'C:\Windows') {
                try { Assert-StartDirectory $false $other $root } catch { continue }
                throw 'ordinary directory accepted'
            }
            foreach ($other in "$root-copy", "$root\tests", 'C:\', 'C:\Windows') {
                try { Assert-StartDirectory $true $root $other } catch { continue }
                throw 'unexpected consent directory accepted'
            }
            [Environment]::CurrentDirectory = $system
            $null = $ExecutionContext.SessionState.Path.SetLocation($system)
            Restore-CheckoutDirectory
            if ($PWD.Path -cne $root -or [Environment]::CurrentDirectory -cne $root) {
                throw 'checkout restoration failed'
            }
        """)

    def test_fixed_child_commands_with_process_double(self) -> None:
        self.require_reviewed_checkout()
        self.run_checks(r"""
            $script:pinApi = New-PinApi
            $startupBody = [IO.File]::ReadAllText($env:TEST_STARTUP_PATH)
            $reviewedHash = Get-Digest ([IO.File]::ReadAllBytes($env:TEST_LAUNCHER_PATH))
            $calls = [Collections.Generic.List[object]]::new()
            function Invoke-Child([string]$Command, [bool]$Elevate) {
                $calls.Add([pscustomobject]@{
                    Text = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($Command))
                    Elevated = $Elevate
                })
                return 7
            }
            try {
                $menu = @(Get-VerifiedMenu)
                $null = Invoke-Elevation
                if ($calls.Count -ne 1 -or !$calls[0].Elevated -or
                    $calls[0].Text -cne (Get-StartupText $true) -or
                    $calls[0].Text.Length -gt 12000) { throw 'unexpected elevation request' }
                foreach ($entry in $menu) {
                    $null = Invoke-SelectedTest $entry
                    $last = $calls[-1]
                    if ($last.Elevated -or $last.Text -cne [Text.Encoding]::ASCII.GetString($entry.Bytes)) {
                        throw 'wrong child payload'
                    }
                }
                if ($calls.Count -ne 3) { throw 'unexpected child count' }
            } finally { Close-Resources }
        """)

    def test_wait_and_dispose_on_success_and_failure(self) -> None:
        self.run_checks(r"""
            class WorkerDouble {
                [int] $ExitCode = 7
                [int] $Waits
                [bool] $Closed
                [bool] $HasExited
                [string] $Mode
                [IO.StringReader] $StandardOutput = [IO.StringReader]::new("Reviewed deliberate failure test" + [Environment]::NewLine)
                [void] WaitForExit() {
                    $this.Waits++
                    if ($this.Mode -in 'normal','race') { $this.HasExited = $true }
                    if ($this.Mode -ne 'normal') { throw 'wait failed' }
                }
                [bool] WaitForExit([int]$timeout) {
                    $this.HasExited = $true
                    return $true
                }
                [void] Kill() {
                    if ($this.Mode -eq 'denied') { throw 'denied' }
                    $this.HasExited = $true
                }
                [void] Dispose() { $this.Closed = $true }
            }
            Set-Selection 2
            function Start-OwnedProcess($StartInfo) {
                if ($StartInfo.FileName -cne $systemHost -or $StartInfo.WorkingDirectory -cne $root -or
                    $StartInfo.Arguments -cne '-NoProfile -EncodedCommand AA==' -or
                    $StartInfo.UseShellExecute -ne $admin -or
                    ($admin -and $StartInfo.Verb -cne 'runas')) { throw 'unexpected process' }
                return $worker
            }
            foreach ($admin in $true, $false) {
                foreach ($mode in 'normal','race','wait','interrupt','denied') {
                    $worker = [WorkerDouble]::new()
                    $worker.Mode = $mode
                    $script:cleanupFailed = $false
                    try { $code = Invoke-Child 'AA==' $admin } catch { $code = 123 }
                    if (!$admin -and $mode -eq 'denied') {
                        if (!$script:cleanupFailed -or $worker.Closed -or $worker.HasExited) { throw 'lost ownership' }
                    } elseif (!$worker.HasExited -or !$worker.Closed -or $code -ne 7 -or $worker.Waits -ne 1) {
                        throw "child lifecycle mismatch $mode $admin $code"
                    }
                }
            }
        """)

    def test_real_inert_output(self) -> None:
        self.require_reviewed_checkout()
        self.run_checks(r"""
            function Start-OwnedProcess($StartInfo) {
                if ($StartInfo.UseShellExecute) { throw 'unexpected elevation' }
                $script:process = [Diagnostics.Process]::Start($StartInfo)
                $script:pidSeen = $script:process.Id
                return $script:process
            }
            foreach ($number in 1,2) {
                Set-Selection $number
                $payload = "[Console]::WriteLine('$script:marker'); exit $script:expected"
                $result = Invoke-Child (ConvertTo-Command $payload) $false
                if ($result -ne $script:expected -or $script:count -ne 1) { throw 'capture failed' }
                try { $live = [Diagnostics.Process]::GetProcessById($script:pidSeen) }
                catch [ArgumentException] { continue }
                if (!$live.HasExited) { throw 'surviving worker' }
            }
            foreach ($bad in 'exit 0', "[Console]::WriteLine('Reviewed success test'); exit 7",
                "[Console]::WriteLine('Reviewed deliberate failure testReviewed deliberate failure test'); exit 7") {
                if ((Invoke-Child (ConvertTo-Command $bad) $false) -ne 121) { throw 'bad marker' }
            }
            foreach ($bad in 0,7,31007,32000,33007) {
                if ((Read-Report $bad) -ne 121) { throw 'bad report' }
            }
            if ((Read-Report 41000) -ne 123 -or $script:testExit -ne 0) { throw 'lost outcome' }
        """)

    def test_console_filter_accepts_every_reviewed_stage(self) -> None:
        usage = (ROOT / "docs" / "guides" / "windows-test.md").read_text(encoding="utf-8")
        pattern = re.search(r"\$line -cmatch '([^']+Refused at [^']+)'", usage)
        self.assertIsNotNone(pattern)
        stages = re.findall(r"(?m)^\s*(601\d\d) = '([^']+)'", LAUNCHER.read_text(encoding="utf-8-sig"))
        self.assertEqual(len(stages), 10)
        for code, description in stages:
            self.assertRegex(f"Refused at {code} - {description}", pattern.group(1))
        self.assertNotRegex("Refused at 60111 - unknown", pattern.group(1))

    def test_consent_refusals_preserve_stage_and_public_exit(self) -> None:
        self.run_checks(DOUBLES + r"""
            $afterConsent = $true
            Check-Run startup 1 60107 0 '' 0
            Check-Run unsafe 1 60108 0 '' 0
            Check-Run elevated x 60109 0 '' 1
            Check-Run target 1 60110 0 '' 1
            foreach ($packet in 60101..60110) {
                if ((Read-Report $packet) -ne 121 -or $script:selection) { throw 'unsafe report' }
            }
        """)

    def test_startup_and_consent(self) -> None:
        self.run_checks(DOUBLES + r"""
            Check-Run ordinary 1 7 1 '' 0
            $afterConsent = $true
            Check-Run elevated 1 31000 0 A 1
            Check-Run elevated 2 32007 0 B 1
            Check-Run cleanup 2 42007 0 B 1
            Check-Run launch 2 52122 0 '' 1
            $afterConsent = $false
            Check-Run ordinary-decline 1 124 1 '' 0
            Check-Run ordinary-error 1 122 1 '' 0
            Check-Run startup 1 121 0 '' 0
            Check-Run unsafe 1 121 0 '' 0
            Check-Run empty 1 121 0 '' 0
            foreach ($extra in 'command', '-Worker', '-File', '-Command', 'tests/admin/01-Success.ps1') {
                Check-Run ordinary 1 121 0 '' 0 $extra
            }
        """)

    def test_preflight_identity_and_host(self) -> None:
        self.require_reviewed_checkout()
        self.run_checks(r"""
            $script:pinApi = New-PinApi
            try {
                Assert-Host
                $pin = Open-PinnedFile $env:TEST_LAUNCHER_PATH
                try {
                    $identity = $pin.Identity
                    $digest = Get-Digest $pin.Bytes
                } finally { Close-PinnedFile $pin }
                if (![IO.File]::ReadAllText($env:TEST_STARTUP_PATH).Contains($identity)) {
                    throw 'launcher identity changed'
                }
                $null = Get-VerifiedFile $env:TEST_LAUNCHER_PATH $digest $identity
                foreach ($changed in ('X' + $identity), ($identity + 'X')) {
                    try { $null = Get-VerifiedFile $env:TEST_LAUNCHER_PATH $digest $changed }
                    catch {
                        if ($_.Exception.Message -like 'Changed file or ancestor:*') { continue }
                        throw
                    }
                    throw 'accepted replacement'
                }
            } finally { Close-Resources }
        """)

    def test_real_menu_and_changed_digest(self) -> None:
        self.require_reviewed_checkout()
        self.run_checks(r"""
            $script:pinApi = New-PinApi
            $script:pins = [Collections.Generic.List[object]]::new()
            try {
                $items = @(Get-VerifiedMenu)
                if (($items.Name -join ',') -cne '01-Success.ps1,02-Failure.ps1') {
                    throw 'unexpected menu or order'
                }
                $catalog[0].Hash = '0' * 64
                try { $null = Get-VerifiedMenu } catch { $refused = $true }
                if (!$refused) { throw 'accepted changed digest' }
            } finally {
                Close-Resources
            }
        """)

    def test_host_identity(self) -> None:
        self.run_checks(r"""
            function Get-VerifiedFile($Path, $Digest) {
                if ($Digest -ne $hostHash) { throw 'incorrect digest' }
                if ($Path -ceq $systemHost) { return [pscustomobject]@{Identity='one/id/'} }
                if ($Path -ceq $componentHost) { return [pscustomobject]@{Identity="two/$leaf/"} }
                throw 'unknown host'
            }
            $leaf = 'id'
            $null = Assert-Host
            $leaf = 'replacement'
            try { $null = Assert-Host } catch { $refused = $true }
            if (!$refused) { throw 'accepted host replacement' }
        """)

    def test_one_selection_and_shutdown(self) -> None:
        before = hashlib.sha256(STARTUP.read_bytes()).digest()
        self.run_checks(DOUBLES + r"""
            Check-Run elevated 1 0 0 A 1
            Check-Run elevated 2 7 0 B 1
            Check-Run launch 1 122 0 '' 1
            Check-Run cleanup 1 123 0 A 1
            foreach ($change in 'bytes', 'target', 'ancestor', 'menu') {
                Check-Run $change 1 121 0 '' 1
            }
        """)
        self.assertEqual(hashlib.sha256(STARTUP.read_bytes()).digest(), before)

    def test_rejects_paths_and_commands_at_picker(self) -> None:
        self.run_checks(DOUBLES + r"""
            foreach ($cancel in $null, '', '0') {
                Check-Run elevated $cancel 120 0 '' 1
            }
            foreach ($invalid in '3', '-1', '1;exit', '1 2', '../test.ps1', 'C:\test.ps1',
                'C:test.ps1', 'test.ps1:data', '\\server\share', '\\?\C:\test.ps1',
                '*.ps1', 'admin-other\test.ps1', 'nested\test.ps1', 'test.cmd', 'unknown.ps1') {
                Check-Run elevated $invalid 121 0 '' 1
            }
        """)

    def test_pin_reads_only_canonical_file_and_releases_handles(self) -> None:
        self.run_checks(r"""
            $script:pinApi = New-PinApi
            $path = $env:TEST_LAUNCHER_PATH
            $pin = Open-PinnedFile $path
            try {
                if (!$pin.Identity -or ![Linq.Enumerable]::SequenceEqual(
                    $pin.Bytes, [IO.File]::ReadAllBytes($path))) { throw 'wrong bytes' }
            } finally {
                Close-PinnedFile $pin
            }
            foreach ($handle in $pin.Handles) {
                if (!$handle.IsClosed) { throw 'open handle' }
            }
            foreach ($bad in 'C:test.ps1', '\\server\share', '\\?\C:\test.ps1',
                "$path*:data", "${path}:foo", "$path[0]", "$path*", "$path.:data",
                'C:\folder\..\test.ps1', 'C:\folder.\test.ps1') {
                try { $unexpected = Open-PinnedFile $bad }
                catch {
                    if ($_.Exception.Message -like 'Invalid local path:*') { continue }
                    throw
                }
                Close-PinnedFile $unexpected
                throw "accepted $bad"
            }
        """)

    def test_reparse_and_hard_link_refusal_before_read(self) -> None:
        self.run_checks(r"""
            class TestHandle : IDisposable {
                [bool] $IsInvalid
                [void] Dispose() {}
            }
            class DiskDouble {
                static [string] $current
                static [string] $fault
                static [int] $reads
                static [object] CreateFileW($path, $access, $share, $security, $mode, $flags, $template) {
                    [DiskDouble]::current = $path
                    return [TestHandle]::new()
                }
                static [int] GetFileType($handle) { return 1 }
                static [int] GetFinalPathNameByHandleW($handle, $buffer, $size, $flags) {
                    return $buffer.Append('\\?\' + [DiskDouble]::current).Length
                }
                static [bool] GetFileInformationByHandle($handle, $buffer) {
                    $words = [int[]]::new(13)
                    $words[10] = $words[12] = 1
                    if ([DiskDouble]::current -eq 'C:\admin\test.ps1') {
                        if ([DiskDouble]::fault -eq 'hardlink') { $words[10] = 2 }
                        if ([DiskDouble]::fault -eq 'symlink') { $words[0] = 0x400 }
                        $words[9] = 1
                    } else {
                        $words[0] = 0x10
                        if ([DiskDouble]::fault -eq 'junction' -and [DiskDouble]::current -eq 'C:\admin') {
                            $words[0] += 0x400
                        }
                    }
                    [Runtime.InteropServices.Marshal]::Copy($words, 0, $buffer, 13)
                    return $true
                }
                static [bool] ReadFile($handle, $bytes, $size, $received, $overlap) {
                    [DiskDouble]::reads++
                    $received.Value = 1
                    return $true
                }
            }
            $script:pinApi = [DiskDouble]
            foreach ($fault in 'hardlink', 'junction', 'symlink') {
                [DiskDouble]::fault = $fault
                try { $unexpected = Open-PinnedFile 'C:\admin\test.ps1' }
                catch {
                    if ($_.Exception.Message -like 'Unsafe file or ancestor:*') { continue }
                    throw
                }
                Close-PinnedFile $unexpected
                throw "accepted $fault"
            }
            if ([DiskDouble]::reads) { throw 'read outside sentinel' }
        """)
