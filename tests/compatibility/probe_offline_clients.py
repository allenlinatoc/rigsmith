"""Verify installed client router discovery against a loopback mock model.

This Windows-only probe uses disposable profiles and fake credentials. It does
not test model behavior. Pass the vendor binaries explicitly; it installs none.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from rigsmith.core import Manager  # noqa: E402


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.path, body))
        if self.path.startswith("/v1/messages"):
            result = {"id": "msg_local", "type": "message", "role": "assistant",
                      "content": [{"type": "text", "text": "OK"}], "model": "claude-test",
                      "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 1}}
            data, content_type = json.dumps(result).encode(), "application/json"
        elif self.path.startswith("/v1beta/"):
            result = {"candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]},
                                      "finishReason": "STOP", "index": 0}],
                      "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11},
                      "modelVersion": "gemini-test"}
            data, content_type = ("data: " + json.dumps(result) + "\n\n").encode(), "text/event-stream"
        elif self.path.startswith("/v1/chat/completions"):
            request = json.loads(body)
            if request.get("stream"):
                first = {"id": "chatcmpl-local", "object": "chat.completion.chunk", "created": 1, "model": "local-test",
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": None}]}
                last = {"id": "chatcmpl-local", "object": "chat.completion.chunk", "created": 1, "model": "local-test",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                data = ("data: " + json.dumps(first) + "\n\ndata: " + json.dumps(last) + "\n\ndata: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                result = {"id": "chatcmpl-local", "object": "chat.completion", "created": 1, "model": "local-test",
                          "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}}
                data, content_type = json.dumps(result).encode(), "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", type=Path, required=True, help="Claude Code executable")
    parser.add_argument("--gemini-js", type=Path, required=True, help="Gemini CLI bundle/gemini.js")
    parser.add_argument("--copilot", type=Path, required=True, help="Copilot CLI executable")
    parser.add_argument("--node", type=Path, default=shutil.which("node"), help="Node.js executable")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This probe currently supports Windows only")
    for name in ("claude", "gemini_js", "copilot", "node"):
        value = getattr(args, name)
        if not value or not Path(value).is_file():
            parser.error(f"A valid {name} executable or file is required")

    root = Path(tempfile.mkdtemp(prefix="rs-probe-"))
    profile, project = root / "profile", root / "project"
    profile.mkdir()
    project.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    server.requests = []
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        manager = Manager(profile)
        for target in ("claude", "gemini", "copilot"):
            manager.install_router(target)
        (profile / ".gemini" / "settings.json").write_text(
            json.dumps({"security": {"auth": {"selectedType": "gemini-api-key"}}}), encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}}
        for key in ("TEMP", "TMP", "APPDATA", "LOCALAPPDATA"):
            folder = root / key.lower()
            folder.mkdir()
            env[key] = str(folder)
        env.update({"USERPROFILE": str(profile), "DO_NOT_TRACK": "1", "CI": "1"})
        base = f"http://127.0.0.1:{server.server_port}"
        configs = [
            ("claude", [str(args.claude), "-p", "Reply OK", "--tools", ""],
             {"CLAUDE_CONFIG_DIR": str(profile / ".claude"), "ANTHROPIC_BASE_URL": base,
              "ANTHROPIC_API_KEY": "local-test-key", "DISABLE_TELEMETRY": "1",
              "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}),
            ("gemini", [str(args.node), str(args.gemini_js), "-p", "Reply OK", "--skip-trust",
                        "--model", "gemini-2.5-flash", "--output-format", "json"],
             {"GEMINI_CLI_HOME": str(profile), "GOOGLE_GEMINI_BASE_URL": base, "GEMINI_API_KEY": "local-test-key",
              "GEMINI_CLI_NO_RELAUNCH": "1", "NO_UPDATE_NOTIFIER": "1"}),
            ("copilot", [str(args.copilot), "--disable-client-telemetry", "--no-auto-update",
                         "--disable-builtin-mcps", "-p", "Reply OK", "--silent"],
             {"COPILOT_HOME": str(profile / ".copilot"), "COPILOT_OFFLINE": "true",
              "COPILOT_PROVIDER_BASE_URL": base + "/v1", "COPILOT_MODEL": "local-test"}),
        ]
        failures = []
        for name, command, extra_env in configs:
            server.requests.clear()
            try:
                result = subprocess.run(command, cwd=project, env={**env, **extra_env}, capture_output=True,
                                        text=True, encoding="utf-8", errors="replace", timeout=60)
                found = any(b".rigsmith/RIGSMITH.md" in body and b"When working in a project" in body
                            for _, body in server.requests)
                print(f"{name}: exit={result.returncode}, router_in_request={found}")
                if result.returncode or not found:
                    failures.append(name)
                    print(result.stderr[-500:], file=sys.stderr)
            except subprocess.TimeoutExpired:
                failures.append(name)
                print(f"{name}: timed out", file=sys.stderr)
        return 1 if failures else 0
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
        if root.parent.resolve() != Path(tempfile.gettempdir()).resolve() or not root.name.startswith("rs-probe-"):
            raise RuntimeError(f"Unexpected temporary directory: {root}")
        value = str(root)
        extended = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
        shutil.rmtree(extended)


if __name__ == "__main__":
    raise SystemExit(main())
