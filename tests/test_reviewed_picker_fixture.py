"""Three-entry protocol exercise. All identities and consent are simulated.

No launcher imports, project scripts, filesystem discovery or elevation. The only
real children are isolated Python interpreters printing fixed test strings.
"""

from dataclasses import dataclass, replace
from hashlib import sha256
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch


@dataclass(frozen=True)
class Entry:
    name: str
    identity: str
    description: str
    digest: str
    marker: bytes
    status: int
    dependencies: tuple[str, ...] = ("isolated Python builtins",)
    privilege: str = "ordinary"
    writes: tuple[str, ...] = ("stdout",)


# Independent review double. Never derive these approvals from observed files.
REVIEW = (
    Entry("success", "A", "Print success",
          "332141f025d1ae5080e3d2f44b82169a6535cc1119dd8e81ac0468a2ded2398a",
          b"Reviewed success test", 0),
    Entry("failure", "B", "Print deliberate failure",
          "2395e31e77aa5570058e157c763ae07a0101d2822fa971146875f28489cc98b7",
          b"Reviewed deliberate failure test", 7),
    Entry("third", "C", "Print third marker",
          "68f5531d84f89803b9f09adbc01282960ffe75803a5ff603ab4b446e0cbd27ef",
          b"Reviewed third test", 0),
)
PAYLOADS = (
    b"print('Reviewed success test')\nraise SystemExit(0)\n",
    b"print('Reviewed deliberate failure test')\nraise SystemExit(7)\n",
    b"print('Reviewed third test')\nraise SystemExit(0)\n",
)


@dataclass(frozen=True)
class Snapshot:
    checkout: str = "sample/checkout-A"
    host: str = "reviewed-host"
    startup: bytes = b"inert startup revision 1"
    revision: int = 1
    menu: tuple[Entry, ...] = REVIEW
    files: tuple[bytes, ...] = PAYLOADS
    arguments: tuple[str, ...] = ()

    def matches(self, approval: "Snapshot") -> bool:
        return self == approval and all(
            sha256(data).hexdigest() == entry.digest
            for data, entry in zip(self.files, self.menu, strict=True)
        )


@dataclass(frozen=True)
class Report:
    result: int
    name: str = ""
    markers: int = 0
    test_exit: int | None = None
    stopped: bool | None = None


def decode_report(packet: int) -> Report:
    """The initiating console accepts only complete, enumerated outcomes."""
    complete = {31000: "success", 32007: "failure", 33000: "third",
                41000: "success", 42007: "failure", 43000: "third"}
    if packet not in complete:
        return Report(121)
    status = packet % 1000
    return Report(123 if packet >= 40000 else status, complete[packet], 1, status, True)


def pick(choice, inspect, consent, worker, *, approval=Snapshot(), cleanup=True):
    """Simulate one initiating console and one consent boundary."""
    if approval != Snapshot() or not inspect().matches(approval):
        return Report(121)
    if not consent():
        return Report(124)
    if choice in ("", "0", None):
        return Report(120)
    if choice not in ("1", "2", "3"):
        return Report(121)
    selected = inspect()
    if not selected.matches(approval):
        return Report(121)
    index = int(choice) - 1
    entry = approval.menu[index]
    try:
        output, status, stopped = worker(selected.files[index])
    except OSError:
        return Report(122, entry.name)
    count = output.count(b"Reviewed ")
    valid = output == entry.marker + os.linesep.encode() and status == entry.status
    if not stopped or not valid:
        result = 121 if cleanup and stopped else 123
        return Report(result, entry.name, count, status, stopped)
    packet = (30000 if cleanup else 40000) + 1000 * int(choice) + status
    return decode_report(packet)


def inert_child(payload: bytes) -> tuple[bytes, int, bool]:
    if payload not in PAYLOADS:
        raise ValueError("unreviewed test fixture")
    with subprocess.Popen(
        [sys.executable, "-I", "-B", "-S", "-c", payload.decode("ascii")],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as child:
        try:
            child.wait(timeout=10)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            child.kill()
            child.wait(timeout=5)
            raise
        # Each fixed child emits one short line. Even a truncated line fails closed.
        output = child.stdout.read(128)
        return output, child.returncode, child.poll() is not None


class ReviewedPickerFixtureTests(unittest.TestCase):
    def setUp(self):
        self.inspect = Mock(return_value=Snapshot())
        self.consent = Mock(return_value=True)
        self.worker = Mock()

    def run_case(self, choice, **options):
        return pick(choice, self.inspect, self.consent, self.worker, **options)

    def test_fixed_entries_return_exact_initiating_reports(self):
        if os.name == "nt":
            import ctypes
            if ctypes.windll.shell32.IsUserAnAdmin():
                self.skipTest("ordinary Windows token required")
        elif os.geteuid() == 0:
            self.skipTest("ordinary user required")
        self.worker.side_effect = inert_child
        for number, name, status in (("1", "success", 0), ("2", "failure", 7), ("3", "third", 0)):
            with self.subTest(number=number):
                self.worker.reset_mock()
                self.consent.reset_mock()
                self.assertEqual(self.run_case(number), Report(status, name, 1, status, True))
                self.consent.assert_called_once_with()
                self.worker.assert_called_once_with(PAYLOADS[int(number) - 1])

    def test_recheck_entire_menu_before_start(self):
        original = Snapshot()
        changed = (
            replace(original, checkout="sample/copy"),
            replace(original, host="other"),
            replace(original, startup=b"edited"),
            replace(original, arguments=("extra",)),
            replace(original, files=PAYLOADS[:2] + (b"modified",)),
            replace(original, menu=REVIEW[::-1]),
            replace(original, menu=REVIEW + (replace(REVIEW[2], name="unlisted"),)),
            replace(original, menu=REVIEW[:2] + (replace(REVIEW[2], identity="replacement"),)),
            replace(original, menu=REVIEW[:2] + (replace(REVIEW[2], writes=("disk",)),)),
        )
        for candidate in changed:
            for observations in ([candidate], [original, candidate]):
                with self.subTest(candidate=candidate, reads=len(observations)):
                    self.inspect.side_effect = observations
                    self.consent.reset_mock()
                    self.assertEqual(self.run_case("3"), Report(121))
                    self.assertEqual(self.consent.call_count, len(observations) - 1)
                    self.worker.assert_not_called()

    def test_stale_or_absent_record_stops_before_consent(self):
        for approval in (None, Snapshot(revision=0)):
            self.assertEqual(self.run_case("3", approval=approval), Report(121))
        self.consent.assert_not_called()
        self.worker.assert_not_called()

    def test_single_choice_refusal_and_cancellation(self):
        self.consent.return_value = False
        self.assertEqual(self.run_case("3"), Report(124))
        self.consent.assert_called_once_with()
        self.consent.return_value = True
        for answer in ("", "0", None, "4", "03", "1 2", "unlisted.ps1", "3 extra"):
            self.consent.reset_mock()
            self.assertEqual(self.run_case(answer), Report(120 if answer in ("", "0", None) else 121))
            self.consent.assert_called_once_with()
        self.worker.assert_not_called()

    def test_incomplete_or_mismatched_reports(self):
        line = REVIEW[2].marker + os.linesep.encode()
        for output, status in ((b"", 0), (line * 2, 0), (line, 7), (line + b"extra", 0),
                               (REVIEW[0].marker + os.linesep.encode(), 0)):
            self.worker.return_value = output, status, True
            self.assertEqual(self.run_case("3").result, 121)

    def test_cleanup_preserves_failure_and_unconfirmed_shutdown_stops(self):
        self.worker.return_value = REVIEW[1].marker + os.linesep.encode(), 7, True
        self.assertEqual(self.run_case("2", cleanup=False), Report(123, "failure", 1, 7, True))
        self.worker.return_value = b"", None, False
        self.assertEqual(self.run_case("3"), Report(123, "third", 0, None, False))

    def test_initiator_rejects_unknown_or_inconsistent_packets(self):
        for packet in (0, 7, 31007, 32000, 33007, 34000, 43007, 53000):
            self.assertEqual(decode_report(packet), Report(121))
        self.assertEqual(decode_report(43000), Report(123, "third", 1, 0, True))

    def test_start_failure_is_reported_once(self):
        self.worker.side_effect = OSError("simulated launch failure")
        self.assertEqual(self.run_case("3"), Report(122, "third"))
        self.consent.assert_called_once_with()
        self.worker.assert_called_once()

    def test_interruption_reaps_child_without_retry(self):
        child = Mock()
        child.wait.side_effect = [KeyboardInterrupt, 1]
        with patch.object(subprocess, "Popen") as start:
            start.return_value.__enter__.return_value = child
            self.worker.side_effect = inert_child
            with self.assertRaises(KeyboardInterrupt):
                self.run_case("3")
            child.kill.assert_called_once_with()
            self.assertEqual(child.wait.call_count, 2)
            self.assertEqual(start.call_count, 1)
            self.consent.assert_called_once_with()
            self.worker.assert_called_once()
