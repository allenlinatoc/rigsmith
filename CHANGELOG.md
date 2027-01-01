# Changelog
## Unreleased

- Add the [skill review workflow](docs/guides/follow-workflows.md#review-or-rescan-a-skill) for scans and rescans. The assistant consults a reviewer and asks the owner before recording or renewing bundled skill approval.

- Add optional release-specific owner trust for routine bundled skill use. Updated context and scanner check the selected profile and exact package inventory. Manual and installation reviews retain both passes. Project owners can use `rigsmith skills trust <id>` and `rigsmith skills untrust <id>` to manage approvals independently of the external lock.

- Include [Windows PowerShell elevation guidance](docs/guides/verify-installation.md#check-powershell-elevation-guidance) in every profile and add the `safety` field to selected workflow output. This additive change targets the next minor release. After installation or upgrade, verify the selected archive and keep startup approval with the owner. Clients must load context. Rolling back or retaining an older pin can omit the guidance.

- Add harness-skill-scanner to all five shipped profiles for local Python and AI review before skill installation, on unverified use and on request. This additive change targets a minor release. The expanded profile selection changes release hashes and native package counts.

- Add Rigsmith Documentation (`rs-documentation`) and an approval step for optional documentation updates after whole-plan completion.

- New Windows releases inherit permissions from the releases folder so authorized clients can read them after an update.
- Add the `rs-natural-writing` skill for clear, conversational writing.
- Support reviewed Codex enrollment for legacy projects with an unchanged registered router. Verify the reviewed project ID on recovery and preserve existing choices.
- Fix Windows release switching when a following project publishes agents and the local profiles directory is missing. Keep profile override protection active while writing the release journal and pointer.

- Generated launchers load the selected release explicitly and report missing or inaccessible packages once, preventing recursive launcher execution.
- Add reviewed active-pointer backup restoration to the CLI and dashboard, binding the saved pointer and native reconciliation to the preview.
- Reconcile reviewed native role release changes and retarget role receipts during verified project relocation.
- Resume reviewed project removal across role, skill and project-file cleanup stages using the recorded operation ID.
- Retry transient Windows release staging access denials briefly, and publish without replacing an existing release directory. Persistent denials still fail.
- Complete reviewed Windows Codex first installations with selected agents and complete skill packages enabled by default. The CLI and dashboard support independent opt-outs, router-only installation and interrupted installation recovery.
- Preserve project context for verified historical archives with malformed agent metadata, reporting the affected agent as blocked while retaining strict validation for new releases.
- Add development guidance for Windows error 145 on a recorded temporary junction, a reviewed evidence renderer, read-only inventory preview and private recovery journal inspection. Elevated recovery remains under validation and public Apply is disabled.
- Reject new plan initialization on volumes without transaction support before publishing a manifest. Require successful initialization reports to show the pending state.
- Clarify manifest lifecycle verification and failure recovery, identify invalid status fields with the accepted exact values, and retain initialization recovery evidence when a publish attempt has an uncertain outcome.
- Clarify selected-release guidance in project routers and context, and record portable planning procedure provenance across creation and resumption.
- Add manifest-based AI plan inventory, lifecycle metadata, individually reviewed legacy migration, and reviewed completed/age cleanup, with `PLAN.md` as the new default master. This phase targets Windows on local NTFS with guarded operations and fails closed when required protection is unavailable. Linux and other POSIX support is deferred.
- Add opt-in native skill registration for Windows Codex through reviewed CLI and dashboard operations. Managed copies use ownership receipts, conflict detection and journaled recovery, reconcile during activation, update, rollback, profile changes, refresh, uninstall and deactivation, and follow verified project relocation. Experimental protected-junction and mirror support and POSIX mutation are deferred.
- Document native managed-copy roots, package ownership, duplicate scope handling, migration, refresh and recovery, with build-specific client verification limits and a rollout checklist.
- Allow explicitly selected `user-` skill IDs in the legacy installer while retaining its skill and agent destination boundaries.
- Preserve project registrations across reviewed folder moves with private identity evidence, transactional ownership and backup retargeting, CLI and dashboard previews, and optional verified automatic reconciliation. Automatic matching is limited to verified fixed local Windows NTFS volumes; ambiguous and legacy moves require review.
- Rename the harness to Rigsmith and add global activation, project installation, release archives, profiles, and a local dashboard.
- Add project conflict review, backups, version pinning, update checks, and legacy cleanup previews.
- Extend AI planning with suspension checkpoints, bounded self-improvement and AI-friendly templates.
- Add a configurable AI planning skill with templates and sub-plan hand-offs.
## 1.0.0
- Introduce canonical artifact layout, example profiles, and open-format skills.
- Add native-format local adapters for Codex, Claude and Copilot, and a skills/instructions adapter for Gemini.
- Add dry-run planning, owned-file installation/removal, collision detection and deterministic tests.
- Provide sample workflows, rules, tool and hook contracts; not registered automatically.
