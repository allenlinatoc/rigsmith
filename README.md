# Rigsmith

Rigsmith manages shared instructions, skills, agent roles and workflows for AI coding assistants. Choose a profile for each project and let it follow the active release or pin it to a specific release and profile.

Rigsmith runs locally through a CLI and a [web dashboard](docs/guides/dashboard.md). It supports Codex, Claude Code, GitHub Copilot CLI and Gemini CLI.

### Approve a bundled skill once per project and release

Run `rigsmith context` in the project. Check the full release ID against your build record and review the selected package with both review passes. With an updated CLI and a release that supports `check-bundle`, run

```text
rigsmith skills trust harness-ai-plans
rigsmith context
```

Confirm the project, skill and release in the prompt. Rigsmith checks the selected profile, scanner and package contents before saving your decision in `.rigsmith/trusted-skills.json`. It preserves existing approvals for the same release. For a noninteractive owner-approved operation, pass `--release` with the full reviewed ID. Both commands accept `--project <path>`. A successful scan alone grants no approval.

Keep the approval file under owner control. Exclude it from untrusted contributions and builds. Existing valid files work as written. Rigsmith records the exact release ID and approved skill IDs. The external `skills` CLI manages `skills-lock.json` separately. A GitHub skill and a bundled skill can share a name without sharing an approval.

On routine use, look for the skill in the generated eligibility line in fresh context. The assistant runs the selected scanner's `check-bundle` on the exact release directory and repeats both checks immediately before use. A match requires the original release, current selection and complete file inventory. Mirrors, missing evidence and expired approvals require both review passes. Failed context or unsafe input stops the action. Manual, installation, replacement and update reviews always require both passes. Use Python with `-B` to keep bytecode out of the release.

To revoke the planner approval, run `rigsmith skills untrust harness-ai-plans`. Rigsmith removes the file after the last revocation. When changing releases, revoke the prior approvals by ID, review the new packages and approve the ones you want. An older pin keeps its original instructions. To roll back, revoke the candidate approvals before restoring the previous pin, then refresh context. See [validation and limitations](VALIDATION.md#bundled-skill-review-candidate).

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

## Documentation

- [Guides and technical references](docs/README.md) cover setup, workflows, administration and troubleshooting.
- Choose and customize [profiles and skills](docs/guides/profiles-and-skills.md).
- [Pin a project](docs/guides/pinning.md) or [update and roll back releases](docs/guides/update-and-rollback.md).
- [CLI reference](docs/technical/cli.md) lists commands and their purpose.
- [Development and contributing](docs/technical/development.md) covers the repository layout and test commands.
