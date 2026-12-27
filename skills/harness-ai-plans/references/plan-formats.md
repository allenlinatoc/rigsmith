# Plan formats

Human-readable plans use natural sentences and descriptive headings to explain objectives, scope, constraints, steps, dependencies and verifiable closure criteria. Use [plan](../assets/plan-template.md) and [sub-plan](../assets/sub-plan-template.md) templates.

AI-friendly plans optimize characters and tokens for reliable LLM execution with little regard for human readability. Use concise imperative fragments and consistent short fields. Include the configured AI-friendly marker at the header and use the [plan](../assets/ai-friendly-plan-template.md) and [sub-plan](../assets/ai-friendly-sub-plan-template.md) templates. State objectives, scope, constraints, steps, dependencies, authorization and verifiable closure explicitly. Keep exact paths, commands and identifiers. Reference shared constraints, supporting evidence and relevant hand-offs without repeating them. Omit ornamental formatting and redundant explanations. Avoid ambiguous abbreviations and preserve execution-critical facts. Explain the plan in human-readable conversation.

The templates show the default marker. Replace it with the configured marker when it differs.

For every new master, record compact procedure provenance: logical skill name, origin, release version and ID, profile and applicable procedure when known. Label unknown values or omit them. Distinguish the instruction release from a candidate being tested and avoid machine-specific absolute paths. Sub-plans inherit provenance via their actual master link. Existing plans remain readable without this field.

New overarching plans link to their plan-level manifest. Keep verification, closure evidence and hand-offs in Markdown; do not require a competing current plan-level status field there. Optional sub-plan status does not close the parent. Existing README masters and their recorded links remain valid until individually approved migration.

Self-improvement is independent of format. Put the fixed `<!-- self-improving -->` marker in the overarching plan header only when requested. It may follow the AI-friendly marker. Token counts depend on the tokenizer and model, so measure rather than assume savings. Preserve suspension checkpoints, revision evidence and verification in either format.
