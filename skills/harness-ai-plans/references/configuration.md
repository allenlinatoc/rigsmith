# AI plans configuration

The optional project-owned file `.rigsmith/config/ai-plans.json` is a JSON object. If absent, use the legacy `.ai-harness/config/ai-plans.json` file. Omitted fields use [defaults](defaults.json). Standard JSON does not support comments. This document describes every field. Settings influence new work and do not rename existing files or invalidate recorded links.

| Field | Type and accepted values | Default | Purpose and example |
|---|---|---|---|
| `schema_version` | Integer `1` | `1` | Identifies this configuration contract. An unsupported version requires correction. |
| `plans_dir` | Nonempty project-relative directory path, without `..`, absolute paths, or path escapes | `.rigsmith/plans` | Location for new plan directories. Example `.agents/plans`. Resolve and verify the destination is inside the project before writing. |
| `default_format` | String `human-readable` or `ai-friendly` | `human-readable` | Sets the format when the user does not specify one. Example `ai-friendly`. |
| `ai_friendly_marker` | Nonempty single-line string | `<!-- ai-friendly -->` | Identifies AI-friendly plans at their header. Example `<!-- plan-format: ai -->`. |
| `overarching_plan_basename` | Nonempty filename component without an extension or path separators, valid on the host filesystem | `PLAN` | Names the overarching plan for new directories. Explicit custom values remain valid. Flag an explicit `README` setting for the owner to retain or change; never silently edit configuration. Existing master paths come from their recorded links or manifest, not this setting. |
| `sequence_increment` | Positive integer | `1` | Sets the initial sequence and increment for new sub-plans. Example `5` produces `005`, `010`, `015`. Do not renumber existing sub-plans. |
| `handoff_policy` | String `when-needed` or `always` | `when-needed` | Records a hand-off when continuation needs context, or after every sub-plan when set to `always`. |
| `track_progress` | Boolean | `true` | Controls optional step and sub-plan progress. Plan-level manifest lifecycle updates and required suspension checkpoints remain mandatory when `false`. |
| `include_goal_summary` | Boolean | `true` | Includes a brief goal list in the completion response when creating a plan. Example `false` omits that list unless requested. |
| `max_stalled_attempts` | Positive integer | `3` | Maximum consecutive unsuccessful attempts to resolve one issue, including the initial attempt. Example `2` suspends after the initial failure and one failed recovery. |
| `suspension_scope` | String `plan` or `affected-branch` | `plan` | Suspends the whole plan, or the affected step and dependent steps while independent authorized work continues. Example `affected-branch`. |

Unknown keys, malformed JSON and invalid values require correction before affected work proceeds. Use strings and booleans as shown, without converting types. A user may explicitly request a different format or response. Project instructions and runtime restrictions remain applicable.

Example project configuration:

```json
{
  "schema_version": 1,
  "plans_dir": ".agents/plans",
  "default_format": "ai-friendly",
  "sequence_increment": 5,
  "handoff_policy": "always"
}
```
