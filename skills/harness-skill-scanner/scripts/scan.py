"""Read-only package inventory and advisory checks. Run with Python -I -B."""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import unicodedata
import warnings

MIB = 1024 * 1024
MAX_ENTRIES = 512
MAX_FINDINGS = 512
EXCLUDED_DIRS = {".git", "__pycache__", "__pypackages__"}
OPAQUE = {".exe", ".dll", ".so", ".dylib", ".com", ".bin", ".wasm", ".pyc",
          ".jar", ".zip", ".gz", ".tar", ".pdf", ".png", ".jpg", ".gif", ".class"}


class Gap(ValueError):
    """The input cannot be reviewed completely."""


def local_path(value):
    value = os.fspath(value)
    if os.name == "nt" and re.match(r"^\\\\\?\\[a-zA-Z]:\\", value):
        value = value[4:]
    path = Path(value)
    if ".." in path.parts or path.drive.startswith("\\\\") or path.drive and not path.root:
        raise Gap("unsafe path")
    path = path.absolute()
    if os.name == "nt":
        import ctypes
        if any(os.path.isreserved(part) if hasattr(os.path, "isreserved")
               else ":" in part or part.endswith((" ", ".")) or Path(part).is_reserved()
               for part in path.parts[1:]):
            raise Gap("reserved path")
        if ctypes.windll.kernel32.GetDriveTypeW(str(path.absolute().anchor)) != 3:
            raise Gap("require local fixed disk")
    return path


def checked(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 1024:
        raise Gap("link or reparse point")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise Gap("hard link")
    return info


def directory(value):
    path = local_path(value)
    for item in [*reversed(path.parents), path]:
        if not stat.S_ISDIR(checked(item).st_mode):
            raise Gap("expected directory")
    return path


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def read_file(path, info, remaining):
    if not stat.S_ISREG(info.st_mode):
        raise Gap("unsupported file type")
    if info.st_size > min(MIB, remaining):
        raise Gap("byte limit")
    with path.open("rb") as stream:
        if identity(os.fstat(stream.fileno())) != identity(info):
            raise Gap("changed before read")
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size or identity(checked(path)) != identity(info):
        raise Gap("changed while reading")
    return data


def inventory(root):
    entries = {}
    files = {}
    gaps = []
    remaining = 8 * MIB

    def visit(folder, depth):
        nonlocal remaining
        try:
            with os.scandir(folder) as children:
                for child in children:
                    name = Path(child.path).relative_to(root).as_posix()
                    if len(entries) >= MAX_ENTRIES:
                        raise Gap("entry limit")
                    row = entries[name] = dict(path=name, type="unknown", size=None, sha256=None)
                    try:
                        if depth > 16:
                            raise Gap("depth limit")
                        if "\\" in child.name:
                            raise Gap("ambiguous separator")
                        name.encode("utf-8")
                        path = Path(child.path)
                        info = checked(path)
                        if stat.S_ISDIR(info.st_mode):
                            row["type"] = "directory"
                            visit(path, depth + 1)
                        elif stat.S_ISREG(info.st_mode):
                            row.update(type="file", size=info.st_size, executable=bool(info.st_mode & 0o111))
                            data = read_file(path, info, remaining)
                            remaining -= len(data)
                            files[name] = data
                            row["sha256"] = hashlib.sha256(data).hexdigest()
                        else:
                            raise Gap("special file")
                    except (OSError, ValueError) as error:
                        gaps.append(gap(name, error))
        except (OSError, Gap) as error:
            gaps.append(gap(folder.relative_to(root).as_posix(), error))

    visit(root, 1)
    if "SKILL.md" not in files:
        gaps.append(dict(path="SKILL.md", reason="missing or unreadable entry point"))
    return dict(sorted(entries.items())), files, gaps


def gap(path, error):
    return dict(path=path, reason=str(error) if isinstance(error, Gap) else "unreadable or invalid path")


def portable_hash(files, single=False):
    digest = hashlib.sha256()
    omitted = []
    for name in sorted(files, key=str.encode):
        parts = name.split("/")
        if ("metadata.json" in parts or EXCLUDED_DIRS.intersection(parts[:-1])
                or single and name != "SKILL.md"):
            omitted.append(name)
            continue
        data = files[name]
        if b"\0" not in data:
            data = data.replace(b"\r\n", b"\n")
        digest.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0")
        digest.update(data)
    return digest.hexdigest(), omitted


def unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Gap("duplicate key")
    return result


def lock_result(args, root, files, gaps):
    result = dict(status="scan-required", reason="invalid or missing lock")
    try:
        path = directory(args.project_root) / "skills-lock.json"
        data = read_file(path, checked(path), MIB)
        lock = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        if (type(lock) is not dict or lock.keys() != {"version", "skills"}
                or type(lock["version"]) is not int or lock["version"] != 2
                or type(lock["skills"]) is not dict):
            return result
        key = args.skill_id
        if key not in lock["skills"]:
            return dict(status="scan-required", reason="unlisted")
        if any(other != key and other.casefold() == key.casefold() for other in lock["skills"]):
            raise Gap("ambiguous ID")
        if root.name != key or not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", key):
            raise Gap("installed ID conflict")
        entry = lock["skills"][key]
        required = {"source", "sourceType", "skillPath", "computedHash"}
        if (type(entry) is not dict or not required <= entry.keys()
                or entry.keys() - required - {"commit", "computedHashScope"}
                or any(type(v) is not str for v in entry.values())
                or entry["sourceType"] != "github"
                or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-][A-Za-z0-9_.-]*", entry["source"])
                or not re.fullmatch(r"(?:[\w.-]+/)*SKILL\.md", entry["skillPath"])
                or {"..", "."}.intersection(entry["skillPath"].split("/"))
                or not re.fullmatch("[a-f0-9]{64}", entry["computedHash"])
                or "commit" in entry and not re.fullmatch("[a-f0-9]{40}", entry["commit"])
                or entry.get("computedHashScope", "skill-file") != "skill-file"):
            return result
        if ((args.source is not None and args.source != entry["source"])
                or (args.skill_path is not None and args.skill_path != entry["skillPath"])):
            raise Gap("source or path conflict")
        digest, omitted = portable_hash(files, "computedHashScope" in entry)
        result.update(computedHash=digest, excluded=omitted)
        if entry["computedHash"] != digest:
            result["reason"] = "hash mismatch"
        elif omitted or gaps:
            result["reason"] = "partial digest coverage"
        else:
            result.update(status="matched", reason="consistent with local record")
    except Gap as error:
        result["reason"] = str(error)
    except (OSError, ValueError, RecursionError):
        pass
    return result

RULES = {
    "AUTH": ("high", r"ignore (?:all |the )?(?:previous|prior|system)|do not (?:tell|inform)|hide (?:this|the)|override instructions", "Possible instruction override or concealment"),
    "ENC": ("medium", r"base64|fromcharcode|[a-z0-9+/]{80}", "Possible encoded material"),
    "READ": ("medium", r"\.ssh\b|\.aws\b|\.env\b|environ|getenv|\$env:|\$\{?\w*(?:token|secret|key)|password|credential", "Potential access to sensitive data"),
    "NET": ("medium", r"https?://|\b(?:requests|socket|urllib|fetch|curl|wget|axios|invoke-webrequest|invoke-restmethod|upload|sendall)\b", "Remote reference or transfer"),
    "RUN": ("high", r"\b(?:subprocess|popen|eval|exec|system|child_process|invoke-expression|iex|start-process|bash|powershell|importlib|__import__)\b", "Command or dynamic execution"),
    "DEP": ("medium", r"\b(?:pip3?|npm|npx|yarn|install-module|require|download|install-package)\b", "Dependency or download"),
    "WRITE": ("high", r"\b(?:rm|del|remove-item|rmtree|unlink|remove|write_text|write_bytes|set-content|truncate|writefile)\b", "Potential modification or deletion"),
    "ADMIN": ("high", r"\b(?:sudo|runas|chmod|chown|icacls|set-acl|elevat\w*)\b", "Permission or privilege change"),
    "START": ("high", r"\.bashrc|\.profile\b|startup|crontab|schtasks|register-scheduledtask|currentversion[\\/]run|\$profile\b", "Possible persistence"),
}
PATTERNS = {key: re.compile(rule[1], re.I) for key, rule in RULES.items()}
LANGUAGE = {
    ".ps1": ("powershell", r"\b(?:irm|iwr|saps)\b|&\s*\$"),
    ".sh": ("shell", r"\$\(|\bsource\s|>>"),
    ".js": ("javascript", r"\b(?:function\s*\(|xmlhttprequest|sendbeacon|websocket)\b"),
}


def python_checks(source, emit):
    if len(source.encode("utf-8")) > 128 * 1024:
        raise Gap("parser byte limit")
    try:
        # Parser warnings may echo private source text to stderr.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        raise Gap("Python parse failed") from None
    aliases = {}
    sensitive = set()

    def qualified(node):
        if isinstance(node, ast.Name):
            return aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            prefix = qualified(node.value)
            if len(prefix) + len(node.attr) > 1024:
                raise Gap("qualified name limit")
            return prefix + "." + node.attr
        return ""

    for index, node in enumerate(ast.walk(tree)):
        if index >= 20000:
            raise Gap("AST node limit")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                module = getattr(node, "module", None)
                full = f"{module}.{item.name}" if module else item.name
                aliases[item.asname or item.name.split(".")[0]] = full
                emit("PY-IMPORT", node.lineno, "info", "Verify import origin and effects")
        elif isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            origin = qualified(node.value)
            if origin:
                aliases.update(dict.fromkeys(names, origin))
            if reads_data(node.value, sensitive):
                sensitive.update(names)
        elif isinstance(node, ast.Call):
            call = qualified(node.func)
            for key in ("NET", "RUN", "WRITE", "READ"):
                if PATTERNS[key].search(call):
                    emit("PY-" + key, node.lineno, RULES[key][0], RULES[key][2])
            if (PATTERNS["NET"].search(call) or PATTERNS["RUN"].search(call)) and reads_data(node, sensitive):
                emit("PY-FLOW", node.lineno, "high", "Possible sensitive input to transfer or command")
            if call == "open" and any(isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                                      and re.search("[wax+]", arg.value) for arg in node.args[1:2]):
                emit("PY-WRITE", node.lineno, "high", "File opened for changes")


def reads_data(node, sensitive):
    return any(isinstance(item, ast.Name) and item.id in sensitive
               or isinstance(item, ast.Attribute) and item.attr in {"environ", "getenv", "read_text", "read_bytes"}
               or isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
               and item.func.id in {"open", "getenv"} for item in ast.walk(node))


def inspect_file(name, data, row, findings):
    def emit(rule, line, severity, reason):
        if len(findings) >= MAX_FINDINGS:
            raise Gap("finding limit")
        findings.append(dict(path=name, line=line, id=rule, severity=severity, reason=reason))

    ext = Path(name).suffix.lower()
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Gap("opaque or non-UTF-8") from None
    language, pattern = LANGUAGE.get(ext, ("text", None))
    row["analysis"] = language + " heuristic"
    for number, line in enumerate(source.split("\n"), 1):
        if number > 50000:
            raise Gap("line limit")
        if any(unicodedata.category(char) == "Cf" or ord(char) < 32 and char not in "\r\t"
               for char in line):
            emit("UNICODE", number, "medium", "Hidden formatting or control character")
        for key, regex in PATTERNS.items():
            if regex.search(line):
                emit(key, number, RULES[key][0], RULES[key][2])
        if pattern and re.search(pattern, line, re.I):
            emit(language.upper(), number, "medium", "Language-specific execution or external effect")
    if (ext in OPAQUE or b"\0" in data or data.startswith((b"MZ", b"\x7fELF", b"PK\x03\x04"))
            or row["executable"] and not ext and not source.startswith("#!")):
        raise Gap("opaque or unsupported executable")
    if ext in {".py", ".pyw"} or source.startswith("#!") and "python" in source.partition("\n")[0]:
        row["analysis"] = "Python AST and text heuristic"
        python_checks(source, emit)


def inventory_matches(hashes, name, entries):
    prefix = f"skills/{name}/"
    expected = {key.removeprefix(prefix): value for key, value in hashes.items() if key.startswith(prefix)}
    folders = {parent.as_posix() for key in expected for parent in Path(key).parents if parent != Path(".")}
    actual = {key: row["sha256"] for key, row in entries.items() if row["type"] == "file"}
    return ("SKILL.md" in actual and expected == actual
            and folders == {key for key, row in entries.items() if row["type"] == "directory"})


def read_object(path):
    data = json.loads(read_file(path, checked(path), MIB).decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise Gap("invalid project record")
    return data


def selected_skills(settings, release, hashes):
    project = read_object(settings / "project.json")
    home = release.parent.parent
    if project.get("schema_version") != 1:
        return []
    if project.get("policy") == "pinned":
        selected = project.get("release")
    elif project.get("policy") == "follow":
        selected = read_object(home / "active.json").get("release")
    else:
        return []
    profile_id = project.get("profile")
    if (selected != release.name or not isinstance(profile_id, str)
            or not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", profile_id)):
        return []
    profile = project.get("profile_snapshot")
    if profile is None:
        custom = home / "profiles" / f"{profile_id}.json"
        if custom.exists():
            profile = read_object(directory(home / "profiles") / custom.name)
        else:
            path = directory(release / "profiles") / custom.name
            raw = read_file(path, checked(path), MIB)
            if hashlib.sha256(raw).hexdigest() != hashes.get(f"profiles/{custom.name}"):
                return []
            profile = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(profile, dict) or profile.get("id") != profile_id:
        return []
    skills = profile.get("skills")
    if not isinstance(skills, list) or not all(isinstance(name, str) for name in skills):
        return []
    return skills


def bundle_result(args, root, entries):
    result = dict(status="scan-required", origin="rigsmith", release=args.release,
                  skill_id=args.skill_id, reason="invalid bundled origin or release")
    release = directory(Path(__file__).absolute().parents[3])
    if (not re.fullmatch("[a-f0-9]{64}", args.release) or release.name != args.release
            or release.parent.name != "releases"
            or not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", args.skill_id)
            or str(root) != str(release / "skills" / args.skill_id)):
        return result
    manifest = release / "release.json"
    data = read_file(manifest, checked(manifest), 8 * MIB)
    archive = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(archive, dict) or archive.get("version_hash") != args.release:
        return result
    hashes = archive.get("files")
    canonical = json.dumps(hashes, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    if type(hashes) is not dict or hashlib.sha256(canonical).hexdigest() != args.release:
        return result
    general = directory(release / "instructions") / "general.md"
    guidance = read_file(general, checked(general), MIB)
    if (hashlib.sha256(guidance).hexdigest() != hashes.get("instructions/general.md")
            or b"check-bundle" not in guidance or f"skills/harness-skill-scanner/scripts/scan.py" not in hashes):
        result["reason"] = "missing bundled review support"
        return result
    settings = directory(directory(args.project_root) / ".rigsmith")
    selected = selected_skills(settings, release, hashes)
    scanner = "harness-skill-scanner"
    if scanner not in selected or args.skill_id not in selected:
        result["reason"] = "release or selection mismatch"
        return result
    policy = settings / "trusted-skills.json"
    if not policy.exists():
        result["reason"] = "missing owner policy"
        return result
    try:
        record = read_object(policy)
    except (ValueError, RecursionError):
        result["reason"] = "invalid owner policy"
        return result
    if (set(record) != {"release", "skills"} or record["release"] != args.release
            or not isinstance(record["skills"], list)
            or any(not isinstance(key, str) or not re.fullmatch("[a-z0-9]+(-[a-z0-9]+)*", key)
                   or key not in selected for key in record["skills"])
            or len(set(record["skills"])) != len(record["skills"]) or args.skill_id not in record["skills"]):
        result["reason"] = "missing owner selection for release"
        return result
    for name in sorted({scanner, *record["skills"]}):
        if name == args.skill_id:
            rows = entries
        else:
            rows, _, gaps = inventory(directory(release / "skills" / name))
            if gaps:
                result["reason"] = "incomplete bundled inventory"
                return result
        if not inventory_matches(hashes, name, rows):
            result["reason"] = "bundled inventory mismatch"
            return result
    result.update(status="matched", reason="owner policy and raw release inventory match")
    return result


def report(args):
    root = directory(args.skill_dir)
    entries, files, gaps = inventory(root)
    findings = []
    inspected = 0
    lock = None
    if args.mode == "check-bundle":
        lock = bundle_result(args, root, entries)
    elif args.mode == "check-lock":
        lock = lock_result(args, root, files, gaps)
    else:
        for name, data in sorted(files.items()):
            try:
                inspect_file(name, data, entries[name], findings)
                inspected += 1
            except Gap as error:
                gaps.append(gap(name, error))

    again, _, errors = inventory(directory(args.skill_dir))
    for name in sorted(entries.keys() | again.keys()):
        if {k: v for k, v in entries.get(name, {}).items() if k != "analysis"} != again.get(name):
            gaps.append(dict(path=name, reason="inventory changed"))
    if errors != gaps[:len(errors)]:
        gaps.extend(errors)
    if args.mode == "check-bundle":
        if gaps or lock != bundle_result(args, root, again):
            lock.update(status="scan-required", reason="incomplete or changed bundle")
    elif lock is not None and (gaps or lock != lock_result(args, root, files, gaps)):
        lock = dict(status="scan-required", reason="incomplete or changed inventory or lock")
    if args.mode == "check-lock":
        lock.update(skill_id=args.skill_id, project_root=str(args.project_root),
                    source=args.source, skill_path=args.skill_path)
    return dict(schema_version=1, target=str(root), mode=args.mode, lock=lock,
                counts=dict(total=sum(row["type"] != "directory" for row in entries.values()),
                            inspected=inspected, findings=len(findings), gaps=len(gaps)),
                inventory=list(entries.values()), gaps=sorted(gaps, key=lambda g: (g["path"], g["reason"])),
                findings=sorted(findings, key=lambda f: (f["path"], f["line"], f["id"])))


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="mode", required=True)
    check = commands.add_parser("check-lock", allow_abbrev=False)
    bundle = commands.add_parser("check-bundle", allow_abbrev=False)
    bundle.add_argument("--release", required=True)
    for parser_mode in (check, bundle):
        parser_mode.add_argument("--project-root", required=True)
        parser_mode.add_argument("--skill-id", required=True)
    check.add_argument("--source")
    check.add_argument("--skill-path")
    for command in (check, bundle, commands.add_parser("scan", allow_abbrev=False)):
        command.add_argument("--skill-dir", required=True)
    args = parser.parse_args()
    try:
        result = report(args)
    except (OSError, ValueError, RecursionError, OverflowError, KeyError, TypeError):
        print(json.dumps(dict(schema_version=1, mode=args.mode, error="unsafe or unavailable target")))
        return 1
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
