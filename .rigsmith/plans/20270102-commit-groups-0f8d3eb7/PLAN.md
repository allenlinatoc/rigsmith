# Group the pending Rigsmith changes for commit and push

[Plan manifest](plan.json)

Prepared 2027-01-02 with the installed `harness-ai-plans` creation procedure, pinned default profile, Rigsmith 2.0.0 release `7cc90e327ff71acf5a2cf95770d0771682a40b1ba16588a4eae92b83e979d07d`.

## Objective and authority

Preserve the full change set in reviewable commits. The owner intends to commit and push. This draft authorizes no staging, publication, installation, trust changes or resumption of other plans. Work from the repository root. Paths below are literal unless a section is specified.

At inspection, `main` and the local `origin/main` reference both pointed to `637de9d`. No fetch was performed. The index was empty of changes. There were 24 modified and nine untracked paths before this plan. Groups 1–6 cover 29 distinct paths, group 7 adds this pair, and four local paths need separate handling.

## Steps and dependencies

- [ ] Recheck `git status -sb -uall`, `git diff --cached` and `git diff --check` with read access to all plans. Stop on permission warnings. Restricted reads falsely reported five deletions under the elevation plan. There were no actual deletions. Reconcile drift before staging.
- [ ] Stage each group separately by exact path. Use `git add -p -- <path>` for the shared files below. Split or edit adjacent hunks, then inspect `git diff --cached --stat`, `git diff --cached --check` and the full staged patch. Preserve the remaining working changes. Avoid blanket staging.

### 1. Explain bundled approvals, pin changes and native role recovery

- [ ] Stage `docs/guides/dashboard.md`, `docs/guides/pinning.md`, `docs/guides/troubleshooting.md` and `docs/guides/update-and-rollback.md`.
- [ ] Include only the approval section of `README.md`, the numbered first owner check in `docs/guides/profiles-and-skills.md` and the changes under “Bundled skill review candidate” in `VALIDATION.md` (installed update and isolated tests).
- [ ] Include `tests/test_skill_scanner.py` for stale release approvals, partial revocation and removal of the last entry. Check the troubleshooting anchors and run the scanner tests. These cover the existing trust CLI independently of the new workflow.

### 2. Add a skill review workflow with consultation and owner approval

- [ ] Keep `workflows/skill-review.json`, `schemas/workflow.schema.json`, `rigsmith/core.py` and `tests/test_rigsmith.py` together. Verify the six stages, dependency order, approval boundary and rejection of blank instructions.
- [ ] Include `profiles/default.json`, `profiles/fullstack.json`, `profiles/rigsmith-development.json`, `profiles/servicenow.json`, `instructions/general.md` and `skills/harness-skill-scanner/SKILL.md`. Verify the four profile selections against a disposable checkout release. The current installed pin lists only feature development and bug resolution.
- [ ] Add `CHANGELOG.md`, `docs/guides/follow-workflows.md`, the remaining workflow paragraph and final catalog link in `docs/guides/profiles-and-skills.md`, and only “Skill review workflow” in `VALIDATION.md`. Check the manual rescan example and the changelog link.

### 3. Document the Windows picker and record partial installed acceptance

- [ ] Stage `guardrails/elevated-powershell.md`, `tests/test_reviewed_picker_fixture.py`, the Windows test section of `README.md`, and “Reviewed runner integration” plus “Isolated installed acceptance, 30 December 2026” in `VALIDATION.md`.
- [ ] Include [the elevation master](../20261230-installed-elevation-policy-dd232dfe/PLAN.md), [002-runner-integration.md](../20261230-installed-elevation-policy-dd232dfe/002-runner-integration.md) and [003-installed-acceptance.md](../20261230-installed-elevation-policy-dd232dfe/003-installed-acceptance.md). Leave unchanged 001 and the manifest intact.
- [ ] Verify ordinary picker fixture and regression tests. The third entry is simulated. Stage 002 is complete. Stage 003 reached its three-attempt limit on launcher paths. The master calls for suspension while the manifest remains `in_progress`. Carry this discrepancy forward. A matched baseline, fresh client checks, a new candidate freeze and owner adoption remain open. No live elevation or retry belongs in this commit.

### 4. Record the completed bundled skill review

- [ ] Review [PLAN.md](../20261230-bundled-skill-review-f09d8968/PLAN.md) and [plan.json](../20261230-bundled-skill-review-f09d8968/plan.json) together. The activation preview names a separate registered project and describes local installation state. Hold both files pending a publication-safe revision. Preserve historical candidate IDs separately from the current pin.
- [ ] Reconcile any redaction under the authorized completion procedure. Reinspect the pair and verify the staged Markdown bytes preserve the reviewed fingerprint. A line-ending conversion can invalidate completion. Never hand-edit the fingerprint.

### 5. Record the project pin and scanner selection

- [ ] Stage only `.rigsmith/project.json` if the owner intends the shared checkout to require this release. It changes the pin from `749d535a…` to the full release above and adds the scanner. Verify collaborators can obtain that exact release and confirm the managed receipt and context. The pin predates group 2. Keep its recorded workflow list intact. Hold this file if the change is machine-specific.

### 6. Track the proposed CLI developer skill installation

- [ ] Stage [the pending installation plan](../20261230-install-cli-developer-mtsatryan-8c91be/PLAN.md) alone. It has no manifest. Keep its legacy form and pending status. The target client is undecided. No downloaded skill, lock change or installation is part of this group.

### 7. Save the commit plan

- [ ] Include `.rigsmith/plans/20270102-commit-groups-0f8d3eb7/PLAN.md` and `.rigsmith/plans/20270102-commit-groups-0f8d3eb7/plan.json` together. If an agent later executes this plan, include any final lifecycle and evidence changes in a follow-up after verification.

## Local files and other plans

- [ ] Keep `.rigsmith/trusted-skills.json` local. It grants routine planner trust for the pinned release. Publishing it could carry one owner's approval into another checkout.
- [ ] Keep `.agents/skills/harness-skill-scanner/SKILL.md`, `.agents/skills/harness-skill-scanner/references/security-checklist.md` and `.agents/skills/harness-skill-scanner/scripts/scan.py` local. All three match the installed release byte for byte. The product scanner instructions changed in group 2. Publishing the mirror would introduce a second, older copy. Leave these files on disk and resolve any intent to distribute them separately.
- [ ] Preserve the [suspended junction work](../20261224-junction-recovery-ebae5e16/PLAN.md) and its retained fixtures. Its staging and native-role failures remain separate. The two December 21 manifests and December 24 source-precedence manifest have unknown status. None has pending Git changes. Leave their lifecycle unchanged.

## Verification and closure

Draft checks covered Git status, diffs, the plan inventory, scanner copy hashes and the completed review fingerprint. Tracked whitespace checks passed. Historical test counts in VALIDATION.md apply to the builds recorded there. No product tests ran during drafting.

- [ ] For execution, use the private temporary workspace rules in AGENTS.md. Test committed snapshots in isolation so later unstaged edits cannot mask missing dependencies. Record failures and skips. Preserve prior suspension limits.
- [ ] Before publication, compare `git diff --name-status 637de9d..HEAD` and `git log --oneline 637de9d..HEAD` with the selected groups. Account for every remaining path in `git status --short -uall`. Exclude backups, approvals, mirrors and private evidence. Resolve outstanding holds explicitly.
- [ ] When authorized, verify the remote and intended branch, fetch and check divergence. Stop on unexpected upstream changes. For a direct fast-forward to the confirmed branch use `git push origin main`. Verify the remote branch tip equals local HEAD. Record commit IDs, checks, unresolved work and any intentionally local paths.

## Suspension checkpoint

Execution paused on 2 January 2027 after commits `5d007c4`, `35f2674` and `64c44bb`; the index was empty after the third commit. The first snapshot passed 15 scanner tests. Four workflow checks passed with extended temporary paths after an initial run reported four Windows cleanup errors. The picker snapshot passed nine fixture tests and nine regression tests, with six checkout-identity skips. The first archive attempt failed because the PowerShell pipeline corrupted binary output; a direct archive succeeded. No live elevation was attempted. The earlier elevation plan remains at its recorded three-attempt limit, with its master calling for suspension while its manifest remains in progress.

Publication remains blocked pending decisions on the completed bundled-review plan's publication-safe revision and whether the pinned project configuration is intended for collaborators who can obtain the exact release. The completed review and manifest, project pin, legacy installation plan, this plan, approvals and scanner mirrors remain uncommitted. No push or fetch occurred. Next, resolve the holds, verify any revised completed-plan fingerprint using the selected lifecycle procedure, finish the remaining groups and compare the final history and status before publication. The project pin's workflow snapshot must remain intact. Do not publish the trust policy or local mirrors. No stalled attempts are attributed to the owner decisions.

The owner chose to keep the project pin local and approved redacting the named follower and profile from the completed review. The plan was reopened, revised and completed with a fresh verified fingerprint; the staged Markdown bytes matched the reviewed file. Commit `4636cf0` records that pair. Commit `56c0f8f` records the pending legacy installation plan without installing it. The private test workspace was inspected and removed. The pin, trusted-skills policy and three scanner mirror files remain local. Continue with publication checks; the earlier elevation plan's limits remain unchanged.

Publication check: `origin/main` remained at `637de9d` after fetch, with zero upstream commits and six local commits. The selected paths and remaining local files were compared with the plan; no approval, mirror or pin was staged. Pushed through `81ee7b1` and verified the remote tip matched it. A follow-up records this closure and the final lifecycle state. The earlier elevation work remains open under its own checkpoint; the six checkout-bound picker checks were skipped in the isolated snapshot.
