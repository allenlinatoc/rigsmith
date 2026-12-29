# Development and contributing

See the [agent instructions](../../AGENTS.md#agent-specific-instructions) for the source-selection procedure when developing this repository.

## Repository structure

| Path | Contents |
| --- | --- |
| [`rigsmith/`](../../rigsmith/) | Python CLI and shared release, profile and project management engine. |
| [`webui/`](../../webui/) | Local HTTP server and dashboard assets. |
| [`harness.json`](../../harness.json) and [`HARNESS.md`](../../HARNESS.md) | Harness manifest and shared operating guidance. |
| [`agents/`](../../agents/), [`skills/`](../../skills/) and [`workflows/`](../../workflows/) | Reusable AI roles, skill packages and workflow definitions. |
| [`profiles/`](../../profiles/) and [`schemas/`](../../schemas/) | Component selections and configuration contracts. |
| [`constitution/`](../../constitution/), [`guardrails/`](../../guardrails/), [`instructions/`](../../instructions/) and [`standards/`](../../standards/) | Shared engineering and operating guidance. |
| [`playbooks/`](../../playbooks/), [`prompts/`](../../prompts/) and [`templates/`](../../templates/) | Reusable procedural and documentation resources. |
| [`adapters/`](../../adapters/) and [`examples/`](../../examples/) | Client integration references and native-format examples, including legacy installer material. |
| [`rules/`](../../rules/), [`tools/`](../../tools/), [`hooks/`](../../hooks/) and [`evals/`](../../evals/) | Supporting contracts, tool examples and evaluation scenarios. |
| [`scripts/`](../../scripts/) and [`tests/`](../../tests/) | CLI entry points, migration utilities and automated tests. |

The [AI Harness Configuration Best Practices guide](../../AI_Harness_Configuration_Best_Practices.md) provides additional background on designing portable harnesses.

## Run from source and test changes

There is no build step. Use the checkout directly and an alternate home for experiments involving installation, profiles or the dashboard.

```sh
python -m rigsmith --help
python -m unittest discover -s tests -v
node --check webui/static/app.js
node tests/dashboard_preview.js
node tests/dashboard_relocation.js
```

Node.js is required for the JavaScript checks. The Python tests use isolated temporary homes and projects. See [VALIDATION.md](../../VALIDATION.md#known-gaps) for recorded test coverage and known verification gaps, and the [dashboard smoke test](../../tests/compatibility/dashboard-smoke.md) for a manual walkthrough.

When modifying a harness component, keep profile references, required skills and workflow dependencies consistent. Update the relevant tests and [changelog](../../CHANGELOG.md) for significant behavior changes. See [AGENTS.md](../../AGENTS.md) for the repository's development guidelines.

Release staging includes the distributable files in the checkout, including new components and tests. It excludes Git metadata, local Rigsmith state, common local configuration directories, `.env` files other than `.env.example`, caches, logs and build output. Git-ignored untracked files are excluded when staging from a Git repository with Git available. Keep additional private files outside the distributable source before staging a release.

For the two fixed scripts on the designated Windows checkout, see [Run one reviewed script as Administrator](../guides/windows-test.md). The [launcher reference](windows-test-picker.md) explains how the picker checks the selection and reports failures.

[Documentation index](../README.md)
