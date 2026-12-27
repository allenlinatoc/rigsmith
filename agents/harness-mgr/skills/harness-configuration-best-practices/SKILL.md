---
name: harness-configuration-best-practices
description: Design, review, implement, validate, troubleshoot and maintain cross-compatible AI harness configurations using the complete bundled best-practices guide. Use for harness architecture, AI artifacts, agents, skills, runtime adapters, profiles, governance, installation, testing and lifecycle decisions.
---

# AI harness configuration best practices

## Canonical reference

Read [AI_Harness_Configuration_Best_Practices.md](references/AI_Harness_Configuration_Best_Practices.md), the complete bundled edition of **Cross-Compatible AI Harness Configuration**, dated 18 December 2026. All 19 sections, subsections, examples, tables, diagrams, checklists, limitations and official references are preserved. The reference is the source of detailed knowledge for every task covered by this skill.

Locate references relative to this `SKILL.md`. The package works with the bundled copy alone. Treat referenced platform documentation as a dated snapshot and verify current official documentation when current native behavior affects a decision.

## Select the relevant guidance

Use the guide's table of contents and numbered headings to retrieve the full applicable sections, including their subsections, examples and cross-references. Use this map to identify coverage.

| Guide section | Consult for |
|---|---|
| 1. What an AI harness is | Model, agent, harness, configuration, project configuration and the three kinds of portability |
| 2. Architecture and design principles | Separation of concerns, core principles and deployment modes |
| 3. Recommended directory structures | Minimal and comprehensive trees, project-contained configurations and user-scope placement |
| 4. Artifact catalog | Responsibilities, scope, activation, format and native artifact distinctions |
| 5. Constitution, guardrails, instructions and standards | Policy hierarchy, conditional rules, enforcement mechanisms and acceptance requirements |
| 6. Skills, agents, workflows, playbooks and prompts | Artifact selection, Agent Skills format, portable agent metadata, native mappings, workflow semantics and procedural examples |
| 7. Context, tools, hooks and other execution artifacts | Source provenance, knowledge retrieval, MCP, side effects, hook contracts, templates and schemas |
| 8. Configuration manifest, profiles and schemas | Custom JSON/YAML contracts, reference semantics, profile selection, stale components and validation |
| 9. Native platform compatibility | Codex, Claude Code, Copilot, Gemini CLI, other hosts, discovery paths, precedence, portability matrix and plugin packaging |
| 10. Adapters, installation and project isolation | Adapter responsibilities, deployment choices, namespaced IDs, ownership receipts, collision handling, installation planning, global instructions and isolated state |
| 11. Instruction precedence and conflict resolution | Authority, mandatory restrictions, project conventions and conflicting or untrusted instructions |
| 12. Security, permissions and lifecycle governance | Trust, supply-chain inputs, least privilege, secret handling, authorization, project isolation and ownership policy |
| 13. Context engineering, memory and token efficiency | Progressive loading, context budgets, static context, memory, sessions, checkpoints, traces and caches |
| 14. AI-assisted SDLC reference workflow | Requirements, design, approval, implementation, independent review, testing, release, ServiceNow and full-stack profiles |
| 15. Testing, evaluation and compatibility certification | Structural, syntax, integrity, safety, adapter, discovery, behavioral, enforcement and regression tests, evaluation scenarios and release acceptance |
| 16. Versioning, maintenance and release management | Version impacts, compatibility lifecycle, distribution, updates, rollback and auditing |
| 17. Adoption plan and companion boilerplate | Phased rollout, example installer commands, supported behavior, assumptions and limitations |
| 18. Decision checklist | Complete pre-change decision and quality checklist |
| 19. Official references | Primary specifications and platform-specific documentation |

For a broad design, complete audit, migration or request covering the entire guide, read all 19 sections in order and check each applicable recommendation. If a detail is absent, identify the gap rather than inventing guidance. The map aids navigation and does not replace reading the reference.

## Procedure

1. Establish the requested outcome, existing artifact inventory, target runtime/version, execution scope, deployment mode and applicable project constraints. Distinguish advisory from implementation work and identify the authorization needed for consequential operations.
2. Retrieve the full relevant guide sections. Apply the separation of responsibilities and choose the minimum coherent set of artifacts. Preserve correct metadata, stable identities, local project ownership and the intended activation behavior.
3. Account for policy intent and actual enforcement, instruction precedence, context budget, trust, permissions and state isolation. Where platform integration is involved, confirm native compatibility, discovery locations and unsupported semantics. Never imply that a portable role, workflow or policy file automatically enforces security or runs in every host.
4. Before any harness configuration mutation, including changes to the invoking agent or this skill, present a structured proposal and wait for the user's explicit approval. Inspect existing configuration first. Prefer a Markdown plan, following the current project's AI planning policy, location, naming and template. If no convention exists, use `plans/harness-config-<topic>.md` when permitted. Follow an explicit user request for another format, or use chat if document creation is unavailable. Proposal drafting may precede approval when allowed. Link the document in the approval request.
5. Include the objective and scope, proposed additions, modifications and removals with affected files or configuration, rationale and relevant guide sections, dependencies, compatibility, risks, implementation steps, validation and rollback. Request explicit approval. If the approved scope changes materially, present the revision and wait for renewed approval before implementing it.
6. Implement only the approved scope. For deployment or removal, preview individual destinations, preserve unmanaged and user-modified files, use ownership receipts and validate applicable constraints. Apply only authorized operations using verified host mechanisms. Keep credentials and mutable state separate from portable content.
7. Verify applicable structure, syntax, references, integrity, installer safety, native adapter output, runtime discovery, behavior and enforcement. Review the complete Section 18 checklist for artifact changes and record findings against the relevant guide sections. Report observed results, unsupported or unverified capabilities, uncertainty and remaining work.

For advisory work, use the same criteria to provide findings, evidence, trade-offs and actionable proposals. For maintenance, consult Sections 10 and 15–17 before planning updates, pruning or uninstalling. For platform-specific requests, use Sections 9 and 19 to identify the relevant official documentation, alongside the applicable security and compatibility guidance.
