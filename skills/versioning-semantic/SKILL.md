---
name: versioning-semantic
description: Determine, recommend, validate and compare semantic versions for software, APIs and versioned artifacts. Use when assessing release changes, compatibility, major/minor/patch increments, prereleases, deprecations or version metadata under SemVer 2.0.0.
---

# Semantic versioning

Use [the SemVer 2.0.0 reference](references/semver-2.0.0.md) for detailed rules and edge cases. Honor project policy and the user's evidence restrictions; identify any conflict with SemVer.

1. Identify the operation and versioned artifact. Find the authoritative current version and its source, and distinguish checkout, installed and published versions. Report conflicting sources rather than guessing.
2. For a release recommendation, establish the previous release baseline and declared public contract. Examine actual changes against that baseline, including documented behavior, interfaces, CLI, schemas, configuration and supported identifiers where relevant. Ask for material missing evidence. Do not infer compatibility from commit labels, change size or file counts.
3. Classify each change and select the highest applicable increment for a stable release. Breaking public changes require major, compatible public functionality or deprecation requires minor, and compatible bug fixes require patch. Substantial private improvements may warrant minor. Apply reset rules. For no changes, explain why a release is unnecessary. For internal or documentation-only changes, explain their contract impact and apply project release policy instead of assuming every edit requires a patch.
4. Treat `0.y.z` as initial development and ask about the project's convention when necessary. Consider readiness for `1.0.0`, prerelease progression and finalization. Published versions are immutable: correct an incorrect release with a new release and explain its compatibility impact. Use the ecosystem's rules for dependency ranges.
5. For validation or comparison, apply the complete syntax and precedence rules in the reference. Distinguish a tag prefix such as `v` from the version string. Use an approved project validator when available.
6. For an assessment, report current version and source, baseline, affected public contract, classification, proposed next version, rationale and unresolved decisions. Give conditional guidance when evidence is insufficient. For validation or comparison, state the result and rule. Recommend coordinated updates to authoritative version sources and release documentation when requested.
7. Advisory requests are read-only. Edit project files only when requested and permitted, and verify consistency. Obtain authorization for publishing or other actions with material side effects.
