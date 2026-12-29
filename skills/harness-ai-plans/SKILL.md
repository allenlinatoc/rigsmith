---
name: harness-ai-plans
description: Create, execute and resume AI plans and AI-friendly plans, including coordinated sub-plans and hand-offs.
---

# AI plans

**Windows support:** use the bundled Python or standalone PowerShell tools on Windows with local NTFS storage. Guarded lifecycle updates, migration and cleanup require filesystem transaction support. Unsupported protection fails closed; an uncertain publication may leave recovery records and must be inspected. Migration handles common inline and reference links, and complex Markdown requires review. Linux and other POSIX environments are deferred.

Use this procedure when asked to create or execute an AI plan, an AI-friendly or self-improving plan, or a sub-plan. Follow the user's instructions and applicable project guidance, including any request to stop after planning or await approval.

## Procedure and provenance

Before invoking any helper, select the governing planning procedure under the project's applicable instructions. When Rigsmith context succeeds, use the selected planning skill and its package-relative scripts, references, templates and dependencies from the resolved release. A same-named checkout package, recorded link or manifest does not activate another procedure. An explicitly authorized checkout test may use its own package only within that task's stated boundary. Preserve higher-priority project and user instructions.

Record portable provenance in each new overarching plan: logical skill name, origin, release version and ID, profile, and applicable procedure when known. Label unknown values or omit them; do not save machine-specific absolute paths as authority. Distinguish the release supplying instructions from any candidate build being evaluated. Sub-plans inherit this information through their master link. Keep durable findings where project policy directs them, rather than duplicating logs in plans.

## Configuration

Read [defaults](references/defaults.json) and [configuration guidance](references/configuration.md). If present, read `<project-root>/.rigsmith/config/ai-plans.json` and apply its valid fields over the defaults. If it is absent, use an existing `<project-root>/.ai-harness/config/ai-plans.json`. Honor explicit user instructions and authorized project conventions. When no explicit configuration selects a plans directory, follow an established project convention if applicable. If JSON is malformed, fields are unknown or values invalid, report the issue and resolve it before relying on affected settings. Never let configuration override authorization or higher-priority instructions.

## Create a plan

1. Establish the objective, authorized scope, constraints and measurable closure criteria. Ask about material unknowns rather than inventing facts. Identify dependencies and decisions needing approval.
2. When asked to plan before implementation, save the plan before implementation. Create the configured plans directory if needed and permitted. Create a unique plan directory named `YYYYMMDD-<slug>-<unique-id>`, checking for collisions. Save the overarching Markdown plan as `<overarching_plan_basename>.md`. Initialize and validate its pending `plan.json` using the management tool described in [plan management](references/plan-management.md); preserve the documents and report a failure if initialization fails.
3. For substantial independently executable stages or explicitly requested sub-plans, create separate Markdown sub-plans. Name them `<sequence>-<slug>.md`, with a minimum three-digit zero-padded sequence. Begin at the configured increment and add that increment for each subsequent sub-plan. Use additional digits as needed and preserve existing identifiers and links. A sub-plan may have its own directory for supporting artifacts. Index every sub-plan and its actual path in the overarching plan, with dependencies and status when progress tracking is enabled. Ordinary steps may remain in one plan.
4. Use the requested format or configured default. Follow [plan formats](references/plan-formats.md) and select the matching overarching and sub-plan templates. An AI-friendly plan starts with the configured marker. If the user explicitly requests a self-improving plan, place the fixed marker `<!-- self-improving -->` in the overarching plan header. Include both markers when both modes are requested. Explain plans in human-readable language in conversation.
5. Report the plan location and, when configured, a brief human-readable list of goals. Follow any instruction to stop or wait for approval.

For every manifest-backed entry point, follow the [execution protocol](references/execution.md). Verify the saved state after initialization, start, suspension, resumption, reopening and completion even with progress tracking disabled. Stop dependent work if verification fails. If the selected release lacks required helpers, report that gap and resolve release selection or explicit project policy before execution.

## Execute and resume

1. Resolve the actual master using recorded links or the manifest, including for sub-plan entry points. Select the governing procedure and compare recorded provenance and checkpoints with current resolution before invoking helpers. Before execution or lifecycle changes, follow the legacy migration preflight in [execution guidance](references/execution.md) when required by that governing procedure. Read the requested plan and compare its actions and affected files with authorized scope. Resolve material conflicts before disputed actions. Follow any approval gate and read persisted checkpoints and attempt counts. Existing plans without checkpoints begin with no recorded attempts.
2. For a sub-plan, read its linked overarching plan, dependencies and relevant prior hand-offs, including the preceding sub-plan in numeric order when applicable. Use recorded links rather than reconstructing paths from current configuration. Check prerequisites before proceeding.
3. When the plan has a valid manifest, transition it to `in_progress` before authorized work, using the expected status and manifest fingerprint; this includes a manifest-backed README whose migration was declined. If migration was declined and no manifest exists, preserve the legacy layout and follow the Markdown status and checkpoint procedure instead. Carry out work and record actual verification and limitations. Apply lifecycle, retry, suspension and self-improvement procedures in [execution guidance](references/execution.md). Update the overarching index and sub-plan status if progress tracking is enabled. Append a hand-off to the completed sub-plan when necessary for continuation, or always when configured. Include outstanding work, blockers, decisions, changed files and verification as relevant. Never invent results.
4. Before reporting completion, compare deliverables and changed files against authorized scope. Report relevant earlier changes that remain after a user correction, along with actual verification and unresolved work.
5. After verified whole-plan closure, make one [documentation offer](references/execution.md#documentation-after-completion) in the completion reply. Wait for explicit approval before delegating to `rs-documentation`.
