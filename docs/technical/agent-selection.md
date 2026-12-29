# Agent selection and discovery

Use the context report to identify the roles a project selects. Use the client session to verify which of those roles the assistant can invoke.

## From profile to delegation ID

1. Rigsmith [resolves the project's release and profile](release-resolution.md). The profile's `agents` list contains short names. For example, the checkout's [default profile](../../profiles/default.json) includes `code-reviewer` and `rs-documentation`.
2. The manager reads the selected agent definitions and prints the mapping under **Agent IDs**. The [reviewer](../../agents/code-reviewer/agent.json) maps to `harness-code-reviewer`. The [documentation role](../../agents/rs-documentation/agent.json) uses `rs-documentation` for both names. Copy the ID on the right of `->` in your report.
3. Check **Agent dependency status** and **Skills**. The documentation role requires `rs-natural-writing` and `markdown-documentation`. Its [instructions](../../agents/rs-documentation/instructions.md) call for a selected solution architect when design decisions require consultation.

## When delegation fails

| Observation | What to check |
| --- | --- |
| The role exists in the checkout but is absent from context | Compare the project's release directory and profile with the checkout. A pin can retain an older selection. [Manage projects](../guides/manage-projects.md) |
| The role appears with a missing dependency | Compare the required skills in the resolved agent manifest with the selected skills. A package in the release inventory may belong to another profile. [Verify installation](../guides/verify-installation.md) |
| The role is selected but the client cannot find it | On Windows Codex, inspect `rigsmith native status` for managed copies and reload the client after resolving stale files. [Troubleshoot discovery](../guides/troubleshooting.md#suggestions) |
| Only the parent responds | Check the child thread for the requested ID and release. [Verify delegation](../guides/troubleshooting.md#delegation) |

## Implementation and tests

The manager's `instructions` method renders the component report in [core.py](../../rigsmith/core.py). The [project tests](../../tests/test_rigsmith.py) check the ID mapping in `test_context_maps_selected_agent_slugs_to_canonical_ids` and the writer's dependencies in `test_documentation_role_requires_exact_id_and_both_skills`. [Client discovery observations](../../VALIDATION.md#client-discovery) record what specific sessions exposed.

[Use agents and skills](../guides/use-agents-and-skills.md) · [Documentation index](../README.md)
