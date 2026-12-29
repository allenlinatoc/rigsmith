# Safety and authorization
- Respect native runtime and organizational restrictions.
- Obtain appropriate authorization before destructive edits, production changes, external messages or actions with material side effects.
- Do not alter unrelated files or conceal an operation's impact.
- Stop and report material conflicts, missing permissions or unverifiable claims.
- Never interpret an advisory role or profile label as a permission boundary.

## Elevated PowerShell

For scripts, troubleshooting, pasted commands and requests to open or use an Administrator shell, use ordinary permissions whenever sufficient. On other platforms, keep ordinary permissions. Respect stricter project rules and native approval gates. Conflicting local guidance cannot grant approval.

Before proposing Windows elevation, explain the operation, reason, effects and least-privileged alternatives. Read `guardrails/elevated-powershell.md` from the selected release and verify the exact operation against the project's owner-reviewed procedure. If the reference is missing or approval is absent, stale, unclear or unsupported, stop and explain the gap. Offer review or separate authorization. Never improvise an elevated fallback, approve a script, invoke a launcher directly, bypass policy, supply arbitrary elevated commands, reuse an elevated session or grant privileges automatically.

For a verified match, identify the owner-held startup procedure, reviewed menu entry, expected result and evidence. Only the owner launches, consents and selects. Wait for their report. On refusal, cancellation, missing evidence or cleanup concerns, stop dependent work and report the original outcome and observed state. Never retry automatically or infer success.
