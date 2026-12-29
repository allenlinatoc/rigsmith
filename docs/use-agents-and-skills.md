# Ask for a review or delegate work

Start in the project root. Use a role to describe who should do the work and a skill to specify how to do it.

1. Run `rigsmith context`. Match the selected short name to its canonical ID. These are the default roles in this release.

| Role | ID for delegation | Task and mode |
| --- | --- | --- |
| solution-architect | harness-solution-architect | Compare designs and risks, advisory |
| developer | harness-developer | Implement an approved change, implementation |
| code-reviewer | harness-code-reviewer | Identify regressions, advisory |
| qa-engineer | harness-qa-engineer | Plan tests and assess results, advisory |
| harness-mgr | harness-mgr | Maintain harness configuration, implementation |

Advisory roles provide recommendations. Implementation roles can edit within authorized scope. Enforce read-only access with client permissions when required.

2. Check **Skills** under the selection. The release inventory also lists packages for other profiles. For example, read `skills/harness-code-review/SKILL.md` under the reported release directory when selected. Check `agents/code-reviewer/agent.json` for required skills and `instructions.md` beside it for role guidance. The manager's bundled `agents/harness-mgr/skills/harness-configuration-best-practices/SKILL.md` belongs to that role. Check top-level selection separately before requesting a standalone skill.

3. Paste this prompt into the assistant with a proposed change available.

> Run rigsmith context here. Confirm harness-code-review is selected and read its SKILL.md from the resolved release. Review the current diff read-only. Report each regression with file, line, impact and a way to verify it. State what you checked and any gaps. Make no edits. Stop if context or the skill is unavailable.

Expect findings tied to the diff or an explicit statement of what was reviewed with no findings. Check the working tree for unexpected edits.

4. For a separate reviewer in a client with delegation enabled, use this prompt.

> Delegate a read-only review of the diff to harness-code-reviewer. Ask the child to report its ID, release ID, instructions used and findings. Stop if delegation is unavailable.

Check for a distinct child thread with the requested ID and matching release. If the client lacks delegation, ask the parent to read the selected reviewer's instructions and apply them in the current chat. Label the result as a parent review.

Windows Codex Desktop trials observed named delegation and project skill selection. Choosing an architect in the picker alone produced no child. Confirm discovery in your own session. [Client observations](../VALIDATION.md#client-discovery) · [Windows setup](../README.md#use-codex-agents-and-skills-on-windows)

[Guide index](README.md) · [Troubleshooting](troubleshooting.md)
