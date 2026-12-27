# Gemini adapter
Default local user paths:
- Skills: `~/.gemini/skills/ (or ~/.agents/skills/ alias)`
- Named agent files: `Not emitted`
- Optional global instructions: `~/.gemini/GEMINI.md`

Selected agent roles will be reported as unsupported; install requires explicit --allow-partial. If an identical selected skill already exists in the shared .agents/skills alias, reuse it without claiming ownership.

The Windows Rigsmith native managed-copy lifecycle currently exposes the Codex mapping only. Gemini's legacy adapter and router support remain separate; its managed-copy discovery, invocation, shared alias and reconciliation are unverified.

The generated roles contain behavioral guidance rather than enforced tool restrictions. Hook, permission, MCP, plugin, and workflow runtime registration are intentionally not enabled by this adapter.

Official documentation:
- https://geminicli.com/docs/cli/gemini-md/
- https://geminicli.com/docs/cli/using-agent-skills/
