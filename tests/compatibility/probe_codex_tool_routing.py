"""Exercise Codex's project routing using a disposable profile and loopback mock.

The mock scripts tool calls; it does not test a real model's decisions.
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
from rigsmith.cli import launcher  # noqa: E402
from rigsmith.core import Manager, SOURCE_ROOT  # noqa: E402


def routing_checks(requests: list[dict], release_hash: str) -> tuple[bool, bool, bool, dict]:
    first = json.dumps(requests[0]) if requests else ""
    router = "When working in a project" in first and ".rigsmith/RIGSMITH.md" in first
    inputs = requests[-1].get("input", []) if requests else []
    outputs = {item.get("call_id"): str(item.get("output", "")) for item in inputs
               if item.get("type") == "function_call_output"}
    wrapper = "Run `rigsmith context`" in outputs.get("call_1", "")
    context = "# Rigsmith context" in outputs.get("call_2", "") and release_hash in outputs.get("call_2", "")
    return router, wrapper, context, outputs


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        self.server.requests.append(request)
        number = len(self.server.requests)
        if number <= 2:
            command = ("Get-Content -Raw -LiteralPath '.rigsmith/RIGSMITH.md'" if number == 1
                       else "rigsmith context")
            output = {"id": f"fc_{number}", "type": "function_call", "status": "completed",
                      "call_id": f"call_{number}", "name": "exec_command",
                      "arguments": json.dumps({"cmd": command, "yield_time_ms": 10000})}
        else:
            output = {"id": "msg_local", "type": "message", "status": "completed", "role": "assistant",
                      "content": [{"type": "output_text", "text": "Probe complete", "annotations": []}]}
        response = {"id": "resp_local", "object": "response", "created_at": 1, "status": "completed",
                    "model": "gpt-5.1-codex-mini", "output": [output], "usage": {"input_tokens": 10,
                    "output_tokens": 1, "total_tokens": 11}}
        events = [{"type": "response.output_item.added", "output_index": 0, "item": output},
                  {"type": "response.output_item.done", "output_index": 0, "item": output},
                  {"type": "response.completed", "response": response}]
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, default=shutil.which("codex"), help="Codex CLI executable")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This probe currently supports Windows only")
    if not args.codex or not Path(args.codex).is_file():
        parser.error("A valid Codex executable is required")
    codex = str(args.codex)
    root = Path(tempfile.mkdtemp(prefix="rs-codex-"))
    home, project = root / "home", root / "project"
    home.mkdir()
    project.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.requests = []
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        manager = Manager(home)
        manifest = manager.stage_release(SOURCE_ROOT)
        manager.activate_release(manifest["version_hash"])
        launcher(manager)
        manager.install_router("codex")
        wanted = manager.project_files(project, "default")
        manager.apply_project(project, wanted, manager.plan_project(project, wanted), set())
        codex_home = home / ".codex"
        (codex_home / "config.toml").write_text(
            'model = "gpt-5.1-codex-mini"\nmodel_provider = "local"\n'
            '[model_providers.local]\nname = "Local mock"\n'
            f'base_url = "http://127.0.0.1:{server.server_port}/v1"\n'
            'wire_api = "responses"\nrequires_openai_auth = false\n', encoding="utf-8")
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"}}
        for key in ("TEMP", "TMP", "APPDATA", "LOCALAPPDATA"):
            folder = root / key.lower()
            folder.mkdir()
            env[key] = str(folder)
        env.update({"CODEX_HOME": str(codex_home), "USERPROFILE": str(home), "HOME": str(home),
                    "PATH": str(home / ".rigsmith" / "bin") + os.pathsep + env.get("PATH", ""),
                    "DO_NOT_TRACK": "1", "CI": "1"})
        result = subprocess.run([codex, "exec", "--skip-git-repo-check", "--ephemeral", "--json", "-C", str(project),
                                 "Follow the local Rigsmith router"], env=env, cwd=project, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=60)
        router, wrapper, context, outputs = routing_checks(server.requests, manifest["version_hash"])
        print(f"exit={result.returncode}, router_in_request={router}, wrapper_read={wrapper}, context_read={context}")
        if not (router and wrapper and context):
            for call_id in ("call_1", "call_2"):
                output = outputs.get(call_id, "")
                if "approval request failed" in output:
                    print(f"{call_id}: Codex rejected the read-only tool call: approval request failed", file=sys.stderr)
                elif not output:
                    print(f"{call_id}: Codex did not return tool output", file=sys.stderr)
        if result.returncode:
            print(result.stderr[-1500:], file=sys.stderr)
        return 0 if result.returncode == 0 and router and wrapper and context else 1
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
        if root.parent.resolve() != Path(tempfile.gettempdir()).resolve() or not root.name.startswith("rs-codex-"):
            raise RuntimeError(f"Unexpected temporary directory: {root}")
        value = str(root)
        if os.name == "nt":
            value = "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
        shutil.rmtree(value)


if __name__ == "__main__":
    raise SystemExit(main())
