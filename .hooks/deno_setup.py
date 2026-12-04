"""Deno package discovery, manifest configuration, audit and freshness checks."""

import json
import re
import shlex
import urllib.parse
from bisect import bisect_right
from collections.abc import Callable
from datetime import datetime
from pathlib import Path, PurePosixPath

from deno_guards import (
    DENO_SUFFIXES,
    ROOT_FMT_EXCLUDES,
    ROOT_SCAFFOLD_EXCLUDES,
    deno_relative_specifier,
    deno_settings_switch_offs,
    has_deno_js_sources,
    has_untrusted_types_entry,
    is_deno_test_file,
    prepare_deno_command,
    validate_deno_command,
    validate_deno_config,
)
from deno_jscpd import validate_deno_jscpd
from deno_test_guards import (
    deno_test_switch_offs,
    has_deno_test_call,
    reject_deno_test_targets,
)
from gate_config import Group, json_file, nonproduction_source
from project_files import missing_lock_error
from scope_check import tracked
from source_scan import blank_spans, scanned_spans, unescape_js_string
from supabase_setup import JS_MODULE_SPEC
from untrusted_input import DECLARATIONS, jsonc_config

DENO_MANIFESTS = ("deno.json", "deno.jsonc")
EXTERNAL_PREFIXES = ("npm:", "jsr:", "http://", "https://")
DENO_OUTDATED_ROW = re.compile(
    r"^│\s*(?P<pkg>(?:jsr|npm):[^│\s]+)\s*│\s*(?P<current>[^│\s]+)\s*│\s*(?P<update>[^│\s]+)\s*│\s*(?P<latest>[^│\s]+)\s*│$"
)
DENO_COMMENT_EXTERNAL_SPEC = re.compile(
    r"""(?:///+\s*<reference\b[^>]*\b(?:types|path)\s*=\s*(?:"([^"\n]+)"|'([^'\n]+)')"""
    r"""|(?://|/\*)\s*@(?:deno|ts)-types\s*=\s*(?:"([^"\n]+)"|'([^'\n]+)')"""
    r"""|@import\s+[^"'\n]*\bfrom\s*(?:"([^"\n]+)"|'([^'\n]+)'))"""
)
SPEC_PACKAGE = re.compile(r"^(?P<scheme>npm|jsr):(?P<pkg>(?:@[^/@]+/)?[^/@]+)")
SPEC_VERSION = re.compile(
    r"^(?P<scheme>npm|jsr):(?P<pkg>(?:@[^/@]+/)?[^/@]+)(?:@(?P<ver>[^/]+))?"
)
Fetch = Callable[[str], object]

__all__ = [
    "DENO_MANIFESTS",
    "DENO_SUFFIXES",
    "configure_deno",
    "deno_dependency",
    "deno_eligible",
    "deno_inline_specs",
    "deno_manifest",
    "deno_rows",
    "deno_settings_switch_offs",
    "deno_stale",
    "deno_test_switch_offs",
    "deno_update_filters",
    "deno_workspace_matches",
    "deno_workspace_members",
    "deno_workspace_root",
    "filter_deno_manifests",
    "has_deno_dependencies",
    "has_deno_test_call",
    "import_map_remaps_target",
    "inline_external_files",
    "is_deno_test_file",
    "nested_deno_children",
    "prepare_deno_command",
    "read_deno_config",
    "reject_deno_test_targets",
    "validate_deno_audit",
    "validate_deno_command",
    "validate_deno_config",
    "validate_deno_jscpd",
    "without_child_packages",
]


def deno_manifest(directory: Path) -> Path | None:
    return next(
        (path for name in DENO_MANIFESTS if (path := directory / name).is_file()),
        None,
    )


def read_deno_config(path: Path) -> dict[str, object]:
    return jsonc_config(path.name, path.read_text())


def _normalize_member(value: str) -> str:
    return value.removeprefix("./").rstrip("/")


def _segment_glob_regex(pattern: str) -> re.Pattern[str]:
    """Glob with Deno/POSIX path-segment semantics: `*` stays within one segment; `**` crosses `/`."""
    clean = pattern.removeprefix("./")
    out, index = "", 0
    while index < len(clean):
        if clean.startswith("**/", index):
            out += "(?:.*/)?"
            index += 3
        elif clean.startswith("**", index):
            out += ".*"
            index += 2
        elif clean[index] == "*":
            out += "[^/]*"
            index += 1
        elif clean[index] == "?":
            out += "[^/]"
            index += 1
        elif clean[index] == "[" and (close := clean.find("]", index + 1)) > index:
            body = clean[index + 1 : close]
            out += f"[{'^' + body[1:] if body.startswith('!') else body}]"
            index = close + 1
        else:
            out += re.escape(clean[index])
            index += 1
    return re.compile(out)


def _compile_workspace_rules(members: list[str]) -> list[tuple[bool, re.Pattern[str]]]:
    rules: list[tuple[bool, re.Pattern[str]]] = []
    for raw in members:
        neg = raw.startswith("!")
        pattern = _normalize_member(raw[1:] if neg else raw)
        if pattern:
            rules.append((neg, _segment_glob_regex(pattern)))
    return rules


def _matches_workspace_rules(
    relative: str, rules: list[tuple[bool, re.Pattern[str]]]
) -> bool:
    clean = relative.removeprefix("./").rstrip("/")
    matched = False
    for neg, regex in rules:
        if regex.fullmatch(clean):
            matched = not neg
    return matched


def deno_workspace_matches(relative: str, members: list[str]) -> bool:
    """Match workspace patterns sequentially in Deno's declaration order (last match wins)."""
    return _matches_workspace_rules(relative, _compile_workspace_rules(members))


def deno_workspace_members(directory: Path) -> list[str]:
    manifest = deno_manifest(directory)
    if manifest is None:
        return []
    raw = read_deno_config(manifest).get("workspace")
    entries = raw.get("members") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return []
    return [
        normalized
        for item in entries
        if isinstance(item, str) and (normalized := _normalize_member(item))
    ]


def _workspace_member_manifests(directory: Path) -> list[Path]:
    members = deno_workspace_members(directory)
    if not members:
        return []
    rules = _compile_workspace_rules(members)
    found: list[Path] = []
    seen: set[Path] = set()
    for pattern in members:
        if pattern.startswith("!"):
            continue
        for candidate in sorted(directory.glob(pattern)):
            if not candidate.is_dir():
                continue
            relative = candidate.relative_to(directory).as_posix()
            if not _matches_workspace_rules(relative, rules):
                continue
            manifest = deno_manifest(candidate)
            if manifest is not None and manifest.resolve() not in seen:
                seen.add(manifest.resolve())
                found.append(manifest)
    return found


def filter_deno_manifests(
    manifests: list[Path], root: Path | None = None
) -> list[Path]:
    """Keep owning Deno roots; skip folders with package.json or owned by a parent Deno workspace."""
    from deno_test_guards import reject_unowned_supabase_shared

    reject_unowned_supabase_shared(manifests, root)
    js_dirs = {path.parent for path in manifests if path.name == "package.json"}
    deno_by_dir: dict[Path, Path] = {}
    for path in manifests:
        if (
            path.name in DENO_MANIFESTS
            and path.parent not in js_dirs
            and (path.parent not in deno_by_dir or path.name == "deno.json")
        ):
            deno_by_dir[path.parent] = path
    owned: set[Path] = set()
    for owner_dir, owner_manifest in deno_by_dir.items():
        if (
            root is not None
            and nonproduction_source(owner_manifest.relative_to(root))
            and not (owner_dir / "deno.lock").exists()
        ):
            continue
        members = deno_workspace_members(owner_dir)
        if not members:
            continue
        rules = _compile_workspace_rules(members)
        for candidate_dir in deno_by_dir:
            if candidate_dir != owner_dir and candidate_dir.is_relative_to(owner_dir):
                relative = candidate_dir.relative_to(owner_dir).as_posix()
                if _matches_workspace_rules(relative, rules):
                    owned.add(candidate_dir)
    kept_deno = {path for folder, path in deno_by_dir.items() if folder not in owned}
    return [
        path
        for path in manifests
        if path.name not in DENO_MANIFESTS or path in kept_deno
    ]


def _is_external_specifier(value: object) -> bool:
    return isinstance(value, str) and value.startswith(EXTERNAL_PREFIXES)


def _mapping_declares_deps(config: dict[str, object]) -> bool:
    imports = config.get("imports")
    if isinstance(imports, dict) and any(
        _is_external_specifier(val) for val in imports.values()
    ):
        return True
    scopes = config.get("scopes")
    if isinstance(scopes, dict):
        for scope in scopes.values():
            if isinstance(scope, dict) and any(
                _is_external_specifier(val) for val in scope.values()
            ):
                return True
    return False


def _manifest_external_types(config: dict[str, object]) -> list[str]:
    options = config.get("compilerOptions")
    if not isinstance(options, dict):
        return []
    types = options.get("types")
    if not isinstance(types, list):
        return []
    return [item for item in types if _is_external_specifier(item)]


def _manifest_declares_deps(manifest: Path, config: dict[str, object]) -> bool:
    if _manifest_external_types(config):
        return True
    if isinstance(config.get("imports"), dict) or isinstance(
        config.get("scopes"), dict
    ):
        return _mapping_declares_deps(config)
    imp_map = config.get("importMap")
    if (
        isinstance(imp_map, str)
        and (map_path := resolve_deno_import_map(manifest.parent, imp_map))
        and map_path.is_file()
    ):
        try:
            return _mapping_declares_deps(read_deno_config(map_path))
        except (OSError, ValueError, TypeError):
            return False
    return False


def _inline_external_specifiers(source: str, suffix: str) -> list[str]:
    spans = scanned_spans(source, suffix)
    specs: list[str] = []
    for is_comment, start, end, _ in spans:
        if not is_comment:
            continue
        for match in DENO_COMMENT_EXTERNAL_SPEC.finditer(source[start:end]):
            spec = next((group for group in match.groups() if group), "")
            if spec.startswith(EXTERNAL_PREFIXES):
                specs.append(spec)
    cleaned = blank_spans(
        source, ((start, end) for is_comment, start, end, _ in spans if is_comment)
    )
    blocked = [(start, end) for _, start, end, _ in spans]
    starts = [start for start, _ in blocked]
    for match in JS_MODULE_SPEC.finditer(cleaned):
        idx = bisect_right(starts, match.start()) - 1
        if idx >= 0 and match.start() < blocked[idx][1]:
            continue
        raw = next((group for group in match.groups() if group is not None), "")
        spec = unescape_js_string(raw)
        if spec.startswith(EXTERNAL_PREFIXES):
            specs.append(spec)
    return specs


def _entrypoint_args_hint(files: list[str]) -> str:
    return "".join(f" --entrypoint {shlex.quote(rel)}" for rel in files)


def _types_dep_entrypoints(directory: Path, tracked_files: list[str]) -> list[str]:
    manifest = deno_manifest(directory)
    if manifest is None or not tracked_files:
        return []
    base = directory.resolve()
    extra: list[str] = []
    for current in (manifest, *_workspace_member_manifests(directory)):
        try:
            cfg = read_deno_config(current)
        except (OSError, ValueError, TypeError):
            continue
        if not _manifest_external_types(cfg):
            continue
        member_dir = current.parent.resolve()
        prefix = (
            ""
            if member_dir == base
            else member_dir.relative_to(base).as_posix().rstrip("/") + "/"
        )
        match = next(
            (
                rel
                for rel in tracked_files
                if (not prefix or rel.startswith(prefix))
                and PurePosixPath(rel).parts[0] not in ROOT_SCAFFOLD_EXCLUDES
                and not rel.endswith((".d.ts", ".d.mts", ".d.cts"))
            ),
            None,
        )
        if match and match not in extra:
            extra.append(match)
    return extra


def inline_external_files(directory: Path) -> list[str]:
    tracked_files = sorted(tracked(directory, DENO_SUFFIXES))
    found: list[str] = []
    for rel in tracked_files:
        path = directory / rel
        if _inline_external_specifiers(path.read_text(errors="replace"), path.suffix):
            found.append(rel)
    for rel in _types_dep_entrypoints(directory, tracked_files):
        if rel not in found:
            found.append(rel)
    return sorted(found)


def has_deno_dependencies(directory: Path) -> bool:
    manifest = deno_manifest(directory)
    if manifest is None:
        return False
    if _manifest_declares_deps(manifest, read_deno_config(manifest)):
        return True
    for child in _workspace_member_manifests(directory):
        if _manifest_declares_deps(child, read_deno_config(child)):
            return True
    return bool(inline_external_files(directory))


def deno_workspace_root(directory: Path, root: Path | None = None) -> Path:
    """Return the owning ancestor Deno workspace root if directory is a declared member, else directory."""
    resolved = directory.resolve()
    bound = root.resolve() if root is not None else None
    for ancestor in resolved.parents:
        if bound is not None and not ancestor.is_relative_to(bound):
            break
        if deno_manifest(ancestor) is not None and (
            members := deno_workspace_members(ancestor)
        ):
            relative = resolved.relative_to(ancestor).as_posix()
            if deno_workspace_matches(relative, members):
                return ancestor
        if bound is None and (ancestor / ".git").exists():
            break
    return directory


def deno_dependency(directory: Path) -> tuple[str, list[str], str]:
    lockfile = "deno.lock"
    lock_dir = deno_workspace_root(directory)
    if has_deno_dependencies(directory) and not (lock_dir / lockfile).exists():
        entry_hint = _entrypoint_args_hint(inline_external_files(directory))
        raise missing_lock_error(
            lock_dir,
            lockfile,
            f"{directory}: deno.lock is required; run `deno install --lockfile-only{entry_hint}` and commit deno.lock",
        )
    return "deno", ["deno", "install", "--frozen"], lockfile


def nested_deno_children(
    root: Path, directory: Path, package: Group, packages: list[Group]
) -> list[str]:
    return sorted(
        (root / other["path"]).resolve().relative_to(directory.resolve()).as_posix()
        for other in packages
        if other.get("language") == "deno"
        and other["path"] != package["path"]
        and (root / other["path"]).resolve().is_relative_to(directory.resolve())
    )


def deno_adapt_workspace(
    root: Path, directory: Path, package: Group, lock_name: str
) -> Path:
    """Resolve the effective deno.lock path and ensure workspace members run `deno outdated -r`."""
    ws_root = deno_workspace_root(directory, root)
    if deno_workspace_members(directory) or ws_root != directory.resolve():
        for gate in package["checks"]:
            command = gate["command"]
            if (
                gate.get("role") == "freshness"
                and command
                and command[0] == "deno"
                and "-r" not in command
                and "--recursive" not in command
            ):
                command.append("-r")
    return ws_root / lock_name


def without_child_packages(
    root: Path,
    directory: Path,
    group: Group,
    groups: list[Group],
    files: set[Path],
    *,
    include_tests: bool = False,
) -> set[Path]:
    result = files
    if group.get("language") == "deno" and not include_tests:
        base = directory.resolve()
        result = {
            path for path in result if not is_deno_test_file(path.relative_to(base))
        }
    if not groups:
        return result
    from dependency_graph import SOURCE_SUFFIXES

    base = directory.resolve()
    children = [
        (
            (root / other["path"]).resolve(),
            SOURCE_SUFFIXES.get(other.get("language", ""), frozenset()),
        )
        for other in groups
        if other["path"] != group["path"]
        and (root / other["path"]).resolve().is_relative_to(base)
    ]
    if not children:
        return result
    return {
        path
        for path in result
        if not any(
            path.is_relative_to(child_dir) and path.suffix in child_suffixes
            for child_dir, child_suffixes in children
        )
    }


def configure_deno(
    root: Path,
    directory: Path,
    package: Group,
    packages: list[Group],
    changes: dict[str, str],
) -> None:
    """Wire untrusted-input.d.ts, checkJs, root scaffold/fmt excludes and parent Fallow ignores for Deno."""
    from untrusted_input import fallow_ignores_pattern

    manifest = deno_manifest(directory)
    if manifest is not None:
        _configure_deno_manifest(root, directory, manifest, changes)
    relative = PurePosixPath(package["path"]).as_posix()
    if relative == ".":
        return
    for parent in packages:
        parent_dir = (root / parent["path"]).resolve()
        if parent.get(
            "language"
        ) == "javascript" and directory.resolve().is_relative_to(parent_dir):
            subpath = directory.resolve().relative_to(parent_dir).as_posix()
            fallow_ignores_pattern(root, parent_dir, f"{subpath}/**", changes)


def _missing_root_fmt_excludes(
    config: dict[str, object], at_root: bool
) -> tuple[dict[str, object], list[str], list[str]]:
    fmt = config.get("fmt")
    fmt_dict = dict(fmt) if isinstance(fmt, dict) else {}
    raw_fmt_exc = fmt_dict.get("exclude")
    fmt_excludes = list(raw_fmt_exc) if isinstance(raw_fmt_exc, list) else []
    missing = (
        [item for item in ROOT_FMT_EXCLUDES if item not in fmt_excludes]
        if at_root
        else []
    )
    return fmt_dict, fmt_excludes, missing


def _deno_manifest_edits(
    root: Path, directory: Path, config: dict[str, object]
) -> tuple[
    dict[str, object],
    list[object],
    bool,
    bool,
    list[str],
    dict[str, object],
    list[str],
    list[str],
]:
    options = config.get("compilerOptions")
    options_dict: dict[str, object] = (
        {str(key): value for key, value in options.items()}
        if isinstance(options, dict)
        else {}
    )
    raw_types = options_dict.get("types")
    types: list[object] = list(raw_types) if isinstance(raw_types, list) else []
    target = (root / DECLARATIONS).resolve()
    needs_types = not has_untrusted_types_entry(types, target, directory)
    needs_check_js = (
        has_deno_js_sources(directory) and options_dict.get("checkJs") is not True
    )
    at_root = directory.resolve() == root.resolve()
    raw_excludes = config.get("exclude")
    excludes: list[object] = (
        list(raw_excludes) if isinstance(raw_excludes, list) else []
    )
    missing_excludes = (
        [folder for folder in ROOT_SCAFFOLD_EXCLUDES if folder not in excludes]
        if at_root
        else []
    )
    fmt_dict, fmt_excludes, missing_fmt = _missing_root_fmt_excludes(config, at_root)
    return (
        options_dict,
        types,
        needs_types,
        needs_check_js,
        missing_excludes,
        fmt_dict,
        fmt_excludes,
        missing_fmt,
    )


def _jsonc_manifest_error(
    name: str,
    declarations: str,
    needs_types: bool,
    needs_check_js: bool,
    missing_excludes: list[str],
    missing_fmt: list[str],
) -> str:
    steps = [
        step
        for needed, step in (
            (needs_types, f'add "{declarations}" to compilerOptions.types'),
            (needs_check_js, "set compilerOptions.checkJs to true"),
            (bool(missing_excludes), f"add {missing_excludes!r} to exclude"),
            (bool(missing_fmt), f"add {missing_fmt!r} to fmt.exclude"),
        )
        if needed
    ]
    return f"{name}: {'; '.join(steps)}, then rerun setup"


def _configure_deno_manifest(
    root: Path, directory: Path, manifest: Path, changes: dict[str, str]
) -> None:
    name = manifest.relative_to(root).as_posix()
    text = changes.get(name) or manifest.read_text()
    config = jsonc_config(name, text)
    target = (root / DECLARATIONS).resolve()
    declarations = deno_relative_specifier(target, directory)
    (
        options_dict,
        types,
        needs_types,
        needs_check_js,
        missing_excludes,
        fmt_dict,
        fmt_excludes,
        missing_fmt,
    ) = _deno_manifest_edits(root, directory, config)
    if not (needs_types or needs_check_js or missing_excludes or missing_fmt):
        return
    try:
        plain = json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(
            _jsonc_manifest_error(
                name,
                declarations,
                needs_types,
                needs_check_js,
                missing_excludes,
                missing_fmt,
            )
        ) from error
    if needs_types:
        cleaned = [
            item
            for item in types
            if not (isinstance(item, str) and (directory / item).resolve() == target)
        ]
        options_dict["types"] = [*cleaned, declarations]
    if needs_check_js:
        options_dict["checkJs"] = True
    if needs_types or needs_check_js:
        plain["compilerOptions"] = options_dict
    if missing_excludes:
        raw_excludes = config.get("exclude")
        excludes = list(raw_excludes) if isinstance(raw_excludes, list) else []
        plain["exclude"] = [*excludes, *missing_excludes]
    if missing_fmt:
        fmt_dict["exclude"] = [*fmt_excludes, *missing_fmt]
        plain["fmt"] = fmt_dict
    changes[name] = json_file(root, plain)


def _collect_import_aliases(manifest: Path, aliases: dict[str, list[str]]) -> None:
    try:
        imports = read_deno_config(manifest).get("imports")
    except (OSError, ValueError):
        return
    if not isinstance(imports, dict):
        return
    for key, value in imports.items():
        if (
            isinstance(key, str)
            and isinstance(value, str)
            and (match := SPEC_PACKAGE.match(value))
        ):
            canonical = f"{match['scheme']}:{match['pkg']}"
            aliases.setdefault(canonical, []).append(key.rstrip("/"))


def deno_update_filters(directory: Path, specs: list[str]) -> list[str]:
    """Map registry specifiers to declared import-map alias keys; return [] if any cannot be mapped."""
    manifest = deno_manifest(directory)
    if manifest is None:
        return []
    aliases: dict[str, list[str]] = {}
    for current in [manifest, *_workspace_member_manifests(directory)]:
        _collect_import_aliases(current, aliases)
    chosen: list[str] = []
    for spec in specs:
        keys = aliases.get(spec)
        if not keys:
            return []
        chosen.extend(alias for alias in keys if alias not in chosen)
    return chosen


def _deno_lock_has_jsr(directory: Path) -> bool:
    lock_path = deno_workspace_root(directory) / "deno.lock"
    if not lock_path.is_file():
        return False
    try:
        parsed = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False
    jsr = parsed.get("jsr")
    if isinstance(jsr, dict) and jsr:
        return True
    specs = parsed.get("specifiers")
    return isinstance(specs, dict) and any(
        isinstance(key, str) and key.startswith("jsr:") for key in specs
    )


def validate_deno_audit(path: Path, directory: Path | None = None) -> None:
    text = path.read_text()
    if (
        "No known vulnerabilities found" not in text
        or "Found " in text
        or "Severity:" in text
    ):
        raise ValueError(
            "Deno audit reported vulnerabilities or an incomplete scan; inspect the audit output"
        )
    if directory is not None and _deno_lock_has_jsr(directory):
        print(
            "note: deno audit checks npm dependencies in deno.lock; "
            "JSR packages have no native Deno advisory feed yet."
        )


def deno_rows(text: str) -> list[tuple[str, str, str]]:
    stripped = text.strip()
    if not stripped:
        return []
    rows = [
        (match["pkg"], match["current"], match["latest"])
        for line in stripped.splitlines()
        if (match := DENO_OUTDATED_ROW.match(line.strip()))
    ]
    if not rows and "Package" not in stripped:
        raise ValueError("deno outdated printed no recognizable report")
    return rows


def _lock_specifiers(directory: Path) -> dict[str, str]:
    lock_path = deno_workspace_root(directory) / "deno.lock"
    if not lock_path.is_file():
        return {}
    try:
        parsed = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    specs = parsed.get("specifiers") if isinstance(parsed, dict) else None
    if not isinstance(specs, dict):
        return {}
    return {
        key: val
        for key, val in specs.items()
        if isinstance(key, str) and isinstance(val, str)
    }


def _resolve_inline_version(
    raw_spec: str, canonical: str, declared: str | None, locked: dict[str, str]
) -> str | None:
    base_spec = f"{canonical}@{declared}" if declared else canonical
    raw_locked = (
        locked.get(raw_spec)
        or locked.get(base_spec)
        or (locked.get(f"{canonical}@*") if not declared else None)
    )
    if raw_locked:
        return raw_locked.split("_", 1)[0].strip()
    if declared:
        return declared.lstrip("^~>=<").strip() or None
    return None


def _add_inline_spec(
    raw_spec: str,
    locked: dict[str, str],
    seen: list[tuple[str, str]],
    seen_set: set[tuple[str, str]],
) -> None:
    parsed = SPEC_VERSION.match(raw_spec)
    if not parsed:
        return
    canonical = f"{parsed['scheme']}:{parsed['pkg']}"
    version = _resolve_inline_version(raw_spec, canonical, parsed.group("ver"), locked)
    if version and (canonical, version) not in seen_set:
        seen_set.add((canonical, version))
        seen.append((canonical, version))


def deno_inline_specs(directory: Path) -> list[tuple[str, str]]:
    """Return all distinct (canonical npm/jsr package, current version) pairs for inline and compilerOptions.types deps."""
    locked = _lock_specifiers(directory)
    seen: list[tuple[str, str]] = []
    seen_set: set[tuple[str, str]] = set()
    if manifest := deno_manifest(directory):
        for current in (manifest, *_workspace_member_manifests(directory)):
            try:
                cfg = read_deno_config(current)
            except (OSError, ValueError, TypeError):
                continue
            for raw_spec in _manifest_external_types(cfg):
                _add_inline_spec(raw_spec, locked, seen, seen_set)
    for rel in inline_external_files(directory):
        path = directory / rel
        for raw_spec in _inline_external_specifiers(
            path.read_text(errors="replace"), path.suffix
        ):
            _add_inline_spec(raw_spec, locked, seen, seen_set)
    return seen


def deno_eligible(
    spec: str, fetch: Fetch, cutoff: datetime, ceiling: str | None
) -> str | None:
    from freshness import newer, newest, released_before

    if spec.startswith("jsr:"):
        name = spec.removeprefix("jsr:")
        package = fetch(f"https://jsr.io/{name}/meta.json")
        if not isinstance(package, dict) or not isinstance(
            package.get("versions"), dict
        ):
            raise TypeError(f"JSR returned an unreadable record for {name}")
        return newest(
            [
                version
                for version, meta in package["versions"].items()
                if isinstance(meta, dict)
                and not meta.get("yanked")
                and released_before(meta.get("createdAt"), cutoff)
                and (ceiling is None or not newer(version, ceiling))
            ]
        )
    if spec.startswith("npm:"):
        name = spec.removeprefix("npm:")
        package = fetch(
            f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}"
        )
        if not isinstance(package, dict) or not isinstance(package.get("time"), dict):
            raise TypeError(f"npm returned an unreadable record for {name}")
        versions = package.get("versions")
        known = set(versions) if isinstance(versions, dict) else set(package["time"])
        return newest(
            [
                version
                for version, stamp in package["time"].items()
                if version in known
                and released_before(stamp, cutoff)
                and (ceiling is None or not newer(version, ceiling))
            ]
        )
    return None


def deno_stale(
    text: str,
    fetch: Fetch,
    cutoff: datetime,
    directory: Path | None = None,
) -> list[tuple[str, str, str]]:
    from freshness import behind

    rows = deno_rows(text)
    ceilings: dict[str, str | None] = {spec: latest for spec, _, latest in rows}
    pairs = [(spec, current) for spec, current, _ in rows]
    seen_pairs = set(pairs)
    if directory is not None:
        from deno_test_guards import deno_manifest_specs

        specs = deno_inline_specs(directory) + deno_manifest_specs(directory)
        for spec, current in specs:
            if (spec, current) not in seen_pairs:
                seen_pairs.add((spec, current))
                ceilings.setdefault(spec, None)
                pairs.append((spec, current))
    return behind(
        pairs, lambda spec: deno_eligible(spec, fetch, cutoff, ceilings[spec])
    )


def deno_freshness_step(
    directory: Path, command: list[str], stale: list[tuple[str, str, str]]
) -> str:
    """Return an accurate repair instruction covering manifest, import-map, and inline Deno dependencies."""
    from deno_test_guards import deno_freshness_step_text

    return deno_freshness_step_text(directory, command, stale)


def _resolve_map_path(base: Path, spec: str) -> Path | None:
    from project_files import resolve_file_url

    if spec.startswith(("file:", "./", "../", "/")):
        return resolve_file_url(base, spec)
    return None


def _mapping_remaps_target(base: Path, mapping: object, target: Path) -> str | None:
    if not isinstance(mapping, dict):
        return None
    for key, val in mapping.items():
        if not isinstance(key, str) or not isinstance(val, str):
            continue
        key_path = _resolve_map_path(base, key)
        if key_path is None:
            continue
        if key.endswith("/"):
            if not target.is_relative_to(key_path):
                continue
            val_path = _resolve_map_path(base, val) if val.endswith("/") else None
            dest = (
                (val_path / target.relative_to(key_path)).resolve()
                if val_path is not None
                else None
            )
            if dest != target:
                return key
        elif key_path == target and _resolve_map_path(base, val) != target:
            return key
    return None


def resolve_deno_import_map(directory: Path, imp_map: str) -> Path | None:
    """Resolve a relative, absolute, percent-encoded, or file: importMap URL to a local Path."""
    from project_files import resolve_file_url

    return resolve_file_url(directory, imp_map)


def _config_import_maps(
    directory: Path, config: dict[str, object]
) -> tuple[list[tuple[Path, dict[str, object]]], str | None]:
    base = directory.resolve()
    if isinstance(config.get("imports"), dict) or isinstance(
        config.get("scopes"), dict
    ):
        return [(base, config)], None
    imp_map = config.get("importMap")
    if not isinstance(imp_map, str):
        return [], None
    map_path = resolve_deno_import_map(directory, imp_map)
    if map_path is None:
        return [], f"importMap ({imp_map[:40]})"
    if map_path.is_file():
        try:
            return [(map_path.parent.resolve(), read_deno_config(map_path))], None
        except (OSError, ValueError, TypeError):
            return [], f"unreadable importMap ({imp_map[:40]})"
    return [], None


def _scope_applies_to(base: Path, prefix: str, referrer: Path) -> bool:
    from project_files import resolve_file_url

    scope_path = resolve_file_url(base, prefix)
    if scope_path is None:
        return False
    return referrer == scope_path or (
        prefix.endswith("/") and referrer.is_relative_to(scope_path)
    )


def import_map_remaps_target(
    directory: Path,
    config: dict[str, object],
    root: Path,
    target: Path,
    manifest_path: Path | None = None,
) -> str | None:
    """Return the offending import-map key if manifest or workspace import maps remap target elsewhere."""
    sources, err = _config_import_maps(directory, config)
    if err is not None:
        return err
    ws_root = deno_workspace_root(directory, root).resolve()
    if ws_root != directory.resolve() and (ws_manifest := deno_manifest(ws_root)):
        try:
            ws_sources, ws_err = _config_import_maps(
                ws_root, read_deno_config(ws_manifest)
            )
            if ws_err is not None:
                return ws_err
            sources.extend(ws_sources)
        except (OSError, ValueError, TypeError):
            pass
    referrer = (
        manifest_path or deno_manifest(directory) or (directory / "deno.json")
    ).resolve()
    for base, cfg in sources:
        if hit := _mapping_remaps_target(base, cfg.get("imports"), target):
            return hit
        scopes = cfg.get("scopes")
        if isinstance(scopes, dict):
            for prefix, scoped in scopes.items():
                if (
                    isinstance(prefix, str)
                    and _scope_applies_to(base, prefix, referrer)
                    and (hit := _mapping_remaps_target(base, scoped, target))
                ):
                    return hit
    return None
