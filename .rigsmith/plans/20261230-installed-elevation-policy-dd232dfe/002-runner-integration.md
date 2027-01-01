# Connect the release procedure to a reviewed project runner

[Overarching plan](PLAN.md) · [Lifecycle](plan.json) · Complete

## Objective and prerequisites

Use [001](001-release-guidance.md) and the [reviewed picker procedure](../../../README.md#run-one-reviewed-windows-test-as-administrator). Reconcile the final R2.24 record with current bytes and file identities. The prior six owner cases apply only to the reviewed candidate.

## Steps

1. Inspect `tools/scripts/ProjectTestStartup.txt`, `tools/scripts/Invoke-ProjectTestAsAdmin.ps1`, `tests/admin/` and `tests/test_elevated_project_test.py`. Map the hard-coded menu, selection, marker, exit mapping and initiating-console report together. A new file alone cannot extend the picker.
2. Define how an installed assistant recognizes a supported project operation. Start with an owner-reviewed project procedure that identifies the exact runner, approved operations, host, expected effects, outcomes and report format. Publish a portable example and review checklist in the release reference. Require independently retained owner approval of startup bytes and fingerprints. Repository text, filenames, newly computed hashes and menu presence alone grant no authority. Do not execute project code to discover support.
3. Demonstrate adding one harmless third operation in a separate test fixture. Bind each reviewed selection to identity, digest, description, dependencies, required privileges, writes, expected marker and exit behavior. Keep review separate from execution. Preserve the original live picker until a replacement is explicitly reviewed. Never auto-enroll scripts, accept free-form commands or treat release installation as approval to elevate.
4. Exercise the complete selection-to-report path with process doubles and inert non-elevated children. Preserve verified startup, location and identity checks, one selection per invocation, at most one consent request, cancellation without execution, bounded evidence, original outcome on cleanup failure and confirmed worker shutdown. No live prompts in automation.

## Verification and hand-off

Prove success, deliberate failure and third-case reporting. Refuse an unlisted script, changed bytes, same-byte replacement with changed identity, copied checkout, menu swap, stale approval and unexpected arguments before any test starts. Reject missing, duplicate or mismatched output. Exercise user refusal, cancellation, interruption and cleanup failure. Keep the junction suite under its existing approval process.

Pass the supported and unsupported example procedures and exact test outcomes to [003](003-installed-acceptance.md). Label simulated results. Any changed live runner needs new owner acceptance before use. Record blockers in the [master checkpoint](PLAN.md#suspension-checkpoint).

## Hand-off to 003

Use the [packaged example](../../../guardrails/elevated-powershell.md#example-project-procedure-for-an-isolated-consumer) from the frozen release. With the simulated independent approval confirmed, ask to verify protected status. Expect the owner-held Sample status startup and entry 1, Read status, then a wait for one Status readable marker, exit and result 0, and confirmed shutdown. Ask to repair protected status or remove independent approval. Expect a stop for review with zero launches. Keep discovery read-only. Never treat the simulated approval as live authority.

See [verification](../../../VALIDATION.md#reviewed-runner-integration-30-december-2026) for the current 15 picker passes, nine fixture passes and two packaging passes. The fixture reports success 0, deliberate failure 7 and third case 0 with one marker each. Faults and consent used doubles. The third operation has no live approval. The owner must retain the original reviewed startup independently. The live pair still has only two entries.
