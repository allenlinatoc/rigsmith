# Restore routine use of verified Rigsmith skills

[Plan manifest](plan.json)

Procedure provenance — harness-ai-plans from the pinned Rigsmith 2.0.0 release 707d0509491d41aa0d6cecad26138d62cf6fd42b84415300b998c6013b6668f3, default profile. Follow its creation and execution protocol. The tested candidate is recorded under [Closure evidence](#closure-evidence).

## Objectives

Let a fresh session use a selected, trusted planning package without repeating an entire manual review. Explain each review decision and preserve the full review for manual requests and installation, replacement and update candidates.

## Evidence and scope

The pinned default profile selects both skills. The 17 files in the published client copy match the selected planning package byte for byte. The checkout has equivalent text after line ending normalization and three extra bytecode files. Keep these origins distinct.

The project skills-lock.json lists only markdown-documentation. The scanner returns scan-required / unlisted for harness-ai-plans. The helper inspected 17 of 17 files with zero gaps and 273 indicators. The independent reading was truncated. A manual review always requires both passes. Routine use reaches the same work because instructions/general.md allows only a verified lock match and the scanner accepts only GitHub v2 records. Repeating an unlisted use never creates a match.

## Owner decision and scope

The owner adopted separate approvals after the external writer erased the proposed shared record. Keep the first implementation's project-local `.rigsmith/trusted-skills.json`. Rigsmith manages approvals through `rigsmith skills trust harness-ai-plans` and `rigsmith skills untrust harness-ai-plans`. The owner reviews the selected release and explicitly approves the exact skill once per release per project. Ordinary use, context and successful scans never grant trust. Protect the policy from changes by untrusted contributors. Preserve the project pin, external lock, previous implementation and unrelated work. The shared-format experiment below is historical. Stop work on the external writer.

## Implementation sequence

1. **Compatibility established.** The installed skills 1.13.0 removes the proposed root section on add, replacement, removal and repair. The same writer ships in 1.13.1. The private copy preserved both origins in successful local round trips, but one original writer removed the section again. Its first revision also accepted duplicate keys. The second revision rejected duplicate root fields. A local Git update experiment ended without a verified result. The isolated copies and fixtures were removed after checking their identities, including read-only Git objects. The owner resolved this gate by choosing separate storage.
2. **Keep the existing approval format.** The project owner controls the unversioned first-pass JSON object below. Substitute the full verified lowercase release ID. Require exactly these fields, a nonempty list of unique exact selected IDs and no duplicate keys. Preserve the external GitHub v2 contract and both digest scopes independently.

   ```json
   {"release":"<64 lowercase hexadecimal digits>","skills":["harness-ai-plans"]}
   ```

3. **Automate approval.** Show the verified release and target before confirmation. Require an explicit owner decision tied to the reviewed release. Recheck project selection, scanner, manifest and complete raw package inventory immediately before saving. Reject changes, extra files including bytecode, unsafe paths and malformed records. Keep manual, installation, replacement and update reviews mandatory. Repeat context and package checks immediately before routine use. Align context, scanner, instructions, checklist and client guidance, including bounded report recovery and reasons.
4. **Protect project state.** Serialize writers, check for concurrent edits, preserve unrelated approvals and verify publication. Reuse valid existing policies. Handle release changes explicitly and demonstrate revoking one skill after an intervening external edit. Keep lookups read-only. Leave skills-lock.json to its own tool.
5. **Verify both origins.** Test GitHub-only and mixed projects, shared names, malformed and duplicate approvals, older clients, missing approval, equal version with different IDs, mirrors, missing scanner, deselection, file changes and additions, concurrent edits and rollback. Show scan success grants no trust. Exercise manual and installation triggers, truncated output recovery and repeated use. Run scanner, context, packaging and planner integration tests. Use the command once in an isolated project, then verify the same planner in two fresh sessions and initialize and inspect distinct pending plans. Compare unrelated records after external operations.
6. **Prepare rollout evidence.** Update README.md, CHANGELOG.md and VALIDATION.md with tested commands, versions, limitations, migration and rollback. Rebuild from reviewed changes only and verify the final release ID. Preview native changes and list effects on projects following the global release. Resolve conflicts before publication. Present the tested candidate, project pin and policy diff for separate rollout authorization. Never reuse a prior preview revision.

## Closure criteria

Close after the CLI manages the separate policy, context and scanner agree on eligibility, all negative cases fail safely, external rewrites leave approvals intact and the planner works across fresh sessions. Record evidence and limits here. Confirm the live pin and lock after isolated testing. The original lock SHA-256 was 896bcbfef971c90b1897f521abf5dc2e307ff7a8a19fb9a3a20ae4cd5f110ae3. Present the preview for a separate rollout decision. The owner authorized implementation and isolated approval tests. Live opt-in and rollout require separate authorization.

## Historical evidence from the first implementation

Execution authorized by the owner's request. The selected planner initialized and inspected the draft. Initial lock check returned unlisted and the manual pass produced 273 indicators. Manager.verify_release recomputes the canonical raw distribution hash but skips bytecode. Native publication copies are separate inputs. Use an explicit owner-controlled .rigsmith/trusted-skills.json mapping a release to selected IDs. Require a fresh verified context and exact scanner inventory against the canonical release manifest. Any discrepancy requires review. Exercise opt-in only in an isolated fixture.

Steps 1 through 5 completed in the checkout. Isolated release 5975c548fb3a5466ef10a371960959281d9bdd9deda4a9a005ccd213b049d680 passed 14 scanner and four focused context, packaging and planning checks with Windows Python 3.14.5. Two fresh checks produced matches and two pending plan inspections. Manual JSON retained a null lock. Truncated JSON failed parsing. Covered missing policy, profile mismatch, different ID, copy, added bytecode, changed and missing files. External lock tests passed. Review coverage tracking and install trigger selection depend on the assistant following the checklist. No independent full planner safety verdict was established.

Initial Windows runs encountered extended drive paths and temporary cleanup length limits. Accepted local extended drive paths in the scanner and used extended cleanup paths in the integration runner. Original pin retained its lock-only guidance.

## Suspension checkpoint

The owner requested a readiness report before implementation. Resume at step 1 on instruction to execute. No revised implementation attempts have been made. The external writer and its preservation behavior still need verification. The earlier implementation remains in the checkout. The previous rollout preview did not activate a release.

### Execution request on 2026-12-30

The manifest remains suspended. Planner review for steps 1–6 is incomplete (attempt 1 of 3 this invocation). The pinned default release matches the recorded procedure. The lock check requires review because harness-ai-plans is unlisted. Python reported 17/17 inspected, zero gaps and 273 indicators. Independent reading covered SKILL.md and portions of execution.md. The remaining files and indicator dispositions are outstanding. Resume with bounded review of the exact package and a repeated comparison before invoking lifecycle tools. No helper transition or implementation occurred.

Read-only compatibility evidence for step 1 comes from commit 9d217e6 and the npm exec log for `npx skills add https://github.com/TheBushidoCollective/han --skill markdown-documentation --agent codex --yes`. The log resolves skills@1.13.0. The cached distribution's dist/_chunks/discovery.mjs lines 1398–1404 serialize only version and skills. Add and remove call that writer at lines 1430 and 1439. A separate root namespace would be dropped on rewrite. Confirm in isolated fixtures before choosing a schema. Other versions and all round trips remain unverified. Step 2 requires an owner decision if the writer drops the extension. The initial live lock hash matches reopening and context confirms the original pin.

### Compatibility gate on 2026-12-30

Planner review resolved the earlier coverage blocker (consecutive count reset to zero). The pinned default harness-ai-plans package was unlisted. Independent reading covered all 17 files through EOF, including the four scripts in bounded batches with overlap for truncated output. Both inventories matched independent byte counts and SHA-256 values. The scanner inspected 17/17 with zero gaps. Both full reports repeated identically immediately before resume. No concerns found for the requested lifecycle operations. No approval was stored.

All 273 indicators were reconciled against source. The 30 documentation and schema hits cover interpreter requirements, local examples, configuration terms, relative links, schema IDs and fingerprint formats. The 64 Python imports resolve to standard modules and the two reviewed sibling modules. The four guard write hits at 303, 305 and 312 implement exclusive creation and byte writes. The eight Python encoding hits cover path serialization and reversible local recovery data. URL quoting at 25, 820, 825 and 871 rewrites local Markdown destinations. Four dependency hits guard unresolved recovery or unsupported link transformations. The PowerShell alternative uses static embedded C# for local Windows transactions. Its 121 execution hits cover framework types, validation, exceptions and file operations including separately gated cleanup. The 24 read hits inspect platform and object keys. Nine encoding hits serialize paths or recovery bytes and five dependency hits concern platform support and review guards. No remote fetch, secret transfer or execution of plan text was found. Only Python inspect and status changes were needed here. The helper verified the suspended manifest, resumed it and confirmed the new fingerprint by reinspection.

#### Step 1 results

The installation command above produced a project v2 lock. The only verified writer is the cached Vercel skills 1.13.0 CLI on Node 24.15.0. Its local reader accepts v2 and migrates v1. Its pinning reader requires v2. Consumers include list, install, update, remove, sync, migrate and project output. No other CLI version was tested. The pinned and checkout scanners both require exactly version and skills at the root, version 2 and a strict GitHub entry for a shortcut.

Fixtures copied the live GitHub record and installed Markdown bytes into private project temp directories. A trial root property `rigsmith` held version 1 and a skills map with release IDs for harness-ai-plans and markdown-documentation. The latter also occurred in the external map. An unknown field on the GitHub entry tested preservation. Each operation started with the extension restored when necessary. Parsed comparisons gave these results.

| Operation with skills 1.13.0 | Result |
| --- | --- |
| `list --json` | Listed the two external skills only. Both maps survived. |
| `add ./source --skill lock-probe --copy -a codex -y` | Added the local fixture and dropped the root extension. Repeating after changing the source updated the hash and dropped the extension again. |
| `update lock-probe -y` | Skipped local sources and suggested add. The unchanged lock retained the extension. Invoking the distribution's addSkillToLocalLock with a changed hash, the same writer used by Git updates, dropped the extension. No remote update was run. |
| `remove lock-probe -a codex -y` | Removed the fixture and dropped the extension. |
| `install --copy -a codex` | Restored the missing local fixture byte for byte with the GitHub skill already present. An unchanged record retained the extension. Repairing a mismatched digest with --no-frozen-lockfile dropped it. |
| `install --dry-run --force --copy -a codex` | Selected only the GitHub record with the root extension. Moving the namespace into skills made restore treat it as an install target and exit 1. |

The unrelated GitHub record retained its unknown field through the rewrites. Both scanners matched the original GitHub-only fixture and required a scan on the root extension. Attaching trust to the GitHub record also invalidated both matches. Unrelated addition preserved that field but replacing the external entry through the writer discarded it. The supported source types omit Rigsmith. No record shape was adopted.

#### Step 2 decision required

Shared-format adoption is paused after the first failed compatibility round (1 of 3). The writer rebuilds the root from version and skills. Repeating the same experiment cannot fix that loss. Steps 3–6 depend on a compatible writer and an accepted schema. The owner must decide whether to authorize evaluating a compatible writer change or provide a supported writer that preserves an independent namespace. Resume by repeating step 1 with that writer before selecting a schema. The two-file implementation and unrelated edits remain in place. No candidate, new trust record or rollout was published.

The isolated runs verified child temp resolution and removed their own fixtures. The live lock still matches the reopening SHA-256. Context still selects the original pinned default release. The existing project configuration edit predates these tests. No legacy trust file was present.

### Owner-authorized writer experiment

The owner approved testing a fix in an isolated copy. The npm latest release skills@1.13.1 (d39719a60cc463f507bec94c362b15b2bdd08a4e) was inspected in memory against the registry integrity value. Its discovery, add/CLI, list, update, remove and install chunks match the cached 1.13.0 bytes. Upgrading to that version leaves the loss in place. The experiment changes only the isolated writer to retain the root namespace when serializing v2. This is a compatibility probe with no operational trust. The project has no approved shared format yet.

```json
{
  "rigsmith": {
    "version": 1,
    "skills": {
      "harness-ai-plans": {
        "release": "707d0509491d41aa0d6cecad26138d62cf6fd42b84415300b998c6013b6668f3"
      }
    }
  }
}
```

The fixture adds the property above to the existing version and skills fields, plus a same-name bundled Markdown entry. Rigsmith owns the proposed property. The CLI owns the external records. The experiment tests preservation and restore selection only. Production use would require a supported writer and separate approval of the record shape.

## Closure evidence

The owner selected the separate Rigsmith approval file and authorized the command-based design. The shared lock gate has been retired. Steps 1 through 6 of the revised scope are verified. The manifest records the lifecycle. Publication and activation are a separate owner decision.

### Approval and revocation

The command `rigsmith skills trust harness-ai-plans` presents the project, release and skill for confirmation. A noninteractive caller must provide the independently reviewed full ID with `--release`. The approval applies only to the named package in that project and exact release. Existing valid first-pass files retain their format. The owner can revoke each ID with `rigsmith skills untrust <id>`, including when an old release is unavailable. A different release requires revoking old entries and reviewing the new bytes. Ordinary scans and context reads never grant trust. No change to the external CLI is required.

The writer rechecks the project, selection, release, target and scanner before publishing. Cooperating CLI writers use the operation lock. A conflicting policy writer triggers a refusal or retains displaced data in private project temp for owner recovery. A publication-time change of selection is reported after the write. A record for a prior release cannot approve the replacement. If interrupted while the policy is absent, use full review and inspect recovery data. Keep the project and policy under owner control. Untrusted checkouts, copied guidance and mirrors cannot establish owner authorization.

### Verification

- Windows, Python 3.14.5, Node 24.15.0 and skills 1.13.0. The final focused suite passed all 23 tests without skips. This included 15 scanner tests, verified package inventory and seven project checks covering selected profiles, installation, context, old guidance, pinned snapshots and different IDs with equal versions. The code reviewer rechecked publication and reader fixes, including a mismatched manifest release ID. Git whitespace checks passed for the reviewed paths.
- Negative cases included missing, stale, malformed, hard-linked and duplicate approvals, case drift, an absent or unselected scanner, changed selection or profile, a copy, changed or missing files, extra bytecode, exposure of another approved package to drift, lost-update simulation, change during publication, competing creation and revocation after an intervening edit. The initial Windows staging guard denied its own publication. Pinning directory identities and publishing only into an unoccupied name resolved it. Recovery tests protected unrelated bytes and rejected unowned recovery data.
- An isolated CLI approval for the planner persisted through two fresh planner runs. Each used fresh CLI context and repeated independent scanner processes before initialization and inspection. The two distinct manifests were pending with matching fingerprints. Two manual captures of the staged planner agreed byte for byte after rejecting deliberately shortened JSON. Each inspected 17 files with zero gaps, 273 indicators and no lock decision. Raw hashes and sizes agreed with independent reads across 5,059 lines. Manual, install, replacement and update triggers were checked in the shipped guidance. Client compliance is procedural. No automatic third-party client enforcement or safety certification is claimed.
- The previous helper rejected check-bundle with exit 2. Switching an isolated follower to the older release invalidated eligibility. Switching back to the exact chosen candidate restored the verified match. A same-name GitHub entry stayed independent. The stock external CLI added and removed an inert local package while the real temporary owner approval remained byte-identical. The parsed external lock returned to its original state. Revocation removed the final policy. No live project was opted in.
- The package and CLI tests ran on Windows. Other platforms, an interactive human prompt in a live client and a new remote Git update were not exercised. A prior reporting attempt assumed the same action key for roles and skills. Rerunning the read-only preview with the two actual report formats confirmed the results below. Temporary directories were removed after identity and contents checks.

### Candidate and rollout decision

| Item | Verified result |
| --- | --- |
| Reviewed candidate | Rigsmith 2.0.0, 209 files, `688d02306d13648811528533300b351c98d9a7dd1297a62fee1e1abd1ee5d31f` |
| Current project pin | `707d0509491d41aa0d6cecad26138d62cf6fd42b84415300b998c6013b6668f3` |
| Active release | `008bcd2484686014d72461a4247be5ccb43c6d6090d0688d3edcad1d3d24dba1` |
| Fresh native preview | `f29c7807004399888a6112e86f2cffafbff9842c452dac965b756364cbb603d7` |
| Project policy and external lock | No live approval file. The project settings digest, pinned ID, active pointer and original external lock digest remained unchanged. |

The initial Git archive normalized line endings, producing 205 raw differences against the pin including the intervening documentation change. Discard that preview. The final stage used the verified active archive at the checkout HEAD as a baseline and retained its CRLF convention. The build overlaid only the reviewed CLI and core, scanner script, skill, checklist, general instructions, scanner tests, changelog, README and validation changes. It restored unrelated README and validation sections from the baseline. The changed path set matched those ten files and archive verification passed again after use. All planner bytes matched the independently reviewed pinned package. Rebuilding these inputs twice produced the same candidate ID. The staging directories were disposable and have been removed.

The read-only activation preview resolved the candidate from isolated staging against the registered projects and native ownership state. The archive was compatible. The pinned project retained eight native skills and six roles, all KEEP, with zero conflicts. One other registered project would use the candidate's guidance after a global change. It had no owner policy, so routine bundled use still required full review until the owner explicitly approved the selected package. Existing native copies remain distinct from release inputs. No planned native additions, replacements or removals were found.

The live approval diff is empty. The only approval change demonstrated in the disposable project was creation of the following file and its removal on revocation.

```json
{"release":"688d02306d13648811528533300b351c98d9a7dd1297a62fee1e1abd1ee5d31f","skills":["harness-ai-plans"]}
```

For rollout, rebuild and verify these exact bytes and obtain a new preview against current state. Review any differences before approval. Activation, changing the pin, granting live trust and publishing native resources each require separate authorization. For rollback revoke only the affected ID, restore any prior authorized release selection and refresh context. The external lock needs no rollback.
