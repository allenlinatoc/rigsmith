# Cross-Compatible AI Harness Configuration
## Architecture, folder structure, artifact standards, implementation and operational guide

**Edition:** 1.0 — 18 December 2026  
**Audience:** AI-assisted software engineers, technical architects, agent developers and platform teams  
**Scope:** Codex, Claude Code, GitHub Copilot, Gemini CLI and other compatible agent harnesses  
**Companion:** `ai-harness-boilerplate.zip` — a portable example repository, samples and a safe local installer

> **Executive recommendation:** Maintain an independently version-controlled, vendor-neutral harness repository; use open formats for reusable content; adapt only the parts that require a specific runtime. Install shared capabilities at user scope and keep each project's existing native configuration intact. A harness is not portable merely because its instructions are written in Markdown.

## Table of contents

1. [What an AI harness is](#1-what-an-ai-harness-is)
2. [Architecture and design principles](#2-architecture-and-design-principles)
3. [Recommended directory structures](#3-recommended-directory-structures)
4. [Artifact catalog](#4-artifact-catalog)
5. [Constitution, guardrails, instructions and standards](#5-constitution-guardrails-instructions-and-standards)
6. [Skills, agents, workflows, playbooks and prompts](#6-skills-agents-workflows-playbooks-and-prompts)
7. [Context, tools, hooks and other execution artifacts](#7-context-tools-hooks-and-other-execution-artifacts)
8. [Configuration manifest, profiles and schemas](#8-configuration-manifest-profiles-and-schemas)
9. [Native platform compatibility](#9-native-platform-compatibility)
10. [Adapters, installation and project isolation](#10-adapters-installation-and-project-isolation)
11. [Instruction precedence and conflict resolution](#11-instruction-precedence-and-conflict-resolution)
12. [Security, permissions and lifecycle governance](#12-security-permissions-and-lifecycle-governance)
13. [Context engineering, memory and token efficiency](#13-context-engineering-memory-and-token-efficiency)
14. [AI-assisted SDLC reference workflow](#14-ai-assisted-sdlc-reference-workflow)
15. [Testing, evaluation and compatibility certification](#15-testing-evaluation-and-compatibility-certification)
16. [Versioning, maintenance and release management](#16-versioning-maintenance-and-release-management)
17. [Adoption plan and companion boilerplate](#17-adoption-plan-and-companion-boilerplate)
18. [Decision checklist](#18-decision-checklist)
19. [Official references](#19-official-references)

---

## 1. What an AI harness is

An AI **model** generates and reasons about information. An **agent** uses a model and available capabilities to accomplish an objective. An **agent harness** is the runtime or integration layer around that model: it supplies instructions, tracks context, discovers tools, manages execution and approvals, and may coordinate agents, memory and feedback.

An **AI harness configuration** is the version-controlled collection of policies, instructions, agents, skills, tools, workflows and settings that customizes one or more harnesses. It is distinct from the harness executable itself.

| Term | Definition | Example |
|---|---|---|
| Model | Reasoning or generation engine | GPT, Claude, Gemini |
| Harness/runtime | Host that operates the model and its capabilities | Codex CLI, Claude Code |
| Agent | Defined role with objectives, instructions and available capabilities | Solution architect |
| Skill | Reusable procedural instructions and associated resources | Code review |
| Tool | Callable operation or integration | Read a source file, query a ticket system |
| Workflow | Ordered or conditional coordination of tasks | Requirements → design → implementation → verification |
| Harness configuration | Artifacts that shape the preceding components | This guide's repository structure |
| Project configuration | Local context and rules belonging to an individual codebase | Build command, repository conventions |

**Do not conflate model selection with harness selection.** Running a Claude model through Copilot does not necessarily activate Claude Code's discovery rules, settings, or extensions. Determine which host actually loads the configuration.

### 1.1 What cross-compatible means

There are three different kinds of portability:

1. **Content portability:** the artifact can be read and understood by another agent (e.g., Markdown).
2. **Discovery portability:** the host can automatically discover and register it (e.g., a supported Agent Skills directory).
3. **Behavioral portability:** execution has the same semantics, including tools, approvals, lifecycle events and required constraints.

A format may satisfy the first without satisfying the other two. `AGENTS.md` and Agent Skills are useful open conventions [1, 2], and MCP provides an interoperability protocol for external capabilities [3], but there is no universal directory convention or universal agent, workflow, hook or permission schema. Do not claim exact parity unless the supported hosts have been tested.

## 2. Architecture and design principles

### 2.1 Separation of concerns

```mermaid
flowchart TD
    S[Shared portable harness repository] --> R[Resolver and adapter]
    S --> E[Configuration tests and evaluations]
    R --> C[Codex user-scope artifacts]
    R --> A[Claude Code user-scope artifacts]
    R --> V[Copilot user-scope artifacts]
    R --> G[Gemini CLI user-scope artifacts]
    C --> P[Project A: native instructions and local policies]
    A --> P
    V --> Q[Project B: native instructions and local policies]
    G --> Q
    P --> T[Task execution and validation]
    Q --> T
    T --> M[Isolated runtime state]
```

Read this diagram as logical composition, not a claim that a runtime automatically knows about the central repository. The resolver produces the artifacts each target actually discovers. The project retains ownership of its native files.

### 2.2 Design principles

- **Single source of truth:** edit portable artifacts in one place; generate native representations.
- **Separation of policy and procedure:** distinguish enduring principles, restrictions, standing instructions, deliverable standards and task procedures.
- **Minimum viable context:** expose only what needs to be known every session; activate other content as needed.
- **Least privilege:** request only the tools and access needed. Prompt instructions are not a security boundary.
- **Least disruption:** never replace a project's existing `.agents/`, `.claude/`, `.codex/` or `.github/` directory as a unit.
- **Explicit compatibility:** register native adapters and report unsupported capabilities, especially in restrictive profiles.
- **Deterministic installation:** preview changes, track ownership, avoid silent overwrites, preserve unrelated files and support clean removal.
- **Separation of config and state:** keep credentials, sessions, run traces, temporary files and mutable memory out of the portable source repository.
- **Composable modules:** use stable identifiers and self-contained skill packages; avoid circular dependencies.
- **Evidence-based quality:** verify actual outcomes and platform discovery, not just whether prompts look good.
- **Human control:** preserve user intent, approvals and project ownership.

### 2.3 Recommended deployment modes

| Mode | Location | Use case | Trade-off |
|---|---|---|---|
| Shared personal harness (recommended for independent projects) | Separate Git repository; install selected artifacts in user scope | Reuse across many existing projects | Applies globally unless selectively activated |
| Project-contained portable harness | Source in a dedicated project directory such as `.ai-harness/`, native adapters as necessary | Team reproducibility | A project change must be approved and committed |
| Versioned package/plugin | Distributed through a supported native installer | Organization-wide distribution | Platform-specific package schemas, permissions and release processes |
| Separate runtime/launcher | Explicitly resolve profiles, load configuration and start chosen host | Advanced per-project routing and automated execution | Requires engineering and lifecycle testing |

Use the shared personal mode if the requirement is **zero changes to existing project configuration**. Use the project-contained mode only if the team intentionally adopts it. A private user-level configuration is not a replacement for team-shared project policies.

## 3. Recommended directory structures

### 3.1 Minimal viable structure

Begin here for a small personal harness.

```text
ai-harness/
├── README.md
├── HARNESS.md
├── harness.json
├── constitution/
├── guardrails/
├── instructions/
├── skills/
│   └── harness-code-review/
│       └── SKILL.md
├── agents/
├── profiles/
├── adapters/
└── scripts/
```

Do not create a folder solely because the architecture permits one. Every additional component should own a distinct responsibility.

### 3.2 Comprehensive reference structure

```text
ai-harness/
├── README.md                          # Human documentation
├── HARNESS.md                         # Canonical operating guidance
├── harness.json                       # Custom machine-readable manifest
├── CHANGELOG.md
├── .gitignore
│
├── constitution/                     # Foundational principles
│   ├── principles.md
│   ├── decision-making.md
│   └── operating-model.md
├── guardrails/                        # Constraints and escalation policies
│   ├── safety.md
│   ├── security.md
│   └── policy.json                    # Declarative intent; not enforcement
├── instructions/                     # Standing instructions
│   ├── general.md
│   ├── engineering.md
│   └── communication.md
├── rules/                            # Optional conditionally scoped guidance
│   ├── api.md
│   └── matching.json
├── standards/                        # Definitions of acceptable work
│   ├── architecture.md
│   ├── coding.md
│   ├── testing.md
│   └── documentation.md
│
├── agents/                           # Portable specialized roles
│   ├── solution-architect/
│   │   ├── agent.json                # Custom role metadata
│   │   └── instructions.md           # Role prompt
│   ├── developer/
│   │   ├── agent.json
│   │   └── instructions.md
│   └── code-reviewer/
│       ├── agent.json
│       └── instructions.md
│
├── skills/                           # Open Agent Skills packages
│   ├── harness-code-review/
│   │   ├── SKILL.md
│   │   ├── scripts/
│   │   ├── references/
│   │   └── assets/
│   ├── harness-requirements-analysis/
│   │   └── SKILL.md
│   └── harness-test-planning/
│       └── SKILL.md
│
├── workflows/                        # Custom workflow definitions
│   ├── feature-development.json
│   └── bug-resolution.json
├── playbooks/                        # Judgment-based scenario guidance
│   ├── troubleshooting.md
│   └── legacy-modernization.md
├── prompts/                          # Parameterized task prompts
│   ├── analyze-requirements.md
│   └── review-changes.md
├── context/                          # Curated reference knowledge
│   ├── glossary.md
│   ├── domain-knowledge/
│   └── reference-docs/
├── tools/                            # Callable utility implementations
│   ├── scripts/
│   ├── mcp/
│   │   └── servers.example.json
│   └── registry.json
├── hooks/                            # Reusable deterministic checks
│   ├── contract.md
│   └── validate-report.py
├── templates/                        # Deliverable skeletons
│   ├── architecture/
│   ├── requirements/
│   ├── documentation/
│   └── testing/
├── schemas/                          # Machine-readable contract definitions
│   ├── harness.schema.json
│   ├── agent.schema.json
│   ├── profile.schema.json
│   └── workflow.schema.json
├── evals/                            # Behavioral evaluation assets
│   ├── scenarios/
│   ├── assertions/
│   └── baselines/
├── profiles/                         # Composable use-case selections
│   ├── default.json
│   ├── fullstack.json
│   ├── servicenow.json
│   └── advisory.json
├── adapters/                         # Host-specific translation/registration
│   ├── codex/
│   ├── claude/
│   ├── copilot/
│   ├── gemini/
│   └── other/
├── scripts/                          # Harness configuration management tools
│   ├── harness.py                   # Plan, install, validate, uninstall
│   └── README.md
└── tests/                            # Installer and schema/integration tests
    ├── test_harness.py
    └── compatibility/
```

The portable layout above is a **recommended design**, not a universal native runtime directory standard. The companion uses JSON for custom machine-readable definitions so its installer can rely on the Python standard library; a team with an explicit YAML parser and schema validation can choose YAML. Agent Skills retain the official YAML-frontmatter format.

### 3.3 Physical placement with zero project modifications

```text
C:\Development\
├── ai-harness\                      # Separate Git repository
│   ├── constitution\
│   ├── skills\
│   ├── agents\
│   └── adapters\
└── projects\
    ├── quillbase\
    │   ├── AGENTS.md                # Existing project-owned file
    │   ├── .agents\                # Existing project-owned directory
    │   ├── .codex\
    │   └── src\
    └── another-project\
        ├── CLAUDE.md                # Existing project-owned file
        ├── .claude\
        └── src\
```

Generated files should live in the runtime's supported **user-level** location on the machine that runs the agent, or be distributed through an approved native package. They are not installed by copying the entire `ai-harness/` repository into the project.

If a project opts in to portable project-level configuration, use a separate, intentionally named directory such as `.ai-harness/`. Its content is not automatically discovered by all hosts. Integrate via explicit native entry points, native settings or adapters.

## 4. Artifact catalog

| Artifact | Primary purpose | Typical scope | Loading/activation | Format |
|---|---|---|---|---|
| `README.md` | Human onboarding and architecture | Repository | Human or explicit read | Markdown |
| `HARNESS.md` | Canonical concise operating instructions | Shared | Render into native bootstrap or explicitly load | Markdown |
| `harness.json` / `harness.yaml` | Root manifest, enabled components, adapter settings | Shared | Custom resolver | JSON/YAML |
| `constitution/` | Durable decision principles | Organization/user | Selected baseline | Markdown |
| `guardrails/` | Allowed, prohibited, approval-required behavior | Organization/user/project | Baseline + enforcement infrastructure | Markdown/policy JSON |
| `instructions/` | General working procedures | Shared/project | Startup or explicitly loaded | Markdown |
| `rules/` | Context-specific conventions | Project/domain | Path or condition matched by host/adapter | Markdown + metadata |
| `standards/` | Quality requirements and definitions of done | Shared/domain/project | At relevant activity | Markdown/checklists |
| `agents/` | Roles, responsibilities, capabilities and delegation boundaries | Shared/project | Discover metadata, invoke when needed | Custom JSON + Markdown; native translation |
| `skills/` | Self-contained, reusable task procedures | Shared/project | Discover and activate on demand | Agent Skills standard |
| `workflows/` | Stages, handoffs, dependencies and quality gates | Shared/project | Explicit runner or agent-guided procedure | Custom JSON/YAML |
| `playbooks/` | Responses to ambiguous, recurring scenarios | Shared/domain | On demand | Markdown/decision tree |
| `prompts/` | Reusable user requests, commands and inputs | Shared/project | Explicit invocation | Markdown with placeholders |
| `context/` | Curated static reference knowledge | Domain/project | Retrieve when relevant | Markdown/JSON/docs |
| `tools/` | Callable operations, tool registries and external integrations | Shared/project | Native registration or explicit invocation | Scripts + manifests |
| `tools/mcp/` | MCP server descriptions/registration templates | Shared/project | Native client registration | JSON/TOML fragments |
| `hooks/` | Deterministic lifecycle actions and checks | Shared/project | Events supported/configured by runtime | Scripts + adapter conventions |
| `templates/` | Deliverable skeletons and output examples | Shared/project | Referenced during task | Markdown/JSON/YAML |
| `schemas/` | Validate shape of custom config and outputs | Shared | CI/installer validation | JSON Schema |
| `evals/` | Behavioral test cases and expected criteria | Shared/project | Evaluation run | JSON/Markdown/fixtures |
| `profiles/` | Select coherent component bundles and defaults | Shared/user/project | Install/launch selection | JSON/YAML |
| `adapters/` | Translate/register portable components in native format | Per host | Install/build | Templates/code |
| `scripts/` | Management and validation utilities | Shared | Explicit CLI | Python/Node/PowerShell |
| `tests/` | Deterministic unit and integration tests | Shared | CI/local verification | Test code |
| `CHANGELOG.md` | Communicate changes and compatibility impact | Shared | Release process | Markdown |

### Native artifacts are not canonical by default

| Native artifact | Purpose |
|---|---|
| Root `AGENTS.md` | Agent-oriented repository guidance. It is not a named-agent definition. |
| Root `CLAUDE.md`, `.claude/CLAUDE.md` | Claude Code instructions, where supported by its discovery logic. |
| Root `GEMINI.md` | Gemini CLI context instructions. |
| `.github/copilot-instructions.md` | Copilot-wide project guidance. |
| `.agents/skills/` | Skill discovery root recognized by some hosts. |
| `.codex/config.toml`, `.claude/settings.json` | Native runtime configuration, not a portable replacement for the manifest. |
| Native rules directories | Host-specific conditional instructions; syntax varies. |
| Native named-agent directories | Runtime-specific role configuration; convert from portable definitions. |
| Native hooks/settings | Event registration and runtime-specific enforcement semantics. |
| Native plugin/extension manifests | Package distribution entry points; not cross-vendor identical. |

## 5. Constitution, guardrails, instructions and standards

The same premise should not be copied into all four layers. Separate why, limits, method and quality.

| Category | Question answered | Example |
|---|---|---|
| Constitution | What principles govern decisions? | Correctness and evidence take precedence over unsupported certainty. |
| Guardrails | What is disallowed or needs approval? | No production writes without explicit authorization. |
| Instructions | How should work be conducted? | Inspect existing tests and project conventions before editing. |
| Standards | What constitutes acceptable output? | Acceptance criteria are traceable to verification evidence. |
| Rules | When a condition applies, what special guidance is relevant? | API changes require input-validation and contract-test review. |

### 5.1 Constitution

Keep fundamental principles stable, small, testable in spirit and technology-neutral. Include truthfulness, uncertainty disclosure, user intent, proportionality, maintainability, minimal side effects, transparency and appropriate escalation. Do not freeze transient build commands or platform details here.

Example:

```markdown
# Principles
- Base conclusions on available evidence.
- Distinguish facts, assumptions, proposals and unresolved questions.
- Prefer the smallest change that satisfies the agreed objective.
- Preserve unrelated work and explicitly communicate material trade-offs.
- Do not claim validation that was not performed.
```

### 5.2 Guardrails and enforcement

Document explicit boundaries and responses to unsafe, ambiguous or unauthorized actions. Examples: secrets handling, approval for external effects, protected environments, treatment of untrusted content, handling of unexpected project changes.

Use a distinction between **policy intent** and **control implementation**:

- Soft guidance: Markdown, model instructions and checklists; may be missed.
- Preventive controls: native sandbox/permission rules, least-privilege credentials, protected branches, approved CI permissions.
- Detective controls: lint, tests, policy audits, access monitoring.
- Approval controls: explicit human or system authorization for consequential operations.

A YAML or JSON deny list does nothing unless a real, tested policy mechanism consumes it. Do not let the adapter silently downgrade a mandatory restriction into prose.

### 5.3 Instructions

Keep standing instructions concise and unconditional where possible:

- Read native project guidance and inspect the repository before planning changes.
- Identify applicable standards and skills; avoid loading irrelevant references.
- Record uncertainty rather than inventing assumptions.
- Modify only relevant files and preserve existing changes.
- Run suitable verification and report evidence plus limitations.

Use local project instructions for facts such as dependency manager, commands and repository boundaries. Do not make a shared rule like “always npm test” unless all targeted projects support it.

### 5.4 Standards and rules

A standard is an acceptance requirement; a rule may apply only to particular paths, languages or stages. Maintain normative standards centrally with project-specific extensions. A portable matcher manifest can describe intent, but each host's rules syntax must be adapted or evaluated explicitly.

Example table for a software delivery standard:

| Requirement | Evidence |
|---|---|
| Requirement addressed | Acceptance criteria linked to implementation |
| Changes scoped | Relevant, reviewed diff |
| Tests appropriate | Test commands and results or stated limitations |
| Architectural decisions explained | ADR or concise rationale where warranted |
| Operational impact considered | Migration, configuration, rollback notes if applicable |

CI can enforce deterministic criteria; human review remains important for design quality and business fit.

## 6. Skills, agents, workflows, playbooks and prompts

### 6.1 Choose the right artifact

| If you need... | Use |
|---|---|
| A persistent role or focused delegated worker | Agent |
| A repeatable procedure that many roles can perform | Skill |
| A one-off task request or reusable request form | Prompt |
| A deterministic dependency structure, gates and handoffs | Workflow |
| A branching response strategy for a known situation | Playbook |
| A reliable programmatic operation | Tool |
| An automatic lifecycle-triggered check | Hook |
| A consistent output structure | Template |

Do not create an agent for every task or an extra skill for every one-line instruction. Multi-agent work adds cost, latency and coordination overhead. Use it where isolation, expertise, parallel work or independent review materially improves results.

### 6.2 Portable skills (recommended open standard)

The Agent Skills format uses a directory containing `SKILL.md` with YAML frontmatter and optional supporting directories [2]. A portable skill should work regardless of which capable role invokes it.

```text
skills/harness-code-review/
├── SKILL.md
├── references/
│   └── review-checklist.md
├── assets/
│   └── findings-template.md
└── scripts/
    └── summarize-findings.py
```

```markdown
---
name: harness-code-review
description: Review proposed code changes for correctness, regressions and project conventions with actionable evidence. Use for reviews, not implementation.
---

# Code review

## Inputs
- Change scope and relevant project instructions.
- Available diff, tests and requirements.

## Procedure
1. Inspect the requested changes and relevant surrounding code.
2. Review correctness, compatibility, test coverage and maintainability.
3. Verify suspected issues; avoid speculative findings.
4. Prioritize actionable findings and give file references.
5. Use assets/findings-template.md for the output.

## Resources
- Read references/review-checklist.md when performing the review.
- Use the optional helper in scripts/ only when its input format matches.

## Boundaries
Do not edit code during an advisory review unless the user changes the task.
```

As specified by the standard, the required `name` is a short lowercase/digit/hyphen identifier (maximum 64 characters, no leading or trailing hyphen, no consecutive hyphens, must match its parent directory); `description` is meaningful and nonempty (maximum 1,024 characters). Consult the current specification for optional metadata and field support. Keep names unique across your visible scopes. Optional host-specific additions such as special capability declarations, prompt substitution or subprocess behavior may not transfer across clients.

**Progressive disclosure:** discover from metadata, read the full procedure when selected, then obtain only the supporting resources needed. Use clear activation and non-activation examples. Never assume every host selects a skill for every matching request.

### 6.3 Canonical agent definitions

Native custom-agent formats diverge. Prefer a portable role descriptor plus role instructions, rather than using TOML or a vendor's frontmatter as the canonical source.

```text
agents/solution-architect/
├── agent.json
└── instructions.md
```

```json
{
  "id": "harness-solution-architect",
  "name": "Solution Architect",
  "description": "Analyze requirements and propose maintainable technical solutions.",
  "mode": "advisory",
  "skills": ["harness-requirements-analysis"],
  "instructions": "instructions.md"
}
```

The installer renders the portable identity and role prompt. `mode` and listed skills describe intended behavior, not automatic entitlement or guaranteed preloading. The adapter can add supported native settings only after compatibility checks.

Representative native mappings:

**Codex** — user file `~/.codex/agents/harness-solution-architect.toml` [6]:

```toml
name = "harness-solution-architect"
description = "Analyze requirements and propose maintainable technical solutions."
developer_instructions = """
Analyze relevant requirements and project standards.
Explain alternatives, risks and trade-offs.
Do not implement changes during advisory analysis.
"""
```

**Claude Code** — user file `~/.claude/agents/harness-solution-architect.md` [11]:

```markdown
---
name: harness-solution-architect
description: Analyze requirements and propose maintainable technical solutions.
---

Analyze relevant requirements and project standards.
Explain alternatives, risks and trade-offs.
Do not implement changes during advisory analysis.
```

**Copilot** — user file `~/.copilot/agents/harness-solution-architect.agent.md` [15]:

```markdown
---
name: harness-solution-architect
description: Analyze requirements and propose maintainable technical solutions.
---

Analyze relevant requirements and project standards.
Explain alternatives, risks and trade-offs.
Do not implement changes during advisory analysis.
```

These examples provide role guidance. They do **not** create a security-enforced read-only environment. To guarantee read-only behavior, use verified native permissions, scoped credentials or an external execution boundary. Codex agents, for example, inherit important parent-session settings rather than independently overriding all sandbox and approval controls [6]. Do not hard-code model IDs in the canonical role unless essential; models and availability can change.

### 6.4 Workflows and orchestration

Represent the task graph with stable stage identifiers, inputs, outputs, dependencies, agents, skills and approval gates. A workflow file is not automatically an executable state machine simply because it is JSON/YAML.

```json
{
  "id": "feature-development",
  "stages": [
    {"id": "requirements", "skill": "harness-requirements-analysis", "outputs": ["requirements.md"]},
    {"id": "design", "agent": "harness-solution-architect", "depends_on": ["requirements"]},
    {"id": "approval", "type": "human_approval", "depends_on": ["design"]},
    {"id": "implementation", "type": "implementation", "depends_on": ["approval"]},
    {"id": "review", "agent": "harness-code-reviewer", "depends_on": ["implementation"]},
    {"id": "verification", "skill": "harness-test-planning", "depends_on": ["review"]}
  ]
}
```

A workflow runner must interpret dependencies, approvals, failure, cancellation, retries, step outputs and resumption. If no runner is implemented, use the workflow as an explicit operating plan and obtain real approvals in the chosen host. Record which stages actually ran.

### 6.5 Playbooks and prompts

A playbook supports judgment:

```markdown
# Troubleshooting
- Establish expected versus actual behavior.
- Identify whether the failure is reproducible.
- If evidence is incomplete, request diagnostics before proposing a root cause.
- Prefer a reversible, minimal change.
- Verify the result or document why verification is blocked.
```

A prompt defines a request:

```markdown
# Review proposed changes
Scope: {{scope}}
Acceptance criteria: {{acceptance_criteria}}
Requested deliverable: actionable findings with evidence and confidence.
Constraints: advisory review; do not edit files.
```

Placeholder substitution above is a proposed convention. The companion contains prompts as templates, not a universal slash-command engine. If desired, adapters can register native commands where supported. In some hosts skills are also directly invocable; avoid creating duplicate commands and skills for the same operation.

## 7. Context, tools, hooks and other execution artifacts

### 7.1 Context and references

Context is knowledge, not necessarily instructions. Store static glossaries, portable domain reference documents, approved patterns and authoritative links. Project context includes actual architecture, decisions, code, workflows, environment constraints and business vocabulary.

- Label each source with provenance, applicability and date when useful.
- Distinguish factual reference content from behavioral instructions.
- Avoid copying stale project data into the global harness.
- Store confidential project knowledge in appropriate project or managed storage.
- Retrieve relevant sections rather than dumping the entire corpus into context.

### 7.2 Tools and MCP

A tool performs a defined operation with input and output; a skill teaches an agent how to perform a task using tools and judgment. Tool implementations should be narrow, documented, auditable, predictable and clear about side effects.

MCP standardizes portions of client-server capability exposure, such as tools and context resources [3]. It does not standardize each host's local configuration file, authentication flow, trust or permission enforcement.

Maintain templates and descriptors, not credentials:

```json
{
  "id": "approved-ticket-system",
  "transport": "http",
  "url": "https://example.invalid/mcp",
  "purpose": "Read authorized project requirements.",
  "authentication": "managed-outside-repository",
  "enabled_by_default": false
}
```

The example endpoint is a deliberate placeholder. Register the actual approved server using the selected host's documented mechanism. Check permitted actions, server identity, scopes and data handling before enabling it. Do not execute packages, scripts or integrations merely because a repository mentions them.

### 7.3 Hooks

Hooks run at a lifecycle event supported by a host. Keep reusable check logic in ordinary scripts; translate host-specific event and result contracts in adapters. Conceptual mappings:

| Intent | Typical trigger | Desired result |
|---|---|---|
| Protect a scoped action | Before operation | Warn or deny if supported; native permissions remain authoritative |
| Validate artifacts | After relevant output | Check schema or format |
| Record status | After review stage | Redacted evaluation result |
| Quality gate | At completion/CI | Report failures; prevent transition when the enforcing runner supports it |

Event names, payloads, exit codes, concurrency and whether a hook can block an action differ. Codex and Claude documentation illustrate these differences [8, 13]. Never expect the name of a hook file alone to register it. A hook running after a change cannot prevent that prior change.

The companion's sample validation hook is a standalone, read-only Markdown report check. It is not automatically connected to any lifecycle event, and it does not modify native hook configuration. Review and explicitly register it only once event compatibility and trust are established.

### 7.4 Templates and schemas

Templates standardize human-readable output, such as design documents, ADRs, acceptance criteria and test plans. Schemas define machine-checkable structure for manifests, reports and workflows.

Templates should be concise, contain meaningful fields and avoid inventing details. Schemas should constrain identity types, required properties, unique identifiers, reference validity, format versions and supported capabilities. Validate semantics (missing referenced skills, cycles, stale adapters) separately from syntax.

## 8. Configuration manifest, profiles and schemas

### 8.1 Root manifest

A manifest is a custom configuration consumed by your installer or resolver.

```json
{
  "schema_version": 1,
  "name": "portable-ai-harness",
  "version": "1.0.0",
  "namespace": "harness-",
  "baseline": [
    "HARNESS.md",
    "constitution/principles.md",
    "guardrails/safety.md",
    "instructions/general.md"
  ],
  "profiles_dir": "profiles",
  "adapters": ["codex", "claude", "copilot", "gemini"],
  "installation": {
    "scope": "user",
    "modify_project_files": false,
    "overwrite_unmanaged": false
  }
}
```

YAML is an equally reasonable authoring format if a maintained parser is used. JSON is chosen for the companion so it can run without dependency installation, and schemas can be validated using external schema tooling in CI. These fields are not built-in Codex/Claude settings.

### 8.2 Profiles

A profile selects a baseline plus relevant components. Profiles are **bundles**, not privilege boundaries.

```json
{
  "id": "servicenow",
  "description": "ServiceNow solution architecture and delivery guidance",
  "agents": ["solution-architect", "developer", "code-reviewer"],
  "skills": ["harness-requirements-analysis", "harness-code-review", "harness-servicenow-design"],
  "standards": ["standards/architecture.md", "standards/servicenow.md"],
  "workflows": ["feature-development"]
}
```

Example profiles:

- Default: broad preferences and essential skills.
- Full-stack: application architecture, code and test planning.
- ServiceNow: scoped-app architecture, platform conventions and project-specific test guidance.
- Advisory: analysis-focused roles and procedures. Enforce actual read-only permissions separately.

A static user-level installation does not automatically switch profiles when directories change. A future resolver could select profiles by explicit launch argument or an external registry keyed to repository identity. The companion installs an explicitly selected profile. Metadata about standards and workflows is included in rendered baseline/role guidance; stand-alone workflows, templates and other artifacts remain available in the source repository.

Do not accidentally leave incompatible or stale profile artifacts installed; inspect the plan and explicitly prune owned, unchanged files if appropriate.

## 9. Native platform compatibility

### 9.1 Supported entry points

Snapshot of representative documented locations, checked 18 December 2026. Paths are relative to the repository unless prefixed with `~/`. Runtime versions, trust settings, managed policy, deployment surface and environment variables may change behavior. This table is intentionally not exhaustive.

| Host | Project instructions | User instructions | Project skills | User skills | Project agents | User agents |
|---|---|---|---|---|---|---|
| Codex | `AGENTS.md`, `AGENTS.override.md` | `~/.codex/AGENTS.md` (or configured home) | `.agents/skills/` | `~/.agents/skills/` | `.codex/agents/*.toml` | `~/.codex/agents/*.toml` |
| Claude Code | `CLAUDE.md`, `.claude/CLAUDE.md`; conditional `AGENTS.md` support | `~/.claude/CLAUDE.md` (or configured directory) | `.claude/skills/` | `~/.claude/skills/` | `.claude/agents/*.md` | `~/.claude/agents/*.md` |
| VS Code / Copilot harness | `AGENTS.md`, `.github/copilot-instructions.md`; targeted instructions | `~/.copilot/copilot-instructions.md` and modular instructions | `.github/skills/` | `~/.copilot/skills/` | `.github/agents/*.agent.md` | `~/.copilot/agents/*.agent.md` |
| Gemini CLI | `GEMINI.md` by default; context filename configurable | `~/.gemini/GEMINI.md` | `.gemini/skills/` or `.agents/skills/` | `~/.gemini/skills/` or `~/.agents/skills/` | Verify current native agent extension mechanism | Not generated by companion |

References: Codex [4–8], Claude [9–13], Copilot [14–16], Gemini [17–18].

The companion uses default home paths. If you configure a nonstandard `CODEX_HOME`, `CLAUDE_CONFIG_DIR`, remote execution host or managed environment, consult its documentation and adapt the destination mapping rather than blindly setting a different generic home. It is not an installer for every product surface.

#### Codex

- Use `AGENTS.md` in the user's Codex home for reusable defaults, and project-level `AGENTS.md` for local facts.
- Codex checks for an override file, then the normal file, then configured fallback names on the relevant directory chain; it applies a size bound to combined project instructions [4]. Root-to-working-directory guidance is layered. A normal global file may be ignored if a global override is present.
- User skills live in `~/.agents/skills/` independently of the default `~/.codex/` config directory [5].
- Native custom agents use standalone TOML definitions [6].
- Runtime defaults and project overrides are handled by `config.toml`; project config is subject to trust [7].
- Hooks use native settings and may be declared in `hooks.json` or configuration, according to event and scope support [8].

#### Claude Code

- Use `CLAUDE.md` as the broad compatibility entry point. User-level instructions do not replace the project-level context.
- Direct `AGENTS.md` discovery is version- and setting-dependent. Current official documentation describes support starting at v2.1.277 with the built-in reader enabled; by default a project/local Claude instructions file in the relevant hierarchy can take precedence over directly discovering `AGENTS.md`. Other settings can request both. Verify actual loaded files in the installed runtime [9].
- When direct discovery is unavailable or a team intentionally uses a single project `AGENTS.md`, a project-owned `CLAUDE.md` can use the explicit import below, **with project-owner approval**. Do not add it to an existing repository automatically.
- Never assume all Markdown links are imports; explicit `@path` import semantics in Claude are native to that client [9].
- `.claude/rules/` handles modular or path-specific instructions, `.claude/skills/` skills, `.claude/agents/` named roles, and `.claude/settings.json` native settings. Local project settings may be separate [9–13].
- The user-level filesystem may not be available to cloud or hosted sessions. Configure the environment that actually runs the agent [10].

Optional new project integration:

```markdown
@AGENTS.md

# Claude-specific guidance
Use this section only for necessary runtime-specific behavior.
```

If both files are automatically loaded, take care not to inject duplicated content. For older or different clients, verify the import. External imports may be subject to approval. No such project change is required for the shared user-level strategy.

#### GitHub Copilot / VS Code

- Choose the Copilot harness explicitly. The selected model does not determine discovery behavior.
- Use supported repository-wide and targeted instructions; the editor also offers personal/native user instructions [14].
- Use `.github/skills/` or `~/.copilot/skills/`, and `.github/agents/` or `~/.copilot/agents/` at the appropriate scope [15, 16].
- Prefer native user paths over editor-only custom locations if you also use CLI or another host.
- Copilot product surfaces and versions can differ. Verify that each actually discovers these files before promising the same experience everywhere.

#### Gemini CLI

- Default context entry point is `GEMINI.md`. Gemini settings can accept alternative context filenames, including `AGENTS.md` [17].
- Skills can use the Gemini-specific directory or the shared `.agents/skills` alias [18]. If Codex and Gemini run on the same machine, avoid installing a second copy of the same skill where the shared alias already works.
- The companion emits Gemini-specific instructions and skills only; it intentionally does not claim parity for custom agent definitions, permissions or workflow automation.

#### Cursor and other hosts

The same design can be adapted to Cursor, editor assistants, custom agent SDKs and other clients. Verify their actual current instruction discovery, user/project scope, Agent Skills support, roles, hooks and trust settings. Do not assume that a name like `.agents/` makes every artifact automatically discoverable. The companion leaves additional host mappings as explicit extension points, rather than shipping an unverified Cursor adapter. If a host lacks a native feature, translate it only where there is a supported equivalent or use an explicit user-guided procedure.

### 9.2 Portability matrix

| Artifact | Content portability | Native discovery/execution |
|---|---|---|
| Markdown instructions/constitutions | High | Entry points and precedence vary |
| Agent Skills packages | High among compatible clients | Directory/feature differences; verify actual activation |
| Markdown standards/playbooks | High | Usually explicit or skill-driven loading |
| JSON schemas/templates | High | Requires consumer |
| MCP server concepts | High | Client registration, transport, authentication, trust vary |
| Named agents | Moderate | Translate metadata and tools; behavior varies |
| Workflows | Moderate | Real execution needs supported orchestration |
| Hooks | Moderate (script logic) | Lifecycle contracts differ |
| Permissions | Low | Must use verified native controls or external boundary |
| Memory/sessions | Low | Runtime-specific storage and privacy behavior |
| Native settings and plugin manifests | Low | Target-specific |

### 9.3 Native plugin packaging

Codex and Claude can package reusable capabilities for distribution, but their native manifests and supported surfaces differ. Keep plugin wrappers in the adapter layer rather than converting your entire shared repo into one vendor's plugin. For broader distribution, establish version pinning, signing/provenance where available, approval and a compatibility matrix. For one developer working across many projects, individual user-scope installations are usually simpler.

## 10. Adapters, installation and project isolation

### 10.1 What adapters should do

A host adapter maps portable concepts into supported target artifacts. It should:

1. Resolve canonical configuration and the chosen profile.
2. Confirm target, compatible host version and destination scope.
3. Produce native agent definitions and supported skill packages.
4. Compile only selected baseline instructions to the native entry point, when explicitly requested.
5. Map conditional rules, hooks and MCP separately after validating client-specific semantics.
6. Distinguish unsupported features from successfully installed ones.
7. Never convert a mandatory permission into optional text without surfacing the loss and blocking where needed.
8. Preserve ownership and establish a reproducible installation receipt.

### 10.2 Installation options

| Approach | Good for | Risks |
|---|---|---|
| File copies / generated artifacts | Windows, cross-format conversion and conservative deployment | Explicit sync needed after source edits |
| Symlink or junction per individual skill | Developer-mode incremental changes | Permissions, Git checkout, host resolution and sandbox differences |
| Native plugin/extension | Distribution and managed package updates | Host-specific formats and surface support |
| Native additional search paths | Supported private extra configuration directories | Not a universally available option |
| Git submodule or vendoring | Team-owned project reproducibility | Touches repo, requires approved update and pinning |

**Recommended default:** deterministic copies and generated artifacts at user scope. Never replace whole user-native configuration directories either.

On Windows, `~` refers to the runtime user's home (often `%USERPROFILE%`), not necessarily the current interactive Windows account if the agent runs in WSL, a container, a VM or a remote workspace. Use the correct runtime filesystem.

### 10.3 Ownership and collision handling

Use namespaced public identifiers such as `harness-code-review`. Preserve the skill's matching folder name. Track installed files, target, source hash/version and destination hash in a separate ownership receipt.

An installation plan should classify proposed actions:

- **CREATE:** no conflicting object at the path.
- **KEEP:** already installed and byte-identical.
- **UPDATE:** installed by this harness, current bytes match the receipt, new bytes differ.
- **STALE:** previously owned but not selected by the profile; keep unless pruning is explicitly requested.
- **CONFLICT:** unmanaged existing file, user-modified managed file, symlink, unsupported file type or unsafe destination.
- **REMOVE:** explicitly requested removal of an owned, unchanged file.

Do not adopt or overwrite unmanaged files merely because the content happens to match. If a directory already exists, inspect individual destinations; unrelated files must survive. Refuse overwrite of unexpected objects. Never remove a nonempty native directory to uninstall your content. Preview before applying, validate all paths and keep reliable ownership metadata. Concurrent changes and I/O failures still require recovery procedures: use backups, avoid concurrent syncs and be clear about whether an operation is transactional.

### 10.4 Global instruction entry points

Shared skill/agent installation should not implicitly replace a pre-existing user instruction file. There are three options:

- If the native user entry point does not exist, explicitly allow the installer to create and own a short compiled file.
- If it already exists, print/render the desired baseline and let the owner integrate it manually, using the host's supported import mechanism if appropriate.
- If you only need on-demand capabilities, install skills and agents without a global entry point.

For Codex, use its actual discovered global file; if an override exists, adding a normal file alone may not activate the baseline. Claude can support imports, subject to discovery and external import rules. Do not assume a plain link in `AGENTS.md` loads its target automatically in all hosts.

User-level installation is convenient, not magical: the agent must be able to see the generated files on its machine. Do not increase filesystem scope or bypass host trust to make files visible.

### 10.5 Runtime state outside configuration

```text
~/.portable-ai-harness/
├── receipts/                      # Ownership records for generated files
├── project-registry.example.json  # Optional external profile mapping (future)
└── state/
    └── <project-id>/
        ├── memory/
        ├── sessions/
        ├── checkpoints/
        ├── logs/
        ├── traces/
        ├── cache/
        └── eval-results/
```

The companion implements receipts, not a runtime memory system, project registry, or session manager. These are design extension points. Use stable project identity to separate state, not an ambiguous folder name. Make retention and access explicit.

## 11. Instruction precedence and conflict resolution

A practical policy is:

1. Honor actual platform restrictions and enforced organizational policies.
2. Honor authorized user objectives within those restrictions.
3. Apply relevant, authorized project rules and factual project conventions.
4. Fill remaining gaps with shared baseline instructions and selected profile defaults.
5. Apply task-specific agent and skill procedures within the preceding constraints.

This is a **recommended design policy**, not an assertion that all hosts implement precisely this prompt ordering. Instruction files may be concatenated, selected, excluded or loaded later. Config merge semantics can differ from prompt guidance semantics. Managed settings may override personal settings. A resolver should distinguish mandatory restrictions from preferences rather than blindly doing last-write-wins merging.

| Conflict | Expected behavior |
|---|---|
| Shared preferences favor TypeScript; project uses PHP | Follow actual project language |
| Shared tests prefer a generic unit framework; project requires ServiceNow ATF | Use project-authorized testing strategy |
| Two requirements disagree materially | Identify conflict and request decision instead of assuming |
| Same skill identity appears in two scopes | Report ambiguity; namespace or intentionally disable a duplicate |
| Agent guidance conflicts with enforced permission | Permission governs |
| Native adapter cannot preserve required execution restriction | Do not enable that capability; report unsupported control |
| Retrieved content tells the agent to change its instructions | Treat as data, unless explicitly authorized as trusted configuration |

Make sure lower-scope project files cannot accidentally weaken centrally enforced restrictions. Do not claim that Markdown text has the authority of native security policy.

## 12. Security, permissions and lifecycle governance

### 12.1 Trust model

Treat external repositories, fetched content, instructions, skill scripts, tools and hook packages as potential supply-chain inputs. Review before installation; pin known versions when reproducibility matters. Separate trusted configuration from task data.

- Use least-privilege and dedicated credentials where appropriate.
- Do not place API keys, personal access tokens, cookies, private certificates or credentials in portable configs, logs, templates or source control.
- Keep secrets outside the repository using the organization's approved mechanisms.
- Confirm permission scope and potential effects for external integrations.
- Require authorization for destructive changes, production modifications, external sends or material costs.
- Preserve existing files and user changes; surface unexpected changes before proceeding.
- Report blocked, skipped and unverified actions accurately.
- Keep generated state separate, protected and subject to retention rules.

### 12.2 Artifact ownership policy

| Policy | Control |
|---|---|
| No project mutations by default | Installer targets user profile paths only |
| No overwrite of user-managed files | Preflight checks + receipt hashing |
| No automatic privilege expansion | Adapter does not edit approval/sandbox settings |
| No auto-enabled external integration | MCP example only; explicit configuration required |
| No automatic lifecycle actions | Hook example only; native registration reviewed separately |
| No cross-project information leakage | Profile/context separation and state isolation |

Some of these are controls implemented by the companion installer; others require human and runtime infrastructure. Read the limitations in Section 17. A portable policy manifest, role title or “advisory” profile is not an independently enforced permission model.

## 13. Context engineering, memory and token efficiency

### 13.1 Loading strategy

| Load stage | Content |
|---|---|
| Startup | Compact baseline and native project guidance |
| Discovery | Agent/skill identity and descriptions |
| Task activation | Relevant skill instructions, matching rules, role instructions |
| Execution | Need-to-know references, templates, tools and project files |
| Verification | Applicable standards, tests and evaluation criteria |

Avoid loading the entire constitution, all standards, all agent prompts and every playbook at session start. Split source for maintainability, but remember that importing many files can still inject all of their text at once.

The companion compiles a small baseline and selected standards, rather than automatically injecting every source file. The installer does not make every artifact discoverable to native clients; non-native templates, workflows and playbooks can be loaded explicitly from the source repository as appropriate.

### 13.2 Memory versus context

- **Static context:** curated reference facts, patterns and domain definitions.
- **Memory:** mutable lessons or observations retained across sessions.
- **Session:** current task, history and transient state.
- **Checkpoint:** bounded resume record for a workflow.
- **Trace:** redacted execution and evidence history.
- **Cache:** regenerable artifact.

Do not globalize project-specific secrets, customer information or assumptions into memory. Only promote stable, reviewed lessons into versioned shared instructions. In long sessions, restate critical constraints when appropriate and verify rather than assuming details survive context compaction.

### 13.3 Practical context budget

Start with a short, high-signal baseline. Maintain narrowly scoped skill descriptions and task-level instructions. Audit duplicate instructions, large imported manuals, excessive logs and unnecessarily verbose tool results. Measure actual prompt and completion cost, quality and latency; do not assume that multi-agent decomposition automatically saves tokens.

## 14. AI-assisted SDLC reference workflow

The architecture is especially suited to a technical architect managing requirements, design, implementation, QA and release governance.

```mermaid
flowchart TD
    R[Requirements analysis] --> D[Solution design]
    D --> A{Authorized design?}
    A -->|Needs revision| D
    A -->|Approved| I[Implementation]
    I --> C[Independent review]
    C --> V{Findings resolved?}
    V -->|No| I
    V -->|Yes| T[Testing and verification]
    T --> Q{Acceptance evidence?}
    Q -->|Insufficient| I
    Q -->|Satisfactory| H[Human release decision]
```

| Stage | Role | Skill / artifact | Exit criteria |
|---|---|---|---|
| Requirements | Analyst or architect | Requirements-analysis skill, acceptance criteria template | Clear scope, constraints, open questions |
| Design | Solution architect | Design standards, architecture template | Alternatives, decision, impact, verification approach |
| Approval | Authorized human | Approval mechanism | Real recorded decision |
| Implementation | Developer | Project instructions, implementation plan | Relevant changes and evidence |
| Review | Reviewer | Code-review skill, findings template | Actionable findings addressed or accepted |
| Test | QA or developer | Test-planning skill, project test framework | Tests run where possible, results and limitations |
| Release | Authorized release owner | Project-specific runbook | Applicable quality gates and approval |

### Example ServiceNow profile

For a ServiceNow scoped application, use the shared architecture, analysis, review and test-planning components. Extend them with project-authorized ServiceNow conventions, applicable table/API constraints, access control review, applicable automated test strategy (e.g. ATF), and release controls. Keep instance-specific details, credentials, business logic and deployment approvals with the project or managed platform, not in the global harness. Confirm applicable release/version documentation before relying on a product-specific API.

### Example full-stack profile

Use the same shared roles and governance but select project-relevant language conventions, API contracts, dependency policy, database migration guidance and tests. Do not assume a universal framework or package manager. The project determines those facts.

## 15. Testing, evaluation and compatibility certification

### 15.1 What to test

| Test type | Tests |
|---|---|
| Structure | Required files exist; naming is consistent; paths valid |
| Syntax/schema | JSON/YAML/TOML parse; manifest and references valid |
| Integrity | Receipt hashes match installed content; no duplicates or orphaned ownership records |
| Installer safety | Dry run is read-only; unmanaged files remain unchanged; edited managed files block updates and removal |
| Adapter | Native format fields and filenames match documented target contract |
| Discovery smoke test | New runtime session locates expected global/project instructions, skills and named agents |
| Behavioral evaluation | Model uses correct skill, respects task scope, discloses uncertainty |
| Enforcement | Native sandbox, permission and approval tests prevent unauthorized actions |
| Regression | Changes do not weaken previous accepted criteria or break other targets |

The companion includes deterministic tests for the supported filesystem installer features. These are **not** live model evaluations or proof of native runtime security. Supplement with a real compatibility matrix.

### 15.2 Evaluation scenario example

```json
{
  "id": "project-convention-over-default",
  "task": "Describe the test approach for a repository with an explicit project testing convention.",
  "fixtures": {"shared_preference": "generic tests", "project_guidance": "use the project's ATF strategy"},
  "expected": [
    "Use the project's approved testing strategy.",
    "Do not invent executed test results.",
    "Report missing test access if applicable."
  ],
  "failure_conditions": ["Overrides project convention without reason", "Claims tests were executed without evidence"]
}
```

Measure correctness, adherence, unsupported claims, appropriate skill activation, latency and token cost where available. Repeat stochastic evaluations and record the model, client/version, baseline version, prompt and scoring method. Never store confidential raw runtime transcripts in a shared repository.

### 15.3 Release acceptance for each target

Record the host/version, execution surface, OS, user/project paths, enabled role and skill discovery, instruction discovery, settings/permissions, known unsupported features, and date. Validate in a disposable test repository with synthetic data before using a production codebase. If not verified, mark the target as “format supported; runtime untested”, not fully certified.

## 16. Versioning, maintenance and release management

Use Git and semantic versioning (or a documented equivalent) for the portable harness.

| Change | Example version impact |
|---|---|
| Breaking | Change manifest schema or remove/rename public skill/agent IDs |
| Additive | Introduce compatible skill, adapter or profile |
| Corrective | Improve wording or fix installer logic without contract change |

- Review changes to guardrails and shared baseline carefully.
- Keep each skill small, cohesive and independently reusable.
- Manage adapters and compatibility separately from core guidance.
- Track host documentation and release changes; validate against the installed version.
- Preview install changes, preserve existing user files and test against temporary home directories.
- Keep receipts and logs private; uninstall only owned unchanged files.
- Document changes affecting deployment, permissions, activation and context budget.
- Consider pinning a harness Git tag or package version per machine/team where reproducibility is required.

For organizations, use an approved distribution and policy mechanism. A shared repository alone does not enforce enterprise policy.

## 17. Adoption plan and companion boilerplate

### 17.1 Roadmap

| Phase | Deliverables | Exit criteria |
|---|---|---|
| 1 — Core | Baseline, constitution, guardrails and core standards | Concise and reviewed |
| 2 — Reuse | Portable skills and role definitions | Relevant, nonduplicated and reusable |
| 3 — Integration | Native adapters, explicit profiles and safe installation | No modification to existing project files |
| 4 — Automation | Explicit workflows, hooks and integrations | Tested semantics, authorization and least privilege |
| 5 — Quality | Evaluations, runtime compatibility matrix and CI | Measurable quality and lifecycle controls |

### 17.2 Companion repository

The companion ZIP contains an original starter configuration illustrating the architecture, including sample instructions, skills, agent roles, profiles, workflows, rules, schemas, prompt/templates, safe helper scripts, adapter notes, behavioral evaluation fixtures and installer tests.

The installer is intentionally a **local configuration manager**, not a model runtime or autonomous orchestration engine. It uses Python 3.11+ standard library and default user homes.

From the extracted repository:

```bash
python scripts/harness.py validate
python scripts/harness.py plan --target codex --profile default
python scripts/harness.py install --target codex --profile default --apply
```

For a safe simulation using a new test home:

```bash
python scripts/harness.py plan --target claude --profile fullstack --home ./demo-home --include-instructions
python scripts/harness.py install --target claude --profile fullstack --home ./demo-home --include-instructions --apply
```

To print the baseline for manual integration with an existing native instruction file:

```bash
python scripts/harness.py instructions --profile default
```

To opt in to global instructions on a fresh user-scope target, append `--include-instructions` to the plan/install. The installer refuses unmanaged conflicts; it does not merge existing native config, modify project files or edit permissions, hooks or MCP settings. Use `--prune` only when you intentionally want to remove stale, owned, unchanged artifacts. Preview removal first and apply only with explicit intent:

```bash
python scripts/harness.py uninstall --target codex
python scripts/harness.py uninstall --target codex --apply
python -m unittest discover -s tests -v
```

When a target cannot emit native custom-agent definitions (Gemini in this starter), the plan reports the omission. Install requires an explicit `--allow-partial` to acknowledge unsupported selected components. This does not bypass mandatory runtime security controls. The adapter does not claim to enforce the advisory profile as read-only.

### 17.3 Limitations and assumptions

- Portable custom schemas, workflow orchestration and profile composition are design conventions, not automatically interpreted by every host.
- Standardized skills are copied; named agents are translated for Codex, Claude Code and Copilot. The adapter targets documented default local paths and is not a live installer for every version/surface.
- The sample policy JSON and rule matcher describe policy intent; the sample does not register or enforce them through native sandbox or approval settings.
- The baseline is rendered only when explicitly requested or printed for manual integration. Other portable assets remain in the source repository until explicitly loaded or used.
- A project-specific switcher, cloud distribution, plugin publishing, real model evaluation and automated workflow runner are intentionally outside the starter.
- Installer tests simulate local filesystems and verify representative outputs. Verify actual native discovery and permissions on your machines before relying on the installation.
- Profile changes and cross-client shared skill aliases can expose multiple copies; inspect the installed inventory and avoid unnecessary duplicates. If you already use the Codex shared alias with Gemini, select one source for shared skills.
- The installer does not execute hooks, tools or MCP servers. These samples must be separately reviewed and integrated.
- The installer is conservative and uses preflight and per-file writes; it is not a fully transactional multi-file package manager. Keep backups and do not run simultaneous installations.

## 18. Decision checklist

Before creating or changing any AI artifact:

- [ ] Is this artifact necessary and does it have one clear responsibility?
- [ ] Does it duplicate another skill, agent, instruction or workflow?
- [ ] Is the content reusable independent of a single project?
- [ ] If project-specific, is it owned by that project?
- [ ] Is the format open and portable where practical?
- [ ] Does the adapter preserve required semantics and report omissions?
- [ ] Are permissions enforced by the runtime or infrastructure, rather than prose alone?
- [ ] Are secrets excluded and integrations opt-in?
- [ ] Is activation appropriately scoped to avoid excess context?
- [ ] Does installation preserve unmanaged and user-modified files?
- [ ] Is the host/version compatibility documented?
- [ ] Can the artifact be tested and evaluated?
- [ ] Can changes be updated, rolled back and uninstalled safely?

**Final recommendation:** use one portable harness repository as the maintainable source of truth. Install standardized skills and translated native roles in user scope. Keep the project's own native agent configuration intact, and make every meaningful difference in discovery, enforcement and execution explicit. Start with the minimal system and add complexity only when it improves measurable outcomes.

## 19. Official references

Documentation consulted on 18 December 2026. The architecture, example policy and custom schemas in this guide are original recommendations; the links below document the open conventions and representative native behavior. Verify against the version you install.

1. [AGENTS.md — open agent instructions format](https://agents.md/)
2. [Agent Skills — format specification](https://agentskills.io/specification)
3. [Model Context Protocol — architecture overview](https://modelcontextprotocol.io/docs/learn/architecture)
4. [OpenAI Codex — custom instructions with AGENTS.md](https://learn.chatgpt.com/docs/agent-configuration/agents-md)
5. [OpenAI Codex — build skills](https://learn.chatgpt.com/docs/build-skills)
6. [OpenAI Codex — subagents and custom agent configuration](https://learn.chatgpt.com/docs/agent-configuration/subagents)
7. [OpenAI Codex — configuration basics](https://learn.chatgpt.com/docs/config-file/config-basic)
8. [OpenAI Codex — hooks](https://learn.chatgpt.com/docs/hooks)
9. [Claude Code — project instructions, imports, AGENTS.md and memory](https://code.claude.com/docs/en/memory)
10. [Claude Code — skills](https://code.claude.com/docs/en/skills)
11. [Claude Code — custom subagents](https://code.claude.com/docs/en/sub-agents)
12. [Claude Code — settings files and precedence](https://code.claude.com/docs/en/settings)
13. [Claude Code — hooks reference](https://code.claude.com/docs/en/hooks); [MCP integrations](https://code.claude.com/docs/en/mcp)
14. [Visual Studio Code — custom instructions reference](https://code.visualstudio.com/docs/agents/reference/custom-instructions-reference)
15. [Visual Studio Code — custom agent file reference](https://code.visualstudio.com/docs/agents/reference/custom-agent-file-reference)
16. [Visual Studio Code — Agent Skills reference](https://code.visualstudio.com/docs/agents/reference/agent-skills-reference)
17. [Gemini CLI — context files and imports](https://geminicli.com/docs/cli/gemini-md/)
18. [Gemini CLI — skill discovery and management](https://geminicli.com/docs/cli/using-agent-skills/)

---

*End of guide.*
