# Claude adapter
Default local user paths:
- Skills: `~/.claude/skills/`
- Named agent files: `~/.claude/agents/*.md`
- Optional global instructions: `~/.claude/CLAUDE.md`

Check CLAUDE_CONFIG_DIR, direct AGENTS.md reader settings and imports, and actual project memory. A project-owned CLAUDE.md may be needed for older versions; never add it automatically.

The Windows Rigsmith native managed-copy lifecycle currently exposes the Codex mapping only. Claude's legacy adapter and router support remain separate; its managed-copy discovery, invocation and reconciliation are unverified.

The generated roles contain behavioral guidance rather than enforced tool restrictions. Hook, permission, MCP, plugin, and workflow runtime registration are intentionally not enabled by this adapter.

Official documentation:
- https://code.claude.com/docs/en/memory
- https://code.claude.com/docs/en/sub-agents
