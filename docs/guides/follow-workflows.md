# Follow a workflow and stop for approval

Start at the project root. You lead the work. The CLI displays the sequence and dependencies. Ask your assistant or an authorized runner to carry out each stage. Check that the workflow and its dependencies are available first.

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
