# Profiles and skills

Profiles are JSON files that select the reusable components relevant to a project. Rigsmith includes the following profiles.

| Profile | Intended use |
| --- | --- |
| [`default`](../../profiles/default.json) | General engineering, architecture, review, planning and testing. |
| [`fullstack`](../../profiles/fullstack.json) | Application development, including documentation standards. |
| [`advisory`](../../profiles/advisory.json) | Architecture, analysis and review guidance without delivery workflows. |
| [`servicenow`](../../profiles/servicenow.json) | ServiceNow architecture and scoped application development. |
| [`rigsmith-development`](../../profiles/rigsmith-development.json) | Development of Rigsmith itself. |

The advisory profile describes expected behavior. Any required permission restrictions must be enforced by the AI client or execution environment.

```sh
rigsmith profiles list
rigsmith profiles show default
rigsmith instructions --profile fullstack
```

To change an existing project's profile, run `rigsmith install --profile fullstack --apply` in that project. Reinstalling without a profile or release option preserves its existing selection.

## Review a skill before installation or use

All five shipped profiles select [harness-skill-scanner](../../skills/harness-skill-scanner/SKILL.md). For a manual report, ask “Use harness-skill-scanner to review skills/markdown-documentation.” The assistant reads the local package independently and compares its evidence with a read-only Python 3.11+ scan. A manual review ends with the verdict, locations, coverage gaps and next action.

A client following the shared instruction reviews every package before the first installation or update write. On each use it checks the actual package against the project’s skills-lock.json. Only a verified v2 match with full digest coverage allows a shortcut. Unlisted packages need review every time. A modified lock can undermine that check. A match establishes local consistency alone.

Use the scanner and resources in the trusted selected release. If they are missing, pause the action. Pinned projects retain their release. Custom profiles need explicit scanner selection to support the shared rule. Clients that skip shared guidance, direct CLI installs and independent client actions can bypass review. Static checks can miss contextual risks, and a review grants no new permissions.

## Create a custom profile

Save the following example as `review.json`. Agent and workflow IDs refer to their directory or file names, while standards refer to paths in the release.

```json
{
  "id": "review",
  "description": "Focused code review guidance",
  "agents": ["code-reviewer"],
  "skills": ["harness-code-review"],
  "standards": ["standards/coding.md"],
  "workflows": []
}
```

```sh
rigsmith profiles save review.json
rigsmith profiles show review
```

Then run `rigsmith install --profile review --apply` in the project where you want to use the profile. You can also create and edit profiles through the dashboard.

Custom profiles are stored in `~/.rigsmith/profiles/`. IDs use lowercase letters, numbers and hyphens. Rigsmith checks component references, required agent skills and workflow dependencies. It prevents deletion of a custom profile while a following project still depends on it. See the [profile schema](../../schemas/profile.schema.json) for the file format.

To remove an unused custom profile, run `rigsmith profiles delete review`.

## Included skills

| Skill | Purpose |
| --- | --- |
| [`harness-requirements-analysis`](../../skills/harness-requirements-analysis/SKILL.md) | Clarify requirements and acceptance criteria. |
| [`harness-code-review`](../../skills/harness-code-review/SKILL.md) | Review changes and produce actionable findings. |
| [`harness-test-planning`](../../skills/harness-test-planning/SKILL.md) | Plan verification against requirements and regression risks. |
| [`rs-natural-writing`](../../skills/rs-natural-writing/SKILL.md) | Write plainly for the documentation role or on explicit request. |
| [`markdown-documentation`](../../skills/markdown-documentation/SKILL.md) | Structure Markdown guides and technical references. |
| [`harness-ai-plans`](../../skills/harness-ai-plans/SKILL.md) | Create, execute and resume AI plans with sub-plans, progress tracking and hand-offs. |
| [`versioning-semantic`](../../skills/versioning-semantic/SKILL.md) | Assess changes and validate or compare semantic versions. |
| [`harness-servicenow-design`](../../skills/harness-servicenow-design/SKILL.md) | Evaluate ServiceNow architecture and implementation decisions. |

The harness also contains [agent definitions](../../agents/), including [Rigsmith Documentation](use-agents-and-skills.md#rigsmith-documentation), solution architect, developer, code reviewer, QA engineer and harness manager, together with [feature development and bug resolution workflows](../../workflows/).

`rigsmith context` lists the skills selected by your project and the full skill inventory of its release. Outside an installed project, `rigsmith instructions` lists the active release's inventory.

To customize how the AI planning skill names, formats and tracks plans, create a project-owned `.rigsmith/config/ai-plans.json` using the [configuration guide](../../skills/harness-ai-plans/references/configuration.md). The earlier `.ai-harness/config/ai-plans.json` location is supported for compatibility.

The AI plan management tools introduce `PLAN.md` and a plan-level `plan.json` for new plans, while retaining legacy `README.md` entry points and offering an individually reviewed migration before execution. Reviewed cleanup supports completed plans or an owner-supplied calendar-age threshold. This phase targets Windows with local NTFS storage using Python 3.11+ or standalone Windows PowerShell 5.1 or PowerShell 7+. Guarded status updates, migration and cleanup require filesystem transaction support, and operations fail closed when protection is unavailable. Linux and other POSIX support is deferred. See the [skill](../../skills/harness-ai-plans/SKILL.md), [management contract](../../skills/harness-ai-plans/references/plan-management.md) and [cleanup guide](../../skills/harness-ai-plans/references/cleanup.md) for usage and recovery.

New manifest initialization checks whether the plan volume advertises transaction support. Some pooled volumes report NTFS without this capability. If the check fails, the documents remain available for review. Verify the intended project location with a disposable plan before adopting the manifest procedure.

For manifest-backed plans, the manifest is the plan-level lifecycle record. Verify each transition on disk; if persistence fails or its outcome is uncertain, stop dependent work and inspect the checkpoint and recovery records before retrying. An installed or pinned release may contain an older planning procedure, so check the selected release and its bundled helpers before execution.

[Documentation index](../README.md)
