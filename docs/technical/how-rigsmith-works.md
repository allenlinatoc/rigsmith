# How Rigsmith works

Rigsmith calls the shared collection of instructions and related artifacts a **harness**. Each installation maintains an active harness release containing the CLI, dashboard and AI guidance. Each project selects a **profile**, which describes the components of the release it needs.

```text
AI coding assistant
  └── Global client instruction router
      └── <project>/.rigsmith/RIGSMITH.md
          └── rigsmith context
              ├── Project settings and profile
              ├── Optional project notes
              └── Active or pinned release
                  ├── Shared instructions and standards
                  ├── Skills
                  ├── Agent roles
                  └── Workflows
```

The harness itself lives in the release archive. A router-only project installation manages two files under `.rigsmith/`. A reviewed Windows Codex first installation can also publish selected native agents and complete skill packages in the project.

## Follow a workflow

For workflow guidance, run `rigsmith context --workflow feature-development` and review requirements.md and design.md before approving implementation. For `rigsmith context --workflow bug-resolution`, review the reproduction and diagnosis at `approve-scope`. Withhold implementation until a human approves. If a required role is missing, stop and inspect the project profile and verified release.

Add project-specific notes to `.rigsmith/context.md` as needed. Rigsmith appends these notes to the resolved context and preserves the file during uninstall. Keep credentials and confidential local information outside shared harness files.

Project `context` reports the effective follow or pinned policy, verified release ID, profile and release directory. Selected components and their package resources come from that release; the inventory does not select them. Standalone `rigsmith instructions --profile default` describes the requested profile and active release without asserting a project policy. If project context fails, report the error and resolve it before relying on Rigsmith guidance; independent work can continue under applicable project instructions. Explicit checkout tests may use checkout resources within their stated scope.

The checkout contains the generator and candidate baseline. The installed CLI produces context and generates the managed project wrapper; the selected release supplies its shared baseline and components. Existing installations keep their archived files and wrappers until deliberately refreshed. After installing a release through the normal update process, preview a project reinstall with `rigsmith plan` and review conflicts before `rigsmith install --apply`; preserve a modified wrapper when appropriate. A new CLI can clarify source selection even when a pinned older release contains older baseline wording. Deployment and activation remain separate decisions.

## Supported AI clients

| Client | `--client` value | Default global instruction file |
| --- | --- | --- |
| Codex | `codex` | `~/.codex/AGENTS.md` |
| Claude Code | `claude` | `~/.claude/CLAUDE.md` |
| GitHub Copilot CLI | `copilot` | `~/.copilot/copilot-instructions.md` |
| Gemini CLI | `gemini` | `~/.gemini/GEMINI.md` |

Rigsmith also accounts for `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `COPILOT_HOME` and `GEMINI_CLI_HOME` when using the regular user home. If Codex has an existing `AGENTS.override.md`, Rigsmith uses that file.

The public CLI integrates through natural-language instruction routers. Skills, agent roles and workflows are discovered through `rigsmith context` and read from the selected release as needed. Windows Codex users can also review [native skill copies](../guides/windows-codex.md#windows-managed-copy-lifecycle). Each client manages permissions and execution settings. Rigsmith supplies workflow instructions for a human or assistant to follow.

Client versions, configuration overrides and remote or cloud sessions can affect discovery. Follow the [client compatibility checklist](../../tests/compatibility/checklist.md) to verify that your client loads the router, reads the project wrapper and resolves the intended release. See [validation results](../../VALIDATION.md#client-discovery) for recorded prompt-discovery checks and remaining verification gaps.

[Documentation index](../README.md)
