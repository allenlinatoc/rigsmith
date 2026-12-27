import unittest

from tests.compatibility.probe_codex_tool_routing import routing_checks


class CodexProbeTests(unittest.TestCase):
    def test_rejected_tool_calls_do_not_count_as_routing_success(self):
        requests = [
            {"input": [{"content": "When working in a project, read .rigsmith/RIGSMITH.md"}]},
            {"input": [{"type": "function_call_output", "call_id": "call_1",
                        "output": 'Rejected("approval request failed")'},
                       {"type": "function_call_output", "call_id": "call_2",
                        "output": 'Rejected("approval request failed")'}]},
        ]
        router, wrapper, context, _ = routing_checks(requests, "release-hash")
        self.assertEqual((router, wrapper, context), (True, False, False))

    def test_success_requires_wrapper_and_selected_release_context(self):
        requests = [
            {"input": [{"content": "When working in a project, read .rigsmith/RIGSMITH.md"}]},
            {"input": [{"type": "function_call_output", "call_id": "call_1",
                        "output": "Run `rigsmith context` from this project"},
                       {"type": "function_call_output", "call_id": "call_2",
                        "output": "# Rigsmith context\nRelease: release-hash"}]},
        ]
        self.assertEqual(routing_checks(requests, "release-hash")[:3], (True, True, True))
        self.assertFalse(routing_checks(requests, "different-hash")[2])


if __name__ == "__main__":
    unittest.main()
