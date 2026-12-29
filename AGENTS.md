# Repository Guidelines

Rigsmith manages portable AI harness releases, project installations, client instruction routers, and local dashboard operations.

## Temporary work

Use memory when practical. Put all disposable files and directories, including helper scripts, staging copies, patches, test fixtures, environments, caches and logs, in a fresh private `.rigsmith/temp/<unique-run>/` under the project root. Apply this to delegated agents and child tools. Keep requested deliverables and durable records at their intended paths.

Check destinations before launching tools. Reject links, junctions and path escapes. Create the run directory atomically and record its identity. Scope temporary environment variables, caches and output settings to child processes. If a temporary write elsewhere is necessary or uncertain, stop that operation, explain why, specify the exact path, contents and cleanup, and wait for explicit user approval. Never silently fall back. Seek fresh consent for a changed path or purpose.

When modifying plans under `.rigsmith/plans/`, agents and tools may create temporary files required for the update within that tree without separate approval. This includes locks beside a plan directory, recovery journals and staged manifests. All path checks, cleanup and recovery safeguards still apply.

After the last use, including on failure, close writers and verify ownership, identity and contents before removing only your own disposable work. Verify absence and report leftovers. Preserve ambiguous entries and other runs.

## Project Structure & Module Organization

- `rigsmith/` contains the Python CLI (`cli.py`) and shared release, profile, and project management logic (`core.py`).
- `webui/` contains the HTTP server and dashboard assets in `static/` (HTML, CSS, and JavaScript).
- `harness.json`, `agents/`, `skills/`, `profiles/`, and `workflows/` define the harness. Keep them consistent with `schemas/` and `adapters/`.
- `scripts/` contains management and legacy migration entry points. See `examples/` for sample configurations and `tests/` for automated and compatibility checks.

## Build, Test, and Development Commands

Use Python 3.11+ and Git. The CLI and dashboard rely on the Python standard library and require no build step.

- `python -m rigsmith --help` — run the checkout CLI.
- `python -m rigsmith --home ./demo-home activate` — stage and activate a disposable installation.
- `python -m rigsmith --home ./demo-home serve --no-browser` — start its local dashboard.
- `python -m unittest discover -s tests -v` — run the full test suite.
- `node --check webui/static/app.js` — check dashboard JavaScript syntax.

## Coding Style & Naming Conventions

Use four-space indentation, `snake_case` functions and variables, `PascalCase` classes, and type hints consistent with surrounding Python code. Use two-space indentation and `camelCase` identifiers in JavaScript. Name agent, skill, and workflow IDs with lowercase hyphenated words. Follow existing interfaces and share management logic between the CLI and dashboard.

## Testing Guidelines

Use `unittest.TestCase` in `tests/test_*.py` with descriptive `test_*` methods. Isolate filesystem operations with temporary homes and projects. Cover success, conflict, recovery, and compatibility paths where relevant. The dashboard behavior test requires Node.js. See `tests/compatibility/checklist.md` for client-specific validation.

For compatibility, release readiness or verification history, read the relevant section of [VALIDATION.md](VALIDATION.md). Check the tested build and environment before applying a result to current work. Record material coverage changes there and keep run logs private.

## Commit & Pull Request Guidelines

Prefer short, imperative commit subjects such as "Preserve pinned profile snapshots". Include the purpose, affected behavior, linked issue (if available), test results, and screenshots for visible dashboard changes in pull requests. Update `CHANGELOG.md` and user documentation for significant behavior changes.

## Agent-Specific Instructions

This repository develops Rigsmith itself. Checkout `HARNESS.md`, `harness.json`, `skills/`, `agents/`, `profiles/`, `workflows/`, `instructions/`, `guardrails/`, `standards/` and similar product sources are development material. Reading, reviewing, editing or packaging them does not activate their guidance. Preserve higher-priority instructions and project-specific restrictions.

1. When a project router exists, read `.rigsmith/RIGSMITH.md` and run the installed `rigsmith context` from the root. If the command is absent from PATH, try the installed launcher identified by the client router.
2. When context succeeds, use its profile, release ID and release directory. Resolve selected components and their scripts, references, templates and dependencies from that release. Inventory is not selection. Check provenance and explicit selection even for identical names or versions, stale links or manifests; report unresolved conflicts.
3. On a fresh checkout or without an installation, continue ordinary development using these instructions and relevant project-owned resources; state any material unavailable capability. If configured context fails, including an invalid pin or identity, report the specific error, preserve project restrictions and continue safe independent work. Resolve the missing authority before dependent operations; never silently substitute the active global release or checkout.
4. For an explicit checkout invocation or authorized development test, identify the artifact, source and task boundary; use that artifact's own resources within that boundary. Return to normal resolution afterward.

Project-owned `.agents/references/` and `.agents/skills/<unique-id>/SKILL.md` are optional supplements for concrete repository-only needs. Before adding one, review ownership and choose a distinct name. Link needed resources explicitly because automatic discovery varies. Check the actual origin of managed mirrors, links and client-discovered packages; leave collisions intact and report them. Preserve independent user and client skills. Consult [VALIDATION.md](VALIDATION.md) on demand; do not copy verification results into supplemental guidance.

Examples: fix ordinary code on a clean machine using repository instructions; for installed planning, resolve context and use the selected planning package and its references from the returned release; for a scoped checkout test, run the named checkout artifact with its own resources in a disposable environment, then return to selected-release guidance for ordinary work. Keep secrets and personal installation state out of shared artifacts.
