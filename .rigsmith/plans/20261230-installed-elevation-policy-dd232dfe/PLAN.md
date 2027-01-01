# Route elevated PowerShell requests through installed Rigsmith releases

[Plan manifest](plan.json) ? [Original runner plan](../20261228-elevated-test-runner-f2cbb346/PLAN.md) ? [Validation history](../../../VALIDATION.md)

Created 2026-12-30. The planning procedure is harness-ai-plans from the installed, pinned Rigsmith 2.0.0 release `c4d132bbc0eaa853391cd2b6558dd79ec73cc026ca2a8df71d1cb632ff732aa9`, profile `default`. The candidate release ID will be determined during execution.

## Objectives

1. Every supported profile that loads Rigsmith context receives the same instructions before an assistant asks someone to run PowerShell as Administrator. This must work outside AI plans and without invoking a specific agent or optional skill.
2. Use a reviewed project runner when it covers the exact operation. Give projects without one a safe, useful response. Keep the human in control of consent, selection and evidence.
3. Demonstrate the behavior from an isolated installation, then verify that Rigsmith itself receives it through the same release selection mechanism.

## Authorized scope and constraints

This request authorizes drafting only. On authorization to execute, resolve context again, compare planning provenance, inspect the manifest and use the selected helper with the expected status and fingerprint to enter in_progress. Preserve concurrent work. Do not modify project AGENTS.md, hand-edit routers, install local skill overrides, patch archived releases or change the global client configuration to produce the behavior.

Follow repository temporary-work requirements throughout. Check path ancestry and identity, reject links and escapes, create a private unique run atomically under `.rigsmith/temp/`, record identity outside the tree and scope all child homes, caches, logs and temporary paths there. Use isolated client roots. Stop before uncertain outside writes for explicit approval of paths, contents and cleanup. Verify ownership, identities and contents before cleanup, confirm absence and report leftovers. Keep durable verification summaries in VALIDATION.md and private logs out of the release.

## Decisions

Ship a short mandatory decision rule in the common release guidance. Ship supporting instructions with the release. Keep approved operations and machine-specific trust with each owner. Guidance can direct a cooperating assistant. Only the runner and native controls can enforce execution restrictions. Do not claim a client loaded guidance merely because it was packaged.

The existing picker is bound to one checkout and two fixed outcomes. Preserve that acceptance record. Demonstrate extensibility with a separately reviewed harmless third case in isolation. A universal privileged command executor, junction-suite acceptance, automatic UAC, machine enrollment and a public release are outside scope.

## Steps and dependencies

| Stage | Depends on | Status |
| --- | --- | --- |
| [001 Release guidance](001-release-guidance.md) | Baseline and current packaging review | Complete |
| [002 Reviewed runner integration](002-runner-integration.md) | 001 decision rule | Complete |
| [003 Installed acceptance and adoption](003-installed-acceptance.md) | 001 and 002 on the same frozen candidate | Paused at step 5 |

## Closure criteria and evidence

Require all three stage checks, including a fresh consumer with no custom instructions, the unsupported-operation case, a reviewed positive case, old-pin isolation and rollback. Record the candidate identity, profile matrix, actual client observations, skips and failures. Keep automated evidence distinct from owner-operated evidence. Verify this repository through its installed launcher after approved adoption. If adoption or required human checks remain outstanding, identify them explicitly and leave the plan open. Recheck changed artifacts before closing with the guarded helper.

## Suspension checkpoint

001 complete. The installed procedure and profile matched the recorded pin. The guarded transition to in_progress was verified. The first temporary directory command failed before creation through a command shim. Direct Python succeeded. Initial regression checks reproduced the missing rule and reference. Long Windows paths interfered with cleanup on two runs. Extended paths resolved this and all seven focused checks passed. Cleanup verified. All consecutive stall counts reset to zero of three. No open 001 blockers.

002 complete. The installed default profile now resolves Rigsmith 2.0.0 release `749d535a8aa7b736c71af02cb854220ca2ed174b893608bdba06aba77f3810d4`. Its planning protocol was compatible. Verified the idempotent in_progress result and matching fingerprint. The retired Windows guide explains the missing link and historical test count. The first combined run had two cleanup errors. Extended paths resolved both on the next run. All 26 checks passed and cleanup was confirmed. Zero consecutive stalls of three. No open 002 blockers.

003 paused. The selected default 2.0.0 release is now `707d0509491d41aa0d6cecad26138d62cf6fd42b84415300b998c6013b6668f3`. The manifest was already in_progress on entry. The selected planning package was unlisted. Its scanner inspected 17/17 files with 273 indicators and no tool gaps. Independent review and reconciliation are incomplete. No helper ran in 003. Project lifecycle remains in_progress pending trusted helper review and approval for its changed transaction paths. No transition attempted. Preserve prior approvals only for their stated scope.

See [003 results](../../../VALIDATION.md#isolated-installed-acceptance-30-december-2026). Candidate `70f93e9e0f63d0bfd5326917f216fb47ed7b76413bb466c8b5fab21a54654330` passed isolated routing, all five profiles, eight workflows and rollback. Resolved the legacy metadata rejection by activating from the candidate, the empty client prompt with explicit private client selection and the pin review by inspecting the two managed files. The reverse pin kept the router. The baseline rollback schema omits role entries. Each selection was verified. Run removed and absence confirmed.

Step 5 launcher regression at three consecutive stalls of three. Extended paths failed in cmd.exe, ordinary paths failed on the deep fixture copy, and normalizing only the child working directory left an inaccessible launcher. Suspend the whole plan. Resume after authorization and resolution of the planning helper review. Recheck current context, manifest and expected fingerprint. Keep long paths for fixture I/O and compare a local path to the same launcher and project for the command-shell boundary. Run a matched baseline control and the location-bound checks. Freeze again after the validation change. Step 3 needs an isolated signed-in client for actual fresh conversations and selected-agent evidence using the [002 hand-off](002-runner-integration.md#hand-off-to-003). Step 6 requires separate owner approval after acceptance. Preserve the actual pin and global client settings.
