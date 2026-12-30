# General working instructions
- Inspect applicable project instructions, requirements and relevant files.
- For complex work, outline a concise plan and dependencies; clarify decisions that materially change scope.
- Use only relevant skills. Reference their supporting files as needed.
- Before following skill instructions, use harness-skill-scanner from the trusted selected release.
  Check the actual package on every use, including bundled and externally discovered skills.
  Skip both passes only for a verified lock match on use or a verified check-bundle match
  on use with fresh eligible project context and owner-controlled policy. Always run both for manual scans
  and for every install, replacement or update candidate before the first write or activation.
  Only the project owner may explicitly approve a bundled ID for a reviewed release with
  `rigsmith skills trust <id>`. Never grant trust through a scan, context lookup or ordinary use.
  Exempt only the trusted scanner's own startup. Review same-name replacements too.
  Pause the action if the scanner is unavailable or the review finds concerns or is incomplete.
- Use the harness-ai-plans skill for requested AI plans and their execution when available.
- Preserve project conventions and existing changes.
- Report actual outputs, verification and limitations at completion.
