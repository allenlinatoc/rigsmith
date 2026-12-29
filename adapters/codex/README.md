# Codex adapter
Default local user paths:
- Skills: `~/.agents/skills/`
- Named agent files: `~/.codex/agents/*.toml`
- Optional global instructions: `~/.codex/AGENTS.md`

Check CODEX_HOME, AGENTS.override.md, workspace trust and the actual instruction chain. The starter does not alter config.toml or hooks.json.

## Rigsmith managed-copy lifecycle on Windows

The opt-in Rigsmith CLI and dashboard publish complete verified packages to the project `.agents/skills` directory or the user compatibility directory `CODEX_HOME/skills` (default `~/.codex/skills`). The canonical user `.agents/skills` mapping remains unverified. A disposable Rigsmith home has its own compatibility root. The legacy adapter paths above belong to the earlier installer and require independent review before migration.

Review `rigsmith native publish --scope project --project PROJECT` or `rigsmith native publish --scope user` and apply the reviewed revision. User publication may specify a subset with `--skill`; project publication resolves the effective profile, including pins. Check `native status`, reload skills and start a fresh session if necessary. Confirm a selected skill reads its packaged references. Use `native refresh`, reviewed repair, and reviewed removal for ownership-aware reconciliation. See the [main lifecycle documentation](../../docs/guides/windows-codex.md#windows-managed-copy-lifecycle).

Codex app-server 0.179.0-alpha.5.1 discovered complete copies in disposable Windows project and user compatibility roots. An explicit project CLI skill invocation read the archived planning defaults in that earlier trial. Desktop picker invocation, canonical user discovery and client precedence across overlapping names remain unverified. The managed lifecycle supports copies; link, junction and protected-mirror publication are deferred. See [validation history](../../VALIDATION.md) for build-specific evidence.

The generated roles contain behavioral guidance rather than enforced tool restrictions. Hook, permission, MCP, plugin, and workflow runtime registration are intentionally not enabled by this adapter.

Official documentation:
- https://learn.chatgpt.com/docs/agent-configuration/agents-md
- https://learn.chatgpt.com/docs/agent-configuration/subagents
