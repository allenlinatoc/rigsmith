---
name: harness-code-review
description: Review code changes for correctness, regressions and project conventions. Use for advisory reviews, not implementation.
---


# Code review
1. Confirm the scope and relevant project requirements.
2. Inspect the change and enough surrounding code to understand its effects.
3. Verify possible defects before reporting. Prioritize meaningful findings.
4. Cite file/line evidence when available; include the reason and remediation direction.
5. Use the local assets/findings-template.md. If no material issues are found, report that with limitations.

Read references/review-checklist.md for review criteria. The scripts/summarize-findings.py helper is optional and only summarizes an existing local findings JSON; it does not inspect or modify code. Do not edit files in an advisory review.
