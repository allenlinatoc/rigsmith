# Getting started

## Requirements

- Python 3.11 or later.
- Git if you intend to fetch updates from a Git repository.
- Windows or a Unix-like environment. See the [validation results](../../VALIDATION.md#windows-coverage) for platform and client coverage.
- A supported AI assistant if you want to integrate Rigsmith into your coding sessions.

The CLI and dashboard use the Python standard library, so there are no Python package dependencies to install.

## 1. Activate Rigsmith

Download or clone this repository, open a terminal in its root directory and run the following command with your preferred clients.

```sh
python -m rigsmith activate --client codex --client claude
```

Activation archives the checkout under `~/.rigsmith/releases/`, creates a launcher in `~/.rigsmith/bin/` and registers that directory on your user PATH. It also adds a marked instruction block to each selected client's global instruction file. Existing client instruction files are reviewed and backed up before changes.

On Windows, new archives inherit permissions from the `releases` folder. Keep write access limited to trusted accounts. If `rigsmith context` works in your terminal but a client gets access denied, check both the active release used by the launcher and the release pinned by the project. Older archives can have inheritance disabled. Review the parent permissions before restoring inheritance on affected folders. The client needs read and execute access.

Available `--client` values are `codex`, `claude`, `copilot` and `gemini`. Repeat the option to select multiple clients, or run `activate` in an interactive terminal to choose from a prompt.

Open a new terminal and check that the command is available.

```sh
rigsmith --help
rigsmith validate
```

## 2. Install Rigsmith in a project

For Windows Codex projects, [preview agents and skills before installing](windows-codex.md#use-codex-agents-and-skills-on-windows). For project guidance alone, run the following commands from the project directory.

```sh
cd /path/to/project
rigsmith plan --profile default
rigsmith install --profile default --apply
rigsmith status
```

Replace `/path/to/project` with the actual directory, such as `"C:\work\my-project"` on Windows.

Rigsmith creates two managed files in your project.

```text
my-project/
└── .rigsmith/
    ├── RIGSMITH.md       # Instructions for resolving project context
    └── project.json      # Selected profile and release policy
```

You can run project commands from the project root or a nested directory. To target a project from elsewhere, supply `--project /path/to/project`.

## 3. Use Rigsmith in an AI coding session

Start your AI assistant in the installed project and verify that it can load your chosen guidance. You can inspect the same context yourself with the CLI.

```sh
rigsmith context
```

The output contains the resolved release and profile, shared instructions, engineering standards, component names and the release directory where the assistant can read relevant skill and agent instruction files.

For example, ask your assistant to read the project's Rigsmith context and review a proposed change using the available code review skill. The assistant needs access to the project files and permission to run local commands.

## Try Rigsmith in an isolated home

To experiment before activating it for your regular account, run these commands from the checkout.

```sh
python -m rigsmith --home ./demo-home activate --client codex
python -m rigsmith --home ./demo-home validate
python -m rigsmith --home ./demo-home serve
```

The installation and client router files will be placed inside `demo-home/`. Its generated launcher uses that alternate home by default, even from another directory. The real user PATH remains intact.

[Documentation index](../README.md)
