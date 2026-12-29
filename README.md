# Rigsmith

Rigsmith manages shared instructions, skills, agent roles and workflows for AI coding assistants. Choose a profile for each project and let it follow the active release or pin it to a specific release and profile.

Rigsmith runs locally through a CLI and a [web dashboard](docs/guides/dashboard.md). It supports Codex, Claude Code, GitHub Copilot CLI and Gemini CLI.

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
