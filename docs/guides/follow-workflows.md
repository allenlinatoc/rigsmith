# Follow a workflow and stop for approval

Start at the project root. You lead the work. The CLI displays the sequence and dependencies. Ask your assistant or an authorized runner to carry out each stage. Check that the workflow and its dependencies are available first.

## Review or rescan a skill

Run `rigsmith context` and look for `skill-review` under **Workflows**. The current `default`, `fullstack`, `rigsmith-development` and `servicenow` profiles include it. A [pinned project](pinning.md#what-happens-after-an-update) can still use an older profile with the same name.

If the workflow is listed, inspect its stages and dependencies.

```powershell
rigsmith context --workflow skill-review
```

If the workflow is missing from the list or you see `Workflow is not selected by this project: skill-review`, follow the selected release's [scanner instructions](profiles-and-skills.md#review-a-skill-before-installation-or-use) directly. If the workflow **is** selected but the assistant can't delegate the review, pause and [check delegation](troubleshooting.md#delegation). The review needs an independent assessment.

For a manual rescan with the workflow selected, try this prompt.

> Rescan harness-ai-plans from this project's selected release. Follow skill-review and ask me before changing trust.

The assistant reads the package, compares its findings with the Python scan and asks `harness-mgr` for a second opinion. If you're reviewing that agent's own bundled guide, `harness-code-reviewer` provides the independent assessment. The assistant stops if the review is incomplete, finds concerns or leaves a disagreement unresolved. For a report only, add “Leave approvals unchanged.”

For a clean, eligible bundled skill, the assistant shows the project, skill, release and command. Answer **yes** to let it record that approval and verify it. Answer **no** to keep the current approval list. If a previous release has saved approvals, the assistant asks separately before removing the listed entries. It needs both decisions before making changes.

An already approved skill gets a fresh report on a manual rescan. An independently installed copy uses its own lock. See [approval checks](profiles-and-skills.md#approve-a-bundled-skill) and [release changes](update-and-rollback.md).

## Add a Clear button

1. Inspect the selected feature workflow.

```powershell
rigsmith context --workflow feature-development
```

2. Give the assistant this prompt.

> Use feature-development for a Clear button on the search box. Draft requirements.md and design.md in chat. Stop at approval. I withhold approval for implementation, review and verification. Make no file changes.

3. Review the requirements from `harness-requirements-analysis` first. Expect a cleared query and all results restored. Have `harness-solution-architect` use those requirements to propose a design covering focus and filter state. At **approval**, compare both drafts. A successful pause leaves the code untouched.
4. If satisfied, send “I approve this design for clearing the query only. Implement it, then review and verify.” The developer implements the approved design. The code reviewer uses `harness-code-review` on the change. QA uses `harness-test-planning` after review to report results against the requirements, including keyboard use.

## Fix a search result that stays empty

1. Inspect the bug workflow.

```powershell
rigsmith context --workflow bug-resolution
```

2. Send this prompt.

> Follow bug-resolution. Reproduce the empty list after clearing search using disposable data. Diagnose the cause and propose the smallest fix in chat. Stop at approve-scope. I withhold approval for the fix, review and verification.

3. Check the reproduction steps and actual versus expected list. Ask the assistant to use that evidence to diagnose the fault. For example, it might find a cached filter still applied. At **approve-scope**, review the evidence and affected files. Ask for more investigation if the cause is uncertain.
4. Only after confirming that diagnosis, send “I approve resetting the cached filter on Clear and adding a regression test. Proceed through review and verification.” The developer fixes the issue, the code reviewer checks the diff, then QA repeats the reproduction and checks ordinary searches. Expect a report showing which checks passed or remain open.

If the proposed scope changes, pause for a new decision. Use the selected role IDs from [Use agents and skills](use-agents-and-skills.md).

[Documentation index](../README.md) · [Troubleshooting](troubleshooting.md)
