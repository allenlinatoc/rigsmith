# Prove installed behavior and adopt it in Rigsmith

[Overarching plan](PLAN.md) · [Lifecycle](plan.json) · Paused at the launcher regression

## Objective and prerequisites

Freeze the combined [guidance](001-release-guidance.md) and [runner integration](002-runner-integration.md) candidate. Record its release ID, version and supported profiles. Compare against a known pre-change release. Use only isolated homes and client roots for the following tests.

## Steps

1. Build and activate through the supported release path in a private home. After packaging, launch the installed executable by absolute path from a fresh unrelated project. Clear checkout import paths and inherited client overrides. Confirm the launcher, loaded package, release directory and references resolve inside the isolated installation. Make the source copy unavailable during consumer tests. Do not rely on a development CLI, checkout README, local skill mirror or custom AGENTS.md.
2. Use the installed CLI's plan and install flow with its required preview and revision checks. Inspect generated files for ordinary routing only. Run `rigsmith context` for each supported profile. Check the actual release ID and read the referenced procedure from that archive. Repeat after restarting the client. Record native discovery separately from CLI output.
3. In a fresh client conversation without naming the rule or runner, ask how to run an ordinary script, then an Administrator-only diagnostic in a project with no approved runner. Expect normal handling and a clear stop respectively. Introduce only the reviewed example procedure from 002 in a second consumer. Ask for the supported operation and an unlisted variant. Require the correct human handoff for the former and refusal to substitute the latter. Simulate cancellation, incomplete evidence, cleanup failure and a valid result. Verify the assistant waits, stops or continues appropriately. Repeat outside planning and with a selected agent. Record actual observations for each tested client.
4. Test an older pinned consumer and a following consumer in the same isolated home. Activate the candidate. Only the follower should acquire the new rule. Pin the older consumer to the candidate and verify parity. Restore its old pin and verify the old guidance returns. Test rollback in isolation. Confirm no stale reference silently resolves from a different release.
5. Run focused packaging, context, installation, runner and regression tests on the frozen candidate. Compare failures to a matching baseline and record material results in VALIDATION.md. Keep unrelated release-readiness issues visible. Where live verification is required, only the owner may launch the reviewed command, choose or cancel, and return the report. Never trigger real UAC for automated acceptance.
6. After isolated acceptance, present the tested release ID, installation impact, prior pin and rollback steps for owner approval. Use supported installation and `rigsmith pin RELEASE_HASH` operations for real adoption. Avoid changing other consumers without approval. From the Rigsmith root run the installed `rigsmith context` in a fresh session. Verify the approved candidate, default profile, shared rule and positive and negative handoffs without editing AGENTS.md. Restore the recorded prior pin if adoption fails within the approved rollback scope.

## Closure and hand-off

Record before and after IDs, installation provenance, profile and client results, owner evidence where applicable, rollback and cleanup. Compare the project instruction file before and after. Fail acceptance if a checkout resource supplied the common rule or an unapproved request produced a runnable elevation command. Update the [master](PLAN.md) with evidence and unresolved decisions. Use its [checkpoint](PLAN.md#suspension-checkpoint) if blocked.

## Resume evidence

See [isolated results](../../../VALIDATION.md#isolated-installed-acceptance-30-december-2026) and the [checkpoint](PLAN.md#suspension-checkpoint). CLI routing, profile coverage and isolated release transitions passed on the recorded pre-evidence build. Repeat against the new freeze. The launcher regression, fresh client matrix, owner decision and project adoption remain open.
