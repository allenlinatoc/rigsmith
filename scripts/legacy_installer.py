#!/usr/bin/env python3
"""Conservative, local, user-scope installer for the portable harness starter.

No network, native permission changes, project writes, or automatic hooks.
The supported canonical contract is the simple JSON/sample SKILL.md subset
documented in this starter. Native client discovery requires separate testing.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
IDENT = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
HASH = re.compile(r"^[a-f0-9]{64}$")
TARGETS = {
    "codex": {
        "skills": ".agents/skills",
        "agents": ".codex/agents",
        "format": "toml",
        "instructions": ".codex/AGENTS.md",
    },
    "claude": {
        "skills": ".claude/skills",
        "agents": ".claude/agents",
        "format": "md",
        "instructions": ".claude/CLAUDE.md",
    },
    "copilot": {
        "skills": ".copilot/skills",
        "agents": ".copilot/agents",
        "format": "agent.md",
        "instructions": ".copilot/copilot-instructions.md",
    },
    "gemini": {
        "skills": ".gemini/skills",
        "agents": None,
        "format": None,
        "instructions": ".gemini/GEMINI.md",
    },
}


class HarnessError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise HarnessError(message)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def posix_rel(value: str) -> PurePosixPath:
    require(isinstance(value, str) and bool(value), "empty or non-string relative path")
    result = PurePosixPath(value)
    require(
        not result.is_absolute() and not any(x in value for x in ("\\", ":", "\x00"))
        and all(x not in ("", ".", "..") for x in value.split("/")),
        f"unsafe relative path: {value!r}",
    )
    return result


def ident(value, label):
    require(isinstance(value, str) and IDENT.fullmatch(value) and len(value) <= 64,
            f"invalid {label}: {value!r}")
    return value


def strlist(obj, key):
    values = obj.get(key)
    require(isinstance(values, list) and all(isinstance(x, str) and x for x in values),
            f"{key} must be an array of nonempty strings")
    require(len(set(values)) == len(values), f"duplicate entries in {key}")
    return values


def nonempty(obj, key):
    value = obj.get(key)
    require(isinstance(value, str) and value.strip(), f"{key} must be a nonempty string")
    return value


def is_linklike(info):
    # Windows junctions and other reparse points need the same conservative
    # handling as symlinks; do not follow them into unexpected destinations.
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)


def safe_path(root: Path, relative: str) -> Path:
    """Reject symlinks and non-directory ancestors, even for nonexistent targets."""
    parts = posix_rel(relative).parts
    if root.exists():
        require(root.is_dir() and not root.is_symlink(), f"not a safe root: {root}")
    path = root
    for i, part in enumerate(parts):
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        require(not is_linklike(info), f"symlink/reparse point is not allowed: {path}")
        if i < len(parts) - 1:
            require(stat.S_ISDIR(info.st_mode), f"ancestor is not a directory: {path}")
    return path


def get_source(relative: str) -> Path:
    p = safe_path(ROOT, relative)
    require(p.is_file(), f"missing source file: {relative}")
    return p


def document(relative: str) -> str:
    text = get_source(relative).read_text(encoding="utf-8")
    require(bool(text.strip()), f"empty source document: {relative}")
    return text.strip()


def get_json(relative: str):
    obj = json.loads(document(relative))
    require(isinstance(obj, dict), f"JSON object required: {relative}")
    return obj


def supported_skill_name(name: str) -> bool:
    return (name in ("versioning-semantic", "markdown-documentation", "rs-natural-writing")
            or name.startswith(("harness-", "user-")))


def skill_package(name: str) -> dict[str, bytes]:
    ident(name, "skill name")
    require(supported_skill_name(name),
            f"skill must be namespaced: {name}")
    folder = safe_path(ROOT, f"skills/{name}")
    require(folder.is_dir(), f"missing skill: {name}")
    contents = {}
    for p in sorted(folder.rglob("*")):
        require(not is_linklike(p.lstat()), f"symlink/reparse point in skill package: {p}")
        if p.is_dir():
            continue
        require(p.is_file(), f"nonregular skill package file: {p}")
        rel = p.relative_to(folder).as_posix()
        if "__pycache__" in p.relative_to(folder).parts or p.suffix in (".pyc", ".pyo"):
            continue
        posix_rel(rel)
        contents[rel] = p.read_bytes()
    require("SKILL.md" in contents, f"missing SKILL.md: {name}")
    # Intentionally validate this starter's single-line basic YAML frontmatter subset.
    # Use a full YAML/Agent Skills validator in CI if adopting complex YAML.
    lines = contents["SKILL.md"].decode("utf-8").splitlines()
    require(bool(lines) and lines[0] == "---", f"missing skill frontmatter: {name}")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise HarnessError(f"unterminated frontmatter: {name}") from exc
    meta = {}
    fields = lines[1:end]
    if name == "markdown-documentation":
        # This bundled package also declares client-specific Markdown tools.
        fields = [line for line in fields if line != "user-invocable: false"
                  and line != "allowed-tools:" and line.strip() not in
                  {"- Read", "- Write", "- Edit", "- Grep", "- Glob"}]
    for line in fields:
        if not line.strip():
            continue
        field, sep, value = line.partition(":")
        require(bool(sep) and field.strip() in ("name", "description"),
                f"starter supports simple name/description fields only: {name}")
        key = field.strip()
        require(key not in meta, f"duplicate skill field: {name}/{key}")
        scalar = value.strip()
        if scalar.startswith('"'):
            scalar = json.loads(scalar)
        require(isinstance(scalar, str) and bool(scalar), f"empty skill field: {name}/{key}")
        meta[key] = scalar
    require(meta.get("name") == name, f"skill name must match folder: {name}")
    require(0 < len(meta.get("description", "")) <= 1024, f"invalid skill description: {name}")
    require(any(line.strip() for line in lines[end + 1:]), f"empty skill content: {name}")
    return contents


def canonical_agent_id(slug: str) -> str:
    if slug == "rs-documentation" or slug.startswith("harness-"):
        return slug
    return "harness-" + slug


def agent_metadata(slug: str) -> dict:
    ident(slug, "agent folder")
    obj = get_json(f"agents/{slug}/agent.json")
    expected_id = canonical_agent_id(slug)
    require(obj.get("id") == expected_id, f"agent id mismatch: {slug}")
    ident(obj["id"], "agent ID")
    nonempty(obj, "name")
    nonempty(obj, "description")
    require(obj.get("mode") in ("advisory", "implementation"), f"invalid mode: {slug}")
    require(obj.get("instructions") == "instructions.md", f"invalid instructions path: {slug}")
    for skill in strlist(obj, "skills"):
        skill_package(skill)
    document(f"agents/{slug}/instructions.md")
    return obj


def verify_workflow(name, agent_ids, skills):
    ident(name, "workflow ID")
    wf = get_json(f"workflows/{name}.json")
    require(wf.get("id") == name and wf.get("schema_version") == 1, f"invalid workflow: {name}")
    nonempty(wf, "description")
    stages = wf.get("stages")
    require(isinstance(stages, list) and len(stages) > 0, f"no stages: {name}")
    by_id = {}
    for stage in stages:
        require(isinstance(stage, dict), f"bad stage: {name}")
        key = ident(stage.get("id"), "stage ID")
        require(key not in by_id, f"duplicate stage: {name}/{key}")
        by_id[key] = stage
        if "agent" in stage:
            require(stage["agent"] in agent_ids, f"unrecognized workflow agent: {name}/{key}")
        if "skill" in stage:
            require(stage["skill"] in skills, f"unrecognized workflow skill: {name}/{key}")
    for key, stage in by_id.items():
        dependencies = stage.get("depends_on", [])
        require(isinstance(dependencies, list) and all(isinstance(x, str) and x in by_id for x in dependencies),
                f"unknown dependency: {name}/{key}")
    visited, stack = set(), set()

    def visit(key):
        require(key not in stack, f"cyclic workflow: {name}/{key}")
        if key in visited:
            return
        stack.add(key)
        for dependency in by_id[key].get("depends_on", []):
            visit(dependency)
        stack.remove(key)
        visited.add(key)

    for key in by_id:
        visit(key)
    return wf


def manifest() -> dict:
    obj = get_json("harness.json")
    require(obj.get("schema_version") == 1, "unsupported manifest schema")
    nonempty(obj, "name")
    nonempty(obj, "version")
    require(obj.get("namespace") == "harness-", "starter requires harness- namespace")
    require(obj.get("profiles_dir") == "profiles", "starter expects profiles directory")
    require(set(strlist(obj, "adapters")) <= set(TARGETS), "unknown adapter listed")
    require(obj.get("installation") in (
        {"scope": "user", "modify_project_files": False, "overwrite_unmanaged": False},
        {"scope": "project", "project_directory": ".rigsmith", "overwrite_unmanaged": "review"},
    ), "unsupported installation configuration")
    for p in strlist(obj, "baseline"):
        document(p)
    return obj


def load_profile(name, cfg):
    ident(name, "profile ID")
    p = get_json(f"profiles/{name}.json")
    require(p.get("id") == name, f"profile id mismatch: {name}")
    nonempty(p, "description")
    skills = set(strlist(p, "skills"))
    agents = set(strlist(p, "agents"))
    for skill in skills:
        skill_package(skill)
    agent_ids = {canonical_agent_id(slug) for slug in agents}
    require(len(agent_ids) == len(agents), f"duplicate agent ID in profile: {name}")
    for slug in agents:
        entry = agent_metadata(slug)
        require(set(entry["skills"]) <= skills, f"profile {name} lacks one or more skills for {slug}")
    for standard in strlist(p, "standards"):
        require(standard.startswith("standards/"), f"not a standard: {standard}")
        document(standard)
    for workflow in strlist(p, "workflows"):
        verify_workflow(workflow, agent_ids, skills)
    return p


def validate_all():
    cfg = manifest()
    for folder in sorted((ROOT / "skills").iterdir()):
        if folder.is_dir():
            skill_package(folder.name)
    ids = set()
    for folder in sorted((ROOT / "agents").iterdir()):
        if folder.is_dir():
            agent_id = agent_metadata(folder.name)["id"]
            require(agent_id not in ids, f"duplicate agent ID: {agent_id}")
            ids.add(agent_id)
    skills = {p.name for p in (ROOT / "skills").iterdir() if p.is_dir()}
    for wf in sorted((ROOT / "workflows").glob("*.json")):
        verify_workflow(wf.stem, ids, skills)
    profiles = sorted((ROOT / "profiles").glob("*.json"))
    require(bool(profiles), "no profiles")
    for file in profiles:
        load_profile(file.stem, cfg)
    for file in (ROOT / "schemas").glob("*.json"):
        get_json(f"schemas/{file.name}")
    print(f"VALID: {len(ids)} agents, {len(skills)} skills, {len(profiles)} profiles.")
    print("Checked the starter contract and reference graph; native runtime discovery is a separate test.")
    return 0


def compiled_instructions(cfg, profile):
    parts = [
        f"# Portable AI harness baseline — {cfg['version']}",
        f"Profile: {profile['id']} — {profile['description']}",
        "Generated from portable configuration. Native permissions and authorized project rules remain applicable.",
    ]
    for source in [*cfg["baseline"], *profile["standards"]]:
        parts.append(document(source))
    parts.append("## Enabled procedures\nRelevant skills: " + ", ".join(profile["skills"]) + ".")
    if profile["workflows"]:
        parts.append("Example workflow IDs: " + ", ".join(profile["workflows"])
                     + ". Execute these explicitly; no orchestration runner is provided.")
    return "\n\n".join(parts) + "\n"


def render_agent(slug, target):
    meta = agent_metadata(slug)
    instructions = document(f"agents/{slug}/instructions.md")
    guidance = (
        instructions
        + "\n\nIntended mode: " + meta["mode"] + " (behavioral guidance only)."
        + "\nRespect actual host permissions and project instructions."
        + "\nUse relevant discovered skills when available: " + ", ".join(meta["skills"]) + ".\n"
    )
    spec = TARGETS[target]
    q = lambda value: json.dumps(value, ensure_ascii=False)
    if spec["format"] == "toml":
        body = f"name = {q(meta['id'])}\ndescription = {q(meta['description'])}\ndeveloper_instructions = {q(guidance)}\n"
        parsed = tomllib.loads(body)
        require(parsed["name"] == meta["id"], "generated TOML identity mismatch")
    else:
        body = f"---\nname: {q(meta['id'])}\ndescription: {q(meta['description'])}\n---\n\n{guidance}"
    return f"{spec['agents']}/{meta['id']}.{spec['format']}", body.encode("utf-8")


def compatible_payload(cfg, profile, target, include_instructions, home):
    spec = TARGETS[target]
    files = {}
    warnings = []
    unsupported = []
    for skill in profile["skills"]:
        package = skill_package(skill)
        if target == "codex":
            gemini_existing = safe_path(home, f".gemini/skills/{skill}")
            if gemini_existing.exists():
                warnings.append(f"Gemini already has {skill} at {gemini_existing}; inspect duplicate discovery.")
        if target == "gemini":
            alias_rel = f".agents/skills/{skill}"
            alias = safe_path(home, alias_rel)
            if alias.exists():
                require(alias.is_dir(), f"shared Gemini skill alias is not a directory: {alias}")
                expected = {name: sha(data) for name, data in package.items()}
                actual = folder_hashes(home, alias_rel)
                require(actual == expected,
                        f"shared Gemini alias {alias} differs from canonical skill; resolve duplicate manually")
                native = safe_path(home, f"{spec['skills']}/{skill}")
                warnings.append(f"Reusing identical shared skill alias {alias_rel} without taking ownership.")
                if native.exists():
                    warnings.append(f"Another copy exists at {native}; inspect/prune owned stale files before use.")
                continue
        for relative, data in package.items():
            dest = f"{spec['skills']}/{skill}/{relative}"
            require(dest not in files, f"duplicate destination: {dest}")
            files[dest] = data
    if spec["agents"] is None:
        unsupported.extend(f"native agent: {canonical_agent_id(slug)}" for slug in profile["agents"])
    else:
        for slug in profile["agents"]:
            relative, data = render_agent(slug, target)
            require(relative not in files, f"duplicate agent target: {relative}")
            files[relative] = data
    if include_instructions:
        files[spec["instructions"]] = compiled_instructions(cfg, profile).encode("utf-8")
        if target == "codex" and safe_path(home, ".codex/AGENTS.override.md").exists():
            warnings.append("Codex global AGENTS.override.md is present and may take precedence over AGENTS.md.")
    else:
        warnings.append("Global instructions not selected; use instructions command or opt in explicitly.")
    return files, warnings, unsupported


def folder_hashes(root, relative):
    base = safe_path(root, relative)
    if not base.exists():
        return {}
    require(base.is_dir(), f"expected directory: {base}")
    result = {}
    for p in sorted(base.rglob("*")):
        require(not is_linklike(p.lstat()), f"symlink/reparse point in package: {p}")
        if p.is_dir():
            continue
        require(p.is_file(), f"nonregular package file: {p}")
        result[p.relative_to(base).as_posix()] = sha(p.read_bytes())
    return result


def allowed_destination(target, relative):
    spec = TARGETS[target]
    parts = posix_rel(relative).parts
    if relative == spec["instructions"]:
        return True
    root = PurePosixPath(spec["skills"]).parts
    if len(parts) >= len(root) + 2 and parts[:len(root)] == root:
        name = parts[len(root)]
        return supported_skill_name(name) and bool(IDENT.fullmatch(name))
    if spec["agents"]:
        root = PurePosixPath(spec["agents"]).parts
        if len(parts) == len(root) + 1 and parts[:len(root)] == root:
            ext = "." + spec["format"]
            name = parts[-1]
            slug = name.removesuffix(ext)
            return name.endswith(ext) and canonical_agent_id(slug) == slug and bool(IDENT.fullmatch(slug))
    return False


def receipt_path(home, target):
    return safe_path(home, f".portable-ai-harness/receipts/{target}.json")


def read_receipt(home, target):
    path = receipt_path(home, target)
    if not path.exists():
        return {}
    require(path.is_file(), f"nonregular receipt: {path}")
    obj = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(obj, dict) and obj.get("schema_version") == 1 and obj.get("target") == target,
            f"invalid receipt: {path}")
    files = obj.get("files")
    require(isinstance(files, dict), f"invalid receipt files: {path}")
    for relative, digest in files.items():
        require(allowed_destination(target, relative) and isinstance(digest, str) and HASH.fullmatch(digest),
                f"receipt contains invalid ownership path/hash: {relative}")
    return dict(files)


def current_hash(home, relative):
    p = safe_path(home, relative)
    if not p.exists():
        return None
    require(p.is_file(), f"destination is not a regular file: {p}")
    return sha(p.read_bytes())


@dataclass
class Action:
    status: str
    relative: str
    reason: str
    before: str | None = None
    data: bytes | None = None


def make_plan(home, target, wanted, owned, prune=False):
    actions = []
    # Existing foreign files in a same-named skill package are conflicts too.
    root = TARGETS[target]["skills"]
    skill_roots = set()
    for relative in wanted:
        if relative.startswith(root + "/"):
            package = relative[len(root) + 1:].split("/", 1)[0]
            skill_roots.add(f"{root}/{package}")
    for package in sorted(skill_roots):
        try:
            existing = folder_hashes(home, package)
            for leaf in existing:
                path = f"{package}/{leaf}"
                if path not in owned and path not in wanted:
                    actions.append(Action("CONFLICT", path, "unmanaged file within selected skill package"))
        except HarnessError as exc:
            actions.append(Action("CONFLICT", package, str(exc)))
    for relative, data in sorted(wanted.items()):
        try:
            require(allowed_destination(target, relative), f"destination not permitted: {relative}")
            old = current_hash(home, relative)
            new = sha(data)
            if old is None:
                actions.append(Action("CREATE", relative, "new file", old, data))
            elif relative not in owned:
                actions.append(Action("CONFLICT", relative, "existing unmanaged file; never adopt silently", old))
            elif owned[relative] != old:
                actions.append(Action("CONFLICT", relative, "managed file was modified", old))
            elif old == new:
                actions.append(Action("KEEP", relative, "unchanged owned file", old, data))
            else:
                actions.append(Action("UPDATE", relative, "owned file update", old, data))
        except HarnessError as exc:
            actions.append(Action("CONFLICT", relative, str(exc)))
    for relative, digest in sorted(owned.items()):
        if relative in wanted:
            continue
        if not prune:
            actions.append(Action("STALE", relative, "not selected; retained (use --prune intentionally)"))
            continue
        try:
            old = current_hash(home, relative)
            if old is None:
                actions.append(Action("FORGET", relative, "owned file already absent"))
            elif old == digest:
                actions.append(Action("REMOVE", relative, "owned, unchanged stale file", old))
            else:
                actions.append(Action("CONFLICT", relative, "modified owned file; refusing removal", old))
        except HarnessError as exc:
            actions.append(Action("CONFLICT", relative, str(exc)))
    return actions


def show_plan(home, target, actions, warnings=(), unsupported=()):
    print(f"Target: {target}\nHome: {home}\nScope: user only")
    for message in warnings:
        print(f"NOTE       {message}")
    for message in unsupported:
        print(f"UNSUPPORTED {message}")
    for action in actions:
        print(f"{action.status:10} {action.relative} — {action.reason}")
    counts = {key: sum(a.status == key for a in actions) for key in sorted({a.status for a in actions})}
    print("Summary:", json.dumps(counts, sort_keys=True))
    return any(a.status == "CONFLICT" for a in actions)


def atomic_write(path, data):
    # Existing owned file updates are replaced atomically; unrelated files never targeted.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".harness-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_receipt(home, target, owned, version):
    path = receipt_path(home, target)
    if not owned:
        if path.exists():
            path.unlink()
        return
    data = (json.dumps({"schema_version": 1, "target": target, "harness_version": version,
                        "files": owned}, indent=2, sort_keys=True) + "\n").encode("utf-8")
    # No override of other receipt types: preflight validated this harness's receipt format.
    atomic_write(path, data)


def apply_plan(home, target, actions, owned, version):
    require(not any(a.status == "CONFLICT" for a in actions), "conflicts must be resolved before applying")
    # Revalidate preconditions for all mutating actions before any write.
    for action in actions:
        if action.status in ("CREATE", "UPDATE", "REMOVE"):
            require(current_hash(home, action.relative) == action.before,
                    f"file changed during planning: {action.relative}")
    for action in actions:
        status = action.status
        if status not in ("CREATE", "UPDATE", "REMOVE", "FORGET"):
            continue
        path = safe_path(home, action.relative)
        if status in ("CREATE", "UPDATE", "REMOVE"):
            require(current_hash(home, action.relative) == action.before,
                    f"file changed during apply: {action.relative}")
        if status == "CREATE":
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as handle:
                handle.write(action.data)
            owned[action.relative] = sha(action.data)
        elif status == "UPDATE":
            atomic_write(path, action.data)
            owned[action.relative] = sha(action.data)
        elif status == "REMOVE":
            path.unlink()
            owned.pop(action.relative, None)
        else:
            owned.pop(action.relative, None)
        # Persist ownership incrementally for recoverability; not a transaction.
        write_receipt(home, target, owned, version)
    print("Applied planned changes. Unrelated files and directories were not removed.")


def run(args):
    if args.command == "validate":
        return validate_all()
    cfg = manifest()
    if args.command == "instructions":
        print(compiled_instructions(cfg, load_profile(args.profile, cfg)), end="")
        return 0
    target = args.target
    require(target in cfg["adapters"], f"adapter not enabled: {target}")
    home = Path(args.home).expanduser().resolve() if args.home else Path.home().resolve()
    if home.exists():
        require(home.is_dir(), f"home is not a directory: {home}")
    if args.home:
        require(not os.path.lexists(home / ".git"),
                "explicit --home is a Git repository root; choose a separate user/test home")
    owned = read_receipt(home, target)
    warnings, unsupported = [], []
    if args.command == "uninstall":
        files = {}
        prune = True
    else:
        profile = load_profile(args.profile, cfg)
        files, warnings, unsupported = compatible_payload(cfg, profile, target, args.include_instructions, home)
        prune = args.prune
    actions = make_plan(home, target, files, owned, prune)
    conflict = show_plan(home, target, actions, warnings, unsupported)
    if conflict:
        print("No changes applied: resolve conflicts.", file=sys.stderr)
        return 2
    if args.command == "plan" or not args.apply:
        print("Dry run — no files changed.")
        return 0
    if unsupported and not getattr(args, "allow_partial", False):
        print("No changes applied: use --allow-partial only after reviewing unsupported capabilities.", file=sys.stderr)
        return 2
    apply_plan(home, target, actions, owned, cfg["version"])
    return 0


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="command", required=True)
    subs.add_parser("validate", help="validate canonical sample configuration and references")
    instructions = subs.add_parser("instructions", help="print compiled baseline for manual integration")
    instructions.add_argument("--profile", default="default")
    for name in ("plan", "install", "uninstall"):
        sub = subs.add_parser(name)
        sub.add_argument("--target", required=True, choices=sorted(TARGETS))
        sub.add_argument("--home", help="explicit home root (use a temporary directory for tests)")
        if name != "uninstall":
            sub.add_argument("--profile", default="default")
            sub.add_argument("--include-instructions", action="store_true",
                             help="opt in to owning a native global instructions file if safe")
            sub.add_argument("--prune", action="store_true", help="remove unchanged owned artifacts not selected")
        if name != "plan":
            sub.add_argument("--apply", action="store_true", help="perform planned mutations; default is dry run")
        if name == "install":
            sub.add_argument("--allow-partial", action="store_true",
                             help="acknowledge explicitly reported unsupported selected components")
    return p


def main():
    try:
        return run(parser().parse_args())
    except (HarnessError, OSError, ValueError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("No further operations performed. If apply was interrupted, inspect files and receipt before retrying.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
