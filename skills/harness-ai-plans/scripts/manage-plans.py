#!/usr/bin/env python3
"""Inspect and manage project-local AI plans.

This script uses only the Python standard library. Guarded initialization and
transaction-backed status updates, migration and cleanup target Windows NTFS.
Other platforms reject mutations.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack, contextmanager, nullcontext
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import stat
import sys
import uuid
from urllib.parse import quote, unquote

from _plan_guards import (RigsmithError, create_file_guarded, guard_existing_directory,
                          guard_owned_file, read_scanned_windows_file, rename_guarded_file_no_replace)
from _windows_transactions import WindowsTransaction


class Invalid(ValueError):
    """Invalid input or unsafe state; no mutation was performed."""


class InvalidManifest(Invalid):
    """A present manifest failed validation."""


class AmbiguousMaster(Invalid):
    """No unique recognized legacy master is available."""


class UnsafePath(Invalid):
    """A path cannot be safely traversed."""


class ReportedFailure(OSError):
    """An operation failed with a structured result."""

    def __init__(self, message: str, result: dict):
        super().__init__(message)
        self.result = result


class PartialFailure(ReportedFailure):
    """A mutation needs explicit recovery review."""


ID = re.compile(r"([0-9]{8})-([a-z0-9]+(?:-[a-z0-9]+)*)-([a-z0-9]+)\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
STATUSES = ("pending", "in_progress", "suspended", "complete", "unknown")
MANIFEST_FIELDS = {"schema_version", "id", "created", "status", "overarching_plan", "completion_fingerprint"}
DEFAULTS = Path(__file__).resolve().parent.parent / "references" / "defaults.json"
LOCK = ".rigsmith-plan.lock"
LOCK_PREFIX = ".rigsmith-plan-lock-"
CLEANUP_RECOVERY_PREFIX = ".rigsmith-cleanup-recovery-"
MIGRATION_RECOVERY_PREFIX = ".rigsmith-migration-recovery-"
FORWARDER = b"<!-- rigsmith-plan-forwarder -->\n\n[Plan](PLAN.md)\n"


def require_status(value: object, plan_id: str, field: str) -> None:
    if not isinstance(value, str) or value not in STATUSES:
        raise Invalid(f"{plan_id}/plan.json {field} must be one of: {', '.join(STATUSES)}")


def check_update_inputs(plan_id: str, status: str, expected: str, fingerprint: str) -> None:
    require_status(status, plan_id, "status")
    require_status(expected, plan_id, "expected status")
    if not isinstance(fingerprint, str) or not SHA256.fullmatch(fingerprint):
        raise Invalid(f"{plan_id}: expected manifest fingerprint must be a lowercase SHA-256")


def unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise Invalid(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def parse_decimal_integer(value: str) -> int:
    """Parse decimal digits in bounded chunks without changing interpreter limits."""
    negative = value.startswith("-")
    digits = value[1:] if value.startswith(("-", "+")) else value
    number = 0
    for start in range(0, len(digits), 9):
        chunk = digits[start:start + 9]
        number = number * (10 ** len(chunk)) + int(chunk)
    return -number if negative else number


def decimal_integer(value: int) -> str:
    """Format an integer without changing Python's process-wide digit limit."""
    negative = value < 0
    number = -value if negative else value
    chunks = []
    while number >= 1_000_000_000:
        number, remainder = divmod(number, 1_000_000_000)
        chunks.append(f"{remainder:09d}")
    return ("-" if negative else "") + str(number) + "".join(reversed(chunks))


def canonical_json(value: object) -> str:
    """Encode JSON deterministically, including integers beyond Python's digit limit."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return decimal_integer(value)
    if isinstance(value, (str, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    if isinstance(value, list):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return "{" + ",".join(canonical_json(key) + ":" + canonical_json(value[key]) for key in sorted(value)) + "}"
    raise Invalid("unsupported JSON value")


def load_json(data: bytes) -> object:
    try:
        parsed = json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_object,
                            parse_int=parse_decimal_integer,
                            parse_constant=lambda value: (_ for _ in ()).throw(Invalid(f"invalid JSON value: {value}")))
        pending = [parsed]
        while pending:
            value = pending.pop()
            if isinstance(value, str):
                value.encode("utf-8")
            elif isinstance(value, dict):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, float) and not math.isfinite(value):
                raise Invalid("non-finite JSON number")
        return parsed
    except Invalid:
        raise
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise Invalid(f"invalid UTF-8 JSON: {exc}") from exc


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def same_json(left: object, right: object) -> bool:
    """Compare reviewed JSON without Python's bool/int or int/float coercions."""
    try:
        return canonical_json(left) == canonical_json(right)
    except (RecursionError, ValueError) as exc:
        raise Invalid("invalid or excessively nested reviewed JSON") from exc


def check_entry(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise UnsafePath(f"link or reparse point: {path}")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise UnsafePath(f"special filesystem entry: {path}")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise UnsafePath(f"hard-linked file: {path}")
    return info


def check_components(path: Path) -> None:
    """Reject existing linklike components, including ancestors of the root."""
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        try:
            info = check_entry(current)
        except FileNotFoundError:
            break
        if current != path and not stat.S_ISDIR(info.st_mode):
            raise Invalid(f"not a directory: {current}")


def linux_mount_points() -> set[Path]:
    """Read the calling Linux mount namespace, including same-device bind mounts."""
    if not sys.platform.startswith("linux"):
        return set()
    try:
        data = Path("/proc/self/mountinfo").read_bytes()
        mounts = set()
        for line in data.splitlines():
            fields = line.split(b" ")
            if len(fields) < 10 or b"-" not in fields[6:]:
                raise ValueError("invalid mountinfo record")
            encoded = fields[4]
            if re.search(rb"\\(?![0-7]{3})", encoded):
                raise ValueError("invalid mountinfo path escape")
            decoded = re.sub(rb"\\([0-7]{3})", lambda match: bytes((int(match.group(1), 8),)), encoded)
            path = Path(os.fsdecode(decoded))
            if not path.is_absolute():
                raise ValueError("invalid mountinfo path")
            mounts.add(path)
        if not mounts:
            raise ValueError("empty mount table")
        return mounts
    except (OSError, ValueError) as exc:
        raise UnsafePath("Linux mount information is unavailable or invalid") from exc


def safe_relative(value: object, *, component: bool = False) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value or ":" in value:
        raise Invalid("invalid relative path")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts) or (component and len(parts) != 1):
        raise Invalid("invalid relative path")
    if any(part.endswith((".", " ")) for part in parts):
        raise Invalid("unsafe path component")
    if os.name == "nt" and any(
        any(ord(char) < 32 or char in '<>"|?*' for char in part)
        or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.I)
        for part in parts
    ):
        raise Invalid("unsafe Windows path component")
    return value


def plan_date(plan_id: str) -> dt.date:
    match = ID.fullmatch(plan_id)
    if not match:
        raise Invalid("invalid plan id")
    try:
        date = dt.datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError as exc:
        raise Invalid("invalid plan date") from exc
    if date > dt.date.today():
        raise Invalid("future plan date")
    return date


def parse_days(value: str) -> int:
    if not re.fullmatch(r"\+?[0-9]+", value):
        raise argparse.ArgumentTypeError("days must be a nonnegative whole integer")
    return parse_decimal_integer(value)


def validate_config(config: object, defaults: dict) -> dict:
    if not isinstance(config, dict) or set(config) - set(defaults):
        raise Invalid("invalid or unknown configuration fields")
    merged = {**defaults, **config}
    if type(merged["schema_version"]) is not int or merged["schema_version"] != 1:
        raise Invalid("unsupported configuration schema")
    safe_relative(merged["plans_dir"])
    if merged["default_format"] not in ("human-readable", "ai-friendly"):
        raise Invalid("invalid default format")
    marker = merged["ai_friendly_marker"]
    if not isinstance(marker, str) or not marker.strip() or "\n" in marker or "\r" in marker:
        raise Invalid("invalid marker")
    basename = safe_relative(merged["overarching_plan_basename"], component=True)
    if "." in basename:
        raise Invalid("invalid master basename")
    for key in ("sequence_increment", "max_stalled_attempts"):
        if type(merged[key]) is not int or merged[key] < 1:
            raise Invalid(f"invalid {key}")
    for key in ("track_progress", "include_goal_summary"):
        if type(merged[key]) is not bool:
            raise Invalid(f"invalid {key}")
    if merged["handoff_policy"] not in ("when-needed", "always") or merged["suspension_scope"] not in ("plan", "affected-branch"):
        raise Invalid("invalid policy")
    return merged


def scope(project_arg: str, override: str | None) -> tuple[Path, Path, dict, str]:
    project = Path(os.path.abspath(os.path.expanduser(project_arg)))
    check_components(project)
    mounts = linux_mount_points()
    if project in mounts:
        raise UnsafePath("project root is a mount point")
    if not project.is_dir():
        raise Invalid("project root is not a directory")
    defaults = load_json(read_scanned_file(DEFAULTS, check_entry(DEFAULTS)))
    modern = project / ".rigsmith" / "config" / "ai-plans.json"
    legacy = project / ".ai-harness" / "config" / "ai-plans.json"
    check_components(modern)
    check_components(legacy)
    config_file = modern if modern.exists() else legacy
    config = load_json(read_scanned_file(config_file, check_entry(config_file))) if config_file.exists() else {}
    settings = validate_config(config, defaults)
    if override is not None:
        settings["plans_dir"] = safe_relative(override)
    plans = project.joinpath(*PurePosixPath(settings["plans_dir"]).parts)
    check_components(plans)
    if plans in mounts:
        raise UnsafePath("plans root is a mount point")
    fingerprint = sha(canonical_json(settings).encode("utf-8"))
    return project, plans, settings, fingerprint


def inventory_tree(root: Path) -> list[tuple[str, Path, os.stat_result]]:
    root_info = check_entry(root)
    if not stat.S_ISDIR(root_info.st_mode):
        raise Invalid("plan is not a directory")
    mounts = linux_mount_points()
    if root in mounts:
        raise UnsafePath(f"mount at plan root: {root}")
    result = []

    def visit(folder: Path, expected: os.stat_result) -> None:
        guard = guard_existing_directory(folder) if os.name == "nt" else nullcontext()
        with guard as held:
            if held is not None and held["identity"] != windows_stat_identity(expected):
                raise UnsafePath(f"scanned directory identity changed: {folder}")
            with os.scandir(folder) as entries:
                children = sorted(entries, key=lambda entry: entry.name.encode("utf-8"))
            for entry in children:
                path = Path(entry.path)
                info = check_entry(path)
                if path in mounts or info.st_dev != root_info.st_dev or (stat.S_ISDIR(info.st_mode) and os.path.ismount(path)):
                    raise UnsafePath(f"mount within plan: {path}")
                relative = path.relative_to(root).as_posix()
                try:
                    safe_relative(relative)
                except Invalid as exc:
                    raise UnsafePath(f"unsafe plan entry: {relative}") from exc
                result.append((relative, path, info))
                if stat.S_ISDIR(info.st_mode):
                    visit(path, info)
            if held is not None:
                held["verify"]()

    try:
        visit(root, root_info)
    except RigsmithError as exc:
        raise UnsafePath(str(exc)) from exc
    return sorted(result, key=lambda entry: entry[0].encode("utf-8"))


def list_directory(folder: Path) -> list[Path]:
    expected = check_entry(folder)
    if not stat.S_ISDIR(expected.st_mode):
        raise UnsafePath(f"not a directory: {folder}")
    if os.name != "nt":
        return list(folder.iterdir())
    try:
        with guard_existing_directory(folder) as held:
            if held["identity"] != windows_stat_identity(expected):
                raise UnsafePath(f"scanned directory identity changed: {folder}")
            entries = list(folder.iterdir())
            held["verify"]()
            return entries
    except RigsmithError as exc:
        raise UnsafePath(str(exc)) from exc


def is_forwarder_bytes(data: bytes) -> bool:
    text = data.decode("utf-8-sig").replace("\r\n", "\n")
    return bool(re.fullmatch(r"<!-- rigsmith-plan-forwarder -->\n\s*\[[^]\n]+\]\(PLAN\.md\)\s*", text))


def is_indented_code(line: str) -> bool:
    return bool(re.match(r"^(?: {4}| {0,3}\t)", line))


def read_scanned_file(path: Path, info: os.stat_result) -> bytes:
    """Read a scanned entry using the available platform guard."""
    try:
        return read_scanned_windows_file(path, info) if os.name == "nt" else path.read_bytes()
    except RigsmithError as exc:
        raise UnsafePath(str(exc)) from exc


def verify_inventory(folder: Path, expected: list[tuple[str, Path, os.stat_result]]) -> None:
    def signature(entries):
        return [(relative, stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                for relative, _, info in entries]

    if signature(inventory_tree(folder)) != signature(expected):
        raise UnsafePath("scanned plan inventory changed")


def completion_fingerprint(entries: list[tuple[str, Path, os.stat_result]]) -> str:
    lines = bytearray()
    has_plan = any(relative == "PLAN.md" and stat.S_ISREG(info.st_mode) for relative, _, info in entries)
    for relative, path, info in entries:
        if not stat.S_ISREG(info.st_mode) or path.suffix.lower() != ".md":
            continue
        if path.name.startswith((".rigsmith-tmp-", ".rigsmith-backup-")):
            continue
        data = read_scanned_file(path, info)
        if relative == "README.md" and has_plan:
            try:
                if is_forwarder_bytes(data):
                    continue
            except UnicodeError as exc:
                raise Invalid(f"invalid UTF-8 Markdown: {path}") from exc
        lines.extend(base64.b64encode(relative.encode("utf-8")) + b" " + sha(data).encode("ascii") + b"\n")
    return sha(lines)


def parse_manifest(raw: bytes, folder: Path, entries=None) -> dict:
    try:
        data = load_json(raw)
    except Invalid as exc:
        if str(exc) == "duplicate JSON field: status":
            raise Invalid(f"{folder.name}/plan.json duplicate JSON field: status. Use one of: {', '.join(STATUSES)}") from exc
        raise
    return validate_manifest(data, folder, entries)


def validate_manifest(data: object, folder: Path, entries: list[tuple[str, Path, os.stat_result]] | None = None) -> dict:
    if isinstance(data, dict):
        require_status(data.get("status"), folder.name, "status")
    if not isinstance(data, dict) or set(data) != MANIFEST_FIELDS:
        raise Invalid("manifest fields do not match version 1")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise Invalid("unsupported manifest schema")
    if not isinstance(data["id"], str) or data["id"] != folder.name:
        raise Invalid("manifest ID does not match directory")
    created = plan_date(data["id"])
    if data["created"] != created.isoformat():
        raise Invalid("manifest creation date does not match ID")
    master = safe_relative(data["overarching_plan"], component=True)
    if not master.endswith(".md"):
        raise Invalid("master must be Markdown")
    if entries is None:
        try:
            info = check_entry(folder / master)
        except FileNotFoundError as exc:
            raise Invalid("manifest master is missing") from exc
    else:
        info = next((item[2] for item in entries if item[0] == master), None)
        if info is None:
            raise Invalid("manifest master is missing")
    forwarder = False
    if stat.S_ISREG(info.st_mode) and master == "README.md":
        try:
            forwarder = is_forwarder_bytes(read_scanned_file(folder / master, info))
        except UnicodeError as exc:
            raise Invalid(f"invalid UTF-8 Markdown: {folder / master}") from exc
    if not stat.S_ISREG(info.st_mode) or forwarder:
        raise Invalid("manifest master is not a regular master file")
    fingerprint = data["completion_fingerprint"]
    if data["status"] == "complete":
        if not isinstance(fingerprint, str) or not SHA256.fullmatch(fingerprint):
            raise Invalid("complete manifest needs a fingerprint")
    elif fingerprint is not None:
        raise Invalid("non-complete manifest must not have a fingerprint")
    return data


def legacy_record(folder: Path, entries: list[tuple[str, Path, os.stat_result]]) -> dict:
    names = {relative for relative, _, info in entries if "/" not in relative and stat.S_ISREG(info.st_mode)}
    markdown = {}
    for relative, path, info in entries:
        if stat.S_ISREG(info.st_mode) and path.suffix.lower() == ".md":
            try:
                markdown[relative] = read_scanned_file(path, info).decode("utf-8-sig")
            except UnicodeError as exc:
                raise Invalid(f"invalid UTF-8 Markdown: {relative}") from exc
    candidates = [name for name in ("PLAN.md", "README.md") if name in names and
                  (name != "README.md" or not is_forwarder_bytes(markdown[name].encode("utf-8")))]
    # A custom master is recognized only from a sub-plan's explicit master link
    # and plan-like headings, rather than from an arbitrary Markdown document.
    linked_masters = set()
    for relative, path, info in entries:
        if not stat.S_ISREG(info.st_mode) or path.suffix.lower() != ".md":
            continue
        lines = markdown[relative].splitlines()
        fenced = False
        for line in lines:
            if is_indented_code(line):
                continue
            if re.match(r"^\s*(```|~~~)", line):
                fenced = not fenced
                continue
            if fenced or line.lstrip().startswith(">"):
                continue
            match = re.match(r"^\s*(?:Overarching plan|Plan):\s*\[[^]]+\]\(([^)\s]+)\)", line, re.I)
            if not match:
                continue
            target = match.group(1).split("#", 1)[0]
            if not target or ":" in target or "\\" in target or target.startswith("/"):
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), target))
            if resolved in names and resolved not in ("PLAN.md", "README.md") and resolved.endswith(".md"):
                linked_masters.add(resolved)
    for name in sorted(linked_masters):
        text = markdown[name]
        if re.search(r"(?im)^\s*(?:#{1,2}\s+)?Objectives\b", text) and re.search(r"(?im)^\s*(?:#{1,2}\s+)?(?:Authorized\s+)?Scope\b", text):
            candidates.append(name)
    if len(candidates) != 1:
        raise AmbiguousMaster("ambiguous or unrecognized legacy master")
    master = candidates[0]
    lines = markdown[master].splitlines()
    status_values = []
    created_values = []
    fence = None
    for number, line in enumerate(lines, 1):
        if is_indented_code(line):
            continue
        marker = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})", line)
        if marker and (fence is None or (marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence))):
            fence = None if fence else marker.group(1)
            continue
        if fence or line.lstrip().startswith(">"):
            continue
        if re.match(r"^[ \t]*##\s", line):
            break
        match = re.fullmatch(r"\s*Status:\s*(pending|in[ _-]progress|suspended|complete|completed)\s*", line, re.I)
        if match:
            value = match.group(1).lower().replace("-", "_").replace(" ", "_")
            status_values.append(("complete" if value == "completed" else value, number))
        elif completion := re.match(r"\s*(?:Status|Verification):\s*Complete (?:as of (\d{4}-\d{2}-\d{2})|\(owner-confirmed on (\d{4}-\d{2}-\d{2})\))(?=\s|[.,:;]|$)", line, re.I):
            conflicting = re.search(r"\b(?:not\s+(?:yet\s+)?complet(?:e|ed)|incomplete|unfinished|pending|suspended|reopen(?:ed)?|in[ _-]progress)\b", line[completion.end():], re.I)
            try:
                completion_date = dt.date.fromisoformat(completion.group(1) or completion.group(2))
            except ValueError:
                status_values.append(("unknown", number))
            else:
                status_values.append(("complete" if completion_date <= dt.date.today() and not conflicting else "unknown", number))
        elif re.match(r"\s*Status\s*:", line, re.I):
            status_values.append(("unknown", number))
        match = re.fullmatch(r"\s*Created:\s*(\d{4}-\d{2}-\d{2})\.?\s*", line, re.I)
        if match:
            created_values.append(match.group(1))
        elif re.match(r"\s*Created\s*:", line, re.I):
            raise Invalid("invalid legacy creation date")
    created = plan_date(folder.name).isoformat()
    if any(value != created for value in created_values) or len(set(created_values)) > 1:
        raise Invalid("legacy creation date conflicts with ID")
    status = status_values[0][0] if len(status_values) == 1 else "unknown"
    return {"schema_version": 1, "id": folder.name, "created": created, "status": status,
            "overarching_plan": master, "completion_fingerprint": None,
            "status_evidence": f"line {status_values[0][1]}" if len(status_values) == 1 else "missing or ambiguous top-level status"}


def inspect_one(folder: Path, entries: list[tuple[str, Path, os.stat_result]] | None = None) -> dict:
    plan_date(folder.name)
    if entries is None:
        entries = inventory_tree(folder)
    manifest_path = folder / "plan.json"
    manifest_entry = next((item for item in entries if item[0] == "plan.json"), None)
    if manifest_entry is not None:
        try:
            if not stat.S_ISREG(manifest_entry[2].st_mode):
                raise Invalid("manifest is not a regular file")
            manifest_bytes = read_scanned_file(manifest_path, manifest_entry[2])
            manifest = parse_manifest(manifest_bytes, folder, entries)
        except Invalid as exc:
            raise InvalidManifest(str(exc)) from exc
        source = "manifest"
        fingerprint = sha(manifest_bytes)
        stale = manifest["status"] == "complete" and manifest["completion_fingerprint"] != completion_fingerprint(entries)
    else:
        manifest = legacy_record(folder, entries)
        source = "legacy"
        fingerprint = None
        stale = False
    verify_inventory(folder, entries)
    return {"id": folder.name, "metadata_source": source, "manifest": manifest,
            "manifest_fingerprint": fingerprint, "stale_completion": stale,
            "migration_needed": source == "legacy" or manifest["overarching_plan"] == "README.md"}


def skipped_reason(error: Exception) -> str:
    if isinstance(error, InvalidManifest):
        return "invalid_manifest"
    if isinstance(error, AmbiguousMaster):
        return "ambiguous_master"
    return "unsafe_path" if isinstance(error, (UnsafePath, OSError)) else "invalid_plan"


def inspect(project: Path, plans: Path, fingerprint: str, plan_id: str | None) -> dict:
    records, skipped = [], []
    if plan_id:
        plan_date(plan_id)
    if plans.exists():
        if not plans.is_dir():
            raise Invalid("plans root is not a directory")
        candidates = [plans / plan_id] if plan_id else sorted(list_directory(plans), key=lambda p: p.name.encode("utf-8"))
        for folder in candidates:
            if not ID.fullmatch(folder.name):
                continue
            try:
                records.append(inspect_one(folder))
            except (Invalid, OSError) as exc:
                skipped.append({"id": folder.name, "reason": skipped_reason(exc), "detail": str(exc)})
    return {"schema_version": 1, "operation": "inspect", "project_root": project.as_posix(),
            "plans_root": plans.as_posix(), "config_fingerprint": fingerprint, "plans": records, "skipped": skipped}


def identity(info: os.stat_result) -> str:
    return f"stat-v1:{info.st_dev}:{info.st_ino}"


def windows_stat_identity(info: os.stat_result) -> tuple[int, int, int]:
    if info.st_ino <= 0 or info.st_ino >= 1 << 64:
        raise Invalid("filesystem identity is unavailable or unsupported")
    return info.st_dev & 0xffffffff, info.st_ino >> 32, info.st_ino & 0xffffffff


@contextmanager
def global_plan_lock(plans: Path, plan_id: str, operation: str = "plan"):
    """Serialize a plan while keeping the lock outside its removable tree."""
    if os.name != "nt":
        raise Invalid("guarded plan locks are unavailable on this platform")
    plan_date(plan_id)
    name = LOCK_PREFIX + plan_id
    data = ("rigsmith-plan-lock-v1 " + uuid.uuid4().hex + "\n").encode("ascii")
    try:
        with guard_existing_directory(plans, allow_create=True) as parent:
            if any(path.name.startswith(MIGRATION_RECOVERY_PREFIX + plan_id + "-") for path in list_directory(plans)):
                raise Invalid("unresolved migration recovery requires review")
            try:
                with create_file_guarded(parent, name, data) as held:
                    body_error = None
                    try:
                        yield
                    except Exception as exc:
                        body_error = exc
                        raise
                    finally:
                        try:
                            held["delete"]()
                        except Exception as exc:
                            recovery = [f"{name}"]
                            if isinstance(body_error, PartialFailure):
                                recovery.extend(body_error.result["results"][0].get("recovery", []))
                            detail = f"plan lock cleanup failed: {exc}"
                            if body_error is not None:
                                detail += f"; operation error: {body_error}"
                            result = {"schema_version": 1, "operation": operation, "approved_ids": [plan_id],
                                      "results": [{"id": plan_id, "status": "partial", "reason": "recovery_required",
                                                   "detail": detail, "affected_paths": ([plan_id] if operation in {"cleanup", "migrate"} else ["plan.json"]) if body_error is None else [],
                                                   "recovery": recovery}], "totals": {"partial": 1}}
                            raise PartialFailure(detail, result) from exc
            except (FileExistsError, PermissionError) as exc:
                if os.path.lexists(plans / name):
                    raise Invalid("plan lock or recovery state exists") from exc
                raise
    except RigsmithError as exc:
        raise Invalid(str(exc)) from exc


@contextmanager
def frozen_markdown(folder: Path, parent: dict):
    """Hold every Markdown file while capturing and checking its inventory."""
    entries = inventory_tree(folder)
    markdown = [(relative, path, info) for relative, path, info in entries
                if stat.S_ISREG(info.st_mode) and path.suffix.lower() == ".md"]
    snapshots = {relative: read_scanned_file(path, info) for relative, path, info in markdown}
    expected = {relative: (windows_stat_identity(info), sha(snapshots[relative]))
                for relative, _, info in markdown}
    has_plan = any(relative == "PLAN.md" for relative, _, _ in markdown)
    try:
        excluded = {relative for relative, path, _ in markdown
                    if (relative == "README.md" and has_plan and is_forwarder_bytes(snapshots[relative]))
                    or path.name.startswith((".rigsmith-tmp-", ".rigsmith-backup-"))}
    except UnicodeError as exc:
        raise Invalid("invalid UTF-8 forwarding README") from exc
    with ExitStack() as stack:
        directories = {folder: parent}
        held = {}
        for relative, path, _ in markdown:
            directory = path.parent
            if directory not in directories:
                directories[directory] = stack.enter_context(guard_existing_directory(directory))
            file_guard = stack.enter_context(guard_owned_file(directories[directory], path.name, expected[relative][1]))
            if file_guard["identity"] != expected[relative][0]:
                raise Invalid("Markdown file identity changed")
            held[relative] = file_guard

        def verify() -> None:
            current = [(relative, path, info) for relative, path, info in inventory_tree(folder)
                       if stat.S_ISREG(info.st_mode) and path.suffix.lower() == ".md"]
            if [relative for relative, _, _ in current] != [relative for relative, _, _ in markdown]:
                raise Invalid("Markdown inventory changed")
            for relative, _, info in current:
                if windows_stat_identity(info) != expected[relative][0]:
                    raise Invalid("Markdown file identity changed")
                held[relative]["verify"]()

        verify()
        lines = bytearray()
        for relative, _, _ in markdown:
            if relative not in excluded:
                lines.extend(base64.b64encode(relative.encode("utf-8")) + b" " + expected[relative][1].encode("ascii") + b"\n")
        yield sha(lines), verify


def tree_summary(folder: Path, entries: list[tuple[str, Path, os.stat_result]] | None = None) -> tuple[list[dict], str, str]:
    root = check_entry(folder)
    if entries is None:
        entries = inventory_tree(folder)
    contents = []
    hashes = {}
    for relative, path, info in entries:
        kind = "directory" if stat.S_ISDIR(info.st_mode) else "file"
        contents.append({"path": relative, "type": kind})
        if kind == "file":
            data = read_scanned_file(path, info)
            hashes[relative] = sha(data)
        else:
            hashes[relative] = "-"
    verify_inventory(folder, entries)
    if identity(check_entry(folder)) != identity(root):
        raise UnsafePath("scanned plan directory changed")
    return contents, tree_fingerprint(entries, hashes), identity(root)


def tree_fingerprint(entries: list[tuple[str, Path, os.stat_result]], hashes: dict[str, str]) -> str:
    digest_lines = bytearray()
    for relative, _, info in entries:
        kind = "directory" if stat.S_ISDIR(info.st_mode) else "file"
        fields = (base64.b64encode(relative.encode("utf-8")).decode("ascii"), kind,
                  str(info.st_dev), str(info.st_ino), str(info.st_size), str(info.st_mtime_ns), hashes[relative])
        digest_lines.extend((" ".join(fields) + "\n").encode("ascii"))
    return sha(digest_lines)


def cleanup_preview(project: Path, plans: Path, config_fingerprint: str, mode: str,
                    days: int | None, excluded: list[str]) -> dict:
    if mode == "age":
        if days is None or days < 0:
            raise Invalid("age mode requires nonnegative days")
    elif mode == "completed":
        if days is not None:
            raise Invalid("completed mode does not accept days")
    else:
        raise Invalid("cleanup mode is required")
    for plan_id in excluded:
        plan_date(plan_id)
    if len(set(excluded)) != len(excluded):
        raise Invalid("duplicate exclusion")
    excluded = sorted(excluded)
    today = dt.date.today()
    candidates, skipped = [], []
    root_identity = identity(check_entry(plans)) if plans.exists() else None
    if plans.exists():
        if not plans.is_dir():
            raise Invalid("plans root is not a directory")
        if any(path.name.startswith(CLEANUP_RECOVERY_PREFIX) for path in list_directory(plans)):
            raise Invalid("unresolved cleanup recovery requires review")
        for folder in sorted(list_directory(plans), key=lambda p: p.name.encode("utf-8")):
            if not ID.fullmatch(folder.name):
                continue
            try:
                if folder.name in excluded:
                    skipped.append({"id": folder.name, "path": folder.name, "reason": "protected", "detail": "excluded by caller"})
                    continue
                if not stat.S_ISDIR(check_entry(folder).st_mode):
                    raise Invalid("plan is not a directory")
                if os.path.lexists(folder / LOCK) or os.path.lexists(plans / (LOCK_PREFIX + folder.name)):
                    skipped.append({"id": folder.name, "path": folder.name, "reason": "locked", "detail": "plan lock or recovery state exists"})
                    continue
                if any(p.name.startswith(MIGRATION_RECOVERY_PREFIX + folder.name + "-") for p in list_directory(plans)):
                    skipped.append({"id": folder.name, "path": folder.name, "reason": "recovery_required", "detail": "unresolved migration recovery"})
                    continue
                if folder.is_dir() and any(p.name.startswith((".rigsmith-tmp-", ".rigsmith-backup-", ".rigsmith-recovery-")) for p in list_directory(folder)):
                    skipped.append({"id": folder.name, "path": folder.name, "reason": "recovery_required", "detail": "unresolved plan recovery files"})
                    continue
                entries = inventory_tree(folder)
                record = inspect_one(folder, entries)
                manifest = record["manifest"]
                age = (today - plan_date(folder.name)).days
                status = manifest["status"]
                if mode == "completed" and (status != "complete" or record["stale_completion"]):
                    reason = "stale_completion" if record["stale_completion"] else "unknown_status" if status == "unknown" else "incomplete"
                    skipped.append({"id": folder.name, "path": folder.name, "reason": reason, "detail": status})
                    continue
                if mode == "age" and age < days:
                    skipped.append({"id": folder.name, "path": folder.name, "reason": "below_threshold", "detail": str(age)})
                    continue
                contents, fingerprint, plan_identity = tree_summary(folder, entries)
                warnings = []
                if status != "complete":
                    warnings.append("unfinished_or_unknown")
                if record["stale_completion"]:
                    warnings.append("stale_completion")
                candidates.append({"id": folder.name, "path": folder.name, "metadata_source": record["metadata_source"],
                                   "overarching_plan": manifest["overarching_plan"], "created": manifest["created"],
                                   "status": status, "age_days": age,
                                   "reason": "status_complete" if mode == "completed" else "age_threshold_met",
                                   "warnings": warnings, "contents": contents,
                                   "tree_fingerprint": fingerprint, "identity": plan_identity})
            except (Invalid, OSError) as exc:
                skipped.append({"id": folder.name, "path": folder.name, "reason": skipped_reason(exc), "detail": str(exc)})
    return {"schema_version": 1, "operation": "cleanup", "project_root": project.as_posix(),
            "plans_root": plans.as_posix(), "config_fingerprint": config_fingerprint,
            "root_identity": root_identity, "mode": mode, "days": days,
            "evaluated_on": today.isoformat(), "exclude_plan_ids": excluded,
            "candidates": candidates, "skipped": skipped,
            "totals": {"candidates": len(candidates), "skipped": len(skipped)}}


def rewrite_master_links(text: str, relative: str, old_master: str, target_master: str,
                         changes: list[dict] | None = None) -> str:
    """Rewrite inline and reference destinations resolving to the old master."""
    link = re.compile(r"(?<=\]\()(<[^>\r\n]+>|[^\s)]+)")
    reference = re.compile(r"^([ \t]{0,3}\[[^]\r\n]+\]:[ \t]*)(<[^>\r\n]+>|[^\s]+)")
    fence = None
    result = []

    def destination(value: str) -> str:
        angled = value.startswith("<") and value.endswith(">")
        inner = value[1:-1] if angled else value
        match = re.fullmatch(r"([^?#]*)([?#].*)?", inner)
        if not match:
            return value
        path, suffix = match.group(1), match.group(2) or ""
        if not path or ":" in path or "\\" in path or path.startswith("/"):
            return value
        decoded = unquote(path)
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), decoded))
        same = resolved.casefold() == old_master.casefold() if os.name == "nt" else resolved == old_master
        if not same:
            return value
        replacement = quote(posixpath.relpath(target_master, posixpath.dirname(relative) or "."), safe="/._-~") + suffix
        replacement = "<" + replacement + ">" if angled else replacement
        if changes is not None and replacement != value:
            changes.append({"path": relative, "before": value, "after": replacement})
        return replacement

    for line in text.splitlines(keepends=True):
        if is_indented_code(line):
            result.append(line)
            continue
        marker = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})", line)
        if marker and (fence is None or (marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence))):
            fence = None if fence else marker.group(1)
            result.append(line)
            continue
        if fence:
            result.append(line)
            continue
        fragments = re.split(r"(`+[^`]*`+)", line)
        for index in range(0, len(fragments), 2):
            fragments[index] = link.sub(lambda match: destination(match.group(1)), fragments[index])
        rewritten = "".join(fragments)
        rewritten = reference.sub(lambda match: match.group(1) + destination(match.group(2)), rewritten, count=1)
        result.append(rewritten)
    return "".join(result)


def unsupported_master_links(text: str, relative: str, old_master: str) -> bool:
    """Conservatively flag remaining relative master links outside examples."""
    fence = None
    for line in text.splitlines():
        if is_indented_code(line):
            continue
        marker = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})", line)
        if marker and (fence is None or (marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence))):
            fence = None if fence else marker.group(1)
            continue
        if fence:
            continue
        outside_code = "".join(re.split(r"(`+[^`]*`+)", line)[::2])
        destinations = re.findall(r"\]\(([^\s]+)|^[ \t]{0,3}\[[^]]+\]:[ \t]*([^\s]+)", outside_code)
        for inline, reference in destinations:
            value = (inline or reference).strip("<>").rstrip(")")
            path = re.split(r"[?#]", value, maxsplit=1)[0]
            if not path or path.startswith("/") or ":" in path or "\\" in path:
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(relative), unquote(path)))
            same = resolved.casefold() == old_master.casefold() if os.name == "nt" else resolved == old_master
            if same:
                return True
    return False


def relabel_legacy_status(text: str) -> str:
    """Keep legacy header status as history without editing examples or checkpoints."""
    fence = None
    in_header = True
    result = []
    for line in text.splitlines(keepends=True):
        if is_indented_code(line):
            result.append(line)
            continue
        marker = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})", line)
        if marker and (fence is None or (marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence))):
            fence = None if fence else marker.group(1)
        elif fence is None and re.match(r"^[ \t]*##\s", line):
            in_header = False
        if in_header and fence is None and not line.lstrip().startswith(">"):
            line = re.sub(r"^([ \t]*)Status:", r"\1Legacy status (before migration):", line, flags=re.I)
        result.append(line)
    return "".join(result)


def migration_transform(entries: list[tuple[str, Path, os.stat_result]], raw_files: dict[str, bytes],
                        record: dict, plan_id: str) -> tuple[dict[str, bytes], dict, list, list, list, list]:
    source = record["manifest"]
    master = source["overarching_plan"]
    target = "PLAN.md" if master == "README.md" else master
    markdown, actions, changed_links, link_rewrites, conflicts = {}, [], [], [], []
    for relative, path, info in entries:
        if not stat.S_ISREG(info.st_mode) or path.suffix.lower() != ".md":
            continue
        original = raw_files[relative]
        try:
            decoded = original.decode("utf-8")
        except UnicodeError as exc:
            raise Invalid(f"invalid UTF-8 Markdown: {relative}") from exc
        rewritten = rewrite_master_links(decoded, relative, master, target, link_rewrites) if target != master else decoded
        if target != master and unsupported_master_links(rewritten, relative, master):
            conflicts.append({"path": relative, "reason": "unsupported_master_link"})
        if rewritten != decoded:
            changed_links.append(relative)
        if relative == master and (target != master or record["metadata_source"] == "legacy"):
            rewritten = relabel_legacy_status(rewritten)
        destination = target if relative == master else relative
        markdown[destination] = rewritten.encode("utf-8")
        if destination != relative:
            actions.append({"action": "move", "source": relative, "path": destination})
        elif rewritten.encode("utf-8") != original:
            actions.append({"action": "update", "path": relative})
    if target != master:
        actions.append({"action": "create", "path": "README.md", "purpose": "forwarder"})
    actions.append({"action": "update" if record["metadata_source"] == "manifest" else "create", "path": "plan.json"})
    fingerprint = None
    if source["status"] == "complete":
        lines = bytearray()
        for name in sorted(markdown, key=lambda item: item.encode("utf-8")):
            if PurePosixPath(name).name.startswith((".rigsmith-tmp-", ".rigsmith-backup-")):
                continue
            if name == "README.md" and target == "PLAN.md" and is_forwarder_bytes(markdown[name]):
                continue
            lines.extend(base64.b64encode(name.encode("utf-8")) + b" " + sha(markdown[name]).encode("ascii") + b"\n")
        fingerprint = sha(lines)
    proposed = {"schema_version": 1, "id": plan_id, "created": source["created"], "status": source["status"],
                "overarching_plan": target, "completion_fingerprint": fingerprint}
    return markdown, proposed, actions, changed_links, link_rewrites, conflicts


def migration_preview(project: Path, plans: Path, config_fingerprint: str, plan_id: str) -> dict:
    plan_date(plan_id)
    folder = plans / plan_id
    if not stat.S_ISDIR(check_entry(folder).st_mode):
        raise Invalid("plan is not a directory")
    if os.path.lexists(folder / LOCK) or os.path.lexists(plans / (LOCK_PREFIX + plan_id)):
        raise Invalid("plan lock or recovery state exists")
    if any(p.name.startswith(MIGRATION_RECOVERY_PREFIX + plan_id + "-") for p in list_directory(plans)):
        raise Invalid("unresolved migration recovery requires review")
    if folder.is_dir() and any(p.name.startswith((".rigsmith-tmp-", ".rigsmith-backup-", ".rigsmith-recovery-")) for p in list_directory(folder)):
        raise Invalid("unresolved plan recovery files require review")
    entries = inventory_tree(folder)
    record = inspect_one(folder, entries)
    source = record["manifest"]
    master = source["overarching_plan"]
    candidate = None
    skipped = []
    if not record["migration_needed"]:
        skipped.append({"id": plan_id, "path": plan_id, "reason": "already_modern", "detail": "manifest and master are current"})
    elif master == "README.md" and any(p.name.casefold() == "plan.md" for p in list_directory(folder)):
        skipped.append({"id": plan_id, "path": plan_id, "reason": "target_collision", "detail": "PLAN.md already exists"})
    else:
        target = "PLAN.md" if master == "README.md" else master
        contents, tree_fingerprint, plan_identity = tree_summary(folder, entries)
        raw_files = {relative: read_scanned_file(path, info) for relative, path, info in entries if stat.S_ISREG(info.st_mode)}
        verify_inventory(folder, entries)
        _, proposed, actions, changed_links, link_rewrites, conflicts = migration_transform(entries, raw_files, record, plan_id)
        candidate = {"id": plan_id, "path": plan_id, "metadata_source": record["metadata_source"],
                     "overarching_plan": master, "created": source["created"], "status": source["status"],
                     "contents": contents, "tree_fingerprint": tree_fingerprint, "identity": plan_identity,
                     "proposed_manifest": proposed, "target_master": target,
                     "forwarder": "README.md" if target != master else None,
                     "actions": actions, "affected_link_paths": changed_links,
                     "link_rewrites": link_rewrites, "conflicts": conflicts,
                     "warnings": ((["external_anchor_links_require_review", "complex_markdown_links_require_review"] if target != master else [])
                                  + (["stale_completion_requires_evidence_review"] if record["stale_completion"] else []))}
    candidates = [candidate] if candidate else []
    return {"schema_version": 1, "operation": "migrate", "project_root": project.as_posix(),
            "plans_root": plans.as_posix(), "config_fingerprint": config_fingerprint,
            "root_identity": identity(check_entry(plans)), "evaluated_on": dt.date.today().isoformat(),
            "candidates": candidates, "skipped": skipped,
            "totals": {"candidates": len(candidates), "skipped": len(skipped)}}


def migration_previews(project: Path, plans: Path, config_fingerprint: str, plan_ids: list[str]) -> dict:
    """Build one deterministic review covering the explicitly requested plans."""
    if not plan_ids or len(set(plan_ids)) != len(plan_ids):
        raise Invalid("one or more distinct plan IDs are required")
    ids = sorted(plan_ids, key=lambda item: item.encode("utf-8"))
    previews = [migration_preview(project, plans, config_fingerprint, plan_id) for plan_id in ids]
    result = dict(previews[0])
    for preview in previews[1:]:
        for key in ("schema_version", "operation", "project_root", "plans_root", "config_fingerprint", "root_identity", "evaluated_on"):
            if preview[key] != result[key]:
                raise Invalid("migration scope changed during preview")
    result["candidates"] = [candidate for preview in previews for candidate in preview["candidates"]]
    result["skipped"] = [item for preview in previews for item in preview["skipped"]]
    result["totals"] = {"candidates": len(result["candidates"]), "skipped": len(result["skipped"])}
    return result


def migration_review_for_id(reviewed: dict, plan_id: str) -> dict:
    """Project an already validated batch review onto one plan transaction."""
    projected = dict(reviewed)
    projected["candidates"] = [item for item in reviewed["candidates"] if item["id"] == plan_id]
    projected["skipped"] = [item for item in reviewed["skipped"] if item["id"] == plan_id]
    projected["totals"] = {"candidates": len(projected["candidates"]), "skipped": len(projected["skipped"])}
    return projected


def apply_cleanup(project: Path, plans: Path, config_fingerprint: str, plans_override: str | None,
                  preview_file: str, approved: list[str]) -> dict:
    """Apply an exact reviewed cleanup subset in one guarded transaction."""
    if os.name != "nt":
        raise Invalid("guarded cleanup is unavailable on this platform")
    if not approved or len(set(approved)) != len(approved):
        raise Invalid("one or more distinct approved plan IDs are required")
    for plan_id in approved:
        plan_date(plan_id)
    approved = sorted(approved, key=lambda item: item.encode("utf-8"))
    preview_path = Path(os.path.abspath(os.path.expanduser(preview_file)))
    check_components(preview_path)
    preview_info = check_entry(preview_path)
    if not stat.S_ISREG(preview_info.st_mode):
        raise Invalid("preview is not a regular file")
    for plan_id in approved:
        try:
            preview_path.relative_to(plans / plan_id)
        except ValueError:
            pass
        else:
            raise Invalid("preview must be outside selected plan directories")
    preview_bytes = read_scanned_file(preview_path, preview_info)
    preview_identity = windows_stat_identity(preview_info)
    journal_name = CLEANUP_RECOVERY_PREFIX + uuid.uuid4().hex + ".json"
    commit_attempted = False
    committed = False
    try:
        with ExitStack() as stack:
            preview_parent = stack.enter_context(guard_existing_directory(preview_path.parent))
            preview_guard = stack.enter_context(guard_owned_file(preview_parent, preview_path.name, sha(preview_bytes)))
            if preview_guard["identity"] != preview_identity:
                raise Invalid("reviewed preview identity changed")
            reviewed = load_json(preview_bytes)
            if not isinstance(reviewed, dict) or reviewed.get("schema_version") != 1 or reviewed.get("operation") != "cleanup":
                raise Invalid("invalid cleanup preview")
            mode, days, excluded = reviewed.get("mode"), reviewed.get("days"), reviewed.get("exclude_plan_ids")
            if (mode not in ("age", "completed") or (days is not None and type(days) is not int)
                    or not isinstance(excluded, list) or not all(isinstance(item, str) for item in excluded)):
                raise Invalid("invalid cleanup preview selection")
            fresh = cleanup_preview(project, plans, config_fingerprint, mode, days, excluded)
            if not same_json(reviewed, fresh):
                raise Invalid("cleanup preview is stale or does not match the current scope")
            by_id = {item["id"]: item for item in fresh["candidates"]}
            if any(plan_id not in by_id for plan_id in approved):
                raise Invalid("approved ID is not a reviewed candidate")
            for plan_id in approved:
                stack.enter_context(global_plan_lock(plans, plan_id, "cleanup"))
            plans_parent = stack.enter_context(guard_existing_directory(plans, allow_create=True))
            transaction = stack.enter_context(WindowsTransaction())
            directories = ExitStack()
            stack.callback(directories.close)
            prepared = []
            for plan_id in approved:
                folder = plans / plan_id
                candidate = by_id[plan_id]
                root_info = check_entry(folder)
                if identity(root_info) != candidate["identity"]:
                    raise Invalid("plan identity changed since review")
                entries = inventory_tree(folder)
                held_directories = [("", folder, root_info)] + [entry for entry in entries if stat.S_ISDIR(entry[2].st_mode)]
                for relative, directory, info in held_directories:
                    guard = directories.enter_context(guard_existing_directory(directory))
                    expected_identity = windows_stat_identity(info)
                    if guard["identity"] != expected_identity or transaction.lock_directory(directory) != expected_identity:
                        raise Invalid("directory identity changed since review")
                hashes = {}
                for relative, path, info in entries:
                    if stat.S_ISDIR(info.st_mode):
                        hashes[relative] = "-"
                        continue
                    data, file_identity = transaction.read_for_update(path)
                    if file_identity != windows_stat_identity(info):
                        raise Invalid("file identity changed since review")
                    hashes[relative] = sha(data)
                if tree_fingerprint(entries, hashes) != candidate["tree_fingerprint"]:
                    raise Invalid("plan tree changed since review")
                contents = [{"path": relative, "type": "directory" if stat.S_ISDIR(info.st_mode) else "file"}
                            for relative, _, info in entries]
                if contents != candidate["contents"]:
                    raise Invalid("plan contents changed since review")
                prepared.append((candidate, folder, entries, hashes))
            _, current_plans, _, current_fingerprint = scope(str(project), plans_override)
            if current_plans != plans or current_fingerprint != config_fingerprint:
                raise Invalid("project configuration changed since review")
            preview_guard["verify"]()
            for candidate, folder, entries, _ in prepared:
                current = inventory_tree(folder)
                signature = lambda items: [(relative, stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino,
                                            info.st_size, info.st_mtime_ns) for relative, _, info in items]
                if signature(current) != signature(entries) or identity(check_entry(folder)) != candidate["identity"]:
                    raise Invalid("plan tree changed before cleanup")
            directories.close()
            journal_data = (json.dumps({"schema_version": 1, "operation": "cleanup", "approved_ids": approved,
                "project_root": project.as_posix(), "plans_root": plans.as_posix(),
                "candidates": [{"id": candidate["id"], "identity": candidate["identity"],
                                "tree_fingerprint": candidate["tree_fingerprint"], "hashes": hashes}
                               for candidate, _, _, hashes in prepared]}, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            with create_file_guarded(plans_parent, journal_name, journal_data) as journal:
                try:
                    for candidate, folder, entries, _ in prepared:
                        files = [(relative, path) for relative, path, info in entries if stat.S_ISREG(info.st_mode)]
                        master = candidate["overarching_plan"]
                        files.sort(key=lambda item: (2 if item[0] == "plan.json" else 1 if item[0] == master else 0,
                                                     item[0].encode("utf-8")))
                        for _, path in files:
                            transaction.delete_file(path)
                        subdirectories = [(relative, path) for relative, path, info in entries if stat.S_ISDIR(info.st_mode)]
                        subdirectories.sort(key=lambda item: (-item[0].count("/"), item[0].encode("utf-8")))
                        for _, path in subdirectories:
                            transaction.remove_directory(path)
                        transaction.remove_directory(folder)
                    preview_guard["verify"]()
                    _, checked_plans, _, checked_fingerprint = scope(str(project), plans_override)
                    if checked_plans != plans or checked_fingerprint != config_fingerprint:
                        raise Invalid("project configuration changed before cleanup commit")
                    if dt.date.today().isoformat() != reviewed["evaluated_on"]:
                        raise Invalid("evaluation date changed before cleanup commit")
                    commit_attempted = True
                    transaction.commit()
                    committed = True
                    if any(os.path.lexists(folder) for _, folder, _, _ in prepared):
                        raise OSError("a removed plan path exists after commit; review required")
                    _, checked_plans, _, checked_fingerprint = scope(str(project), plans_override)
                    if checked_plans != plans or checked_fingerprint != config_fingerprint:
                        raise OSError("project configuration changed during cleanup commit")
                    if dt.date.today().isoformat() != reviewed["evaluated_on"]:
                        raise OSError("evaluation date changed during cleanup commit")
                    journal["delete"]()
                except Exception:
                    if not commit_attempted:
                        transaction.rollback()
                        journal["delete"]()
                    raise
        results = [{"id": plan_id, "status": "applied", "reason": "removed", "detail": "plan directory removed",
                    "affected_paths": [plan_id]} for plan_id in approved]
        return {"schema_version": 1, "operation": "cleanup", "approved_ids": approved,
                "results": results, "totals": {"applied": len(results)}}
    except (Invalid, RigsmithError, OSError) as exc:
        if isinstance(exc, ReportedFailure):
            raise
        journal_exists = os.path.lexists(plans / journal_name)
        if commit_attempted or committed or journal_exists:
            results = [{"id": plan_id, "status": "partial", "reason": "recovery_required", "detail": str(exc),
                        "affected_paths": [], "recovery": [journal_name] if journal_exists else []} for plan_id in approved]
            raise PartialFailure("cleanup needs recovery review", {"schema_version": 1, "operation": "cleanup",
                "approved_ids": approved, "results": results, "totals": {"partial": len(results)}}) from exc
        if isinstance(exc, RigsmithError):
            raise Invalid(str(exc)) from exc
        if isinstance(exc, OSError):
            if getattr(exc, "winerror", None) in {1, 50, 6704, 6805, 6832}:
                raise Invalid("filesystem transactions are unavailable; no unguarded cleanup was attempted") from exc
            results = [{"id": plan_id, "status": "failed", "reason": "rolled_back", "detail": str(exc),
                        "affected_paths": []} for plan_id in approved]
            raise ReportedFailure("cleanup failed without a committed removal", {"schema_version": 1,
                "operation": "cleanup", "approved_ids": approved, "results": results,
                "totals": {"failed": len(results)}}) from exc
        raise


def apply_migration(project: Path, plans: Path, config_fingerprint: str, plans_override: str | None,
                    preview_file: str, plan_id: str, expected_preview_bytes: bytes | None = None) -> dict:
    """Apply one reviewed migration in a guarded Windows transaction."""
    if os.name != "nt":
        raise Invalid("guarded migration is unavailable on this platform")
    plan_date(plan_id)
    folder = plans / plan_id
    preview_path = Path(os.path.abspath(os.path.expanduser(preview_file)))
    check_components(preview_path)
    info = check_entry(preview_path)
    if not stat.S_ISREG(info.st_mode):
        raise Invalid("preview is not a regular file")
    try:
        preview_path.relative_to(folder)
    except ValueError:
        pass
    else:
        raise Invalid("preview must be outside the selected plan directory")
    preview_bytes = read_scanned_file(preview_path, info)
    if expected_preview_bytes is not None and preview_bytes != expected_preview_bytes:
        raise Invalid("reviewed preview changed")
    preview_identity = windows_stat_identity(info)
    journal_name = MIGRATION_RECOVERY_PREFIX + plan_id + "-" + uuid.uuid4().hex + ".json"
    commit_attempted = False
    committed = False
    try:
        with ExitStack() as stack:
            preview_parent = stack.enter_context(guard_existing_directory(preview_path.parent))
            preview_guard = stack.enter_context(guard_owned_file(preview_parent, preview_path.name, sha(preview_bytes)))
            if preview_guard["identity"] != preview_identity:
                raise Invalid("reviewed preview identity changed")
            reviewed = load_json(preview_bytes)
            if expected_preview_bytes is not None:
                reviewed = migration_review_for_id(reviewed, plan_id)
            fresh = migration_preview(project, plans, config_fingerprint, plan_id)
            if not same_json(reviewed, fresh):
                raise Invalid("migration preview is stale or does not match the current scope")
            if (not fresh["candidates"] and len(fresh["skipped"]) == 1
                    and fresh["skipped"][0].get("id") == plan_id and fresh["skipped"][0].get("reason") == "already_modern"):
                return {"schema_version": 1, "operation": "migrate", "approved_ids": [plan_id],
                        "results": [{"id": plan_id, "status": "skipped", "reason": "already_modern",
                                     "detail": "plan is already modern", "affected_paths": []}],
                        "totals": {"skipped": 1}}
            if len(fresh["candidates"]) != 1 or fresh["candidates"][0]["id"] != plan_id:
                raise Invalid("approved ID is not a reviewed migration candidate")
            candidate = fresh["candidates"][0]
            if candidate["conflicts"]:
                raise Invalid("unsupported master links require review before migration")
            if "stale_completion_requires_evidence_review" in candidate["warnings"]:
                raise Invalid("stale completion requires evidence review before migration")
            stack.enter_context(global_plan_lock(plans, plan_id, "migrate"))
            plans_parent = stack.enter_context(guard_existing_directory(plans, allow_create=True))
            if identity(check_entry(plans)) != reviewed["root_identity"]:
                raise Invalid("plans root identity changed since review")
            record = inspect_one(folder)
            root_info = check_entry(folder)
            if identity(root_info) != candidate["identity"]:
                raise Invalid("plan identity changed since review")
            entries = inventory_tree(folder)
            transaction = stack.enter_context(WindowsTransaction())
            directories = ExitStack()
            stack.callback(directories.close)
            held_directories = [("", folder, root_info)] + [entry for entry in entries if stat.S_ISDIR(entry[2].st_mode)]
            for _, directory, directory_info in held_directories:
                guard = directories.enter_context(guard_existing_directory(directory))
                expected = windows_stat_identity(directory_info)
                if guard["identity"] != expected or transaction.lock_directory(directory) != expected:
                    raise Invalid("directory identity changed since review")
            raw_files, hashes = {}, {}
            for relative, path, file_info in entries:
                if stat.S_ISDIR(file_info.st_mode):
                    hashes[relative] = "-"
                    continue
                raw, file_identity = transaction.read_for_update(path)
                if file_identity != windows_stat_identity(file_info):
                    raise Invalid("file identity changed since review")
                raw_files[relative] = raw
                hashes[relative] = sha(raw)
            if tree_fingerprint(entries, hashes) != candidate["tree_fingerprint"]:
                raise Invalid("plan tree changed since review")
            contents = [{"path": relative, "type": "directory" if stat.S_ISDIR(file_info.st_mode) else "file"}
                        for relative, _, file_info in entries]
            if contents != candidate["contents"]:
                raise Invalid("plan contents changed since review")
            markdown, proposed, actions, changed, rewrites, conflicts = migration_transform(entries, raw_files, record, plan_id)
            if (proposed != candidate["proposed_manifest"] or actions != candidate["actions"]
                    or changed != candidate["affected_link_paths"] or rewrites != candidate["link_rewrites"] or conflicts):
                raise Invalid("migration transformation changed since review")
            outputs = {name: data for name, data in markdown.items() if raw_files.get(name) != data}
            if candidate["forwarder"]:
                outputs["README.md"] = FORWARDER
            outputs["plan.json"] = (json.dumps(proposed, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            originals = {name: base64.b64encode(raw_files[name]).decode("ascii") for name in outputs if name in raw_files}
            journal_data = (json.dumps({"schema_version": 1, "operation": "migrate", "id": plan_id,
                "tree_fingerprint": candidate["tree_fingerprint"], "originals_base64": originals,
                "created_paths": sorted(set(outputs) - set(raw_files)),
                "new_hashes": {name: sha(data) for name, data in outputs.items()}},
                ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            _, checked_plans, _, checked_fingerprint = scope(str(project), plans_override)
            if checked_plans != plans or checked_fingerprint != config_fingerprint:
                raise Invalid("project configuration changed since review")
            preview_guard["verify"]()
            with create_file_guarded(plans_parent, journal_name, journal_data) as journal:
                try:
                    output_identities = {}
                    for name in sorted(outputs, key=lambda item: (item == "plan.json", item.encode("utf-8"))):
                        destination = folder.joinpath(*PurePosixPath(name).parts)
                        if name in raw_files:
                            staged = destination.parent / (".rigsmith-tmp-" + uuid.uuid4().hex)
                            output_identities[name] = transaction.write_new(staged, outputs[name])
                            transaction.replace(staged, destination)
                        else:
                            output_identities[name] = transaction.write_new(destination, outputs[name])
                    current = inventory_tree(folder)
                    # TxF can update a nested parent directory's observed timestamp
                    # when this transaction stages a replacement. Its contents and
                    # identity are still checked while the directory lock is held.
                    staged_parents = {str(PurePosixPath(name).parent) for name in outputs}

                    def signature(items):
                        return [(relative, stat.S_IFMT(file_info.st_mode), file_info.st_dev, file_info.st_ino,
                                 None if stat.S_ISDIR(file_info.st_mode) and relative in staged_parents else file_info.st_size,
                                 None if stat.S_ISDIR(file_info.st_mode) and relative in staged_parents else file_info.st_mtime_ns)
                                for relative, _, file_info in items]
                    if signature(current) != signature(entries):
                        raise Invalid("plan tree changed before migration commit")
                    preview_guard["verify"]()
                    _, checked_plans, _, checked_fingerprint = scope(str(project), plans_override)
                    if checked_plans != plans or checked_fingerprint != config_fingerprint or dt.date.today().isoformat() != reviewed["evaluated_on"]:
                        raise Invalid("configuration or evaluation date changed before migration commit")
                    commit_attempted = True
                    transaction.commit()
                    committed = True
                    expected_names = {relative for relative, _, _ in entries} | set(outputs)
                    after = inventory_tree(folder)
                    if {relative for relative, _, _ in after} != expected_names:
                        raise OSError("plan contents changed during migration commit")
                    original_entries = {relative: info for relative, _, info in entries}
                    for name, path, info in after:
                        if name in outputs:
                            continue
                        original = original_entries[name]
                        if (stat.S_IFMT(info.st_mode) != stat.S_IFMT(original.st_mode)
                                or windows_stat_identity(info) != windows_stat_identity(original)):
                            raise OSError("unchanged plan entry changed during migration commit")
                        if stat.S_ISREG(info.st_mode):
                            with guard_existing_directory(path.parent) as parent:
                                with guard_owned_file(parent, path.name, hashes[name]) as saved:
                                    if saved["identity"] != windows_stat_identity(original):
                                        raise OSError("unchanged plan file identity changed")
                                    saved["verify"]()
                    for name, data in outputs.items():
                        path = folder.joinpath(*PurePosixPath(name).parts)
                        with guard_existing_directory(path.parent) as output_parent:
                            with guard_owned_file(output_parent, path.name, sha(data)) as saved:
                                if saved["identity"] != output_identities[name]:
                                    raise OSError("migrated file identity changed")
                                saved["verify"]()
                    _, checked_plans, _, checked_fingerprint = scope(str(project), plans_override)
                    if checked_plans != plans or checked_fingerprint != config_fingerprint or dt.date.today().isoformat() != reviewed["evaluated_on"]:
                        raise OSError("configuration or evaluation date changed during migration commit")
                    journal["delete"]()
                except Exception:
                    if not commit_attempted:
                        transaction.rollback()
                        journal["delete"]()
                    raise
        return {"schema_version": 1, "operation": "migrate", "approved_ids": [plan_id],
                "results": [{"id": plan_id, "status": "applied", "reason": "migrated",
                             "detail": "migration completed", "affected_paths": sorted(outputs)}],
                "totals": {"applied": 1}}
    except (Invalid, RigsmithError, OSError) as exc:
        if isinstance(exc, ReportedFailure):
            raise
        journal_exists = os.path.lexists(plans / journal_name)
        if commit_attempted or committed or journal_exists:
            result = {"schema_version": 1, "operation": "migrate", "approved_ids": [plan_id],
                      "results": [{"id": plan_id, "status": "partial", "reason": "recovery_required",
                                   "detail": str(exc), "affected_paths": [],
                                   "recovery": [journal_name] if journal_exists else []}], "totals": {"partial": 1}}
            raise PartialFailure("migration needs recovery review", result) from exc
        if isinstance(exc, RigsmithError):
            raise Invalid(str(exc)) from exc
        if isinstance(exc, OSError):
            if getattr(exc, "winerror", None) in {1, 50, 6704, 6805, 6832}:
                raise Invalid("filesystem transactions are unavailable; no unguarded migration was attempted") from exc
            result = {"schema_version": 1, "operation": "migrate", "approved_ids": [plan_id],
                      "results": [{"id": plan_id, "status": "failed", "reason": "rolled_back",
                                   "detail": str(exc), "affected_paths": []}], "totals": {"failed": 1}}
            raise ReportedFailure("migration failed without a committed change", result) from exc
        raise


def apply_migrations(project: Path, plans: Path, config_fingerprint: str, plans_override: str | None,
                     preview_file: str, approved: list[str]) -> dict:
    """Validate the complete review, then apply only its approved plans in order."""
    if os.name != "nt":
        raise Invalid("guarded migration is unavailable on this platform")
    if not approved or len(set(approved)) != len(approved):
        raise Invalid("one or more distinct approved plan IDs are required")
    approved = sorted(approved, key=lambda item: item.encode("utf-8"))
    for plan_id in approved:
        plan_date(plan_id)
    preview_path = Path(os.path.abspath(os.path.expanduser(preview_file)))
    check_components(preview_path)
    info = check_entry(preview_path)
    if not stat.S_ISREG(info.st_mode):
        raise Invalid("preview is not a regular file")
    preview_bytes = read_scanned_file(preview_path, info)
    with ExitStack() as stack:
        parent = stack.enter_context(guard_existing_directory(preview_path.parent))
        held = stack.enter_context(guard_owned_file(parent, preview_path.name, sha(preview_bytes), allow_delete=False))
        if held["identity"] != windows_stat_identity(info):
            raise Invalid("reviewed preview identity changed")
        reviewed = load_json(preview_bytes)
        if (not isinstance(reviewed, dict) or not isinstance(reviewed.get("candidates"), list)
                or not isinstance(reviewed.get("skipped"), list)):
            raise Invalid("invalid migration preview")
        records = reviewed["candidates"] + reviewed["skipped"]
        if not records or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in records):
            raise Invalid("invalid migration preview records")
        reviewed_ids = [item["id"] for item in records]
        if len(set(reviewed_ids)) != len(reviewed_ids):
            raise Invalid("duplicate migration preview ID")
        for plan_id in reviewed_ids:
            plan_date(plan_id)
            try:
                preview_path.relative_to(plans / plan_id)
            except ValueError:
                pass
            else:
                raise Invalid("preview must be outside reviewed plan directories")
        fresh = migration_previews(project, plans, config_fingerprint, reviewed_ids)
        if not same_json(reviewed, fresh):
            raise Invalid("migration preview is stale or does not match the current scope")
        for plan_id in approved:
            selected = migration_review_for_id(fresh, plan_id)
            if len(selected["candidates"]) == 1:
                candidate = selected["candidates"][0]
                if candidate["conflicts"] or "stale_completion_requires_evidence_review" in candidate["warnings"]:
                    raise Invalid("migration candidate requires evidence or link review")
            elif not (len(selected["skipped"]) == 1 and selected["skipped"][0]["reason"] == "already_modern"):
                raise Invalid("approved ID is not a reviewed migration candidate")
        results = []
        for index, plan_id in enumerate(approved):
            try:
                held["verify"]()
                result = apply_migration(project, plans, config_fingerprint, plans_override,
                                         preview_file, plan_id, preview_bytes)
                results.extend(result["results"])
            except (Invalid, RigsmithError, OSError) as exc:
                if not results and len(approved) == 1:
                    raise
                if isinstance(exc, ReportedFailure):
                    results.extend(exc.result["results"])
                else:
                    results.append({"id": plan_id, "status": "failed", "reason": "not_applied",
                                    "detail": str(exc), "affected_paths": []})
                results.extend({"id": remaining, "status": "skipped", "reason": "not_attempted",
                                "detail": "an earlier migration failed", "affected_paths": []}
                               for remaining in approved[index + 1:])
                totals = {status: sum(item["status"] == status for item in results)
                          for status in {item["status"] for item in results}}
                raise ReportedFailure("batch migration stopped", {"schema_version": 1, "operation": "migrate",
                                      "approved_ids": approved, "results": results, "totals": totals}) from exc
        totals = {status: sum(item["status"] == status for item in results)
                  for status in {item["status"] for item in results}}
        return {"schema_version": 1, "operation": "migrate", "approved_ids": approved,
                "results": results, "totals": totals}


def require_transaction_volume(parent: dict) -> None:
    """Do not publish a new manifest on a volume lacking FILE_SUPPORTS_TRANSACTIONS."""
    import ctypes
    from ctypes import wintypes

    query = ctypes.WinDLL("kernel32", use_last_error=True).GetVolumeInformationByHandleW
    query.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                      ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    flags = wintypes.DWORD()
    if not query(parent["handle"], None, 0, None, None, ctypes.byref(flags), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    if not flags.value & 0x00200000:
        raise Invalid("volume lacks filesystem transactions required for plan status updates")


def initialize_plan(plans: Path, plan_id: str, master: str) -> dict:
    """Create a pending manifest with an exclusive lock and handle-bound publish."""
    if os.name != "nt":
        raise Invalid("guarded manifest initialization is unavailable on this platform")
    created = plan_date(plan_id)
    master = safe_relative(master, component=True)
    if not master.endswith(".md"):
        raise Invalid("master must be Markdown")
    folder = plans / plan_id
    check_components(folder)
    inventory_tree(folder)
    if os.path.lexists(folder / LOCK):
        raise Invalid("plan lock or recovery state exists")
    manifest_path = folder / "plan.json"
    if os.path.lexists(manifest_path):
        raise Invalid("manifest already exists")
    master_path = folder / master
    try:
        info = check_entry(master_path)
    except FileNotFoundError as exc:
        raise Invalid("master is missing") from exc
    if not stat.S_ISREG(info.st_mode):
        raise Invalid("master is not a regular plan file")
    master_bytes = read_scanned_file(master_path, info)
    if master_path.name == "README.md" and is_forwarder_bytes(master_bytes):
        raise Invalid("master is not a regular plan file")
    if info.st_ino <= 0 or info.st_ino >= 1 << 64:
        raise Invalid("master identity is unavailable or unsupported")
    expected_identity = (info.st_dev & 0xffffffff, info.st_ino >> 32, info.st_ino & 0xffffffff)
    expected_master = sha(master_bytes)
    manifest = {"schema_version": 1, "id": plan_id, "created": created.isoformat(), "status": "pending",
                "overarching_plan": master, "completion_fingerprint": None}
    validate_manifest(manifest, folder)
    data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temporary = ".rigsmith-tmp-" + uuid.uuid4().hex
    journal_name = ".rigsmith-recovery-" + uuid.uuid4().hex + ".json"
    journal_data = (json.dumps({"schema_version": 1, "operation": "init", "id": plan_id,
                                "master": master, "master_fingerprint": expected_master,
                                "temporary": temporary, "manifest_fingerprint": sha(data)},
                               sort_keys=True) + "\n").encode("utf-8")
    lock_data = ("rigsmith-plan-lock-v1 " + uuid.uuid4().hex + "\n").encode("ascii")
    publication_attempted = False
    try:
        with guard_existing_directory(folder, allow_create=True) as parent:
            require_transaction_volume(parent)
            try:
                with create_file_guarded(parent, LOCK, lock_data) as lock:
                    try:
                        if os.path.lexists(manifest_path):
                            raise Invalid("manifest already exists")
                        unresolved = [p.name for p in folder.iterdir()
                                      if p.name.startswith((".rigsmith-tmp-", ".rigsmith-backup-", ".rigsmith-recovery-"))]
                        if unresolved:
                            raise Invalid("unresolved plan recovery files require review")
                        with guard_owned_file(parent, master, expected_master) as held_master:
                            if held_master["identity"] != expected_identity:
                                raise Invalid("master identity changed before initialization")
                            with create_file_guarded(parent, journal_name, journal_data) as journal:
                                complete = False
                                try:
                                    with create_file_guarded(parent, temporary, data) as staged:
                                        try:
                                            held_master["verify"]()
                                            # The rename helper can fail after the filesystem has published the name.
                                            # Retain the journal from this point until publication is verified.
                                            publication_attempted = True
                                            rename_guarded_file_no_replace(parent, staged, "plan.json")
                                            held_master["verify"]()
                                            staged["verify"]()
                                            if load_json(data) != manifest:
                                                raise OSError("staged manifest did not match validated data")
                                            complete = True
                                        finally:
                                            if not publication_attempted:
                                                staged["delete"]()
                                finally:
                                    if complete or (not publication_attempted and not os.path.lexists(folder / temporary)):
                                        journal["delete"]()
                    finally:
                        lock["delete"]()
            except FileExistsError as exc:
                raise Invalid("plan lock or destination already exists; review before retry") from exc
            except PermissionError as exc:
                if os.path.lexists(folder / LOCK):
                    raise Invalid("plan lock or recovery state exists") from exc
                raise
    except (Invalid, RigsmithError, OSError) as exc:
        recovery = [name for name in (journal_name, temporary, LOCK) if os.path.lexists(folder / name)]
        if publication_attempted or journal_name in recovery or temporary in recovery:
            result = {"schema_version": 1, "operation": "init", "approved_ids": [plan_id],
                      "results": [{"id": plan_id, "status": "partial", "reason": "recovery_required",
                                   "detail": str(exc), "affected_paths": ["plan.json"] if os.path.lexists(manifest_path) else [],
                                   "recovery": recovery}], "totals": {"partial": 1}}
            raise PartialFailure("initialization needs recovery review", result) from exc
        if isinstance(exc, RigsmithError):
            raise Invalid(str(exc)) from exc
        raise
    return {"schema_version": 1, "operation": "init", "path": f"{plan_id}/plan.json",
            "outcome": "initialized", "manifest": manifest, "manifest_fingerprint": sha(data)}


def set_plan_status(plans: Path, plan_id: str, status: str, expected_status: str, expected_fingerprint: str) -> dict:
    """Atomically replace a manifest using an isolated Windows transaction."""
    if os.name != "nt":
        raise Invalid("guarded status updates are unavailable on this platform")
    plan_date(plan_id)
    check_update_inputs(plan_id, status, expected_status, expected_fingerprint)
    folder = plans / plan_id
    check_components(folder)
    folder_info = check_entry(folder)
    if not stat.S_ISDIR(folder_info.st_mode):
        raise Invalid("plan is not a directory")
    inventory_tree(folder)
    if os.path.lexists(folder / LOCK):
        raise Invalid("plan lock or recovery state exists")
    manifest_path = folder / "plan.json"
    try:
        manifest_info = check_entry(manifest_path)
    except FileNotFoundError as exc:
        raise Invalid("manifest is missing") from exc
    if not stat.S_ISREG(manifest_info.st_mode):
        raise Invalid("manifest is not a regular file")
    original_identity = windows_stat_identity(manifest_info)
    directory_identity = windows_stat_identity(folder_info)
    temporary = ".rigsmith-tmp-" + uuid.uuid4().hex
    journal_name = ".rigsmith-recovery-" + uuid.uuid4().hex + ".json"
    lock_data = ("rigsmith-plan-lock-v1 " + uuid.uuid4().hex + "\n").encode("ascii")
    commit_attempted = False
    committed = False
    try:
        with guard_existing_directory(folder, allow_create=True) as parent:
            if parent["identity"] != directory_identity:
                raise Invalid("plan directory identity changed")
            try:
                with create_file_guarded(parent, LOCK, lock_data) as lock:
                    try:
                        if any(p.name.startswith((".rigsmith-tmp-", ".rigsmith-backup-", ".rigsmith-recovery-")) for p in folder.iterdir()):
                            raise Invalid("unresolved plan recovery files require review")
                        with WindowsTransaction() as transaction:
                            old_bytes, current_identity = transaction.read_for_update(manifest_path)
                            if current_identity != original_identity:
                                raise Invalid("manifest identity changed")
                            old = parse_manifest(old_bytes, folder)
                            if old["status"] != expected_status or sha(old_bytes) != expected_fingerprint:
                                raise Invalid("manifest changed since review")
                            transitions = {"pending": {"in_progress", "suspended"},
                                           "in_progress": {"suspended", "complete"},
                                           "suspended": {"in_progress"}, "complete": {"in_progress"},
                                           "unknown": {"pending", "in_progress", "suspended", "complete"}}
                            if status != old["status"] and status not in transitions[old["status"]]:
                                raise Invalid("illegal lifecycle transition")
                            freeze = frozen_markdown(folder, parent) if status == "complete" else nullcontext((None, lambda: None))
                            with freeze as (digest, verify_markdown):
                                if status == old["status"]:
                                    if status == "complete" and old["completion_fingerprint"] != digest:
                                        raise Invalid("stale completion requires evidence review")
                                    return {"schema_version": 1, "operation": "set-status", "path": f"{plan_id}/plan.json",
                                            "outcome": "unchanged", "manifest": old, "manifest_fingerprint": sha(old_bytes)}
                                new = {"schema_version": 1, "id": plan_id, "created": old["created"], "status": status,
                                       "overarching_plan": old["overarching_plan"], "completion_fingerprint": digest}
                                new_bytes = (json.dumps(new, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                                journal_data = (json.dumps({"schema_version": 1, "operation": "set-status", "id": plan_id,
                                    "prior_manifest_base64": base64.b64encode(old_bytes).decode("ascii"),
                                    "prior_fingerprint": sha(old_bytes), "new_fingerprint": sha(new_bytes),
                                    "temporary": temporary}, sort_keys=True) + "\n").encode("utf-8")
                                with create_file_guarded(parent, journal_name, journal_data) as journal:
                                    try:
                                        staged_identity = transaction.write_new(folder / temporary, new_bytes)
                                        transaction.replace(folder / temporary, manifest_path)
                                        verify_markdown()
                                        commit_attempted = True
                                        transaction.commit()
                                        committed = True
                                        verify_markdown()
                                        with guard_owned_file(parent, "plan.json", sha(new_bytes)) as saved:
                                            if saved["identity"] != staged_identity:
                                                raise OSError("published manifest identity changed")
                                            saved["verify"]()
                                        journal["delete"]()
                                    except Exception:
                                        if not commit_attempted:
                                            transaction.rollback()
                                            journal["delete"]()
                                        raise
                        return {"schema_version": 1, "operation": "set-status", "path": f"{plan_id}/plan.json",
                                "outcome": "updated", "manifest": new, "manifest_fingerprint": sha(new_bytes)}
                    finally:
                        lock["delete"]()
            except FileExistsError as exc:
                raise Invalid("plan lock or destination already exists; review before retry") from exc
            except PermissionError as exc:
                if os.path.lexists(folder / LOCK):
                    raise Invalid("plan lock or recovery state exists") from exc
                raise
    except (Invalid, RigsmithError, OSError) as exc:
        recovery = [name for name in (journal_name, temporary, LOCK) if os.path.lexists(folder / name)]
        if commit_attempted or committed or journal_name in recovery or temporary in recovery:
            result = {"schema_version": 1, "operation": "set-status", "approved_ids": [plan_id],
                      "results": [{"id": plan_id, "status": "partial", "reason": "recovery_required",
                                   "detail": str(exc), "affected_paths": ["plan.json"] if committed else [],
                                   "recovery": recovery}], "totals": {"partial": 1}}
            raise PartialFailure("status update needs recovery review", result) from exc
        if isinstance(exc, RigsmithError):
            raise Invalid(str(exc)) from exc
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in {1, 50, 6704, 6805, 6832}:
            raise Invalid("filesystem transactions are unavailable; no unguarded update was attempted") from exc
        raise


def main() -> int:
    if sys.version_info < (3, 11):
        print(json.dumps({"error": "Python 3.11 or later is required"}), file=sys.stderr)
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--plans-dir")
    parser.add_argument("--operation", required=True, choices=("inspect", "init", "set-status", "migrate", "cleanup"))
    parser.add_argument("--plan-id", action="append")
    parser.add_argument("--master")
    parser.add_argument("--status")
    parser.add_argument("--expected-status")
    parser.add_argument("--expected-manifest-fingerprint")
    parser.add_argument("--mode", choices=("completed", "age"))
    parser.add_argument("--days", type=parse_days)
    parser.add_argument("--exclude-plan-id", action="append")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--preview-file")
    args = parser.parse_args()
    try:
        if args.operation != "set-status" and any(value is not None for value in (
                args.status, args.expected_status, args.expected_manifest_fingerprint)):
            raise Invalid("status and expected state are only valid for set-status")
        project, plans, _, config_fingerprint = scope(args.project_root, args.plans_dir)
        if args.operation == "inspect":
            if any((args.master, args.status, args.expected_status, args.expected_manifest_fingerprint,
                    args.mode, args.days is not None, args.exclude_plan_id, args.apply, args.preview_file)) or len(args.plan_id or []) > 1:
                raise Invalid("incompatible inspect options")
            result = inspect(project, plans, config_fingerprint, (args.plan_id or [None])[0])
        elif args.operation == "init":
            if len(args.plan_id or []) != 1 or not args.master or any((args.status, args.expected_status,
                    args.expected_manifest_fingerprint, args.mode, args.days is not None,
                    args.exclude_plan_id, args.apply, args.preview_file)):
                raise Invalid("init requires one plan ID and master with no incompatible options")
            safe_relative(args.master, component=True)
            if not args.master.endswith(".md"):
                raise Invalid("master must be Markdown")
            with global_plan_lock(plans, args.plan_id[0], "init"):
                result = initialize_plan(plans, args.plan_id[0], args.master)
        elif args.operation == "set-status":
            if len(args.plan_id or []) != 1 or any((
                    args.master, args.mode, args.days is not None, args.exclude_plan_id, args.apply, args.preview_file)):
                raise Invalid("set-status requires one ID, status and expected state with no incompatible options")
            check_update_inputs(args.plan_id[0], args.status, args.expected_status, args.expected_manifest_fingerprint)
            with global_plan_lock(plans, args.plan_id[0], "set-status"):
                result = set_plan_status(plans, args.plan_id[0], args.status, args.expected_status, args.expected_manifest_fingerprint)
        elif args.operation == "cleanup" and not args.apply:
            if any((args.plan_id, args.master, args.status, args.expected_status, args.expected_manifest_fingerprint, args.preview_file)):
                raise Invalid("incompatible cleanup preview options")
            result = cleanup_preview(project, plans, config_fingerprint, args.mode, args.days, args.exclude_plan_id or [])
        elif args.operation == "cleanup" and args.apply:
            if not args.preview_file or any((args.master, args.status, args.expected_status,
                    args.expected_manifest_fingerprint, args.mode, args.days is not None, args.exclude_plan_id)):
                raise Invalid("cleanup apply requires a reviewed preview and approved IDs without selection options")
            result = apply_cleanup(project, plans, config_fingerprint, args.plans_dir, args.preview_file, args.plan_id or [])
        elif args.operation == "migrate" and not args.apply:
            if not args.plan_id or any((args.master, args.status, args.expected_status,
                    args.expected_manifest_fingerprint, args.mode, args.days is not None, args.exclude_plan_id, args.preview_file)):
                raise Invalid("migration preview requires plan IDs and no incompatible options")
            result = migration_previews(project, plans, config_fingerprint, args.plan_id)
        elif args.operation == "migrate" and args.apply:
            if not args.plan_id or not args.preview_file or any((args.master, args.status,
                    args.expected_status, args.expected_manifest_fingerprint, args.mode, args.days is not None, args.exclude_plan_id)):
                raise Invalid("migration apply requires approved IDs and a reviewed preview")
            result = apply_migrations(project, plans, config_fingerprint, args.plans_dir, args.preview_file, args.plan_id)
        else:
            raise Invalid("operation is not implemented; no changes were made")
        print(canonical_json(result))
        return 0
    except ReportedFailure as exc:
        print(canonical_json(exc.result))
        return 1
    except Invalid as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    except OSError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
