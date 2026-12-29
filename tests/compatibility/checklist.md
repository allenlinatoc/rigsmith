# Live-runtime compatibility checklist
For a Windows-only prompt-discovery check without an account, run `python tests/compatibility/probe_offline_clients.py --help`. The probe uses disposable profiles and a loopback mock model; it does not verify a real model's behavior.

For a manual dashboard layout and install/uninstall review in a disposable home,
see [dashboard-smoke.md](dashboard-smoke.md).

For a scripted Codex tool-routing check, run `python tests/compatibility/probe_codex_tool_routing.py --help`. It uses a disposable Rigsmith home and project, a local mock model, and no real account. It checks whether Codex sends the global router and returns the wrapper and `rigsmith context` through its command tool. It exits unsuccessfully if those tool calls are rejected. The scripted mock does not establish that a real model will decide to follow the router.

Run each target in a disposable project, on its actual execution machine. Activate Rigsmith in a disposable home, select the client, install a project, and confirm the client loads the global router. Check that the client reads `.rigsmith/RIGSMITH.md`, runs or otherwise reads the output of `rigsmith context`, and follows the selected profile. Repeat with a pinned project after a global update.
- [ ] Record host/version, surface, OS, harness version and profile.
- [ ] Verify dry-run plan and target home path.
- [ ] Verify actual discovery of optional global and local project instructions.
- [ ] Verify skill names/descriptions and explicit activation.
- [ ] Verify named role registration when supported.
- [ ] Check host-specific approved native permission and approval restrictions.
- [ ] Ensure no duplicate or stale names.
- [ ] Run a synthetic project-precedence/uncertainty scenario.
- [ ] Exercise the applicable `evals/scenarios/harness-source-*.json` cases with distinguishable release IDs and package resources; record observed model actions separately from prompt delivery.
- [ ] Check following and pinned projects, failed context, scoped checkout tests and managed native collisions without changing user installations.
- [ ] Record actual behavior, unsupported components and status.
The router relies on the client following instructions and its permissions. The deterministic tests in this repository do not constitute runtime certification.

## Windows native managed-copy lifecycle

Use an alternate Rigsmith home and a disposable client configuration and project. Record the candidate release hash along with the host and client version.

**29 December 2026, Windows Codex**. Explicitly named Desktop delegation was verified for five distinct child roles using a marked trial release. The architect picker displayed a suggestion but produced no child in its separate trial. The two workflows stopped before implementation when approval was withheld. The restricted, empty and missing-pin controls rejected stale project suggestions or stopped at the failed authority check. Fresh CLI app-server sessions confirmed repo skill listing and package contents. Live CLI delegation, per-role picker reliability, post-switch child identity and live skill invocation are deferred by owner decision. The items below remain reusable checks for future candidates. Record actual delegated children separately from visible suggestions.

- [ ] Validate the candidate archive. Compare CLI and dashboard previews and applied files for fresh Codex projects with both categories enabled by default, each independent opt-out, router-only and no Codex selection. Repeat the install and verify legacy projects retain their choices until reviewed enrollment.
- [ ] In fresh sessions record picker selection and explicit delegation separately for every selected role. Check child identity, release instructions, local resources, standards and absence of generated shortcuts. Repeat after switching releases and rolling back with a pinned control.
- [ ] Follow feature-development to `approval` and bug-resolution to `approve-scope`. Withhold approval and verify implementation stops. Repeat with a missing role and record the blocker.
- [ ] Preview publication, inspect destinations and apply the reviewed revision. Compare all package files and receipt hashes to the verified archive.
- [ ] Check user compatibility and project roots independently, including user inventory/subsets and project profile selection.
- [ ] Force a skill listing reload, open a fresh session and explicitly select the planning skill and a second registered skill. Verify reference values, assets and resulting artifacts.
- [ ] Test changed, added and removed skills across update and rollback, including pinned/follow projects, local conflicts, shared consumers and stale previews.
- [ ] Rehearse interruption recovery, pre-feature rollback after reviewed removal, refresh and uninstall/deactivation. Confirm foreign and changed files are preserved and owned destinations cleaned up.
- [ ] Record picker and invocation results separately from metadata discovery. Report unavailable surfaces, canonical user-root support and other client mappings as unverified until directly tested.

Current rollout scope is Codex on Windows with managed copies. Grouped and individual links, junctions, protected mirrors, POSIX publication and other client mappings are deferred or unverified. Live installation requires separate reviewed authorization.
