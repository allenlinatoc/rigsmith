"""Release and project management shared by the command line and web UI."""

from __future__ import annotations

import hashlib
import errno
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import uuid
import time
from datetime import datetime, timezone
from contextlib import ExitStack, closing, contextmanager


SOURCE_ROOT = Path(__file__).resolve().parents[1]
_ROLE_PROJECT_GUARD_VERSION = 2
_PROJECT_REMOVAL_GUARD_VERSION = 1
EXCLUDED_RELEASE_DIRS = {
    ".git", ".rigsmith", ".agents", ".codex", ".aws", ".venv", ".idea", ".vscode",
    ".pytest_cache", ".mypy_cache", "__pycache__", "node_modules", "demo-home", "dist",
    "build", "state", "receipts",
}
ROUTERS = {
    "codex": ".codex/AGENTS.md",
    "claude": ".claude/CLAUDE.md",
    "copilot": ".copilot/copilot-instructions.md",
    "gemini": ".gemini/GEMINI.md",
}
START = "<!-- Rigsmith router begin -->"
END = "<!-- Rigsmith router end -->"
HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_LOCK_STATE = threading.local()


class RigsmithError(Exception):
    """An operation cannot safely continue."""


def unique_policy_keys(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate skill policy key")
    return record


SKILL_FILE_LIMIT = 1024 * 1024
SCANNER_ID = "harness-skill-scanner"
SKILL_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def read_skill_policy(path: Path) -> tuple[bytes | None, dict | None]:
    check_path(Path(path.anchor), path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > SKILL_FILE_LIMIT:
        raise RigsmithError("Expected a private regular skill policy of at most 1 MiB")
    with path.open("rb") as stream:
        data = stream.read(SKILL_FILE_LIMIT + 1)
        if (not os.path.samestat(info, os.fstat(stream.fileno())) or len(data) != info.st_size
                or not os.path.samestat(info, path.lstat())):
            raise RigsmithError("Skill policy changed during reading")
    try:
        record = json.loads(data.decode("utf-8"), object_pairs_hook=unique_policy_keys)
        if (not isinstance(record, dict) or set(record) != {"release", "skills"}
                or not isinstance(record["release"], str) or not HASH_PATTERN.fullmatch(record["release"])
                or not isinstance(record["skills"], list) or not record["skills"]
                or any(not isinstance(name, str) or not SKILL_ID.fullmatch(name) for name in record["skills"])
                or len(set(record["skills"])) != len(record["skills"])):
            raise ValueError
    except (ValueError, RecursionError) as exc:
        raise RigsmithError("Invalid owner policy. Review .rigsmith/trusted-skills.json before editing.") from exc
    return data, record


def publish_new_policy(source: Path, destination: Path, run: dict, parent: dict) -> None:
    """Publish without replacing a policy created by a competing writer."""
    if os.name == "nt":
        source.rename(destination)
    else:
        os.link(source.name, destination.name, src_dir_fd=run["fd"], dst_dir_fd=parent["fd"],
                follow_symlinks=False)
        os.unlink(source.name, dir_fd=run["fd"])

def commit_skill_policy(policy: Path, previous: bytes | None, staged: Path, data: bytes | None,
                        saved: Path, parent: dict, private: dict) -> None:
    # Capture the displaced file so an edit after the last read cannot be lost.
    # An absent policy always requires full review, including during recovery.
    if os.path.lexists(saved):
        raise RigsmithError("Unexpected policy recovery data")
    if previous is not None:
        if os.name == "nt":
            policy.rename(saved)
        else:
            os.rename(policy.name, saved.name, src_dir_fd=parent["fd"], dst_dir_fd=private["fd"])
    try:
        if read_skill_policy(saved)[0] != previous:
            raise RigsmithError("Skill policy changed during publication")
        if data is not None:
            publish_new_policy(staged, policy, private, parent)
    except Exception:
        if previous is not None and saved.exists():
            publish_new_policy(saved, policy, private, parent)
        raise
    parent["verify"]()
    if read_skill_policy(policy)[0] != data:
        raise RigsmithError("Skill policy verification failed")
    if previous is not None:
        if read_skill_policy(saved)[0] != previous:
            raise RigsmithError("Previous policy changed during publication")
        if os.name == "nt":
            saved.unlink()
        else:
            os.unlink(saved.name, dir_fd=private["fd"])


def verify_skill_tree(release: Path, manifest: dict, name: str) -> None:
    """Include files and empty directories omitted by ordinary release discovery."""
    prefix = f"skills/{name}/"
    expected = {key.removeprefix(prefix): value for key, value in manifest["files"].items()
                if key.startswith(prefix)}
    folders = {p.as_posix() for key in expected for p in Path(key).parents if p != Path(".")}
    root = release / "skills" / name
    check_path(release, root)
    pending = [root]
    entries = 0
    size = 0
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as children:
            for child in children:
                path = Path(child.path)
                relative = path.relative_to(root).as_posix()
                entries += 1
                check_path(folder, path)
                info = path.lstat()
                if entries > 512 or len(path.relative_to(root).parts) > 16:
                    raise RigsmithError("Skill inventory exceeds scanner limits")
                if stat.S_ISDIR(info.st_mode) and relative in folders:
                    folders.remove(relative)
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and relative in expected:
                    size += info.st_size
                    if info.st_size > SKILL_FILE_LIMIT or size > 8 * SKILL_FILE_LIMIT:
                        raise RigsmithError("Skill files exceed scanner limits")
                    if digest(path.read_bytes()) != expected.pop(relative):
                        raise RigsmithError(f"Changed bundled file in {name}")
                else:
                    raise RigsmithError(f"Unexpected bundled entry in {name}")
    if expected or folders or f"{prefix}SKILL.md" not in manifest["files"]:
        raise RigsmithError(f"Incomplete bundled inventory for {name}")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def requires_review(status: str) -> bool:
    return status == "UPDATE" or status.startswith("CONFLICT")


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise RigsmithError(f"Cannot read {path}: {exc}") from exc


def json_bytes(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def release_path(path: Path) -> Path:
    """Use Windows extended paths for release archives with deeply nested files."""
    if os.name != "nt":
        return path
    value = str(path)
    if value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def publish_release_staging(staging: Path, destination: Path) -> None:
    """Publish a Windows release without replacing an existing destination."""
    if os.name != "nt":
        os.replace(staging, destination)
        return
    for delay in (0.05, 0.1, 0.2, None):
        try:
            os.rename(staging, destination)
            return
        except OSError as exc:
            if exc.winerror != 5 or delay is None:
                raise
            time.sleep(delay)


def find_project(path: Path) -> Path:
    path = path.expanduser().resolve()
    for candidate in (path, *path.parents):
        if (candidate / ".rigsmith" / "project.json").is_file():
            return candidate
        if (candidate / ".git").exists():
            return candidate
    return path


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".rigsmith-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def exclusive_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def check_path(root: Path, path: Path) -> None:
    """Reject links and Windows reparse points in managed destinations."""
    try:
        parts = path.relative_to(root).parts
    except ValueError as exc:
        raise RigsmithError(f"Path escapes managed root: {path}") from exc
    if ".." in parts:
        raise RigsmithError(f"Path escapes managed root: {path}")
    current = root
    for part in ("", *parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if current.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise RigsmithError(f"Links and reparse points are not supported: {current}")


def distribution_files(source: Path) -> dict[str, bytes]:
    files = {}
    eligible_files = None
    eligible_dirs = None
    if (source / ".git").exists() and shutil.which("git"):
        result = subprocess.run(["git", "-C", str(source), "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                                capture_output=True)
        if result.returncode:
            raise RigsmithError("Cannot enumerate files in the source Git checkout")
        eligible_files = {os.fsdecode(name) for name in result.stdout.split(b"\0") if name}
        eligible_dirs = set()
        for name in eligible_files:
            parent = Path(name).parent
            while parent != Path("."):
                eligible_dirs.add(parent.as_posix())
                parent = parent.parent

    def raise_walk_error(error: OSError) -> None:
        raise error

    for directory, child_dirs, child_files in os.walk(source, topdown=True, followlinks=False, onerror=raise_walk_error):
        parent = Path(directory)
        child_dirs[:] = sorted(name for name in child_dirs if name not in EXCLUDED_RELEASE_DIRS
                               and (eligible_dirs is None or (parent / name).relative_to(source).as_posix() in eligible_dirs))
        for name in child_dirs:
            candidate = parent / name
            info = candidate.lstat()
            if candidate.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise RigsmithError(f"Release contains a link or reparse point: {candidate}")
        for name in sorted(child_files):
            candidate = parent / name
            relative = candidate.relative_to(source).as_posix()
            if ((eligible_files is not None and relative not in eligible_files)
                    or relative == "release.json" or name.endswith((".pyc", ".pyo", ".log"))
                    or name == ".env" or (name.startswith(".env.") and name != ".env.example")):
                continue
            info = candidate.lstat()
            if candidate.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise RigsmithError(f"Release contains a link or reparse point: {candidate}")
            if candidate.is_file():
                files[relative] = candidate.read_bytes()
    if "harness.json" not in files:
        raise RigsmithError(f"Missing harness.json in {source}")
    return files


def release_manifest(files: dict[str, bytes], commit: str | None = None) -> dict:
    hashes = {name: digest(data) for name, data in sorted(files.items())}
    canonical = json.dumps(hashes, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    source_manifest = json.loads(files["harness.json"].decode("utf-8"))
    return {"schema_version": 1, "version": source_manifest["version"],
            "version_hash": digest(canonical), "commit": commit, "files": hashes,
            "profiles": sorted(Path(name).stem for name in files
                               if name.startswith("profiles/") and name.endswith(".json"))}


def canonical_agent_id(slug: str) -> str:
    if slug == "rs-documentation" or slug.startswith("harness-"):
        return slug
    return "harness-" + slug


def validate_profile_components(profile: dict, load) -> None:
    """Validate the metadata and workflow relationships a profile references."""
    def component(path: str) -> dict:
        try:
            value = json.loads(load(path))
        except (ValueError, UnicodeError) as exc:
            raise RigsmithError(f"Invalid JSON in {path}") from exc
        if not isinstance(value, dict):
            raise RigsmithError(f"JSON object required: {path}")
        return value

    skills = set(profile["skills"])
    agent_ids = set()
    for name in profile["agents"]:
        path = f"agents/{name}/agent.json"
        agent = component(path)
        expected = canonical_agent_id(name)
        if (agent.get("id") != expected or agent.get("instructions") != "instructions.md"
                or agent.get("mode") not in ("advisory", "implementation")
                or not all(isinstance(agent.get(field), str) and agent[field].strip() for field in ("name", "description"))):
            raise RigsmithError(f"Invalid agent metadata: {path}")
        required = agent.get("skills")
        if (not isinstance(required, list) or not all(isinstance(item, str) and item for item in required)
                or len(set(required)) != len(required)):
            raise RigsmithError(f"Invalid agent skills: {path}")
        missing = sorted(set(required) - skills)
        if missing:
            raise RigsmithError(f"Profile is missing skills required by {name}: {', '.join(missing)}")
        if expected in agent_ids:
            raise RigsmithError(f"Duplicate agent ID: {expected}")
        agent_ids.add(expected)

    for name in profile["workflows"]:
        path = f"workflows/{name}.json"
        workflow = component(path)
        stages = workflow.get("stages")
        if (type(workflow.get("schema_version")) is not int or workflow["schema_version"] != 1
                or workflow.get("id") != name or not isinstance(workflow.get("description"), str)
                or not workflow["description"].strip() or not isinstance(stages, list) or not stages):
            raise RigsmithError(f"Invalid workflow: {path}")
        dependencies = {}
        for stage in stages:
            if not isinstance(stage, dict) or not isinstance(stage.get("id"), str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", stage["id"]):
                raise RigsmithError(f"Invalid workflow stage: {path}")
            identifier = stage["id"]
            if identifier in dependencies:
                raise RigsmithError(f"Duplicate workflow stage in {path}: {identifier}")
            if "agent" in stage and (not isinstance(stage["agent"], str) or stage["agent"] not in agent_ids):
                raise RigsmithError(f"Unknown workflow agent in {path}: {stage['agent']}")
            if "skill" in stage and (not isinstance(stage["skill"], str) or stage["skill"] not in skills):
                raise RigsmithError(f"Unknown workflow skill in {path}: {stage['skill']}")
            if "type" in stage and not isinstance(stage["type"], str):
                raise RigsmithError(f"Invalid workflow stage type in {path}: {identifier}")
            if "instructions" in stage and (not isinstance(stage["instructions"], str)
                                             or not stage["instructions"].strip()):
                raise RigsmithError(f"Invalid workflow stage instructions in {path}: {identifier}")
            outputs = stage.get("outputs", [])
            if (not isinstance(outputs, list) or not all(isinstance(item, str) and item for item in outputs)
                    or len(set(outputs)) != len(outputs)):
                raise RigsmithError(f"Invalid workflow outputs in {path}: {identifier}")
            depends = stage.get("depends_on", [])
            if (not isinstance(depends, list) or not all(isinstance(item, str) and item for item in depends)
                    or len(set(depends)) != len(depends)):
                raise RigsmithError(f"Invalid workflow dependencies in {path}: {identifier}")
            dependencies[identifier] = set(depends)
        for identifier, depends in dependencies.items():
            if not depends <= dependencies.keys():
                raise RigsmithError(f"Unknown workflow dependency in {path}: {identifier}")
        while dependencies:
            ready = {identifier for identifier, depends in dependencies.items() if not depends}
            if not ready:
                raise RigsmithError(f"Cyclic workflow dependencies: {path}")
            dependencies = {identifier: depends - ready for identifier, depends in dependencies.items() if identifier not in ready}


def validate_distribution(files: dict[str, bytes], *, check_components: bool = True) -> None:
    required = ("harness.json", "HARNESS.md", "rigsmith/__main__.py", "rigsmith/core.py",
                "rigsmith/cli.py", "webui/server.py", "webui/static/index.html")
    missing = [name for name in required if name not in files]
    if missing:
        raise RigsmithError("Release is missing required files: " + ", ".join(missing))
    try:
        manifest = json.loads(files["harness.json"])
        if not isinstance(manifest, dict):
            raise RigsmithError("Release manifest must be a JSON object")
        profiles = [name for name in files if re.fullmatch(r"profiles/[a-z0-9-]+\.json", name)]
        if not profiles or not isinstance(manifest.get("version"), str):
            raise RigsmithError("Release requires a version and at least one profile")
        baseline = manifest.get("baseline")
        if (not isinstance(baseline, list) or not all(isinstance(path, str) and path.strip() for path in baseline)
                or (check_components and len(set(baseline)) != len(baseline))):
            raise RigsmithError("Release baseline must be a list of unique, nonempty paths")
        for path in baseline:
            if path not in files:
                raise RigsmithError(f"Release baseline is missing: {path}")
        for filename in profiles:
            profile = json.loads(files[filename])
            if not isinstance(profile, dict):
                raise RigsmithError(f"Profile must be a JSON object: {filename}")
            if profile.get("id") != Path(filename).stem:
                raise RigsmithError(f"Profile ID mismatch: {filename}")
            if check_components and (not isinstance(profile.get("description"), str) or not profile["description"].strip()):
                raise RigsmithError(f"Profile requires a description: {filename}")
            for field in ("agents", "skills", "standards", "workflows"):
                if (not isinstance(profile.get(field), list)
                        or not all(isinstance(item, str) and (item or not check_components) for item in profile[field])
                        or (check_components and len(set(profile[field])) != len(profile[field]))):
                    raise RigsmithError(f"Invalid {field} in {filename}")
                if check_components and field != "standards" and not all(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", item) for item in profile[field]):
                    raise RigsmithError(f"Invalid {field} identifier in {filename}")
                if check_components and field == "standards" and not all(item.startswith("standards/") for item in profile[field]):
                    raise RigsmithError(f"Invalid standard in {filename}")
            agent_files = ("agent.json", "instructions.md") if check_components else ("agent.json",)
            references = ([f"agents/{name}/{filename}" for name in profile["agents"] for filename in agent_files] +
                          [f"skills/{name}/SKILL.md" for name in profile["skills"]] +
                          [f"workflows/{name}.json" for name in profile["workflows"]] + profile["standards"])
            for reference in references:
                if reference not in files:
                    raise RigsmithError(f"Missing profile reference in {filename}: {reference}")
            if check_components:
                validate_profile_components(profile, files.__getitem__)
    except (ValueError, TypeError, KeyError) as exc:
        raise RigsmithError(f"Invalid release configuration: {exc}") from exc


def validate_profile_files(profile: dict, release: Path, *, check_agent_instructions: bool = False) -> None:
    for field in ("agents", "skills", "standards", "workflows"):
        values = profile.get(field)
        if not isinstance(values, list) or not all(isinstance(item, str) and item for item in values):
            raise RigsmithError(f"Profile requires a list of {field}")
        for value in values:
            if field == "standards":
                if not value.startswith("standards/"):
                    raise RigsmithError(f"Invalid standard: {value}")
                relative = value
            else:
                if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value):
                    raise RigsmithError(f"Invalid {field} identifier: {value}")
                relative = {"agents": f"agents/{value}/agent.json", "skills": f"skills/{value}/SKILL.md",
                            "workflows": f"workflows/{value}.json"}[field]
            references = [relative]
            if field == "agents" and check_agent_instructions:
                references.append(f"agents/{value}/instructions.md")
            for reference in references:
                path = release / reference
                check_path(release, path)
                if not path.is_file():
                    raise RigsmithError(f"Profile reference is missing in release: {reference}")


def read_verified_release_file(release: Path, manifest: dict, relative: str) -> bytes:
    """Read only bytes matching the already verified release manifest."""
    expected = manifest.get("files", {}).get(relative)
    if not isinstance(expected, str):
        raise RigsmithError(f"Release file is not in the manifest: {relative}")
    path = release / relative
    check_path(release, path)
    try:
        data = path.read_bytes()
    except FileNotFoundError as exc:
        raise RigsmithError(f"Release file is missing: {relative}") from exc
    if digest(data) != expected:
        raise RigsmithError(f"Release file changed during reading: {relative}")
    return data


def validated_bundled_paths(slug: str, metadata: dict, manifest: dict, load) -> list[str]:
    bundled = metadata.get("bundled_skills", [])
    if not isinstance(bundled, list):
        raise RigsmithError(f"Invalid bundled skills for {slug}")
    resources = []
    for entry in bundled:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise RigsmithError(f"Invalid bundled skill for {slug}")
        name = entry["name"]
        if (not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
                or entry.get("path") != f"skills/{name}/SKILL.md"):
            raise RigsmithError(f"Invalid bundled skill path for {slug}: {name}")
        relative = f"agents/{slug}/{entry['path']}"
        if relative not in manifest["files"]:
            raise RigsmithError(f"Bundled skill is missing in release: {relative}")
        if relative.casefold() in {path.casefold() for path in resources}:
            raise RigsmithError(f"Duplicate bundled skill for {slug}: {name}")
        load(relative)
        resources.append(relative)
    return resources


def validated_selected_workflow(profile: dict, name: str, manifest: dict, load) -> dict:
    if name not in profile.get("workflows", []):
        raise RigsmithError(f"Workflow is not selected by this project: {name}")
    relative = f"workflows/{name}.json"
    try:
        workflow = json.loads(load(relative))
    except (ValueError, UnicodeError) as exc:
        raise RigsmithError(f"Invalid workflow: {relative}") from exc
    stages = workflow.get("stages", []) if isinstance(workflow, dict) else []
    stages = stages if isinstance(stages, list) else []
    required_ids = {stage["agent"] for stage in stages
                    if isinstance(stage, dict) and isinstance(stage.get("agent"), str)}
    required_slugs = [slug for slug in profile["agents"]
                      if canonical_agent_id(slug) in required_ids]
    scoped = {**profile, "agents": required_slugs, "workflows": [name]}
    validate_profile_components(scoped, load)
    for slug in required_slugs:
        metadata = json.loads(load(f"agents/{slug}/agent.json"))
        load(f"agents/{slug}/instructions.md").decode("utf-8")
        for skill in metadata["skills"]:
            load(f"skills/{skill}/SKILL.md")
        validated_bundled_paths(slug, metadata, manifest, load)
    for stage in stages:
        if isinstance(stage, dict) and isinstance(stage.get("skill"), str):
            load(f"skills/{stage['skill']}/SKILL.md")
    return workflow


class Manager:
    def __init__(self, home: Path | None = None):
        self.home = (home or Path.home()).expanduser().resolve()
        self.root = self.home / ".rigsmith"

    @contextmanager
    def lock(self):
        """Serialize mutations across CLI and web processes using an OS file lock."""
        self.root.mkdir(parents=True, exist_ok=True)
        key = os.path.normcase(str(self.root))
        held = getattr(_LOCK_STATE, "held", None)
        if held is None:
            held = _LOCK_STATE.held = {}
        if key in held:
            held[key] += 1
            try:
                yield
            finally:
                held[key] -= 1
            return
        path = self.root / "operation.lock"
        with path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                while True:
                    try:
                        handle.seek(0)
                        if not handle.read(1):
                            handle.write(b"0")
                            handle.flush()
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                            raise
                        time.sleep(0.1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            held[key] = 1
            try:
                yield
            finally:
                del held[key]
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    @contextmanager
    def connect(self):
        self.root.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.root / "state.db", timeout=30)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS projects (path TEXT PRIMARY KEY, profile TEXT NOT NULL, policy TEXT NOT NULL, release TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS receipts (scope TEXT NOT NULL, path TEXT NOT NULL, hash TEXT NOT NULL, backup TEXT, PRIMARY KEY(scope, path))")
            db.execute("CREATE TABLE IF NOT EXISTS backups (id TEXT PRIMARY KEY, original TEXT NOT NULL, stored TEXT NOT NULL, hash TEXT NOT NULL, created TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS integrations (target TEXT PRIMARY KEY, original_backup TEXT, installed_hash TEXT NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(integrations)")}
            if "path" not in columns:
                db.execute("ALTER TABLE integrations ADD COLUMN path TEXT")
            db.execute("CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, scope TEXT NOT NULL, path TEXT NOT NULL, action TEXT NOT NULL, before_hash TEXT, after_hash TEXT, original_backup TEXT, state TEXT NOT NULL)")
            db.commit()
            expected = {("table", name) for name in ("project_identities", "project_backup_links", "relocation_history",
                                                       "relocation_retained_backups", "relocation_preferences")}
            expected.update(("trigger", f"relocation_invalidate_{table}_{action}") for table in ("projects", "receipts")
                            for action in ("insert", "update", "delete", "old_update"))
            present = set(db.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')"))
            if not expected <= present:
                # Archived releases use positional INSERTs, so all additions are
                # side tables and triggers. Hold the same cross-process lock as
                # project mutations and commit the entire feature schema together.
                with self.lock():
                    db.execute("BEGIN IMMEDIATE")
                    with db:
                        db.execute("CREATE TABLE IF NOT EXISTS project_identities (id TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, root_dev TEXT NOT NULL, root_ino TEXT NOT NULL, config_dev TEXT NOT NULL, config_ino TEXT NOT NULL, valid INTEGER NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS project_backup_links (backup_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, relative_path TEXT NOT NULL, origin TEXT NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS relocation_history (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, old_path TEXT NOT NULL, new_path TEXT NOT NULL, created TEXT NOT NULL, details TEXT NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS relocation_retained_backups (backup_id TEXT PRIMARY KEY, original TEXT NOT NULL)")
                        db.execute("CREATE TABLE IF NOT EXISTS relocation_preferences (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
                        # REPLACE's implicit DELETE does not always fire DELETE
                        # triggers, so INSERT must also invalidate stale evidence.
                        for table, scope_column in (("projects", "path"), ("receipts", "scope")):
                            for action in ("INSERT", "UPDATE", "DELETE"):
                                reference = "OLD" if action == "DELETE" else "NEW"
                                db.execute(f"CREATE TRIGGER IF NOT EXISTS relocation_invalidate_{table}_{action.lower()} "
                                           f"AFTER {action} ON {table} BEGIN UPDATE project_identities SET valid=0 "
                                           f"WHERE path={reference}.{scope_column}; END")
                                if action == "UPDATE":
                                    db.execute(f"CREATE TRIGGER IF NOT EXISTS relocation_invalidate_{table}_old_update "
                                               f"AFTER UPDATE ON {table} BEGIN UPDATE project_identities SET valid=0 "
                                               f"WHERE path=OLD.{scope_column}; END")
            with db:
                yield db
        finally:
            db.close()

    def active(self) -> dict:
        active = read_json(self.root / "active.json")
        if (not isinstance(active, dict) or not isinstance(active.get("release"), str)
                or not HASH_PATTERN.fullmatch(active["release"])):
            raise RigsmithError("Rigsmith is not activated. Run rigsmith activate first.")
        return active

    def project_settings(self, project: Path) -> dict:
        path = project / ".rigsmith" / "project.json"
        check_path(project, path)
        settings = read_json(path)
        if not isinstance(settings, dict):
            raise RigsmithError(f"Project is not installed: {project}")
        if (settings.get("schema_version") != 1 or not isinstance(settings.get("profile"), str)
                or settings.get("policy") not in ("follow", "pinned")):
            raise RigsmithError(f"Project configuration is invalid: {path}")
        snapshot = settings.get("profile_snapshot")
        if snapshot is not None and (not isinstance(snapshot, dict) or snapshot.get("id") != settings["profile"]):
            raise RigsmithError(f"Project profile snapshot is invalid: {path}")
        return settings

    def release(self, release_id: str) -> Path:
        if not isinstance(release_id, str) or not HASH_PATTERN.fullmatch(release_id):
            raise RigsmithError("Invalid release hash")
        path = release_path(self.root / "releases" / release_id)
        if not path.is_dir():
            raise RigsmithError(f"Release is unavailable: {release_id}")
        return path

    def backup(self, path: Path) -> str:
        data = path.read_bytes()
        backup_id = uuid.uuid4().hex
        stored = self.root / "backups" / backup_id / "content"
        atomic_write(stored, data)
        if digest(stored.read_bytes()) != digest(data):
            raise RigsmithError(f"Backup verification failed: {path}")
        metadata = {"original": str(path), "hash": digest(data),
                    "created": datetime.now(timezone.utc).isoformat()}
        atomic_write(stored.parent / "backup.json", json_bytes(metadata))
        with self.connect() as db:
            db.execute("INSERT INTO backups VALUES (?, ?, ?, ?, ?)",
                       (backup_id, str(path), str(stored), metadata["hash"], metadata["created"]))
        return backup_id

    def _directory_identity(self, project: Path) -> tuple[str, str, str, str]:
        """Return corroborating directory IDs without following a path alias."""
        if not project.is_absolute() or ".." in project.parts:
            raise RigsmithError(f"Project path must be absolute and contain no parent traversal: {project}")
        check_path(Path(project.anchor), project / ".rigsmith")
        root = project.stat()
        config = (project / ".rigsmith").stat()
        if not stat.S_ISDIR(root.st_mode) or not stat.S_ISDIR(config.st_mode):
            raise RigsmithError(f"Project and .rigsmith must be directories: {project}")
        return tuple(str(value) for value in (root.st_dev, root.st_ino, config.st_dev, config.st_ino))

    def _live_identity(self, db, project: Path):
        row = db.execute("SELECT id, root_dev, root_ino, config_dev, config_ino, valid "
                         "FROM project_identities WHERE path=?", (str(project),)).fetchone()
        if not row or row[-1] != 1 or not db.execute("SELECT 1 FROM projects WHERE path=?", (str(project),)).fetchone():
            return None
        try:
            evidence = self._directory_identity(project)
        except (OSError, RigsmithError):
            return None
        if tuple(row[1:5]) != evidence or "0" in evidence:
            return None
        return row[0]

    def _registered_identity_error(self, project: Path, *, read_only: bool = False, record: tuple | None = None) -> str | None:
        if read_only:
            row = record
        else:
            with self.connect() as db:
                row = db.execute("SELECT root_dev, root_ino, config_dev, config_ino, valid FROM project_identities WHERE path=?", (str(project),)).fetchone()
        if not row or row[-1] == 0:
            return None
        if row[-1] != 1:
            return "Registered project identity has an invalid verification state"
        try:
            evidence = self._directory_identity(project)
        except (OSError, RigsmithError) as exc:
            return f"Registered project identity cannot be verified: {exc}"
        if tuple(row[:4]) != evidence:
            return "Registered project directory identity changed; review the replacement before modifying it"
        return None

    def _record_identity(self, db, project: Path, previous_id: str | None = None) -> str:
        evidence = self._directory_identity(project)
        old = db.execute("SELECT id, root_dev, root_ino, config_dev, config_ino FROM project_identities WHERE path=?",
                         (str(project),)).fetchone()
        reuse = old and old[0] == previous_id and tuple(old[1:]) == evidence and "0" not in evidence
        project_id = old[0] if reuse else uuid.uuid4().hex
        if old and not reuse:
            db.execute("DELETE FROM project_identities WHERE path=?", (str(project),))
        db.execute("INSERT OR REPLACE INTO project_identities VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (project_id, str(project), *evidence, int("0" not in evidence)))
        return project_id

    def _link_project_backup(self, db, backup_id: str, project_id: str, project: Path, relative: str) -> None:
        relative_path = self._relative_managed_path(relative)
        expected = str(project / ".rigsmith" / relative_path)
        row = db.execute("SELECT original FROM backups WHERE id=?", (backup_id,)).fetchone()
        if not row or os.path.normcase(os.path.normpath(row[0])) != os.path.normcase(os.path.normpath(expected)):
            raise RigsmithError(f"Backup destination does not match project ownership: {backup_id}")
        db.execute("INSERT OR IGNORE INTO project_backup_links VALUES (?, ?, ?, ?)",
                   (backup_id, project_id, relative, row[0]))

    def _automatic_filesystem(self, project: Path) -> bool:
        """Only claim automatic continuity on a locally verified filesystem."""
        if os.name != "nt" or not re.fullmatch(r"[A-Za-z]:\\", project.anchor):
            return False
        import ctypes
        kernel = ctypes.windll.kernel32
        if kernel.GetDriveTypeW(str(project.anchor)) != 3:  # DRIVE_FIXED
            return False
        filesystem = ctypes.create_unicode_buffer(256)
        if not kernel.GetVolumeInformationW(str(project.anchor), None, 0, None, None, None,
                                             filesystem, len(filesystem)):
            return False
        return filesystem.value.upper() == "NTFS"

    def _backfill_identities(self, db) -> list[dict]:
        results = []
        for (scope,) in db.execute("SELECT path FROM projects ORDER BY path").fetchall():
            project = Path(scope)
            db.execute("SAVEPOINT identity_backfill")
            try:
                previous_id = self._live_identity(db, project)
                evidence = self._directory_identity(project)
                if "0" in evidence:
                    raise RigsmithError("Filesystem directory identifiers are unavailable")
                recorded = db.execute("SELECT root_dev, root_ino, config_dev, config_ino, valid FROM project_identities WHERE path=?", (scope,)).fetchone()
                if recorded and recorded[-1] not in (0, 1):
                    raise RigsmithError("Registered project identity has an invalid verification state")
                if recorded and recorded[-1] == 1 and tuple(recorded[:4]) != evidence:
                    raise RigsmithError("Registered project directory identity changed; review the replacement")
                receipts = db.execute("SELECT path, hash, backup FROM receipts WHERE scope=? ORDER BY path", (scope,)).fetchall()
                if not {"project.json", "RIGSMITH.md"} <= {row[0] for row in receipts}:
                    raise RigsmithError("Required ownership receipts are missing")
                self.project_settings(project)
                seen_paths, seen_files = set(), set()
                for name, expected, backup in receipts:
                    relative = self._relative_managed_path(name)
                    self._validate_receipt(name, expected, backup)
                    path = project / ".rigsmith" / relative
                    check_path(Path(project.anchor), path)
                    info = path.lstat()
                    self._check_receipt_alias(relative, info, seen_paths, seen_files)
                    if not stat.S_ISREG(info.st_mode) or digest(path.read_bytes()) != expected:
                        raise RigsmithError(f"Managed file is missing or modified: {name}")
                if db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (scope,)).fetchone():
                    raise RigsmithError("An interrupted operation needs recovery")
                project_id = self._record_identity(db, project, previous_id)
                for name, _, backup_id in receipts:
                    if backup_id:
                        self._link_project_backup(db, backup_id, project_id, project, name)
                db.execute("RELEASE identity_backfill")
                results.append({"project": scope, "status": "recorded", "project_id": project_id})
            except (OSError, RigsmithError, ValueError) as exc:
                db.execute("ROLLBACK TO identity_backfill")
                db.execute("RELEASE identity_backfill")
                results.append({"project": scope, "status": "review", "reason": str(exc)})
        return results

    def backfill_project_identities(self) -> list[dict]:
        """Record evidence for intact registered projects; caller holds the operation lock."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self._backfill_identities(db)

    def auto_relocate_enabled(self) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT value FROM relocation_preferences WHERE name='auto_relocate'").fetchone()
        return bool(row and row[0] == "1")

    def set_auto_relocate(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise RigsmithError("Auto-relocation preference must be true or false")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            baseline = self._backfill_identities(db) if enabled else []
            db.execute("INSERT OR REPLACE INTO relocation_preferences VALUES ('auto_relocate', ?)",
                       ("1" if enabled else "0",))
        return {"enabled": enabled, "baseline": baseline}

    @staticmethod
    def _relocation_path(path: Path) -> Path:
        path = path.expanduser()
        if not path.is_absolute() or ".." in path.parts:
            raise RigsmithError(f"Relocation paths must be absolute without parent traversal: {path}")
        check_path(Path(path.anchor), path)
        return Path(os.path.normpath(str(path)))

    @staticmethod
    def _checked_project_path(path: Path) -> Path:
        path = path.expanduser()
        if not path.is_absolute():
            if path.drive:
                raise RigsmithError(f"Project path must not be drive-relative: {path}")
            path = Path.cwd() / path
        current = Path(path.anchor)
        for part in path.parts[1:]:
            if part == "..":
                current = current.parent
            else:
                current = current / part
                check_path(Path(current.anchor), current)
        return current.resolve()

    @staticmethod
    def _path_key(path: str | Path) -> str:
        return os.path.normcase(os.path.normpath(str(path)))

    @staticmethod
    def _relative_managed_path(value: str) -> Path:
        if not isinstance(value, str):
            raise RigsmithError("Managed path must be text")
        path = Path(value)
        if path.is_absolute() or not path.parts or path == Path(".") or ".." in path.parts or path.drive:
            raise RigsmithError(f"Invalid managed path: {value}")
        if os.name == "nt":
            is_reserved = getattr(os.path, "isreserved", None)
            if (any(":" in part or part.endswith((" ", ".")) for part in path.parts)
                    or (is_reserved(str(path)) if is_reserved else path.is_reserved())):
                raise RigsmithError(f"Invalid managed path: {value}")
        return path

    @staticmethod
    def _validate_receipt(name: str, expected: str, backup: str | None) -> None:
        if not isinstance(expected, str) or not HASH_PATTERN.fullmatch(expected):
            raise RigsmithError(f"Invalid receipt hash: {name}")
        if backup is not None and (not isinstance(backup, str) or not re.fullmatch(r"[0-9a-f]{32}", backup)):
            raise RigsmithError(f"Invalid receipt backup: {name}")

    def _check_receipt_alias(self, relative: Path, info, seen_paths: set, seen_files: set) -> None:
        key = self._path_key(relative)
        if key in seen_paths:
            raise RigsmithError(f"Duplicate managed receipt path: {relative}")
        seen_paths.add(key)
        if info is not None and info.st_dev and info.st_ino:
            identity = (info.st_dev, info.st_ino)
            if identity in seen_files:
                raise RigsmithError(f"Managed receipts reference the same file: {relative}")
            seen_files.add(identity)

    @staticmethod
    def _validate_journal(operation_id: str, action: str, before: str | None, after: str | None,
                          original: str | None) -> None:
        writes = {"CREATE", "UPDATE", "CONFLICT"}
        removals = {"REMOVE", "CONFLICT_REMOVE", "FORGET"}
        if action not in writes | removals:
            raise RigsmithError(f"Invalid action for interrupted operation {operation_id}")
        if any(value is not None and (not isinstance(value, str) or not HASH_PATTERN.fullmatch(value))
               for value in (before, after)):
            raise RigsmithError(f"Invalid hash for interrupted operation {operation_id}")
        if (action in writes and after is None) or (action in removals and after is not None):
            raise RigsmithError(f"Invalid expected result for interrupted operation {operation_id}")
        if original is not None and (not isinstance(original, str) or not re.fullmatch(r"[0-9a-f]{32}", original)):
            raise RigsmithError(f"Invalid backup for interrupted operation {operation_id}")

    def _old_path_state(self, old: Path, new: Path) -> str:
        # A missing parent may mean an offline mount or share, not a move.
        check_path(Path(old.anchor), old.parent)
        if not old.parent.is_dir():
            raise RigsmithError(f"Original project parent is unavailable: {old.parent}")
        with os.scandir(old.parent) as entries:
            next(entries, None)
        try:
            old.lstat()
        except FileNotFoundError:
            return "missing"
        if self._path_key(old) == self._path_key(new) and os.path.samefile(old, new) and str(old) != str(new):
            return "case-only"
        raise RigsmithError(f"Original project path still exists: {old}")

    def _backup_integrity_error(self, stored: str, checksum: str, origin: str) -> str | None:
        try:
            stored_path = Path(stored)
            check_path(self.root / "backups", stored_path)
            check_path(self.root / "backups", stored_path.parent / "backup.json")
            if not stat.S_ISREG(stored_path.lstat().st_mode) or digest(stored_path.read_bytes()) != checksum:
                raise RigsmithError("Stored backup is not a regular file or its hash does not match")
            metadata = read_json(stored_path.parent / "backup.json")
            if (not isinstance(metadata, dict) or metadata.get("hash") != checksum
                    or not isinstance(metadata.get("original"), str)
                    or self._path_key(metadata["original"]) != self._path_key(origin)):
                raise RigsmithError("Backup origin metadata does not match")
        except (OSError, RigsmithError, ValueError) as exc:
            return str(exc)
        return None

    def _plan_relocation(self, db, old_path: Path, new_path: Path) -> dict:
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before relocation")
        old_requested = self._relocation_path(old_path)
        new = self._relocation_path(new_path)
        if not new.is_dir():
            raise RigsmithError(f"Destination project directory is unavailable: {new}")
        # Resolve spelling only after rejecting links and junctions.
        new = new.resolve(strict=True)
        check_path(Path(new.anchor), new / ".rigsmith")
        projects = db.execute("SELECT path, profile, policy, release FROM projects ORDER BY path").fetchall()
        sources = [row for row in projects if self._path_key(row[0]) == self._path_key(old_requested)]
        if len(sources) != 1:
            raise RigsmithError("The original path does not uniquely identify a registered project")
        source = sources[0]
        old = self._relocation_path(Path(source[0]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_install_operations'").fetchone():
            if db.execute("SELECT 1 FROM fresh_install_operations WHERE project_key=? "
                          "AND state NOT IN ('completed', 'cancelled')", (self._path_key(old),)).fetchone():
                raise RigsmithError("A first-install operation needs recovery before project relocation")
        if str(old) == str(new):
            raise RigsmithError("Original and destination paths are identical")
        old_state = self._old_path_state(old, new)
        for row in projects:
            if row[0] != source[0] and self._path_key(row[0]) == self._path_key(new):
                raise RigsmithError(f"Destination is already registered: {new}")
        for table in ("receipts", "operations"):
            query = f"SELECT DISTINCT scope FROM {table}" + (" WHERE state='prepared'" if table == "operations" else "")
            for (scope,) in db.execute(query).fetchall():
                if scope != source[0] and self._path_key(scope) == self._path_key(new):
                    raise RigsmithError(f"Destination has existing {table} ownership: {new}")
        for (scope,) in db.execute("SELECT path FROM project_identities").fetchall():
            if scope != source[0] and self._path_key(scope) == self._path_key(new):
                raise RigsmithError(f"Destination already has an identity: {new}")

        evidence = self._directory_identity(new)
        identity = db.execute("SELECT id, root_dev, root_ino, config_dev, config_ino, valid FROM project_identities WHERE path=?",
                              (source[0],)).fetchone()
        identity_match = bool(identity and identity[-1] == 1 and "0" not in evidence and tuple(identity[1:5]) == evidence)
        choices = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_discovery_choices'").fetchone():
            row = db.execute("SELECT project_id, project_path, clients, agents_enabled, skills_enabled, router_only, "
                             "review_revision FROM project_discovery_choices WHERE project_path=? OR project_id=?",
                             (str(old), identity[0] if identity else "")).fetchall()
            if len(row) > 1:
                raise RigsmithError("Project discovery choices have conflicting identities")
            if row:
                try:
                    choice = row[0]
                    clients = json.loads(choice[2])
                    if (not identity_match or choice[0] != identity[0] or choice[1] != str(old)
                            or not isinstance(clients, list) or len(set(clients)) != len(clients)
                            or not all(isinstance(client, str) and client in ROUTERS for client in clients)
                            or choice[3] not in (0, 1) or choice[4] not in (0, 1) or choice[5] not in (0, 1)
                            or not isinstance(choice[6], str) or not HASH_PATTERN.fullmatch(choice[6])):
                        raise ValueError("invalid discovery choices")
                    choices = list(choice)
                except (TypeError, ValueError) as exc:
                    raise RigsmithError("Project discovery choices cannot be safely relocated") from exc
        duplicate = db.execute("SELECT COUNT(*) FROM project_identities WHERE valid=1 AND root_dev=? AND root_ino=? AND config_dev=? AND config_ino=?",
                               evidence).fetchone()[0] > 1
        receipts = db.execute("SELECT path, hash, backup FROM receipts WHERE scope=? ORDER BY path", (source[0],)).fetchall()
        if not {"project.json", "RIGSMITH.md"} <= {row[0] for row in receipts}:
            raise RigsmithError("Required project ownership receipts are missing")
        files = []
        seen_paths, seen_files = set(), set()
        for name, expected, backup in receipts:
            relative = self._relative_managed_path(name)
            self._validate_receipt(name, expected, backup)
            path = new / ".rigsmith" / relative
            check_path(Path(new.anchor), path)
            try:
                info = path.lstat()
            except FileNotFoundError:
                info = None
                actual = None
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise RigsmithError(f"Managed destination is not a regular file: {path}")
                actual = digest(path.read_bytes())
            self._check_receipt_alias(relative, info, seen_paths, seen_files)
            files.append({"path": name, "installed_hash": expected, "current_hash": actual, "backup": backup,
                          "status": "missing" if actual is None else "unchanged" if actual == expected else "modified"})
        settings_error = None
        try:
            settings = self.project_settings(new)
        except (RigsmithError, OSError, ValueError) as exc:
            settings = None
            settings_error = str(exc)
        if any(f["current_hash"] is None for f in files if f["path"] in {"project.json", "RIGSMITH.md"}):
            raise RigsmithError("Destination is missing the project settings or router")

        pending = []
        for op in db.execute("SELECT id, path, action, before_hash, after_hash, original_backup FROM operations WHERE scope=? AND state='prepared' ORDER BY id", (source[0],)).fetchall():
            op_id, name, action, before, after, original = op
            self._validate_journal(op_id, action, before, after, original)
            relative = self._relative_managed_path(name)
            path = new / ".rigsmith" / relative
            check_path(Path(new.anchor), path)
            try:
                info = path.lstat()
            except FileNotFoundError:
                current = None
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise RigsmithError(f"Interrupted operation targets a non-regular file: {path}")
                current = digest(path.read_bytes())
            effective_after = after
            if action in {"REMOVE", "CONFLICT_REMOVE", "FORGET"} and original:
                backup_row = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (original,)).fetchone()
                if not backup_row:
                    raise RigsmithError(f"Missing backup for interrupted operation {op_id}")
                link = db.execute("SELECT origin FROM project_backup_links WHERE backup_id=?", (original,)).fetchone()
                error = self._backup_integrity_error(backup_row[1], backup_row[2], link[0] if link else backup_row[0])
                if error:
                    raise RigsmithError(f"Backup for interrupted operation {op_id} is invalid: {error}")
                effective_after = backup_row[2]
            safe = current == before or current == effective_after
            pending.append({"id": op_id, "path": name, "action": action, "before": before, "after": after,
                            "effective_after": effective_after, "original_backup": original, "current": current, "safe": safe})

        required_backups = {}
        for name, _, backup_id in receipts:
            if backup_id:
                required_backups.setdefault(backup_id, set()).add(name)
        for operation in pending:
            if operation["original_backup"]:
                required_backups.setdefault(operation["original_backup"], set()).add(operation["path"])
        if identity:
            for backup_id, name in db.execute("SELECT backup_id, relative_path FROM project_backup_links WHERE project_id=?", (identity[0],)).fetchall():
                required_backups.setdefault(backup_id, set()).add(name)
        for names in required_backups.values():
            for name in names:
                self._relative_managed_path(name)
        backups = []
        old_root = old / ".rigsmith"
        found_backups = set()
        for backup_id, original, stored, checksum, created in db.execute("SELECT id, original, stored, hash, created FROM backups ORDER BY id").fetchall():
            original_path = Path(original)
            within_old_root = False
            try:
                within_old_root = self._path_key(os.path.commonpath((str(old_root), original))) == self._path_key(old_root)
            except ValueError:
                pass
            if not within_old_root and backup_id not in required_backups:
                continue
            if within_old_root:
                relative = self._relative_managed_path(os.path.relpath(original, str(old_root)))
            else:
                relative = self._relative_managed_path(sorted(required_backups[backup_id])[0])
            found_backups.add(backup_id)
            link = db.execute("SELECT project_id, relative_path, origin FROM project_backup_links WHERE backup_id=?", (backup_id,)).fetchone()
            references = db.execute("SELECT scope, path FROM receipts WHERE backup=?", (backup_id,)).fetchall()
            references += db.execute("SELECT scope, path FROM operations WHERE state='prepared' AND original_backup=?", (backup_id,)).fetchall()
            foreign_reference = (len({self._path_key(name) for name in required_backups.get(backup_id, ())}) > 1
                                 or any(scope != source[0] or self._path_key(name) != self._path_key(relative)
                                        for scope, name in references))
            linked_owner = None
            if link:
                linked_owner = db.execute("SELECT p.path FROM project_identities i JOIN projects p ON p.path=i.path "
                                          "WHERE i.id=?", (link[0],)).fetchone()
            conflicting_owner = bool(foreign_reference or (linked_owner and linked_owner[0] != source[0]))
            associated = bool(link and identity and identity[-1] == 1 and link[0] == identity[0]
                              and self._path_key(link[1]) == self._path_key(relative))
            associated = associated or any(scope == source[0] and self._path_key(name) == self._path_key(relative)
                                           for scope, name in references)
            retained = db.execute("SELECT 1 FROM relocation_retained_backups WHERE backup_id=?", (backup_id,)).fetchone()
            associated = associated and within_old_root and not conflicting_owner and not retained
            origin = link[2] if link else original
            integrity_error = self._backup_integrity_error(stored, checksum, origin)
            if integrity_error:
                associated = False
            unsafe_origin = not original_path.is_absolute() or ".." in original_path.parts
            if unsafe_origin:
                associated = False
            target = new / ".rigsmith" / relative
            check_path(Path(new.anchor), target)
            backups.append({"id": backup_id, "original": original, "target": str(target), "relative": str(relative),
                            "stored": stored, "hash": checksum, "created": created,
                            "origin": origin, "associated": associated, "integrity_error": integrity_error,
                            "conflicting_owner": conflicting_owner, "unsafe_origin": unsafe_origin})
        missing_backups = set(required_backups) - found_backups
        if missing_backups:
            raise RigsmithError("Referenced project backups are missing: " + ", ".join(sorted(missing_backups)))
        by_backup = {item["id"]: item for item in backups}
        for operation in pending:
            original = operation["original_backup"]
            if original and (by_backup[original]["conflicting_owner"] or by_backup[original]["integrity_error"]):
                operation["safe"] = False
            if sum(self._path_key(other["path"]) == self._path_key(operation["path"]) for other in pending) > 1:
                operation["safe"] = False

        reasons = []
        if not identity_match:
            reasons.append("Directory identity does not establish continuity")
        if duplicate:
            reasons.append("Directory identity is not unique")
        if not self._automatic_filesystem(new) or not self._automatic_filesystem(old.parent):
            reasons.append("Filesystem is not verified for automatic relocation")
        if str(old.parent.stat().st_dev) != evidence[0] or str(new.parent.stat().st_dev) != evidence[0]:
            reasons.append("Original and destination parent volumes do not establish continuity")
        if settings_error:
            reasons.append("Project settings need review")
        if next(f for f in files if f["path"] == "RIGSMITH.md")["status"] != "unchanged":
            reasons.append("Managed router is not intact")
        if any(f["status"] == "missing" for f in files):
            reasons.append("Managed files are missing")
        if pending:
            reasons.append("Interrupted operations require review")
        if any(not b["associated"] for b in backups):
            reasons.append("Historical backup destinations require review")
        plan = {"old": str(old), "new": str(new), "old_state": old_state,
                "registration": {"profile": source[1], "policy": source[2], "release": source[3]},
                "project_id": identity[0] if identity else None, "identity": list(identity[1:]) if identity else None,
                "directory_identity": list(evidence), "identity_match": identity_match,
                "settings": settings, "settings_error": settings_error, "files": files,
                "backups": backups, "pending": pending, "confidence": "verified" if not reasons else "review",
                "reasons": reasons}
        if choices is not None:
            plan["discovery_choices"] = choices
        from .native_lifecycle import plan_project_native_relocation, plan_project_role_relocation

        native = plan_project_native_relocation(self, db, old, new, plan["project_id"], identity_match and not duplicate)
        if native is not None:
            plan["native"] = native
        native_roles = plan_project_role_relocation(self, db, old, new, plan["project_id"],
                                                    identity_match and not duplicate,
                                                    bool(choices and choices[3] == 1))
        if native_roles is not None:
            plan["native_roles"] = native_roles
        plan["revision"] = digest(json_bytes(plan))
        return plan

    def plan_relocation(self, old_path: Path, new_path: Path) -> dict:
        with self.connect() as db:
            return self._plan_relocation(db, old_path, new_path)

    def apply_relocation(self, preview: dict, *, confirmed: bool = False, automatic: bool = False,
                         require_enabled: bool = False, backup_decisions: dict | None = None,
                         review_pending: bool = False) -> dict:
        """Revalidate and atomically rekey registry state; caller holds the operation lock."""
        if not isinstance(preview, dict) or not isinstance(preview.get("old"), str) or not isinstance(preview.get("new"), str):
            raise RigsmithError("Invalid relocation preview")
        if any(not isinstance(value, bool) for value in (confirmed, automatic, require_enabled, review_pending)):
            raise RigsmithError("Relocation confirmation options must be true or false")
        old, new = Path(preview["old"]), Path(preview["new"])
        if not confirmed and not automatic:
            raise RigsmithError("Confirm the reviewed project mapping before applying it")
        decisions = backup_decisions if backup_decisions is not None else {}
        if not isinstance(decisions, dict):
            raise RigsmithError("Invalid backup decisions")
        with ExitStack() as native_guards, self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if require_enabled:
                pref = db.execute("SELECT value FROM relocation_preferences WHERE name='auto_relocate'").fetchone()
                if not pref or pref[0] != "1":
                    raise RigsmithError("Automatic relocation is disabled")
            source = db.execute("SELECT 1 FROM projects WHERE path=?", (str(old),)).fetchone()
            if not source:
                aliases = [row[0] for row in db.execute("SELECT path FROM projects")
                           if self._path_key(row[0]) == self._path_key(old) and row[0] != str(new)]
                if aliases:
                    raise RigsmithError("The original path is registered under another spelling; review the conflict")
                history = db.execute("SELECT project_id, details FROM relocation_history WHERE old_path=? AND new_path=? ORDER BY created DESC LIMIT 1",
                                     (str(old), str(new))).fetchone()
                if history and preview.get("revision"):
                    try:
                        recorded_revision = json.loads(history[1]).get("revision")
                    except (ValueError, TypeError, AttributeError) as exc:
                        raise RigsmithError("Relocation audit is invalid; review the current registration") from exc
                    if recorded_revision != preview["revision"]:
                        raise RigsmithError("Relocation revision does not match the committed audit")
                current = db.execute("SELECT id, root_dev, root_ino, config_dev, config_ino, valid FROM project_identities WHERE path=?", (str(new),)).fetchone()
                if (history and current and current[0] == history[0] and current[-1] == 1
                        and db.execute("SELECT 1 FROM projects WHERE path=?", (str(new),)).fetchone()
                        and tuple(current[1:5]) == self._directory_identity(new)):
                    return {"old": str(old), "new": str(new), "project_id": current[0], "already_relocated": True}
                raise RigsmithError("Original registration is no longer available; generate a new preview")
            fresh = self._plan_relocation(db, old, new)
            if fresh != preview:
                raise RigsmithError("Relocation state changed since the preview. Generate a new preview.")
            if automatic and fresh["confidence"] != "verified":
                raise RigsmithError("Automatic relocation requires a unique verified match")
            ambiguous = {item["id"] for item in fresh["backups"] if not item["associated"]}
            if set(decisions) != ambiguous or any(value not in {"retarget", "retain"} for value in decisions.values()):
                raise RigsmithError("Choose retarget or retain for every ambiguous backup")
            if any(item["integrity_error"] and decisions.get(item["id"]) == "retarget" for item in fresh["backups"]):
                raise RigsmithError("A damaged or unverifiable backup cannot be retargeted; repair it or retain its historical destination")
            if any(item["conflicting_owner"] and decisions.get(item["id"]) == "retarget" for item in fresh["backups"]):
                raise RigsmithError("A backup referenced by another owner cannot be retargeted")
            if any(item["unsafe_origin"] and decisions.get(item["id"]) == "retarget" for item in fresh["backups"]):
                raise RigsmithError("A backup with an unsafe historical origin cannot be retargeted")
            if any(not item["safe"] for item in fresh["pending"]):
                raise RigsmithError("An interrupted operation cannot be safely relocated; inspect and recover it first")
            if fresh["pending"] and not review_pending:
                raise RigsmithError("Review and explicitly confirm interrupted operations before relocation")
            old_id = fresh["project_id"] if fresh["identity"] and fresh["identity"][-1] == 1 else None
            project_id = old_id or uuid.uuid4().hex
            if db.execute("UPDATE projects SET path=? WHERE path=?", (str(new), str(old))).rowcount != 1:
                raise RigsmithError("Relocation registration changed during apply")
            if db.execute("UPDATE receipts SET scope=? WHERE scope=?", (str(new), str(old))).rowcount != len(fresh["files"]):
                raise RigsmithError("Relocation ownership changed during apply")
            if fresh["pending"]:
                count = db.execute("UPDATE operations SET scope=? WHERE scope=? AND state='prepared'", (str(new), str(old))).rowcount
                if count != len(fresh["pending"]):
                    raise RigsmithError("Interrupted operations changed during relocation")
            if old_id:
                count = db.execute("UPDATE project_identities SET path=?, root_dev=?, root_ino=?, config_dev=?, config_ino=?, valid=? WHERE id=?",
                                   (str(new), *fresh["directory_identity"], int("0" not in fresh["directory_identity"]), project_id)).rowcount
                if count != 1:
                    raise RigsmithError("Project identity changed during relocation")
            else:
                db.execute("DELETE FROM project_identities WHERE path=?", (str(old),))
                db.execute("INSERT INTO project_identities VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (project_id, str(new), *fresh["directory_identity"], int("0" not in fresh["directory_identity"])))
            if fresh.get("native") is not None:
                from .native_lifecycle import apply_project_native_relocation

                apply_project_native_relocation(self, db, fresh["native"], new, native_guards)
            if fresh.get("native_roles") is not None:
                from .native_lifecycle import apply_project_role_relocation

                apply_project_role_relocation(self, db, fresh["native_roles"], native_guards)
            if fresh.get("discovery_choices") is not None:
                choice = fresh["discovery_choices"]
                if not old_id or choice[0] != old_id or db.execute(
                        "UPDATE project_discovery_choices SET project_path=? WHERE project_id=? AND project_path=?",
                        (str(new), old_id, str(old))).rowcount != 1:
                    raise RigsmithError("Project discovery choices changed during relocation")
            for item in fresh["backups"]:
                action = "retarget" if item["associated"] else decisions[item["id"]]
                if action == "retarget":
                    if db.execute("UPDATE backups SET original=? WHERE id=?", (item["target"], item["id"])).rowcount != 1:
                        raise RigsmithError("Backup changed during relocation")
                    db.execute("INSERT OR REPLACE INTO project_backup_links VALUES (?, ?, ?, ?)",
                               (item["id"], project_id, item["relative"], item["origin"]))
                    db.execute("DELETE FROM relocation_retained_backups WHERE backup_id=?", (item["id"],))
                else:
                    db.execute("INSERT OR REPLACE INTO relocation_retained_backups VALUES (?, ?)",
                               (item["id"], item["original"]))
            # External filesystem moves are not covered by the SQLite lock. Check
            # the directory IDs and each reviewed file again immediately before commit.
            if list(self._directory_identity(new)) != fresh["directory_identity"]:
                raise RigsmithError("Destination changed while applying relocation")
            self._old_path_state(old, new)
            if automatic and (not self._automatic_filesystem(new) or not self._automatic_filesystem(old.parent)
                              or str(old.parent.stat().st_dev) != fresh["directory_identity"][0]
                              or str(new.parent.stat().st_dev) != fresh["directory_identity"][0]):
                raise RigsmithError("Filesystem continuity changed while applying relocation")
            for item in fresh["backups"]:
                if item["associated"] or decisions.get(item["id"]) == "retarget":
                    if self._backup_integrity_error(item["stored"], item["hash"], item["origin"]):
                        raise RigsmithError(f"Backup changed while applying relocation: {item['id']}")
            for item in fresh["files"] + fresh["pending"]:
                path = new / ".rigsmith" / self._relative_managed_path(item["path"])
                check_path(Path(new.anchor), path)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    current_hash = None
                else:
                    if not stat.S_ISREG(info.st_mode):
                        raise RigsmithError(f"Managed destination changed type: {path}")
                    current_hash = digest(path.read_bytes())
                expected_hash = item.get("current_hash", item.get("current"))
                if current_hash != expected_hash:
                    raise RigsmithError("Project files changed while applying relocation")
            if db.execute("SELECT COUNT(*) FROM projects WHERE path=?", (str(new),)).fetchone()[0] != 1:
                raise RigsmithError("Relocation registration integrity check failed")
            if db.execute("SELECT 1 FROM receipts WHERE scope=?", (str(old),)).fetchone():
                raise RigsmithError("Relocation left ownership at the original path")
            if db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (str(old),)).fetchone():
                raise RigsmithError("Relocation left an interrupted operation at the original path")
            details = {"receipts": len(fresh["files"]), "pending": len(fresh["pending"]),
                       "backups": [{"id": item["id"], "origin": item["origin"], "from": item["original"],
                                    "to": item["target"] if item["associated"] or decisions.get(item["id"]) == "retarget" else item["original"]}
                                   for item in fresh["backups"]], "automatic": automatic, "revision": fresh["revision"],
                       "reason": "verified identity" if automatic else "reviewed mapping"}
            if fresh.get("native") is not None:
                details["native"] = {"destinations": len(fresh["native"]["destinations"]),
                                     "backups": fresh["native"]["backups"]}
            if fresh.get("native_roles") is not None:
                details["native_roles"] = {"destinations": len(fresh["native_roles"]["roles"])}
            db.execute("INSERT INTO relocation_history VALUES (?, ?, ?, ?, ?, ?)",
                       (uuid.uuid4().hex, project_id, str(old), str(new), datetime.now(timezone.utc).isoformat(),
                        json.dumps(details, sort_keys=True)))
        return {"old": str(old), "new": str(new), "project_id": project_id,
                "receipts": details["receipts"], "backups": len(details["backups"]),
                "pending": details["pending"], "already_relocated": False}

    def discover_relocations(self, candidate: Path | None = None, search_roots=(), old_path: Path | None = None) -> dict:
        """Inspect exact candidates and one level of selected roots, with bounded enumeration."""
        if not isinstance(search_roots, (list, tuple)) or len(search_roots) > 32:
            raise RigsmithError("Provide at most 32 search directories")
        warnings = []
        incomplete = False
        deadline = time.monotonic() + 2.0
        limit = 1000
        paths = {}
        roots = {}
        if candidate is not None:
            try:
                path = self._relocation_path(candidate)
                paths[self._path_key(path)] = path
            except (RigsmithError, OSError) as exc:
                warnings.append(str(exc))
                incomplete = True
        with self.connect() as db:
            rows = db.execute("SELECT p.path, i.root_dev, i.root_ino, i.config_dev, i.config_ino, i.valid "
                              "FROM projects p LEFT JOIN project_identities i ON p.path=i.path ORDER BY p.path").fetchall()
            if old_path is not None:
                key = self._path_key(self._relocation_path(old_path))
                rows = [row for row in rows if self._path_key(row[0]) == key]
                if len(rows) != 1:
                    raise RigsmithError("The original path does not uniquely identify a registered project")
            missing = []
            for row in rows:
                old = Path(row[0])
                # Include case-only renames supplied explicitly as candidates.
                if not old.is_dir() or (candidate is not None and self._path_key(old) == self._path_key(candidate)
                                        and str(old) != str(candidate)):
                    missing.append(row)
                    roots[self._path_key(old.parent)] = old.parent
            for root in search_roots:
                selected = self._relocation_path(Path(root))
                roots[self._path_key(selected)] = selected
            scanned = 0
            for root in roots.values():
                if scanned >= limit or time.monotonic() >= deadline:
                    incomplete = True
                    break
                try:
                    check_path(Path(root.anchor), root)
                    with os.scandir(root) as entries:
                        for entry in entries:
                            scanned += 1
                            if scanned > limit or time.monotonic() >= deadline:
                                incomplete = True
                                break
                            try:
                                info = entry.stat(follow_symlinks=False)
                                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                                    warnings.append(f"Skipped link or reparse point: {entry.path}")
                                elif stat.S_ISDIR(info.st_mode):
                                    path = Path(entry.path)
                                    paths.setdefault(self._path_key(path), path)
                            except OSError as exc:
                                warnings.append(f"Cannot inspect {entry.path}: {exc}")
                                incomplete = True
                except (OSError, RigsmithError) as exc:
                    warnings.append(f"Cannot scan {root}: {exc}")
                    incomplete = True
            candidates = []
            for path in paths.values():
                if time.monotonic() >= deadline:
                    incomplete = True
                    break
                try:
                    evidence = self._directory_identity(path)
                except FileNotFoundError:
                    continue
                except (OSError, RigsmithError) as exc:
                    warnings.append(f"Cannot inspect {path}: {exc}")
                    incomplete = True
                    continue
                for row in missing:
                    exact_review = old_path is not None and candidate is not None and self._path_key(path) == self._path_key(candidate)
                    match = bool(row[1] is not None and tuple(row[1:5]) == evidence and "0" not in evidence)
                    if not match and not exact_review:
                        continue
                    try:
                        candidates.append(self._plan_relocation(db, Path(row[0]), path))
                    except (OSError, RigsmithError, ValueError) as exc:
                        warnings.append(f"Cannot relocate {row[0]} to {path}: {exc}")
            matched = {item["old"] for item in candidates}
            unmatched = [{"old": row[0], "reason": ("No recorded identity; review an explicit mapping" if row[1] is None
                                                     else "Identity is unverified; review an explicit mapping" if row[-1] != 1
                                                     else "No matching candidate found")}
                         for row in missing if row[0] not in matched]
            return {"candidates": candidates, "unmatched": unmatched, "warnings": warnings, "incomplete": incomplete,
                    "scanned_entries": min(scanned, limit)}

    def reconcile_relocations(self, candidate: Path | None = None, search_roots=(), *, apply: bool = False,
                              require_enabled: bool = False, backfill: bool = True, candidate_only: bool = False) -> dict:
        """Discover or apply unique verified moves; caller locks when applying."""
        if any(not isinstance(value, bool) for value in (apply, require_enabled, backfill, candidate_only)):
            raise RigsmithError("Reconciliation options must be true or false")
        if candidate_only and candidate is None:
            raise RigsmithError("A candidate is required for candidate-only reconciliation")
        if require_enabled and not self.auto_relocate_enabled():
            raise RigsmithError("Automatic relocation is disabled")
        baseline = self.backfill_project_identities() if apply and backfill else []
        discovery = self.discover_relocations(candidate, search_roots)
        candidates = discovery["candidates"]
        results = []
        for preview in candidates:
            if candidate_only and candidate is not None and self._path_key(preview["new"]) != self._path_key(candidate):
                continue
            old_count = sum(item["old"] == preview["old"] for item in candidates)
            new_count = sum(self._path_key(item["new"]) == self._path_key(preview["new"]) for item in candidates)
            if preview["confidence"] != "verified" or old_count != 1 or new_count != 1 or discovery["incomplete"]:
                results.append({"old": preview["old"], "new": preview["new"], "status": "review",
                                "reasons": preview["reasons"] or ["Discovery was incomplete or the match was not unique"]})
            elif apply:
                try:
                    result = self.apply_relocation(preview, automatic=True, require_enabled=require_enabled)
                    results.append({**result, "status": "relocated"})
                except (RigsmithError, OSError, ValueError, sqlite3.Error) as exc:
                    results.append({"old": preview["old"], "new": preview["new"], "status": "error", "reason": str(exc)})
            else:
                results.append({"old": preview["old"], "new": preview["new"], "status": "verified"})
        return {**discovery, "baseline": baseline, "results": results}

    def relocation_hints(self, project: Path) -> list[str]:
        """Find registered identities matching an exact candidate without scanning."""
        project = self._relocation_path(project)
        try:
            project = project.resolve(strict=True)
            evidence = self._directory_identity(project)
        except (OSError, RigsmithError):
            return []
        if "0" in evidence:
            return []
        with self.connect() as db:
            rows = db.execute("SELECT p.path FROM projects p JOIN project_identities i ON i.path=p.path "
                              "WHERE i.root_dev=? AND i.root_ino=? AND i.config_dev=? AND i.config_ino=?",
                              evidence).fetchall()
        return [row[0] for row in rows if row[0] != str(project)]

    def stage_release(self, source: Path, commit: str | None = None) -> dict:
        files = distribution_files(source)
        validate_distribution(files)
        manifest = release_manifest(files, commit)
        destination = release_path(self.root / "releases" / manifest["version_hash"])
        if destination.exists():
            return self.verify_release(manifest["version_hash"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Windows preserves the staging ACL on rename. mkdtemp's private
        # 0o700 ACL would exclude readers authorized by the releases folder.
        staging = destination.parent / f".staging-{uuid.uuid4().hex}"
        staging.mkdir(mode=0o777 if os.name == "nt" else 0o700)
        try:
            for name, data in files.items():
                atomic_write(staging / name, data)
            atomic_write(staging / "release.json", json_bytes(manifest))
            publish_release_staging(staging, destination)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return manifest

    def verify_release(self, release_id: str) -> dict:
        path = self.release(release_id)
        manifest = read_json(path / "release.json")
        if not isinstance(manifest, dict):
            raise RigsmithError(f"Release manifest is missing or invalid: {release_id}")
        files = distribution_files(path)
        for entry in path.rglob("*"):
            relative = entry.relative_to(path)
            if "__pycache__" in relative.parts or entry.suffix in {".pyc", ".pyo"}:
                continue
            if entry.is_symlink():
                raise RigsmithError(f"Unexpected symbolic link in release: {entry}")
            if entry.is_file() and relative.as_posix() != "release.json" and relative.as_posix() not in files:
                raise RigsmithError(f"Unexpected file in release: {entry}")
        validate_distribution(files, check_components=False)
        actual = release_manifest(files, manifest.get("commit"))
        if actual != manifest or actual["version_hash"] != release_id:
            raise RigsmithError(f"Release integrity check failed: {release_id}")
        return manifest

    def validate_release(self, release_id: str) -> dict:
        """Check integrity and the current rules without changing archive compatibility."""
        manifest = self.verify_release(release_id)
        files = distribution_files(self.release(release_id))
        validate_distribution(files)
        if release_manifest(files, manifest.get("commit")) != manifest:
            raise RigsmithError(f"Release integrity check failed: {release_id}")
        return manifest

    def releases(self) -> list[dict]:
        folder = release_path(self.root / "releases")
        if not folder.exists():
            return []
        releases = []
        for path in sorted(folder.iterdir()):
            if not path.is_dir() or path.name.startswith("."):
                continue
            try:
                releases.append({**self.verify_release(path.name), "valid": True})
            except (RigsmithError, OSError, ValueError, TypeError, KeyError) as exc:
                releases.append({"version_hash": path.name, "valid": False, "error": str(exc)})
        return releases

    def activate_release(self, release_id: str, upstream: str | None = None, source_commit: str | None = None,
                         branch: str | None = None, *, check_following_components: bool | None = None,
                         native_preview: dict | None = None, accept_incomplete: bool = False) -> dict:
        with self.lock():
            return self._activate_release(release_id, upstream, source_commit, branch,
                                          check_following_components=check_following_components,
                                          native_preview=native_preview, accept_incomplete=accept_incomplete)

    def _activate_release(self, release_id: str, upstream: str | None = None, source_commit: str | None = None,
                          branch: str | None = None, *, check_following_components: bool | None = None,
                          native_preview: dict | None = None, accept_incomplete: bool = False) -> dict:
        from .project_discovery import inspect_fresh_installs
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before changing the active release")
        if inspect_fresh_installs(self):
            raise RigsmithError("A first-install operation needs recovery before changing the active release")
        manifest, pointer = self._activation_inputs(release_id, upstream, source_commit, branch,
                                                    check_following_components=check_following_components)
        data = json_bytes(pointer)
        from .native_lifecycle import (apply_release_transition, has_native_registrations,
                                       pending_transition, plan_release_transition, recover_release_transition)
        native_needed = native_preview is not None or has_native_registrations(self)
        pending = pending_transition(self)
        if pending:
            if (native_preview is not None or pending["preview"]["pointer"] != pointer
                    or pending["preview"]["deactivate"]):
                raise RigsmithError("Recover the pending native release transition before activation")
            recovery = recover_release_transition(self)
            if pending_transition(self):
                raise RigsmithError("Native release reconciliation still requires recovery review")
            return {**manifest, "native_sync": recovery[-1]}
        if accept_incomplete and native_preview is None and native_needed:
            raise RigsmithError("Review the native release preview before accepting incomplete synchronization")
        preview = native_preview or plan_release_transition(self, release_id, pointer=pointer)
        native_needed = native_needed or bool(preview["entries"] or preview.get("role_entries"))
        if native_preview is None and preview.get("role_entries"):
            raise RigsmithError("Review the native role release preview before activating the release")
        if accept_incomplete and native_preview is None and native_needed:
            raise RigsmithError("Review the native release preview before accepting incomplete synchronization")
        if (preview.get("pointer") != pointer or preview.get("pointer_text") != data.decode("utf-8")
                or preview.get("deactivate") or preview.get("intent_ids") is not None):
            raise RigsmithError("Native release preview does not match the activation request")
        native_sync = apply_release_transition(self, preview, accept_incomplete=accept_incomplete)
        return {**manifest, "native_sync": native_sync} if native_needed else manifest

    def plan_release_activation(self, release_id: str, upstream: str | None = None,
                                source_commit: str | None = None, branch: str | None = None,
                                *, check_following_components: bool | None = None) -> dict:
        from .native_lifecycle import plan_release_transition

        _, pointer = self._activation_inputs(release_id, upstream, source_commit, branch,
                                             check_following_components=check_following_components, read_only=True)
        return plan_release_transition(self, release_id, pointer=pointer)

    def _activation_inputs(self, release_id: str, upstream: str | None, source_commit: str | None,
                           branch: str | None, *, check_following_components: bool | None,
                           read_only: bool = False) -> tuple[dict, dict]:
        manifest = self.verify_release(release_id)
        available = self.profiles(release_id)
        following = ([project for project in self._configured_projects(read_only=read_only) if project["policy"] == "follow"]
                     if (self.root / "state.db").is_file() else [])
        missing = sorted({project["profile"] for project in following
                          if not project.get("profile_snapshot") and project["profile"] not in available})
        if missing:
            raise RigsmithError("Release does not contain profiles used by projects: " + ", ".join(missing))
        release = self.release(release_id)
        if check_following_components is None and following:
            try:
                validate_distribution(distribution_files(release))
            except RigsmithError:
                check_following_components = False
            else:
                check_following_components = True
        for project in following:
            profile = project.get("profile_snapshot") or available[project["profile"]]
            try:
                validate_profile_files(profile, release, check_agent_instructions=bool(check_following_components))
                if check_following_components:
                    validate_profile_components(profile, lambda relative: (release / relative).read_bytes())
            except RigsmithError as exc:
                raise RigsmithError(f"Profile {project['profile']} used by {project['path']} is incompatible: {exc}") from exc
        old = read_json(self.root / "active.json", {})
        if not isinstance(old, dict):
            raise RigsmithError("Active release configuration is invalid")
        upstream_changed = upstream is not None and upstream != old.get("upstream")
        selected_branch = branch
        if selected_branch is None and not upstream_changed:
            selected_branch = old.get("branch")
        old.update({"release": release_id, "upstream": upstream if upstream is not None else old.get("upstream"),
                    "upstream_commit": source_commit or manifest.get("commit"),
                    "branch": selected_branch})
        return manifest, old

    def update(self, upstream: str | None = None, branch: str | None = None, *,
               native_preview: dict | None = None, accept_incomplete: bool = False) -> dict:
        with self.lock():
            manifest, remote, commit, selected_branch = self._stage_update(upstream, branch)
            return self.activate_release(manifest["version_hash"], remote, commit, selected_branch,
                                         check_following_components=True, native_preview=native_preview,
                                         accept_incomplete=accept_incomplete)

    def plan_update(self, upstream: str | None = None, branch: str | None = None) -> dict:
        """Stage a verified upstream candidate and preview its release transition."""
        with self.lock():
            manifest, remote, commit, selected_branch = self._stage_update(upstream, branch)
            return self.plan_release_activation(manifest["version_hash"], remote, commit, selected_branch,
                                                check_following_components=True)

    def _stage_update(self, upstream: str | None, branch: str | None) -> tuple[dict, str, str, str | None]:
        from .native_lifecycle import pending_transition
        from .project_discovery import inspect_fresh_installs
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before staging an update")
        if inspect_fresh_installs(self):
            raise RigsmithError("A first-install operation needs recovery before staging an update")
        if pending_transition(self):
            raise RigsmithError("Recover the pending native release transition before updating")
        active = self.active()
        remote = upstream or active.get("upstream")
        if not branch and remote == active.get("upstream"):
            branch = active.get("branch")
        if not remote:
            raise RigsmithError("Set an upstream URL with --upstream")
        temporary_parent = Path(tempfile.gettempdir()).resolve()
        temporary = Path(tempfile.mkdtemp(prefix="rigsmith-update-", dir=temporary_parent))
        try:
            checkout = temporary / "source"
            command = ["git"]
            if os.name == "nt":
                command.extend(["-c", "core.longpaths=true"])
            command.extend(["clone", "--no-local", "--depth", "1"])
            if branch:
                command.extend(["--branch", branch])
            command.extend(["--", remote, str(checkout)])
            subprocess.run(command, check=True, capture_output=True, text=True)
            commit = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                    check=True, capture_output=True, text=True).stdout.strip()
            manifest = self.stage_release(release_path(checkout), commit)
        finally:
            if os.path.lexists(temporary):
                info = temporary.lstat()
                resolved = temporary.resolve()
                if (temporary.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400
                        or resolved.parent != temporary_parent or not resolved.name.startswith("rigsmith-update-")):
                    raise RigsmithError(f"Unexpected update temporary directory: {temporary}")
                def remove_read_only(function, path, error):
                    if os.name != "nt" or not isinstance(error[1], PermissionError):
                        raise error[1].with_traceback(error[2])
                    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
                    function(path)

                shutil.rmtree(release_path(resolved), onerror=remove_read_only)
        return manifest, remote, commit, branch

    def check_update(self, upstream: str | None = None, branch: str | None = None) -> dict:
        active = self.active()
        remote = upstream or active.get("upstream")
        if not remote:
            raise RigsmithError("Set an upstream URL with --upstream")
        if not branch and remote == active.get("upstream"):
            branch = active.get("branch")
        reference = f"refs/heads/{branch}" if branch else "HEAD"
        output = subprocess.run(["git", "ls-remote", "--", remote, reference], check=True,
                                capture_output=True, text=True).stdout.strip()
        if not output:
            raise RigsmithError(f"Upstream reference was not found: {reference}")
        latest = output.split()[0]
        current = active.get("upstream_commit") or self.verify_release(active["release"]).get("commit")
        return {"upstream": remote, "reference": reference, "current_commit": current,
                "latest_commit": latest, "update_available": latest != current if current else None}

    def profiles(self, release_id: str | None = None) -> dict:
        release_id = release_id or self.active()["release"]
        result = {}
        for folder in (self.release(release_id) / "profiles", self.root / "profiles"):
            if folder.exists():
                for path in sorted(folder.glob("*.json")):
                    profile = read_json(path)
                    if isinstance(profile, dict) and profile.get("id") == path.stem:
                        result[path.stem] = profile
        return result

    def save_profile(self, profile: dict, *, native_revision: str | None = None) -> None:
        with self.lock():
            self._save_profile(profile, native_revision=native_revision)

    def _save_profile(self, profile: dict, *, native_revision: str | None = None) -> None:
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before changing profiles")
        profile_id = profile.get("id", "")
        if not isinstance(profile_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", profile_id):
            raise RigsmithError("Profile ID must contain lowercase letters, numbers, and hyphens")
        if not isinstance(profile.get("description"), str) or not profile["description"].strip():
            raise RigsmithError("Profile requires a description")
        release = self.release(self.active()["release"])
        validate_profile_files(profile, release, check_agent_instructions=True)
        for field in ("agents", "skills", "standards", "workflows"):
            if len(set(profile[field])) != len(profile[field]):
                raise RigsmithError(f"Duplicate entries in {field}")
        validate_profile_components(profile, lambda relative: (release / relative).read_bytes())
        from .native_lifecycle import pending_transition, plan_profile_refresh, refresh_registrations

        native_preview = plan_profile_refresh(self, profile=profile)
        self._require_role_review(native_preview, native_revision)
        path = self.root / "profiles" / f"{profile_id}.json"
        before = path.read_bytes() if path.exists() else None
        data = json_bytes(profile)
        if path.exists():
            self.backup(path)
        atomic_write(path, data)
        if native_preview:
            try:
                refresh_registrations(self, native_preview)
            except (RigsmithError, OSError, sqlite3.Error):
                # If no native mutation was prepared, the profile can safely
                # return to its previous version. Otherwise recovery needs the
                # newly selected profile and its durable transition journal.
                if not pending_transition(self) and path.read_bytes() == data:
                    if before is None:
                        path.unlink()
                    else:
                        atomic_write(path, before)
                raise

    def delete_profile(self, name: str) -> None:
        with self.lock():
            self._delete_profile(name)

    def _delete_profile(self, name: str) -> None:
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before changing profiles")
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise RigsmithError("Invalid profile ID")
        for project in self._configured_projects():
            depends_on_profile = (project["policy"] == "follow" or
                                  ("profile_snapshot" in project and not project["profile_snapshot"]))
            if project["profile"] == name and depends_on_profile:
                raise RigsmithError(f"Profile is used by project {project['path']}")
        path = self.root / "profiles" / f"{name}.json"
        if not path.is_file():
            raise RigsmithError("Custom profile not found")
        self.backup(path)
        path.unlink()

    def project_files(self, project: Path, profile: str, policy: str = "follow", release_id: str | None = None) -> dict[str, bytes]:
        active = self.active()["release"]
        selected = release_id if policy == "pinned" else active
        if policy not in {"follow", "pinned"} or not selected:
            raise RigsmithError("Invalid project release policy")
        profiles = self.profiles(selected)
        selected_profile = profiles.get(profile)
        project = project.expanduser().resolve()
        settings_path = project / ".rigsmith" / "project.json"
        if policy == "pinned" and settings_path.is_file():
            check_path(project, settings_path)
            with self.connect() as db:
                receipt = db.execute("SELECT hash FROM receipts WHERE scope=? AND path='project.json'", (str(project),)).fetchone()
            contents = settings_path.read_bytes()
            if receipt:
                try:
                    previous = json.loads(contents)
                except (ValueError, UnicodeError):
                    previous = None
                if (isinstance(previous, dict) and previous.get("policy") == "pinned" and previous.get("profile") == profile
                        and previous.get("release") == selected
                        and isinstance(previous.get("profile_snapshot"), dict)
                        and previous["profile_snapshot"].get("id") == profile):
                    selected_profile = previous["profile_snapshot"]
        if selected_profile is None:
            raise RigsmithError(f"Unknown profile: {profile}")
        validate_profile_files(selected_profile, self.release(selected))
        settings = {"schema_version": 1, "profile": profile, "policy": policy,
                    "release": selected if policy == "pinned" else None,
                    "profile_snapshot": selected_profile if policy == "pinned" else None}
        router = ("# Rigsmith project router\n\n"
                  "Run `rigsmith context` from this project and read its output before applying Rigsmith guidance "
                  "or answering questions about the project's available AI skills. "
                  "If the command is unavailable on PATH, invoke the installed launcher directly from the "
                  "Rigsmith home identified by the global client router (normally `~/.rigsmith/bin/rigsmith.cmd` "
                  "on Windows or `~/.rigsmith/bin/rigsmith` on Unix-like systems). "
                  "In PowerShell, run `& \"$HOME/.rigsmith/bin/rigsmith.cmd\" context` for the default home. "
                  "Use the returned project policy, profile, release ID and release directory to resolve selected "
                  "Rigsmith components and their scripts, references, templates and dependencies from that release. "
                  "Context maps selected role slugs to canonical IDs and identifies guidance sources. "
                  "For selected workflow stages, use `rigsmith context --workflow <name>` when supported, "
                  "or read its workflow JSON from the verified release; observe human approval stops. "
                  "Inventory alone does not select a component. If configured context fails, report the specific error, "
                  "preserve project restrictions and continue safe independent work; resolve the missing authority "
                  "before dependent work. Do not silently substitute the active release or a checkout. "
                  "An explicit checkout invocation or authorized development test may use its own resources within "
                  "the identified task boundary; return to project resolution afterward. "
                  "Project instructions and the user's explicit requests take precedence.\n")
        return {"RIGSMITH.md": router.encode(), "project.json": json_bytes(settings)}

    def installation_inputs(self, project: Path, profile: str, policy: str = "follow", release_id: str | None = None) -> tuple[dict[str, bytes], dict]:
        wanted = self.project_files(project, profile, policy, release_id)
        selected = release_id if policy == "pinned" else self.active()["release"]
        manifest = self.verify_release(selected)
        settings = json.loads(wanted["project.json"])
        selected_profile = settings["profile_snapshot"] if policy == "pinned" else self.profiles(selected)[profile]
        return wanted, {"release": selected, "version": manifest["version"],
                        "profile": profile, "profile_hash": digest(json_bytes(selected_profile))}

    def plan_project(self, project: Path, wanted: dict[str, bytes] | None) -> list[dict]:
        project = self._checked_project_path(project)
        if not project.is_dir():
            raise RigsmithError(f"Project directory does not exist: {project}")
        root = project / ".rigsmith"
        check_path(project, root)
        if root.is_dir():
            identity_error = self._registered_identity_error(project)
            if identity_error:
                raise RigsmithError(identity_error)
        hints = self.relocation_hints(project) if root.is_dir() else []
        if hints:
            raise RigsmithError(f"This directory matches a registered project at {hints[0]}. "
                                "Review and apply project relocation before changing its files.")
        scope = str(project)
        with self.connect() as db:
            pending = db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (scope,)).fetchone()
            if pending:
                raise RigsmithError("An interrupted project operation needs recovery. Run rigsmith recover.")
            owned = {row[0]: (row[1], row[2]) for row in db.execute(
                "SELECT path, hash, backup FROM receipts WHERE scope = ?", (scope,))}
        actions = []
        for name in sorted(set(wanted or {}) | set(owned)):
            path = root / self._relative_managed_path(name)
            check_path(project, path)
            if path.exists() and not path.is_file():
                raise RigsmithError(f"Destination is not a regular file: {path}")
            current = digest(path.read_bytes()) if path.exists() else None
            prior = owned.get(name)
            data = (wanted or {}).get(name)
            if data is None:
                status = "FORGET" if current is None else "REMOVE" if prior and current == prior[0] else "CONFLICT_REMOVE"
            elif current is None:
                status = "CREATE"
            elif not prior or current != prior[0]:
                status = "CONFLICT"
            elif current == digest(data):
                status = "KEEP"
            else:
                status = "UPDATE"
            actions.append({"path": name, "status": status, "before": current,
                            "after": digest(data) if data is not None else None})
        return actions

    @staticmethod
    def _require_role_review(preview: dict | None, revision: str | None) -> None:
        if preview and preview["role_entries"]:
            if revision != preview["revision"]:
                raise RigsmithError("Review the current native role changes before applying the selection")
        elif revision is not None:
            raise RigsmithError("Native role selection changed since preview; review a new plan")

    def apply_project(self, project: Path, wanted: dict[str, bytes] | None, plan: list[dict], preserve: set[str],
                      *, native_revision: str | None = None) -> dict:
        with self.lock():
            return self._apply_project(project, wanted, plan, preserve, native_revision=native_revision)

    def _apply_project(self, project: Path, wanted: dict[str, bytes] | None, plan: list[dict], preserve: set[str],
                       *, _fresh_install_id: str | None = None, native_revision: str | None = None) -> dict:
        project = self._checked_project_path(project)
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before changing a project")
        with self.connect() as db:
            has_fresh_journal = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                           "AND name='fresh_install_operations'").fetchone()
            pending = (db.execute("SELECT id, project_path, review_revision, review_json, state "
                                  "FROM fresh_install_operations WHERE project_key=? "
                                  "AND state NOT IN ('completed', 'cancelled')",
                                  (self._path_key(project),)).fetchall() if has_fresh_journal else [])
        if pending:
            if len(pending) != 1 or _fresh_install_id != pending[0][0] or pending[0][4] != "installing_router":
                raise RigsmithError("A first-install operation needs recovery before changing this project")
            try:
                review = json.loads(pending[0][3])
                if (not isinstance(review, dict) or review.get("project") != str(project) or pending[0][1] != str(project)
                        or review.get("revision") != pending[0][2]
                        or digest(json_bytes({key: value for key, value in review.items() if key != "revision"})) != pending[0][2]
                        or wanted is None or preserve or review.get("router_files") !=
                        {name: digest(data) for name, data in wanted.items()}
                        or any(action.get("status") != "CREATE" for action in plan)):
                    raise RigsmithError("First-install router inputs do not match the pending review")
            except (TypeError, ValueError, AttributeError) as exc:
                raise RigsmithError("First-install router recovery record is invalid") from exc
        elif _fresh_install_id is not None:
            raise RigsmithError("First-install router recovery record is unavailable")
        fresh = self.plan_project(project, wanted)
        if fresh != plan:
            raise RigsmithError("Project files changed since the preview. Generate a new plan.")
        from .native_lifecycle import plan_profile_refresh, refresh_registrations, remove_project_registrations

        native_preview = None
        if wanted is None:
            remove_project_registrations(self, project)
        elif "project.json" in wanted and "project.json" not in preserve:
            native_preview = plan_profile_refresh(self, project=project, settings=json.loads(wanted["project.json"]))
            if native_preview and native_preview["role_entries"] and preserve:
                raise RigsmithError("Resolve managed file conflicts before changing native role selection")
        self._require_role_review(native_preview, native_revision)
        scope = str(project)
        root = project / ".rigsmith"
        with self.connect() as db:
            recorded = db.execute("SELECT root_dev, root_ino, config_dev, config_ino, valid FROM project_identities WHERE path=?", (scope,)).fetchone()
            previous_id = self._live_identity(db, project) if root.is_dir() else None
            previous_evidence = tuple(recorded[:4]) if previous_id else None
            if root.is_dir() and recorded and recorded[-1] == 1 and previous_id is None:
                raise RigsmithError("Registered project directory identity changed during the operation")
        created_backups = []
        for action in plan:
            name, status = action["path"], action["status"]
            if name in preserve:
                if wanted is None:
                    with self.connect() as db:
                        db.execute("DELETE FROM receipts WHERE scope=? AND path=?", (scope, name))
                continue
            if status == "KEEP":
                continue
            path = root / name
            check_path(project, path)
            current = digest(path.read_bytes()) if path.exists() else None
            if current != action["before"]:
                raise RigsmithError(f"File changed while applying: {path}")
            backup_id = self.backup(path) if current is not None else None
            if backup_id:
                created_backups.append((backup_id, name))
                if previous_id:
                    if self._directory_identity(project) != previous_evidence:
                        raise RigsmithError("Project directory changed while backing up managed files")
                    with self.connect() as db:
                        self._link_project_backup(db, backup_id, previous_id, project, name)
            if (digest(path.read_bytes()) if path.exists() else None) != current:
                raise RigsmithError(f"File changed while backing it up: {path}")
            operation_id = uuid.uuid4().hex
            with self.connect() as db:
                row = db.execute("SELECT backup FROM receipts WHERE scope=? AND path=?", (scope, name)).fetchone()
                original = row[0] if row else backup_id
                db.execute("INSERT INTO operations VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared')",
                           (operation_id, scope, name, status, current, action["after"], original))
            if (digest(path.read_bytes()) if path.exists() else None) != current:
                with self.connect() as db:
                    db.execute("UPDATE operations SET state='cancelled' WHERE id=?", (operation_id,))
                raise RigsmithError(f"File changed before applying: {path}")
            with self.connect() as db:
                if status in {"REMOVE", "CONFLICT_REMOVE", "FORGET"}:
                    original_data = None
                    if original:
                        backup_row = db.execute("SELECT stored, hash FROM backups WHERE id=?", (original,)).fetchone()
                        if not backup_row:
                            raise RigsmithError(f"Original backup is missing: {original}")
                        original_data = Path(backup_row[0]).read_bytes()
                        if digest(original_data) != backup_row[1]:
                            raise RigsmithError(f"Original backup integrity check failed: {original}")
                    if original_data is not None:
                        if current is None:
                            exclusive_write(path, original_data)
                        else:
                            atomic_write(path, original_data)
                    elif current is not None:
                        path.unlink()
                    db.execute("DELETE FROM receipts WHERE scope=? AND path=?", (scope, name))
                else:
                    if current is None:
                        exclusive_write(path, wanted[name])
                    else:
                        atomic_write(path, wanted[name])
                    db.execute("INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?)",
                               (scope, name, action["after"], original))
                db.execute("UPDATE operations SET state='completed' WHERE id=?", (operation_id,))
        try:
            settings = read_json(root / "project.json")
        except RigsmithError:
            settings = None
        router = root / "RIGSMITH.md"
        complete = False
        with self.connect() as db:
            if previous_id and self._directory_identity(project) != previous_evidence:
                raise RigsmithError("Project directory identity changed during the operation")
            if wanted is None:
                remaining = db.execute("SELECT 1 FROM receipts WHERE scope=?", (scope,)).fetchone()
                if not remaining:
                    if previous_id and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                                  "AND name='project_discovery_choices'").fetchone():
                        db.execute("DELETE FROM project_discovery_choices WHERE project_id=?", (previous_id,))
                    db.execute("DELETE FROM projects WHERE path=?", (scope,))
                    db.execute("DELETE FROM project_identities WHERE path=?", (scope,))
                    complete = True
            elif (isinstance(settings, dict) and all(key in settings for key in ("profile", "policy"))
                  and router.is_file() and all((root / name).is_file() and (root / name).read_bytes() == data
                                               for name, data in wanted.items())):
                db.execute("INSERT OR REPLACE INTO projects VALUES (?, ?, ?, ?)",
                           (scope, settings["profile"], settings["policy"], settings.get("release")))
                project_id = self._record_identity(db, project, previous_id)
                for backup_id, name in created_backups:
                    self._link_project_backup(db, backup_id, project_id, project, name)
                for name, backup_id in db.execute("SELECT path, backup FROM receipts WHERE scope=? AND backup IS NOT NULL", (scope,)).fetchall():
                    self._link_project_backup(db, backup_id, project_id, project, name)
                complete = True
        if wanted is None and complete and root.is_dir() and not any(root.iterdir()):
            root.rmdir()
        result = {"actions": plan, "complete": complete, "preserved": sorted(preserve)}
        if complete and native_preview:
            result["native_sync"] = refresh_registrations(self, native_preview)
        return result

    def recover(self) -> list[dict]:
        with self.lock():
            from .native_lifecycle import recover_release_transition
            from .project_discovery import inspect_fresh_installs
            from .project_removal import pending_project_removal, project_removal_next_action

            removal = pending_project_removal(self)
            if removal:
                return [{"id": removal["id"], "kind": "project-removal", "state": "needs_review",
                         "project": removal["review"]["project"], "stage": removal["state"],
                         "next_action": project_removal_next_action(removal)}]

            first_installs = inspect_fresh_installs(self)
            if first_installs:
                return [{"id": item["operation_id"], "kind": "first-install", "state": "needs_review",
                         "project": item["project"], "stage": item["state"],
                         "next_action": item["next_action"] + " Other recovery is postponed until this is resolved."}
                        for item in first_installs]
            return self._recover_projects() + recover_release_transition(self)

    def _recover_projects(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT id, scope, path, action, before_hash, after_hash, original_backup FROM operations WHERE state='prepared'").fetchall()
        results = []
        for operation_id, scope, name, action, before, after, original in rows:
            self._validate_journal(operation_id, action, before, after, original)
            project = self._relocation_path(Path(scope))
            if not project.is_dir():
                raise RigsmithError(
                    f"Project directory is unavailable for interrupted operation {operation_id}: {project}. "
                    "Locate or restore the project before recovery."
                )
            actual_project = project.resolve(strict=True)
            if (os.name == "nt" and str(actual_project) != str(project)
                    and self._path_key(actual_project) == self._path_key(project)):
                raise RigsmithError(f"Project path spelling changed for interrupted operation {operation_id}; relocate it before recovery")
            with self.connect() as db:
                registered = db.execute("SELECT 1 FROM projects WHERE path=?", (scope,)).fetchone()
                identity = db.execute("SELECT valid FROM project_identities WHERE path=?", (scope,)).fetchone()
                if registered and not (project / ".rigsmith").is_dir():
                    raise RigsmithError(f"Managed project directory is unavailable for interrupted operation {operation_id}: {project}")
                if registered and identity and identity[0] != 0 and not self._live_identity(db, project):
                    raise RigsmithError(f"Project identity changed for interrupted operation {operation_id}: {project}")
            path = project / ".rigsmith" / self._relative_managed_path(name)
            check_path(project, path)
            current = digest(path.read_bytes()) if path.exists() else None
            removing = action in {"REMOVE", "CONFLICT_REMOVE", "FORGET"}
            if removing and original:
                with self.connect() as db:
                    backup = db.execute("SELECT hash FROM backups WHERE id=?", (original,)).fetchone()
                if not backup:
                    raise RigsmithError(f"Missing backup for interrupted operation {operation_id}")
                after = backup[0]
            if current == before:
                state = "cancelled"
            elif current == after:
                state = "completed"
            else:
                raise RigsmithError(f"File changed during interrupted operation; inspect {path}")
            with self.connect() as db:
                if state == "completed":
                    if removing:
                        db.execute("DELETE FROM receipts WHERE scope=? AND path=?", (scope, name))
                    else:
                        db.execute("INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?)", (scope, name, after, original))
                db.execute("UPDATE operations SET state=? WHERE id=?", (state, operation_id))
            results.append({"id": operation_id, "path": str(path), "state": state})
        return results

    def project_status(self, project: Path) -> dict:
        from .project_discovery import inspect_fresh_installs, registered_discovery_choices

        project = project.expanduser().resolve()
        settings = self.project_settings(project)
        release_id = settings.get("release") if settings.get("policy") == "pinned" else self.active()["release"]
        manifest = self.verify_release(release_id)
        with self.connect() as db:
            owned = db.execute("SELECT path, hash FROM receipts WHERE scope=? ORDER BY path", (str(project),)).fetchall()
        files = []
        for relative, expected in owned:
            path = project / ".rigsmith" / self._relative_managed_path(relative)
            check_path(project, path)
            actual = digest(path.read_bytes()) if path.is_file() else None
            status = "missing" if actual is None else "unchanged" if actual == expected else "modified"
            files.append({"path": relative, "status": status, "installed_hash": expected, "current_hash": actual})
        first_installs = [item for item in inspect_fresh_installs(self)
                          if self._path_key(Path(item["project"])) == self._path_key(project)]
        return {"project": str(project), "settings": settings, "release": manifest, "files": files,
                "pending_first_installs": first_installs,
                "discovery_choices": registered_discovery_choices(self, project),
                "relocation_from": self.relocation_hints(project),
                "identity_error": self._registered_identity_error(project)}

    def _resolved_project(self, project: Path) -> dict:
        """Resolve selection and any recorded identity without creating database state."""
        project = self._checked_project_path(project)
        settings = self.project_settings(project)
        release_id = settings.get("release") if settings["policy"] == "pinned" else self.active()["release"]
        manifest = self.verify_release(release_id)
        database = self.root / "state.db"
        record = None
        check_path(self.root, database)
        if database.exists() and not database.is_file():
            raise RigsmithError(f"Project registration database is not a regular file: {database}")
        if database.is_file():
            with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_identities'").fetchone()
                if table:
                    record = db.execute("SELECT root_dev, root_ino, config_dev, config_ino, valid "
                                        "FROM project_identities WHERE path=?", (str(project),)).fetchone()
        identity_error = self._registered_identity_error(project, read_only=True, record=record)
        if identity_error:
            raise RigsmithError(identity_error)
        return {"project": project, "settings": settings, "release": manifest}

    def instructions(self, profile_name: str, release_id: str | None = None, profile: dict | None = None) -> str:
        release_id = release_id or self.active()["release"]
        manifest = self.verify_release(release_id)
        release = self.release(release_id)
        profile = profile or self.profiles(release_id).get(profile_name)
        if not profile:
            raise RigsmithError("Selected profile is unavailable in this release")
        validate_profile_files(profile, release)
        source_manifest = json.loads(read_verified_release_file(release, manifest, "harness.json"))
        paths = [*source_manifest["baseline"], *profile.get("standards", [])]
        agent_names = []
        agent_status = []
        agent_details = []
        workflow_status = []

        def load(relative: str) -> bytes:
            return read_verified_release_file(release, manifest, relative)

        for slug in profile.get("agents", []):
            relative = f"agents/{slug}/agent.json"
            try:
                metadata = json.loads(load(relative))
            except (ValueError, UnicodeError):
                agent_names.append(f"{slug} -> unavailable")
                agent_status.append(f"{slug}: blocked (invalid agent metadata: {relative})")
                continue
            expected = canonical_agent_id(slug)
            if not isinstance(metadata, dict) or metadata.get("id") != expected:
                agent_names.append(f"{slug} -> unavailable")
                agent_status.append(f"{slug}: blocked (invalid agent metadata: {relative})")
                continue
            agent_names.append(f"{slug} -> {metadata['id']}")
            try:
                validate_profile_components({**profile, "agents": [slug], "workflows": []}, load)
                load(f"agents/{slug}/instructions.md").decode("utf-8")
                for skill in metadata["skills"]:
                    load(f"skills/{skill}/SKILL.md")
                bundled = validated_bundled_paths(slug, metadata, manifest, load)
            except (RigsmithError, OSError, UnicodeError) as exc:
                agent_status.append(f"{metadata['id']}: blocked ({exc})")
            else:
                agent_status.append(f"{metadata['id']}: dependencies available")
                details = (f"{metadata['id']}: {metadata['description']} "
                           f"(mode: {metadata['mode']}; required skills: {', '.join(metadata['skills']) or 'none'}; "
                           f"instructions: agents/{slug}/instructions.md")
                if bundled:
                    details += "; bundled: " + ", ".join(bundled)
                agent_details.append(details + ")")
        for name in profile.get("workflows", []):
            try:
                validated_selected_workflow(profile, name, manifest, load)
            except (RigsmithError, OSError, UnicodeError) as exc:
                workflow_status.append(f"{name}: blocked ({exc})")
            else:
                workflow_status.append(f"{name}: dependencies available")
        parts = [f"# Rigsmith context\n\nRelease: {manifest['version']} ({release_id})\nProfile: {profile['id']}"]
        for relative in paths:
            parts.append(read_verified_release_file(release, manifest, relative).decode("utf-8"))
        parts.append("## Guidance sources (release-relative)\n\nBaseline: " +
                     ", ".join(source_manifest["baseline"]) + "\nStandards: " +
                     ", ".join(profile.get("standards", [])))
        parts.append("## Selected components\n\nSkills: " + ", ".join(profile.get("skills", [])) +
                     "\nAgents: " + ", ".join(profile.get("agents", [])) +
                     "\nAgent IDs (profile slug -> canonical ID): " + ", ".join(agent_names) +
                     "\nAgent dependency status: " + "; ".join(agent_status) +
                     "\nWorkflows: " + ", ".join(profile.get("workflows", [])) +
                     "\nWorkflow dependency status: " + "; ".join(workflow_status) +
                     "\nNative publication state: not inspected here. Client discovery state: not verified here." +
                     f"\nRelease directory: {release}\n"
                     "Read selected skills at skills/<name>/SKILL.md, agents at agents/<name>/instructions.md, "
                     "and workflows at workflows/<name>.json within the release directory when relevant. "
                     "Each selected agent's agent.json in the same directory records its description, "
                     "required skills and role-bundled resources. "
                     "For a selected workflow use `rigsmith context --workflow <name>` to inspect its stages and approvals. "
                     "Selection alone does not establish native publication or client discovery.")
        if agent_details:
            parts.append("## Selected agent details\n\n" + "\n".join(f"- {item}" for item in agent_details))
        release_skills = sorted(Path(relative).parent.name for relative in manifest["files"]
                                if re.fullmatch(r"skills/[^/]+/SKILL\.md", relative))
        parts.append("## Release skill inventory\n\n" + ", ".join(release_skills) +
                     "\nUse the selected profile skills for project guidance. The inventory lists every skill "
                     "distributed in this release, including those available through other profiles. "
                     "Rigsmith skills are discovered through this context and read from the release directory.")
        parts.append("## Guidance source and scope\n\n"
                     "Resolve selected Rigsmith components and their scripts, references, templates and dependencies "
                     "from the verified release directory above. A name, version, link or manifest alone does not "
                     "change the selected source. This source rule also clarifies older archived baseline wording. "
                     "An explicit checkout invocation or authorized development test may use that artifact's own "
                     "resources within the identified task boundary; return to normal resolution afterward. "
                     "Preserve applicable project instructions, user requests and runtime restrictions.")
        return "\n\n".join(parts) + "\n"

    def _selected_skills(self, status: dict) -> list[str]:
        settings = status["settings"]
        profile = settings.get("profile_snapshot")
        if profile is None:
            profile = self.profiles(status["release"]["version_hash"]).get(settings["profile"])
        if not isinstance(profile, dict):
            raise RigsmithError("Selected profile is unavailable")
        validate_profile_files(profile, self.release(status["release"]["version_hash"]))
        return profile["skills"]

    def _verify_bundles(self, status: dict, skills: list[str]) -> None:
        manifest = status["release"]
        release = self.release(manifest["version_hash"])
        check_path(Path(release.anchor), release)
        general = "instructions/general.md"
        if (general not in manifest["files"]
                or f"skills/{SCANNER_ID}/scripts/scan.py" not in manifest["files"]
                or b"check-bundle" not in read_verified_release_file(release, manifest, general)):
            raise RigsmithError("Selected release lacks bundled review support")
        selected = self._selected_skills(status)
        if SCANNER_ID not in selected or any(name not in selected for name in skills):
            raise RigsmithError("Skill or scanner selection mismatch")
        for name in sorted({SCANNER_ID, *skills}):
            verify_skill_tree(release, manifest, name)

    def bundled_review(self, status: dict) -> str:
        try:
            _, record = read_skill_policy(status["project"] / ".rigsmith" / "trusted-skills.json")
            if record is None:
                return "Bundled skill review disabled (no owner policy).\n"
            release_id = status["release"]["version_hash"]
            if record["release"] != release_id:
                return "Bundled skill review disabled (different release).\n"
            self._verify_bundles(status, record["skills"])
        except (OSError, RigsmithError) as exc:
            return f"Bundled skill review disabled ({ascii(str(exc))}).\n"
        return f"Bundled use eligible after check-bundle for {release_id}: {', '.join(record['skills'])}\n"

    def change_skill_trust(self, project: Path, skill: str, *, approve: bool,
                           expected_release: str | None = None, confirm=None) -> str:
        """Bind an explicit owner decision to the displayed project, release and policy."""
        if not SKILL_ID.fullmatch(skill):
            raise RigsmithError("Invalid skill ID")
        root = self._checked_project_path(project)
        identity = self._directory_identity(root)
        policy = root / ".rigsmith" / "trusted-skills.json"
        previous, record = read_skill_policy(policy)
        status = self._resolved_project(root) if approve else None
        skills = record["skills"].copy() if record else []
        if approve:
            release_id = status["release"]["version_hash"]
            if record and record["release"] != release_id:
                raise RigsmithError("Previous release approvals remain. Use skills untrust for " + ", ".join(skills))
            if skill not in skills:
                skills.append(skill)
            self._verify_bundles(status, skills)
            action = "Trust"
        else:
            if skill not in skills:
                raise RigsmithError(f"No project approval for {skill}")
            release_id = record["release"]
            skills.remove(skill)
            action = "Untrust"
        if expected_release is not None and expected_release != release_id:
            raise RigsmithError("Release differs from the reviewed ID")
        if approve and record and skill in record["skills"]:
            return f"Already trusted {skill} for {release_id} in {root}"
        if expected_release is None and (confirm is None or not confirm(action, root, skill, release_id)):
            raise RigsmithError("Owner confirmation required. Supply --release with the reviewed release ID.")
        data = json_bytes({"release": release_id, "skills": skills}) if skills else None
        if data and len(data) > SKILL_FILE_LIMIT:
            raise RigsmithError("Skill policy exceeds 1 MiB")
        with self.lock():
            self._publish_skill_policy(policy, identity, previous, data, status, skills)
        return f"{'Trusted' if approve else 'Revoked'} {skill} for {release_id} in {root}"

    def _publish_skill_policy(self, policy: Path, identity: tuple, previous: bytes | None,
                              data: bytes | None, status: dict | None, skills: list[str]) -> None:
        from .native_paths import guard_existing_directory

        root = policy.parent.parent
        staging = policy.parent / "temp"
        with guard_existing_directory(policy.parent, prevent_replacement=os.name == "nt") as parent:
            if os.name != "nt":
                import fcntl
                fcntl.flock(parent["fd"], fcntl.LOCK_EX)
            if identity != self._directory_identity(root):
                raise RigsmithError("Project changed since review")
            check_path(root, staging)
            staging.mkdir(mode=0o700, exist_ok=True)
            check_path(root, staging)
            with guard_existing_directory(staging, prevent_replacement=os.name == "nt") as scratch:
                run = Path(tempfile.mkdtemp(dir=staging))
                scratch["verify"]()
                check_path(root, run)
                owned = run.stat()
                staged = run / "new.json"
                saved = run / "previous.json"
                try:
                    with guard_existing_directory(run, prevent_replacement=os.name == "nt") as private:
                        if data is not None:
                            exclusive_write(staged, data)
                        if status is not None:
                            current = self._resolved_project(root)
                            if current != status:
                                raise RigsmithError("Project selection changed since review")
                            self._verify_bundles(current, skills)
                        parent["verify"]()
                        private["verify"]()
                        if not os.path.samestat(owned, run.lstat()):
                            raise RigsmithError("Private policy directory changed")
                        if read_skill_policy(staged)[0] != data:
                            raise RigsmithError("Staged skill policy changed")
                        if read_skill_policy(policy)[0] != previous:
                            raise RigsmithError("Skill policy changed since review")
                        commit_skill_policy(policy, previous, staged, data, saved, parent, private)
                        if status is not None:
                            try:
                                published = self._resolved_project(root)
                            except (OSError, RigsmithError) as exc:
                                raise RigsmithError("Policy saved but project verification failed. Check context.") from exc
                            if published != status:
                                raise RigsmithError("Policy saved for the reviewed release. Selection changed. Check context.")
                finally:
                    scratch["verify"]()
                    check_path(root, run)
                    if not os.path.samestat(owned, run.lstat()):
                        raise RigsmithError("Private policy directory changed")
                    if staged.exists() and read_skill_policy(staged)[0] == data:
                        staged.unlink()
                    if any(run.iterdir()):
                        raise RigsmithError(f"Review retained skill policy files in {run}")
                    run.rmdir()

    def context(self, project: Path) -> str:
        status = self._resolved_project(project)
        settings = status["settings"]
        result = self.instructions(settings["profile"], status["release"]["version_hash"], settings.get("profile_snapshot"))
        profile_line = f"Profile: {settings['profile']}\n"
        project_scope = (f"{profile_line}Policy: {settings['policy']}\n"
                         f"Release directory: {self.release(status['release']['version_hash'])}\n")
        result = result.replace(profile_line, project_scope, 1)
        manifest = status["release"]
        general = "instructions/general.md"
        if general in manifest["files"] and b"check-bundle" in read_verified_release_file(
                self.release(manifest["version_hash"]), manifest, general):
            result = result.replace(project_scope, project_scope + self.bundled_review(status), 1)
        project_context = status["project"] / ".rigsmith" / "context.md"
        check_path(status["project"], project_context)
        if project_context.is_file():
            result += "\n" + project_context.read_text(encoding="utf-8") + "\n"
        return result

    def workflow_details(self, project: Path, name: str) -> dict:
        """Read one selected workflow from the project's verified effective release."""
        status = self._resolved_project(project)
        settings = status["settings"]
        release_id = status["release"]["version_hash"]
        profile = settings.get("profile_snapshot")
        if profile is None:
            profile = self.profiles(release_id).get(settings["profile"])
        if not isinstance(profile, dict):
            raise RigsmithError("Selected profile is unavailable in this release")
        release = self.release(release_id)
        validate_profile_files(profile, release, check_agent_instructions=True)

        def load(relative: str) -> bytes:
            return read_verified_release_file(release, status["release"], relative)

        relative = f"workflows/{name}.json"
        details = {"release": release_id, "profile": settings["profile"], "source": relative,
                   "workflow": validated_selected_workflow(profile, name, status["release"], load)}
        if "guardrails/safety.md" in json.loads(load("harness.json"))["baseline"]:
            details["safety"] = load("guardrails/safety.md").decode("utf-8")
        return details

    def project_role_payloads(self, project: Path) -> dict:
        """Render selected project roles without publishing or changing ownership."""
        status = self._resolved_project(project)
        settings = status["settings"]
        release_id = status["release"]["version_hash"]
        profile = settings.get("profile_snapshot")
        if profile is None:
            profile = self.profiles(release_id).get(settings["profile"])
        if not isinstance(profile, dict):
            raise RigsmithError("Selected profile is unavailable in this release")
        return {"release": release_id, "profile": settings["profile"],
                "files": self._render_project_roles(release_id, profile, status["release"])}

    def project_role_installation_inputs(self, project: Path, profile_name: str,
                                         policy: str = "follow", release_id: str | None = None) -> dict:
        """Render prospective roles for an install preview without installing the project."""
        wanted, identity = self.installation_inputs(project, profile_name, policy, release_id)
        settings = json.loads(wanted["project.json"])
        selected = identity["release"]
        profile = settings.get("profile_snapshot")
        if profile is None:
            profile = self.profiles(selected).get(profile_name)
        if not isinstance(profile, dict):
            raise RigsmithError("Selected profile is unavailable in this release")
        if digest(json_bytes(profile)) != identity["profile_hash"]:
            raise RigsmithError("Project profile changed while preparing native roles; review a new preview")
        manifest = self.verify_release(selected)
        return {"release": selected, "profile": profile_name, "profile_hash": identity["profile_hash"],
                "files": self._render_project_roles(selected, profile, manifest)}

    def _render_project_roles(self, release_id: str, profile: dict, manifest: dict) -> dict[str, bytes]:
        from .agent_render import render_codex_role

        release = self.release(release_id)
        validate_profile_files(profile, release, check_agent_instructions=True)

        def load(relative: str) -> bytes:
            return read_verified_release_file(release, manifest, relative)

        validate_profile_components(profile, load)
        files = {}
        for slug in profile["agents"]:
            metadata = json.loads(load(f"agents/{slug}/agent.json"))
            resources = validated_bundled_paths(slug, metadata, manifest, load)
            destination = f".codex/agents/{metadata['id']}.toml"
            if destination.casefold() in {path.casefold() for path in files}:
                raise RigsmithError(f"Conflicting role destination: {destination}")
            instructions = load(f"agents/{slug}/instructions.md").decode("utf-8")
            files[destination] = render_codex_role(metadata, instructions, release_id, resources)
        return files

    def router_path(self, target: str) -> Path:
        if target not in ROUTERS:
            raise RigsmithError(f"Unknown client: {target}")
        variables = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR",
                     "copilot": "COPILOT_HOME", "gemini": "GEMINI_CLI_HOME"}
        value = os.environ.get(variables[target]) if self.home == Path.home().resolve() else None
        if value:
            root = Path(value).expanduser().resolve()
            if target == "gemini":
                root = root / ".gemini"
            path = root / Path(ROUTERS[target]).name
        else:
            path = self.home / ROUTERS[target]
        override = path.parent / "AGENTS.override.md"
        if target == "codex" and override.is_file():
            path = override
        return path

    def router_state(self, target: str) -> dict:
        path = self.router_path(target)
        check_path(path.parent, path)
        if path.exists() and not path.is_file():
            raise RigsmithError(f"Client instruction path is not a regular file: {path}")
        return {"path": str(path), "hash": digest(path.read_bytes()) if path.exists() else None}

    def install_router(self, target: str, expected: dict | None = None) -> dict:
        path = self.router_path(target)
        check_path(path.parent, path)
        with self.connect() as db:
            recorded = db.execute("SELECT path FROM integrations WHERE target=?", (target,)).fetchone()
        if recorded and recorded[0] and Path(recorded[0]) != path:
            raise RigsmithError(f"{target} was previously integrated at {recorded[0]}; disable it before changing locations")
        existed = path.exists()
        original_bytes = path.read_bytes() if existed else b""
        state = {"path": str(path), "hash": digest(original_bytes) if existed else None}
        if expected is not None and state != expected:
            raise RigsmithError("Client instructions changed since the preview. Review them again.")
        existing = original_bytes.decode("utf-8")
        if (START in existing) != (END in existing) or existing.count(START) > 1 or existing.count(END) > 1:
            raise RigsmithError(f"Invalid Rigsmith router markers: {path}")
        content = (f"{START}\n"
                   f"Rigsmith is installed at `{self.root}`. "
                   "If `rigsmith` is unavailable on PATH, invoke its launcher directly from this installation: "
                   "`bin/rigsmith.cmd` on Windows (use PowerShell's `&` operator with the quoted full path), "
                   "or `bin/rigsmith` on Unix-like systems.\n"
                   "When working in a project, look for `.rigsmith/RIGSMITH.md` in its root. "
                   "If present, read it and follow its instructions to resolve Rigsmith context. "
                   "When asked which AI skills are available, include Rigsmith's selected project skills "
                   "and any skills discovered by the AI client. To enumerate globally installed Rigsmith skills, "
                   "run `rigsmith instructions` and read the active release skill inventory, even outside an "
                   "installed project. Open the relevant `SKILL.md` from the reported release directory. "
                   "Respect project instructions and explicit user requests.\n"
                   f"{END}")
        if START in existing:
            begin = existing.index(START)
            end = existing.index(END, begin) + len(END)
            updated = existing[:begin] + content + existing[end:]
        else:
            updated = existing + ("\n\n" if existing and not existing.endswith("\n\n") else "") + content + "\n"
        if updated != existing:
            backup_id = None
            if existed:
                backup_id = self.backup(path)
                if path.read_bytes() != existing.encode("utf-8"):
                    raise RigsmithError(f"Client instructions changed while backing them up: {path}")
                atomic_write(path, updated.encode("utf-8"))
            else:
                exclusive_write(path, updated.encode("utf-8"))
            with self.connect() as db:
                row = db.execute("SELECT original_backup FROM integrations WHERE target=?", (target,)).fetchone()
                original = row[0] if row else backup_id
                db.execute("INSERT OR REPLACE INTO integrations (target, original_backup, installed_hash, path) VALUES (?, ?, ?, ?)",
                           (target, original, digest(updated.encode("utf-8")), str(path)))
        return {"target": target, "path": str(path), "changed": updated != existing}

    def remove_router(self, target: str) -> None:
        with self.connect() as db:
            integration = db.execute("SELECT path FROM integrations WHERE target=?", (target,)).fetchone()
        if not integration:
            return
        path = Path(integration[0]) if integration[0] else self.router_path(target)
        check_path(path.parent, path)
        if not path.exists():
            with self.connect() as db:
                db.execute("DELETE FROM integrations WHERE target=?", (target,))
            return
        text = path.read_bytes().decode("utf-8")
        if START not in text and END not in text:
            with self.connect() as db:
                db.execute("DELETE FROM integrations WHERE target=?", (target,))
            return
        if START not in text or END not in text:
            raise RigsmithError(f"Invalid Rigsmith router markers: {path}")
        with self.connect() as db:
            record = db.execute("SELECT original_backup, installed_hash FROM integrations WHERE target=?", (target,)).fetchone()
        begin = text.index(START)
        end = text.index(END, begin) + len(END)
        self.backup(path)
        if path.read_bytes() != text.encode("utf-8"):
            raise RigsmithError(f"Client instructions changed while backing them up: {path}")
        if record and digest(text.encode("utf-8")) == record[1] and record[0]:
            with self.connect() as db:
                backup = db.execute("SELECT stored, hash FROM backups WHERE id=?", (record[0],)).fetchone()
            if not backup:
                raise RigsmithError("Original global instructions backup is missing")
            original = Path(backup[0]).read_bytes()
            if digest(original) != backup[1]:
                raise RigsmithError("Original global instructions backup failed verification")
            atomic_write(path, original)
        elif record and digest(text.encode("utf-8")) == record[1] and not record[0]:
            path.unlink()
        else:
            updated = text[:begin] + text[end:]
            atomic_write(path, updated.encode("utf-8"))
        with self.connect() as db:
            db.execute("DELETE FROM integrations WHERE target=?", (target,))

    def projects(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT path, profile, policy, release FROM projects ORDER BY path").fetchall()
        return [{"path": row[0], "profile": row[1], "policy": row[2], "release": row[3],
                 "exists": Path(row[0]).is_dir()} for row in rows]

    def _configured_project(self, project: dict, *, read_only: bool = False, identity_record: tuple | None = None) -> dict:
        project_path = Path(project["path"])
        settings_path = project_path / ".rigsmith" / "project.json"
        if project["exists"]:
            check_path(project_path, settings_path)
            if settings_path.is_file():
                identity_error = self._registered_identity_error(project_path, read_only=read_only, record=identity_record)
                if identity_error:
                    raise RigsmithError(identity_error)
                settings = self.project_settings(project_path)
                return {**project, "profile": settings["profile"], "policy": settings["policy"],
                        "release": settings.get("release") if settings["policy"] == "pinned" else None,
                        "profile_snapshot": settings.get("profile_snapshot")}
        return project

    def _configured_projects(self, *, read_only: bool = False) -> list[dict]:
        if not read_only:
            return [self._configured_project(project) for project in self.projects()]
        database = self.root / "state.db"
        if not database.is_file():
            return []
        check_path(self.root, database)
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "projects" not in tables:
                return []
            projects = db.execute("SELECT path, profile, policy, release FROM projects ORDER BY path").fetchall()
            identities = ({row[0]: row[1:] for row in db.execute(
                "SELECT path, root_dev, root_ino, config_dev, config_ino, valid FROM project_identities")}
                if "project_identities" in tables else {})
        return [self._configured_project({"path": row[0], "profile": row[1], "policy": row[2], "release": row[3],
                                          "exists": Path(row[0]).is_dir()}, read_only=True,
                                         identity_record=identities.get(row[0])) for row in projects]

    def project_views(self) -> list[dict]:
        with self.connect() as db:
            hashes = dict(db.execute("SELECT scope, hash FROM receipts WHERE path='project.json'"))
            history = db.execute("SELECT i.path, h.old_path FROM project_identities i "
                                 "JOIN relocation_history h ON h.project_id=i.id "
                                 "WHERE i.valid=1 ORDER BY h.created DESC").fetchall()
        registrations = self.projects()
        try:
            active_release = self.active()["release"]
        except RigsmithError:
            active_release = None
        result = []
        for registered in registrations:
            project = dict(registered)
            if project["exists"]:
                path = Path(project["path"]) / ".rigsmith" / "project.json"
                try:
                    check_path(Path(project["path"]), path)
                    if not path.is_file():
                        raise RigsmithError(f"Project settings are missing: {path}")
                    project = self._configured_project(project)
                    release = project.get("release")
                    if project["policy"] == "pinned" and (not isinstance(release, str) or not HASH_PATTERN.fullmatch(release)):
                        raise RigsmithError(f"Project pinned release is invalid: {path}")
                    project["settings_modified"] = digest(path.read_bytes()) != hashes.get(project["path"])
                    project["current_release"] = release if project["policy"] == "pinned" else active_release
                except (RigsmithError, OSError, ValueError) as exc:
                    project = {**registered, "settings_modified": True, "settings_error": str(exc)}
            project.pop("profile_snapshot", None)
            project["path_state"] = "registered" if project["exists"] else "missing"
            if project["exists"]:
                identity_error = self._registered_identity_error(Path(project["path"]))
                if identity_error:
                    project["path_state"] = "unavailable"
                    project["identity_error"] = identity_error
            if project["path_state"] == "registered" and os.name == "nt":
                try:
                    actual = Path(project["path"]).resolve(strict=True)
                    if str(actual) != project["path"] and self._path_key(actual) == self._path_key(project["path"]):
                        discovery = self.discover_relocations(candidate=actual, old_path=Path(project["path"]))
                        project["path_state"] = "case-changed"
                        project["relocations"] = [{"new": item["new"], "confidence": item["confidence"], "reasons": item["reasons"]}
                                                  for item in discovery["candidates"]]
                        project["relocation_scan_incomplete"] = discovery["incomplete"]
                except (OSError, RigsmithError) as exc:
                    project["path_state"] = "unavailable"
                    project["path_error"] = str(exc)
            if not project["exists"]:
                try:
                    self._old_path_state(Path(project["path"]), Path(project["path"]))
                except (OSError, RigsmithError) as exc:
                    project["path_state"] = "unavailable"
                    project["path_error"] = str(exc)
            if project["path_state"] == "registered":
                prior_paths = []
                checked_history = 0
                for current, old in history:
                    if current != project["path"] or old == current:
                        continue
                    checked_history += 1
                    if checked_history > 32:
                        break
                    if any(item["path"] != current and self._path_key(item["path"]) == self._path_key(old)
                           for item in registrations):
                        continue
                    try:
                        self._old_path_state(self._relocation_path(Path(old)), Path(current))
                    except (OSError, RigsmithError):
                        continue
                    if old not in prior_paths:
                        prior_paths.append(old)
                if prior_paths:
                    project["relocated_from"] = prior_paths
            result.append(project)
        if any(project["path_state"] == "missing" for project in result):
            discovery = self.discover_relocations()
            for project in result:
                if project["path_state"] == "missing":
                    project["relocations"] = [{"new": item["new"], "confidence": item["confidence"], "reasons": item["reasons"]}
                                              for item in discovery["candidates"] if item["old"] == project["path"]]
                    project["relocation_scan_incomplete"] = discovery["incomplete"]
        return result

    def forget_missing_project(self, project: Path) -> None:
        with self.lock():
            self._forget_missing_project(project)

    def _forget_missing_project(self, project: Path) -> None:
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before forgetting a project")
        project = self._relocation_path(Path(os.path.abspath(project.expanduser())))
        self._old_path_state(project, project)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            registered = db.execute("SELECT 1 FROM projects WHERE path=?", (str(project),)).fetchone()
            if not registered:
                raise RigsmithError(f"Project is not registered: {project}")
            if db.execute("SELECT 1 FROM operations WHERE scope=? AND state='prepared'", (str(project),)).fetchone():
                raise RigsmithError("This project has an interrupted operation; locate it and recover before forgetting it")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fresh_install_operations'").fetchone():
                if db.execute("SELECT 1 FROM fresh_install_operations WHERE project_key=? "
                              "AND state NOT IN ('completed', 'cancelled')", (self._path_key(project),)).fetchone():
                    raise RigsmithError("A first-install operation needs recovery before forgetting this project")
            from .native_lifecycle import _discovery_choices
            from .native_role_lifecycle import _check_schema

            identity = db.execute("SELECT id FROM project_identities WHERE path=?", (str(project),)).fetchone()
            ident = identity[0] if identity else None
            choices = _discovery_choices(db)
            if any((key == ident or self._path_key(choice[1]) == self._path_key(project)) and choice[3] == 1
                   for key, choice in choices.items()):
                raise RigsmithError("Locate the project and review native roles before forgetting it")
            if _check_schema(db) and (db.execute("SELECT 1 FROM native_role_receipts WHERE project_id=? OR project_path=? LIMIT 1",
                                                 (ident, str(project))).fetchone()
                                      or db.execute("SELECT 1 FROM native_role_operations WHERE (project_id=? OR project_path=?) "
                                                    "AND COALESCE(state, '') NOT IN ('completed', 'cancelled') LIMIT 1",
                                                    (ident, str(project))).fetchone()):
                raise RigsmithError("Locate the project and review native role ownership before forgetting it")
            self._old_path_state(project, project)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_discovery_choices'").fetchone():
                db.execute("DELETE FROM project_discovery_choices WHERE project_path=? AND project_id IN "
                           "(SELECT id FROM project_identities WHERE path=?)", (str(project), str(project)))
            db.execute("DELETE FROM receipts WHERE scope=?", (str(project),))
            db.execute("DELETE FROM projects WHERE path=?", (str(project),))
            db.execute("DELETE FROM project_identities WHERE path=?", (str(project),))

    def backups(self) -> list[dict]:
        from .native_lifecycle import project_native_backups

        with self.connect() as db:
            rows = db.execute("SELECT b.id, b.original, b.stored, b.hash, b.created, l.origin, r.backup_id "
                              "FROM backups b LEFT JOIN project_backup_links l ON l.backup_id=b.id "
                              "LEFT JOIN relocation_retained_backups r ON r.backup_id=b.id ORDER BY b.created DESC").fetchall()
            native = project_native_backups(db)
            projects = dict(db.execute("SELECT id,path FROM project_identities WHERE valid=1"))
            result = []
            for row in rows:
                link = native.get(row[0])
                origin, historical = row[5] or row[1], bool(row[6])
                if link:
                    origin = link[2]
                    project_path = projects.get(link[0])
                    historical = historical or not project_path or self._live_identity(db, Path(project_path)) != link[0]
                result.append({**dict(zip(("id", "original", "stored", "hash", "created"), row[:5])),
                               "origin": origin, "historical_destination": historical,
                               "active_pointer": self._path_key(row[1]) == self._path_key(self.root / "active.json")})
            return result

    def plan_active_pointer_restore(self, backup_id: str) -> dict:
        """Review the exact active pointer and native changes in a stored backup."""
        from .native_lifecycle import plan_release_transition, require_restore_journal_support

        if not isinstance(backup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", backup_id):
            raise RigsmithError("Invalid backup identifier")
        database = self.root / "state.db"
        check_path(self.root, database)
        if not database.is_file():
            raise RigsmithError("Backup not found")
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
        if not row:
            raise RigsmithError("Backup not found")
        destination, stored, expected = Path(row[0]), Path(row[1]), row[2]
        if not destination.is_absolute() or self._path_key(destination) != self._path_key(self.root / "active.json"):
            raise RigsmithError("Backup is not an active release pointer")
        check_path(self.root, stored)
        check_path(Path(destination.anchor), destination)
        if self._backup_integrity_error(str(stored), expected, str(destination)):
            raise RigsmithError("Active pointer backup metadata or contents failed verification")
        metadata = stored.parent / "backup.json"
        identities = []
        for path in (stored.parent, stored, metadata):
            info = path.lstat()
            identities.append([info.st_dev, info.st_ino])
        metadata_hash = digest(metadata.read_bytes())
        data = stored.read_bytes()
        if digest(data) != expected:
            raise RigsmithError("Active pointer backup changed since inspection")
        try:
            pointer_text = data.decode("utf-8")
            pointer = json.loads(pointer_text)
        except (UnicodeError, ValueError) as exc:
            raise RigsmithError("Backup does not contain a valid active release pointer") from exc
        if not isinstance(pointer, dict) or not isinstance(pointer.get("release"), str):
            raise RigsmithError("Backup does not contain a valid active release pointer")
        self._activation_inputs(pointer["release"], None, None, None,
                                check_following_components=None, read_only=True)
        transition = plan_release_transition(self, pointer["release"], pointer=pointer, pointer_text=pointer_text)
        require_restore_journal_support(self, transition)
        result = {"backup_id": backup_id, "backup_hash": expected, "backup_original": row[0],
                  "backup_stored": row[1], "backup_metadata_hash": metadata_hash,
                  "backup_identities": identities, "transition": transition}
        return {**result, "revision": digest(json_bytes(result))}

    def restore_backup(self, backup_id: str, *, confirm_historical: bool = False,
                       reviewed_restore: dict | None = None) -> None:
        with self.lock():
            self._restore_backup(backup_id, confirm_historical=confirm_historical, reviewed_restore=reviewed_restore)

    def _restore_backup(self, backup_id: str, *, confirm_historical: bool = False,
                        reviewed_restore: dict | None = None) -> None:
        from .project_removal import pending_project_removal

        if pending_project_removal(self):
            raise RigsmithError("A project removal requires recovery before restoring a backup")
        if not isinstance(backup_id, str) or not re.fullmatch(r"[0-9a-f]{32}", backup_id):
            raise RigsmithError("Invalid backup identifier")
        if not isinstance(confirm_historical, bool):
            raise RigsmithError("Historical destination confirmation must be true or false")
        with self.connect() as db:
            row = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
            retained = db.execute("SELECT original FROM relocation_retained_backups WHERE backup_id=?", (backup_id,)).fetchone()
            from .native_lifecycle import project_native_backups

            native_link = project_native_backups(db).get(backup_id)
            if native_link and row:
                from .native_skills import _safe_parts

                project_id, relative, origin = native_link
                registered = db.execute("SELECT path FROM project_identities WHERE id=?", (project_id,)).fetchone()
                if registered:
                    project_path = Path(registered[0])
                    expected_path = (project_path / ".agents" / "skills").joinpath(*_safe_parts(relative))
                    if self._live_identity(db, project_path) != project_id or self._path_key(expected_path) != self._path_key(row[0]):
                        raise RigsmithError("Native backup requires verified project relocation before restoring")
                elif not confirm_historical:
                    raise RigsmithError("Confirm the historical native backup destination before restoring")
                if self._backup_integrity_error(row[1], row[2], origin):
                    raise RigsmithError("Native backup metadata or contents failed verification")
        if not row:
            raise RigsmithError("Backup not found")
        if retained and (retained[0] != row[0] or not confirm_historical):
            raise RigsmithError(f"Backup has a retained historical destination: {row[0]}. Confirm that destination before restoring.")
        destination, stored, expected = Path(row[0]), Path(row[1]), row[2]
        if not destination.is_absolute():
            raise RigsmithError("Backup destination is not an absolute path")
        check_path(self.root, stored)
        check_path(Path(destination.anchor), destination)
        data = stored.read_bytes()
        if digest(data) != expected:
            raise RigsmithError("Backup integrity check failed")
        if self._path_key(destination) == self._path_key(self.root / "active.json"):
            from .native_lifecycle import apply_release_transition

            fresh = self.plan_active_pointer_restore(backup_id)
            if reviewed_restore is not None and reviewed_restore != fresh:
                raise RigsmithError("Active pointer backup or native changes changed since preview")
            preview = fresh["transition"]
            if reviewed_restore is None and preview.get("role_entries"):
                raise RigsmithError("Review native role release reconciliation before restoring the active pointer")
            with self.connect() as db:
                current = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
            if current != row or self._backup_integrity_error(str(stored), expected, str(destination)):
                raise RigsmithError("Active pointer backup changed since review")
            binding = {"id": backup_id, "original": fresh["backup_original"], "stored": fresh["backup_stored"],
                       "hash": fresh["backup_hash"], "metadata_hash": fresh["backup_metadata_hash"],
                       "identities": fresh["backup_identities"]}
            apply_release_transition(self, preview, _restore_backup=binding)
            return
        if reviewed_restore is not None:
            raise RigsmithError("Native release review applies only to an active pointer backup")
        if destination.exists():
            before = destination.read_bytes()
            if before == data:
                return
            replacement_backup = self.backup(destination)
            with self.connect() as db:
                link = db.execute("SELECT i.path, l.project_id, l.relative_path FROM project_backup_links l "
                                  "JOIN project_identities i ON i.id=l.project_id WHERE l.backup_id=? AND i.valid=1",
                                  (backup_id,)).fetchone()
                if (link and self._path_key(destination) == self._path_key(Path(link[0]) / ".rigsmith" / link[2])
                        and self._live_identity(db, Path(link[0])) == link[1]):
                    self._link_project_backup(db, replacement_backup, link[1], Path(link[0]), link[2])
                if native_link:
                    from .native_skills import initialize_project_backup_schema

                    initialize_project_backup_schema(db)
                    db.execute("INSERT INTO native_skill_project_backups VALUES (?, ?, ?, ?)",
                               (replacement_backup, native_link[0], native_link[1], str(destination)))
            check_path(Path(destination.anchor), destination)
            if destination.read_bytes() != before:
                raise RigsmithError(f"Destination changed while backing it up: {destination}")
            with self.connect() as db:
                current = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
                retained_now = db.execute("SELECT original FROM relocation_retained_backups WHERE backup_id=?", (backup_id,)).fetchone()
            if current != row or retained_now != retained:
                raise RigsmithError("Backup destination changed during restore; review it again")
            atomic_write(destination, data)
        else:
            with self.connect() as db:
                current = db.execute("SELECT original, stored, hash FROM backups WHERE id=?", (backup_id,)).fetchone()
                retained_now = db.execute("SELECT original FROM relocation_retained_backups WHERE backup_id=?", (backup_id,)).fetchone()
            if current != row or retained_now != retained:
                raise RigsmithError("Backup destination changed during restore; review it again")
            exclusive_write(destination, data)

    def legacy_plan(self) -> list[dict]:
        from scripts import legacy_installer

        actions = []
        for target in sorted(legacy_installer.TARGETS):
            receipt = legacy_installer.read_receipt(self.home, target)
            for relative, expected in sorted(receipt.items()):
                actual = legacy_installer.current_hash(self.home, relative)
                status = "FORGET" if actual is None else "REMOVE" if actual == expected else "CONFLICT_REMOVE"
                actions.append({"target": target, "path": relative, "status": status, "before": actual})
        return actions

    def apply_legacy(self, plan: list[dict], preserve: set[str]) -> None:
        with self.lock():
            self._apply_legacy(plan, preserve)

    def _apply_legacy(self, plan: list[dict], preserve: set[str]) -> None:
        from scripts import legacy_installer

        if self.legacy_plan() != plan:
            raise RigsmithError("Legacy files changed since the preview")
        for target in sorted(legacy_installer.TARGETS):
            receipt = legacy_installer.read_receipt(self.home, target)
            receipt_path = legacy_installer.receipt_path(self.home, target)
            changed = False
            for action in (item for item in plan if item["target"] == target):
                if f"{target}:{action['path']}" in preserve:
                    continue
                path = legacy_installer.safe_path(self.home, action["path"])
                if legacy_installer.current_hash(self.home, action["path"]) != action["before"]:
                    raise RigsmithError(f"Legacy file changed during cleanup: {path}")
                if path.exists():
                    self.backup(path)
                    if legacy_installer.current_hash(self.home, action["path"]) != action["before"]:
                        raise RigsmithError(f"Legacy file changed while backing it up: {path}")
                    path.unlink()
                receipt.pop(action["path"], None)
                changed = True
            if changed:
                self.backup(receipt_path)
                legacy_installer.write_receipt(self.home, target, receipt, "legacy")

    def deactivate(self, *, native_preview: dict | None = None, accept_incomplete: bool = False) -> dict | None:
        from .native_lifecycle import (apply_release_transition, pending_transition,
                                       plan_release_transition, recover_release_transition)
        from .project_discovery import inspect_fresh_installs
        from .project_removal import pending_project_removal

        with self.lock():
            if pending_project_removal(self):
                raise RigsmithError("A project removal requires recovery before deactivation")
            if inspect_fresh_installs(self):
                raise RigsmithError("A first-install operation needs recovery before deactivation")
            pending = pending_transition(self)
            if pending:
                if not pending["preview"]["deactivate"] or native_preview is not None:
                    raise RigsmithError("Recover the pending native release transition before deactivation")
                results = recover_release_transition(self)
                if pending_transition(self):
                    raise RigsmithError("Native deactivation still requires recovery review")
                return results[-1]
            if not (self.root / "active.json").exists():
                self._deactivate_routers()
                return
            if accept_incomplete and native_preview is None:
                raise RigsmithError("Review the native deactivation preview before accepting incomplete synchronization")
            release_id = self.active()["release"]
            preview = native_preview or plan_release_transition(self, release_id, deactivate=True)
            if native_preview is None and preview.get("role_entries"):
                raise RigsmithError("Review the native role release preview before deactivation")
            if not preview.get("deactivate") or preview.get("release") != release_id:
                raise RigsmithError("Native preview does not match the deactivation request")
            return apply_release_transition(self, preview, accept_incomplete=accept_incomplete)

    def _prepare_deactivate_routers(self) -> list[dict]:
        """Back up and review global router removals before taking the registry lock."""
        with self.connect() as db:
            rows = {row[0]: row[1:] for row in db.execute(
                "SELECT target, original_backup, installed_hash, path FROM integrations")}
            backups = {row[0]: row[1:] for row in db.execute("SELECT id, stored, hash FROM backups")}
        result = []
        seen_paths, seen_files = set(), set()
        for target in ROUTERS:
            record = rows.get(target)
            if record is None:
                continue
            original_backup, installed_hash, recorded_path = record
            path = Path(recorded_path) if recorded_path else self.router_path(target)
            check_path(path.parent, path)
            key = self._path_key(path)
            if key in seen_paths:
                raise RigsmithError(f"Client integrations share a router path: {path}")
            seen_paths.add(key)
            try:
                info = path.lstat()
            except FileNotFoundError:
                result.append({"target": target, "path": str(path), "record": record,
                               "before": None, "identity": None, "action": "forget", "backup": None,
                               "after": None})
                continue
            if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or info.st_nlink != 1 or not info.st_ino):
                raise RigsmithError(f"Client instruction path is not a safe regular file: {path}")
            identity = (info.st_dev, info.st_ino)
            if identity in seen_files:
                raise RigsmithError(f"Client integrations share a router file: {path}")
            seen_files.add(identity)
            data = path.read_bytes()
            text = data.decode("utf-8")
            if START not in text and END not in text:
                result.append({"target": target, "path": str(path), "record": record,
                               "before": digest(data), "identity": [str(info.st_dev), str(info.st_ino)],
                               "action": "forget", "backup": None, "after": data})
                continue
            if START not in text or END not in text:
                raise RigsmithError(f"Invalid Rigsmith router markers: {path}")
            backup = self.backup(path)
            current = path.lstat()
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino) or path.read_bytes() != data:
                raise RigsmithError(f"Client instructions changed while backing them up: {path}")
            if digest(data) == installed_hash and original_backup:
                original = backups.get(original_backup)
                if not original:
                    raise RigsmithError("Original global instructions backup is missing")
                if self._backup_integrity_error(original[0], original[1], str(path)):
                    raise RigsmithError("Original global instructions backup failed verification")
                restored = Path(original[0]).read_bytes()
                if digest(restored) != original[1]:
                    raise RigsmithError("Original global instructions backup failed verification")
                action, after = "write", restored
            elif digest(data) == installed_hash and not original_backup:
                action, after = "remove", None
            else:
                begin = text.index(START)
                end = text.index(END, begin) + len(END)
                action, after = "write", (text[:begin] + text[end:]).encode("utf-8")
            result.append({"target": target, "path": str(path), "record": record,
                           "before": digest(data), "identity": [str(info.st_dev), str(info.st_ino)],
                           "action": action, "backup": backup, "after": after})
        return result

    def _deactivate_routers(self, *, _db=None, _prepared: list[dict] | None = None) -> None:
        from rigsmith.cli import unregister_path

        if _db is None:
            for target in ROUTERS:
                self.remove_router(target)
        else:
            if _prepared is None:
                raise RigsmithError("Reviewed router removals are unavailable")
            for item in _prepared:
                target = item["target"]
                current = _db.execute("SELECT original_backup, installed_hash, path FROM integrations WHERE target=?",
                                      (target,)).fetchone()
                if current != item["record"]:
                    raise RigsmithError(f"Client integration changed before deactivation: {target}")
                path = Path(item["path"])
                check_path(path.parent, path)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    info = None
                if item["before"] is None:
                    if info is not None:
                        raise RigsmithError(f"Client instructions appeared before deactivation: {path}")
                elif (info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                      or getattr(info, "st_file_attributes", 0) & 0x400
                      or [str(info.st_dev), str(info.st_ino)] != item["identity"]
                      or digest(path.read_bytes()) != item["before"]):
                    raise RigsmithError(f"Client instructions changed before deactivation: {path}")
                if item["backup"] is not None:
                    backup = _db.execute("SELECT original, stored, hash FROM backups WHERE id=?",
                                         (item["backup"],)).fetchone()
                    if (not backup or backup[0] != str(path) or backup[2] != item["before"]
                            or self._backup_integrity_error(backup[1], backup[2], backup[0])):
                        raise RigsmithError(f"Client instructions backup changed before deactivation: {path}")
                if item["action"] == "remove":
                    path.unlink()
                elif item["action"] == "write":
                    atomic_write(path, item["after"])
                elif item["action"] != "forget":
                    raise RigsmithError("Invalid reviewed client router action")
                if _db.execute("DELETE FROM integrations WHERE target=?", (target,)).rowcount != 1:
                    raise RigsmithError(f"Client integration changed during deactivation: {target}")
        unregister_path(self)
