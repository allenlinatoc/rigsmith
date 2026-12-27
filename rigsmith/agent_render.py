"""Render portable, validated role data for Codex project discovery."""

import json
import tomllib


def render_codex_role(metadata: dict, instructions: str, release_id: str,
                      bundled_paths: list[str]) -> bytes:
    """Return deterministic TOML without changing a client configuration."""
    guidance = [instructions.rstrip(),
                f"This role was generated from Rigsmith release {release_id}.",
                "Run rigsmith context for this project before acting. Stop if the effective release differs "
                "or this role is no longer selected; do not use a stale copy as authority.",
                f"Intended mode: {metadata['mode']} (behavioral guidance only).",
                "Respect project instructions and actual host permissions."]
    if metadata["skills"]:
        guidance.append("Required selected skills (release-relative): " +
                        ", ".join(f"skills/{name}/SKILL.md" for name in metadata["skills"]))
    if bundled_paths:
        guidance.append("Role-bundled resources (release-relative): " + ", ".join(bundled_paths))
    quote = lambda value: json.dumps(value, ensure_ascii=False)
    body = (f"name = {quote(metadata['id'])}\n"
            f"description = {quote(metadata['description'])}\n"
            f"developer_instructions = {quote(chr(10).join(guidance) + chr(10))}\n")
    parsed = tomllib.loads(body)
    if parsed["name"] != metadata["id"]:
        raise ValueError("Rendered role identity mismatch")
    return body.encode("utf-8")
