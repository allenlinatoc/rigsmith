# Rigsmith

Rigsmith manages shared instructions, skills, agent roles and workflows for AI coding assistants. Choose a profile for each project and let it follow the active release or pin it to a specific release and profile.

Rigsmith runs locally through a CLI and a [web dashboard](docs/guides/dashboard.md). It supports Codex, Claude Code, GitHub Copilot CLI and Gemini CLI.

## Approve a bundled skill once per project and release

If you use the same bundled skill regularly, you can approve it after a full review. Rigsmith saves your decision in `.rigsmith/trusted-skills.json`. Keep this file under owner control. You don't need to edit JSON or change the external tool's `skills-lock.json`.

First, run `rigsmith skills trust --help` and `rigsmith context` in the project. The installed CLI can recognize the command while a [pinned project](docs/guides/pinning.md) still uses an older scanner. Check the full release ID against your build record. If the selected scanner lacks `check-bundle`, continue using the project's existing review procedure.

For example, follow the [owner review steps](docs/guides/profiles-and-skills.md#approve-a-bundled-skill) for the AI planner. Once the assistant and the scanner have both reviewed the package and you've resolved any concerns, run the following commands. Confirm the project, skill and release at the prompt.

```text
rigsmith skills trust harness-ai-plans
rigsmith context
```

Look for `harness-ai-plans` on the line starting with `Bundled use eligible after check-bundle`. Before each routine use, the assistant verifies the release, selection and files again. Manual scans, installations, replacements and updates still require both reviews.

To withdraw approval, run `rigsmith skills untrust harness-ai-plans`. Before approving a different release, revoke the old approvals and review the new packages. See the [CLI reference](docs/technical/cli.md#bundled-skill-approvals) for options and recovery, and [validation results](VALIDATION.md#bundled-skill-review-candidate) for tested behavior.

## Quick start

Use Python 3.11 or later. The CLI and dashboard use the standard library. Install Git to fetch updates from a Git repository. See [platform and client coverage](VALIDATION.md#windows-coverage).

### 1. Activate Rigsmith

From the downloaded or cloned Rigsmith repository, select your assistant. Replace `codex` with `claude`, `copilot` or `gemini`, or repeat `--client` for multiple assistants.

```sh
python -m rigsmith activate --client codex
```

Activation archives the checkout under `~/.rigsmith/releases/`, adds the launcher to your user PATH and updates the selected client's global instructions. Rigsmith backs up existing instruction files before changing them. To try it in isolation, see [the installation guide](docs/guides/installation.md#try-rigsmith-in-an-isolated-home).

### 2. Set up a project

Open a new terminal in the project you want to configure. Validate the active release and preview the default profile.

```sh
rigsmith validate
rigsmith plan --profile default
```

Review the proposed files and conflicts. For native agents and skills in Codex on Windows, follow the [Windows Codex guide](docs/guides/windows-codex.md) before installing. For project instructions alone, apply the reviewed plan.

```sh
rigsmith install --profile default --apply
rigsmith context
```

Check that the report shows the intended release, profile and selected components. The project settings live in `.rigsmith/project.json`, and `.rigsmith/RIGSMITH.md` tells your assistant how to load them.

### 3. Try a review

Start your assistant in the project with a change ready to review. Try this prompt.

> Run `rigsmith context` here. If the code review skill is selected, use it to review my current diff. Report findings with file paths and line numbers. Leave the files untouched.

## Run one reviewed Windows test as Administrator

Use ordinary permissions for routine tests. The Windows picker demonstrates a consent and reporting workflow for a specific reviewed checkout. Its two fixtures only write to the console. The owner must hold the independently reviewed startup procedure and approval record for that exact checkout and host. If either is missing or has changed, stop for review. See the [review checklist](guardrails/elevated-powershell.md#owner-review-checklist).

Only the owner performs startup, handles Windows consent and chooses once. An ordinary session can request consent once. An already authorized Administrator session requests it zero times. Declining consent returns 124. Cancelling the menu returns 120. Both paths start zero tests.

| Entry | Single marker | Test exit and public result |
| --- | --- | --- |
| 1. `01-Success.ps1` | `Reviewed success test` | 0 |
| 2. `02-Failure.ps1` | `Reviewed deliberate failure test` | 7 |

Return the initiating console's selection, marker count, test exit, marker, project test result, consent count and shutdown evidence. Report any refusal (121), launch problem (122) or cleanup issue (123) and preserve the observed test exit. Stop if evidence is missing or inconsistent. The third case in the test suite is simulated. New files and the junction suite are outside this menu.

## Documentation

- [Guides and technical references](docs/README.md) cover setup, workflows, administration and troubleshooting.
- Choose and customize [profiles and skills](docs/guides/profiles-and-skills.md).
- [Pin a project](docs/guides/pinning.md) or [update and roll back releases](docs/guides/update-and-rollback.md).
- [CLI reference](docs/technical/cli.md) lists commands and their purpose.
- [Development and contributing](docs/technical/development.md) covers the repository layout and test commands.
