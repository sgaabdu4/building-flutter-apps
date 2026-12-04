"""Refuse Vulture and Deptry switch-offs, test-only private Python helpers and empty Python files."""

import fnmatch
import json
import re
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import cast

from comments import UNOWNED
from generated_marks import generated_sources
from project_files import GIT_LISTING
from python_dead_code_ast import DEAD_CODE_HEADER, dead_code_hits
from python_setup import entry_point_names
from scope_check import SOURCE_FOLDERS, installed_files

__all__ = [
    "DEAD_CODE_HEADER",
    "dead_code_hits",
    "deptry_command",
    "deptry_scanned_files",
    "package_python_files",
    "parse_deptry_cli",
    "parse_vulture_cli",
    "resolve_deptry_config",
    "resolve_vulture_config",
    "settings_switch_offs",
    "validate_dead_code_command",
    "vulture_command",
    "vulture_match_exclude",
    "vulture_scanned_files",
]

VULTURE_MAX_CONFIDENCE = 60
WILDCARD_CHARS = "*?["
LAUNCHER_VALUE_FLAGS = frozenset(
    {"--with", "--upgrade-package", "--refresh-package", "--from", "-w"}
)
DEPTRY_DEFAULT_EXCLUDE = (
    "venv",
    r"\.venv",
    r"\.direnv",
    "tests",
    r"\.git",
    r"setup\.py",
)
TOML_HEADER = re.compile(r"^\s*\[+\s*([^\]]+?)\s*\]+")
RUST_END_ANCHOR = re.compile(r"(?<!\\)((?:\\\\)*)\\z")

VULTURE_DEFAULTS: dict[str, object] = {
    "config": "pyproject.toml",
    "min_confidence": 0,
    "paths": [],
    "exclude": [],
    "ignore_decorators": [],
    "ignore_names": [],
    "make_whitelist": False,
    "sort_by_size": False,
    "verbose": False,
}
VULTURE_VALUE_FLAGS = frozenset(
    {
        "--exclude",
        "--ignore-decorators",
        "--ignore-names",
        "--min-confidence",
        "--config",
    }
)
VULTURE_BOOL_FLAGS = {
    "--make-whitelist": "make_whitelist",
    "--sort-by-size": "sort_by_size",
    "-v": "verbose",
    "--verbose": "verbose",
}
DEPTRY_VALUE_FLAGS = {
    "--config": "config",
    "-i": "ignore",
    "--ignore": "ignore",
    "-pri": "per_rule_ignores",
    "--per-rule-ignores": "per_rule_ignores",
    "-e": "exclude",
    "--exclude": "exclude",
    "-ee": "extend_exclude",
    "--extend-exclude": "extend_exclude",
    "-kf": "known_first_party",
    "--known-first-party": "known_first_party",
    "-o": "json_output",
    "--json-output": "json_output",
    "-rf": "requirements_files",
    "--requirements-files": "requirements_files",
    "-rfd": "requirements_files_dev",
    "--requirements-files-dev": "requirements_files_dev",
    "-gwe": "github_warning_errors",
    "--github-warning-errors": "github_warning_errors",
    "-pmnm": "package_module_name_map",
    "--package-module-name-map": "package_module_name_map",
    "-oddg": "optional_dependencies_dev_groups",
    "--optional-dependencies-dev-groups": "optional_dependencies_dev_groups",
    "-ddg": "pep621_dev_dependency_groups",
    "--pep621-dev-dependency-groups": "pep621_dev_dependency_groups",
    "-nddg": "non_dev_dependency_groups",
    "--non-dev-dependency-groups": "non_dev_dependency_groups",
}
DEPTRY_MULTI_KEYS = frozenset({"exclude", "extend_exclude", "known_first_party"})
DEPTRY_SHORT_BOOLS = {"v": "verbose"}
DEPTRY_SHORT_VALUES = {"i": "ignore", "e": "exclude", "o": "json_output"}
DEPTRY_BOOL_FLAGS = {
    "-v": "verbose",
    "--verbose": "verbose",
    "--no-ansi": "no_ansi",
    "-nb": "ignore_notebooks",
    "--ignore-notebooks": "ignore_notebooks",
    "-go": "github_output",
    "--github-output": "github_output",
    "--experimental-namespace-package": "experimental_namespace_package",
    "--enforce-posix-paths": "enforce_posix_paths",
}
DEPTRY_DEFAULT_PATTERNS = tuple(re.compile(pat) for pat in DEPTRY_DEFAULT_EXCLUDE)


def _tool_args(command: list[str], tool: str) -> list[str] | None:
    skip = False
    for index, word in enumerate(command):
        if skip:
            skip = False
            continue
        flag, equals, _ = word.partition("=")
        if flag in LAUNCHER_VALUE_FLAGS:
            skip = not equals
            continue
        if PurePosixPath(word).name.split("@", 1)[0] == tool:
            return command[index + 1 :]
    return None


def vulture_command(command: list[str]) -> list[str] | None:
    return _tool_args(command, "vulture")


def deptry_command(command: list[str]) -> list[str] | None:
    return _tool_args(command, "deptry")


def _tracked_python_files(directory: Path) -> list[str]:
    result = subprocess.run(
        [*GIT_LISTING, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return sorted(
            name
            for name in result.stdout.split("\0")
            if name.endswith(".py")
            and (directory / name).is_file()
            and not (directory / name).is_symlink()
        )
    return sorted(
        path.relative_to(directory).as_posix()
        for path in directory.rglob("*.py")
        if path.is_file()
        and not path.is_symlink()
        and not (SOURCE_FOLDERS & set(path.relative_to(directory).parts))
    )


def _configured_child_prefixes(directory: Path) -> set[str]:
    gates_file = directory / "hard-eng.gates.json"
    if not gates_file.is_file():
        return set()
    try:
        data = json.loads(gates_file.read_text(errors="replace"))
    except (OSError, ValueError):
        return set()
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        return set()
    prefixes: set[str] = set()
    for group in packages:
        path = group.get("path") if isinstance(group, dict) else None
        clean = (
            PurePosixPath(path).as_posix().strip("/") if isinstance(path, str) else ""
        )
        if clean and clean != ".":
            prefixes.add(clean + "/")
    return prefixes


def _manifest_child_prefixes(directory: Path) -> set[str]:
    prefixes: set[str] = set()
    for manifest in directory.rglob("pyproject.toml"):
        parent = manifest.parent
        if parent == directory:
            continue
        rel = parent.relative_to(directory)
        if SOURCE_FOLDERS & set(rel.parts) or rel.as_posix().startswith(UNOWNED):
            continue
        if (parent / "uv.lock").exists() or (parent / "poetry.lock").exists():
            prefixes.add(rel.as_posix().rstrip("/") + "/")
    return prefixes


def _child_package_prefixes(directory: Path) -> tuple[str, ...]:
    return tuple(
        sorted(
            _configured_child_prefixes(directory) | _manifest_child_prefixes(directory)
        )
    )


def _is_sphinx_docs(directory: Path, rel: str) -> bool:
    if PurePosixPath(rel).parts[:1] != ("docs",):
        return False
    return (directory / "docs/conf.py").is_file() or (
        directory / "docs/source/conf.py"
    ).is_file()


def _in_git_repo(directory: Path) -> bool:
    return (
        subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=directory,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def package_python_files(directory: Path) -> list[str]:
    """Tracked non-generated Python files owned by this package (excluding hooks, skills, child packages and Sphinx docs)."""
    raw = _tracked_python_files(directory)
    if not raw:
        return []
    children = _child_package_prefixes(directory)
    candidates = [
        name
        for name in raw
        if not name.startswith(UNOWNED)
        and not (SOURCE_FOLDERS & set(PurePosixPath(name).parts))
        and not _is_sphinx_docs(directory, name)
        and not name.startswith(children)
    ]
    if not candidates:
        return []
    own = installed_files(directory)
    if (directory / ".git").exists() or _in_git_repo(directory):
        own |= generated_sources(directory, candidates, generated_only=True)
    return [name for name in candidates if name not in own]


def _read_toml_table(path: Path, tool: str) -> dict[str, object]:
    try:
        data = tomllib.loads(path.read_text(errors="replace"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    section = data.get("tool")
    table = section.get(tool) if isinstance(section, dict) else None
    return dict(table) if isinstance(table, dict) else {}


def _toml_key_line(text: str, section: str, key: str) -> int:
    table = ""
    dotted = f"{section}.{key}"
    for number, line in enumerate(text.splitlines(), 1):
        header = TOML_HEADER.match(line)
        if header:
            table = header[1].strip()
            if table == dotted:
                return number
            continue
        if table == section and "=" in line:
            lhs = line.split("=", 1)[0].strip().strip('"')
            if lhs == key:
                return number
    return 1


def _make_placer(location: str, section: str, text: str | None) -> Callable[[str], str]:
    def place(key: str) -> str:
        line = _toml_key_line(text, section, key) if text is not None else 1
        return f"{location}:{line}" if text is not None else location

    return place


def _parse_int(value: str) -> int | str:
    try:
        return int(value)
    except ValueError:
        return value


def _split_flag(
    argv: list[str], index: int, value_flags: frozenset[str]
) -> tuple[str, str | None, int]:
    word = argv[index]
    flag, equals, value = word.partition("=")
    if flag in value_flags:
        if equals:
            return flag, value, index + 1
        if index + 1 < len(argv):
            return flag, argv[index + 1], index + 2
        return flag, "", index + 1
    return word, None, index + 1


def parse_vulture_cli(argv: list[str]) -> dict[str, object]:
    """Parse canonical Vulture CLI arguments; record abbreviated or unlisted flags for refusal."""
    parsed: dict[str, object] = {"config": "pyproject.toml"}
    paths: list[str] = []
    unknown: list[str] = []
    index, after_dash = 0, False
    while index < len(argv):
        word = argv[index]
        if after_dash:
            paths.append(word)
            index += 1
            continue
        if word == "--":
            after_dash = True
            index += 1
            continue
        if word in VULTURE_BOOL_FLAGS:
            parsed[VULTURE_BOOL_FLAGS[word]] = True
            index += 1
            continue
        flag, value, next_index = _split_flag(argv, index, VULTURE_VALUE_FLAGS)
        if value is not None:
            _apply_vulture_flag(parsed, flag, value)
            index = next_index
            continue
        if word.startswith("-"):
            unknown.append(word)
        else:
            paths.append(word)
        index += 1
    if paths:
        parsed["paths"] = paths
    if unknown:
        parsed["unknown_flags"] = unknown
    return parsed


def _apply_vulture_flag(parsed: dict[str, object], flag: str, value: str) -> None:
    if flag == "--min-confidence":
        parsed["min_confidence"] = _parse_int(value)
    elif flag == "--config":
        parsed["config"] = value
    elif flag in {"--exclude", "--ignore-decorators", "--ignore-names"}:
        parsed[flag[2:].replace("-", "_")] = value.split(",")


def resolve_vulture_config(directory: Path, argv: list[str]) -> dict[str, object]:
    """Merge `[tool.vulture]` from `--config` with CLI arguments (CLI overrides TOML)."""
    cli = parse_vulture_cli(argv)
    config_raw = str(cli.get("config", "pyproject.toml"))
    toml_path = (directory / config_raw).resolve()
    config: dict[str, object] = (
        _read_toml_table(toml_path, "vulture") if toml_path.is_file() else {}
    )
    config.update(cli)
    for key, default in VULTURE_DEFAULTS.items():
        config.setdefault(key, list(default) if isinstance(default, list) else default)
    return config


def vulture_match_exclude(path: Path, patterns: list[str]) -> bool:
    """Match an absolute path against Vulture exclude patterns."""
    resolved = str(path.resolve())
    for raw in patterns:
        pattern = raw if any(ch in raw for ch in WILDCARD_CHARS) else f"*{raw}*"
        if fnmatch.fnmatch(resolved, pattern):
            return True
    return False


def vulture_scanned_files(directory: Path, config: dict[str, object]) -> list[str]:
    """Python files Vulture scans for `config`, relative to `directory`."""
    raw_paths = config.get("paths")
    raw_exclude = config.get("exclude")
    paths = [str(p) for p in raw_paths] if isinstance(raw_paths, list) else []
    exclude = [str(p) for p in raw_exclude] if isinstance(raw_exclude, list) else []
    base = directory.resolve()
    scanned: set[str] = set()
    for raw in paths:
        target = (directory / raw).resolve()
        modules = (
            [target]
            if target.is_file() and target.suffix != ".pyc"
            else list(target.rglob("*.py"))
            if target.is_dir()
            else []
        )
        for module in modules:
            if not vulture_match_exclude(module, exclude) and module.is_relative_to(
                base
            ):
                scanned.add(module.relative_to(base).as_posix())
    return sorted(scanned)


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return []


def _vulture_ignore_hits(
    config: dict[str, object],
    directory: Path,
    place: Callable[[str], str],
) -> list[str]:
    hits: list[str] = []
    allowed = set(entry_point_names(directory))
    for name in _string_list(config.get("ignore_names")):
        if any(ch in name for ch in WILDCARD_CHARS):
            hits.append(
                f"{place('ignore_names')} uses wildcard {name!r} in vulture ignore_names"
            )
        elif name not in allowed:
            hits.append(
                f"{place('ignore_names')} ignores non-entry-point name {name!r} in vulture ignore_names"
            )
    for dec in _string_list(config.get("ignore_decorators")):
        if any(ch in dec for ch in WILDCARD_CHARS) or dec.strip() in {"", "@"}:
            hits.append(
                f"{place('ignore_decorators')} uses wildcard decorator {dec!r} in vulture ignore_decorators"
            )
    return hits


def _vulture_hits(
    config: dict[str, object],
    directory: Path,
    location: str,
    text: str | None = None,
    *,
    check_excludes: bool = True,
) -> list[str]:
    hits: list[str] = []
    place = _make_placer(location, "tool.vulture", text)
    confidence = config.get("min_confidence", 0)
    if (
        isinstance(confidence, bool)
        or not isinstance(confidence, int)
        or confidence > VULTURE_MAX_CONFIDENCE
    ):
        hits.append(
            f"{place('min_confidence')} sets vulture min_confidence to {confidence!r}, above the limit {VULTURE_MAX_CONFIDENCE}"
        )
    if config.get("make_whitelist") is True:
        hits.append(f"{place('make_whitelist')} enables vulture make_whitelist")
    hits += _vulture_ignore_hits(config, directory, place)
    exclude = _string_list(config.get("exclude"))
    if check_excludes and exclude:
        dropped = [
            rel
            for rel in package_python_files(directory)
            if vulture_match_exclude(directory / rel, exclude)
        ]
        if dropped:
            hits.append(
                f"{place('exclude')} excludes tracked Python file {dropped[0]} via vulture exclude"
            )
    return hits


def _parse_deptry_mapping(raw: object) -> dict[str, tuple[str, ...]]:
    if isinstance(raw, dict):
        result: dict[str, tuple[str, ...]] = {}
        for key, value in raw.items():
            if isinstance(value, str):
                result[str(key)] = (value,)
            elif isinstance(value, (list, tuple)):
                result[str(key)] = tuple(str(item) for item in value)
        return result
    if not isinstance(raw, str) or not raw.strip():
        return {}
    grouped: dict[str, list[str]] = {}
    for pair in raw.split(","):
        if "=" not in pair:
            continue
        code, _, targets = pair.partition("=")
        grouped.setdefault(code.strip(), []).extend(
            item.strip() for item in targets.split("|") if item.strip()
        )
    return {code: tuple(items) for code, items in grouped.items()}


def _parse_deptry_tuple(raw: object) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(item for item in raw.split(",") if item)
    if isinstance(raw, (list, tuple)):
        return tuple(str(item) for item in raw)
    return ()


def _parse_deptry_cluster(
    argv: list[str],
    index: int,
    parsed: dict[str, object],
    multi: dict[str, list[str]],
    unknown: list[str],
) -> int:
    """Walk Click clustered short options such as `-viDEP002` or `-ve^src/`."""
    chars = argv[index][1:]
    for pos, ch in enumerate(chars):
        if ch in DEPTRY_SHORT_BOOLS:
            parsed[DEPTRY_SHORT_BOOLS[ch]] = True
        elif ch in DEPTRY_SHORT_VALUES:
            key = DEPTRY_SHORT_VALUES[ch]
            if pos + 1 < len(chars):
                _apply_deptry_flag(parsed, multi, key, chars[pos + 1 :])
                return index + 1
            if index + 1 < len(argv):
                _apply_deptry_flag(parsed, multi, key, argv[index + 1])
                return index + 2
            _apply_deptry_flag(parsed, multi, key, "")
            return index + 1
        else:
            unknown.append(f"-{ch}")
            return index + 1
    return index + 1


def _split_deptry_option(argv: list[str], index: int) -> tuple[str, str | None, int]:
    word = argv[index]
    if word in DEPTRY_VALUE_FLAGS:
        if index + 1 < len(argv):
            return word, argv[index + 1], index + 2
        return word, "", index + 1
    flag, equals, value = word.partition("=")
    if equals and len(flag) > 2 and flag in DEPTRY_VALUE_FLAGS:
        return flag, value, index + 1
    return word, None, index + 1


def parse_deptry_cli(argv: list[str]) -> dict[str, object]:
    """Parse Deptry CLI arguments matching Click options (including clustered short flags)."""
    parsed: dict[str, object] = {}
    roots: list[str] = []
    multi: dict[str, list[str]] = {}
    unknown: list[str] = []
    index, after_dash = 0, False
    while index < len(argv):
        word = argv[index]
        if after_dash:
            roots.append(word)
            index += 1
        elif word == "--":
            after_dash = True
            index += 1
        elif word in DEPTRY_BOOL_FLAGS:
            parsed[DEPTRY_BOOL_FLAGS[word]] = True
            index += 1
        else:
            index = _parse_deptry_non_bool(argv, index, parsed, multi, roots, unknown)
    for key, values in multi.items():
        parsed[key] = tuple(values)
    if roots:
        parsed["root"] = tuple(roots)
    if unknown:
        parsed["unknown_flags"] = unknown
    return parsed


def _parse_deptry_non_bool(
    argv: list[str],
    index: int,
    parsed: dict[str, object],
    multi: dict[str, list[str]],
    roots: list[str],
    unknown: list[str],
) -> int:
    word = argv[index]
    flag, value, next_index = _split_deptry_option(argv, index)
    if value is not None:
        _apply_deptry_flag(parsed, multi, DEPTRY_VALUE_FLAGS[flag], value)
        return next_index
    if word.startswith("-") and not word.startswith("--") and len(word) > 1:
        return _parse_deptry_cluster(argv, index, parsed, multi, unknown)
    if word.startswith("-"):
        unknown.append(word)
    else:
        roots.append(word)
    return index + 1


def _apply_deptry_flag(
    parsed: dict[str, object], multi: dict[str, list[str]], key: str, value: str
) -> None:
    if key in DEPTRY_MULTI_KEYS:
        multi.setdefault(key, []).append(value)
    elif key == "ignore":
        parsed[key] = _parse_deptry_tuple(value)
    elif key == "per_rule_ignores":
        parsed[key] = _parse_deptry_mapping(value)
    else:
        parsed[key] = value


def resolve_deptry_config(directory: Path, argv: list[str]) -> dict[str, object]:
    """Merge defaults, `[tool.deptry]` from `--config`, and CLI arguments (CLI overrides TOML)."""
    cli = parse_deptry_cli(argv)
    config_raw = str(cli.get("config", "pyproject.toml"))
    toml_path = (directory / config_raw).resolve()
    raw_toml = _read_toml_table(toml_path, "deptry") if toml_path.is_file() else {}
    resolved: dict[str, object] = {
        "config": config_raw,
        "root": (".",),
        "ignore": (),
        "per_rule_ignores": {},
        "exclude": (),
        "extend_exclude": (),
        "ignore_notebooks": False,
        "known_first_party": (),
    }
    if "ignore" in raw_toml:
        resolved["ignore"] = _parse_deptry_tuple(raw_toml["ignore"])
    if "per_rule_ignores" in raw_toml:
        resolved["per_rule_ignores"] = _parse_deptry_mapping(
            raw_toml["per_rule_ignores"]
        )
    for key in ("exclude", "extend_exclude", "known_first_party"):
        if key in raw_toml:
            resolved[key] = tuple(_string_list(raw_toml[key]))
    if isinstance(raw_toml.get("ignore_notebooks"), bool):
        resolved["ignore_notebooks"] = raw_toml["ignore_notebooks"]
    resolved.update(cli)
    custom_exclude = cast("tuple[str, ...]", resolved["exclude"])
    resolved["using_default_exclude"] = not bool(custom_exclude)
    resolved["effective_exclude"] = custom_exclude or DEPTRY_DEFAULT_EXCLUDE
    return resolved


def _translate_deptry_regex(pattern: str) -> str:
    """Translate Rust regex end-of-text `\\z` anchor to Python `\\Z`."""
    return RUST_END_ANCHOR.sub(r"\1\\Z", pattern)


def _compile_patterns(
    patterns: tuple[str, ...],
) -> tuple[list[re.Pattern[str]], list[str]]:
    compiled: list[re.Pattern[str]] = []
    invalid: list[str] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(_translate_deptry_regex(pattern)))
        except re.error:
            invalid.append(pattern)
    return compiled, invalid


def _deptry_matches_compiled(rel_posix: str, compiled: list[re.Pattern[str]]) -> bool:
    parts = PurePosixPath(rel_posix).parts
    candidates = ["/".join(parts[: size + 1]) for size in range(len(parts))]
    return any(regex.match(candidate) for regex in compiled for candidate in candidates)


def deptry_scanned_files(directory: Path, config: dict[str, object]) -> list[str]:
    """Python files Deptry scans for `config`, relative to `directory`."""
    roots = cast("tuple[str, ...]", config.get("root", (".",)))
    effective = cast(
        "tuple[str, ...]", config.get("effective_exclude", DEPTRY_DEFAULT_EXCLUDE)
    )
    extended = cast("tuple[str, ...]", config.get("extend_exclude", ()))
    compiled, _ = _compile_patterns((*effective, *extended))
    base = directory.resolve()
    scanned: set[str] = set()
    for raw in roots:
        target = (directory / raw).resolve()
        if not target.is_dir():
            continue
        for file in target.rglob("*.py"):
            if not file.is_file() or not file.is_relative_to(base):
                continue
            rel = file.relative_to(base).as_posix()
            if not _deptry_matches_compiled(rel, compiled):
                scanned.add(rel)
    return sorted(scanned)


def _deptry_exclude_hits(
    patterns: tuple[str, ...],
    key: str,
    non_default: list[str],
    place: Callable[[str], str],
) -> list[str]:
    if not patterns:
        return []
    compiled, invalid = _compile_patterns(patterns)
    hits = [
        f"{place(key)} uses unreadable deptry regex {bad!r} in deptry {key}"
        for bad in invalid
    ]
    dropped = [rel for rel in non_default if _deptry_matches_compiled(rel, compiled)]
    if dropped:
        hits.append(
            f"{place(key)} excludes tracked Python file {dropped[0]} via deptry {key}"
        )
    return hits


def _deptry_hits(
    config: dict[str, object],
    directory: Path,
    location: str,
    text: str | None = None,
    *,
    check_excludes: bool = True,
) -> list[str]:
    place = _make_placer(location, "tool.deptry", text)
    hits: list[str] = []
    ignore = cast("tuple[str, ...]", config.get("ignore", ()))
    if ignore:
        hits.append(f"{place('ignore')} ignores deptry rules {', '.join(ignore)}")
    per_rule = cast("dict[str, tuple[str, ...]]", config.get("per_rule_ignores", {}))
    if per_rule:
        codes = ", ".join(sorted(per_rule))
        hits.append(
            f"{place('per_rule_ignores')} sets deptry per_rule_ignores for {codes}"
        )
    custom_exclude = cast("tuple[str, ...]", config.get("exclude", ()))
    extend_exclude = cast("tuple[str, ...]", config.get("extend_exclude", ()))
    if custom_exclude or extend_exclude:
        non_default = (
            [
                rel
                for rel in package_python_files(directory)
                if not _deptry_matches_compiled(rel, list(DEPTRY_DEFAULT_PATTERNS))
            ]
            if check_excludes
            else []
        )
        hits += _deptry_exclude_hits(custom_exclude, "exclude", non_default, place)
        hits += _deptry_exclude_hits(
            extend_exclude, "extend_exclude", non_default, place
        )
    return hits


def settings_switch_offs(root: Path, name: str, text: str) -> list[str]:
    """Vulture and Deptry switch-offs in a `pyproject.toml` file."""
    if PurePosixPath(name).name != "pyproject.toml":
        return []
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return []
    directory = (root / name).parent
    hits: list[str] = []
    if isinstance(vulture := tool.get("vulture"), dict):
        hits += _vulture_hits(dict(vulture), directory, name, text)
    if isinstance(deptry := tool.get("deptry"), dict):
        normalized: dict[str, object] = {
            "ignore": _parse_deptry_tuple(deptry.get("ignore", ())),
            "per_rule_ignores": _parse_deptry_mapping(
                deptry.get("per_rule_ignores", {})
            ),
            "exclude": tuple(_string_list(deptry.get("exclude", ()))),
            "extend_exclude": tuple(_string_list(deptry.get("extend_exclude", ()))),
        }
        hits += _deptry_hits(normalized, directory, name, text)
    return hits


def _validate_vulture_args(
    v_args: list[str], directory: Path, *, check_excludes: bool = True
) -> list[str]:
    cli = parse_vulture_cli(v_args)
    found: list[str] = []
    if unknown := _string_list(cli.get("unknown_flags")):
        found.append(
            f"vulture gate uses unlisted or abbreviated flag {', '.join(unknown)}; spell canonical flags in full"
        )
    config_path = (directory / str(cli.get("config", "pyproject.toml"))).resolve()
    if not config_path.is_relative_to(directory.resolve()):
        found.append("vulture --config points outside the package")
    else:
        resolved = resolve_vulture_config(directory, v_args)
        found += _vulture_hits(
            resolved, directory, "vulture gate", check_excludes=check_excludes
        )
    return found


def _validate_deptry_args(
    d_args: list[str], directory: Path, *, check_excludes: bool = True
) -> list[str]:
    cli = parse_deptry_cli(d_args)
    found: list[str] = []
    if unknown := _string_list(cli.get("unknown_flags")):
        found.append(f"deptry gate uses unlisted flag {', '.join(unknown)}")
    config_path = (directory / str(cli.get("config", "pyproject.toml"))).resolve()
    if not config_path.is_relative_to(directory.resolve()):
        found.append("deptry --config points outside the package")
    else:
        resolved = resolve_deptry_config(directory, d_args)
        found += _deptry_hits(
            resolved, directory, "deptry gate", check_excludes=check_excludes
        )
    return found


def validate_dead_code_command(
    command: list[str],
    directory: Path,
    _role: object = None,
    *,
    check_excludes: bool = True,
) -> None:
    """Refuse Vulture or Deptry gate commands whose CLI flags or config weaken checks."""
    found: list[str] = []
    if (v_args := vulture_command(command)) is not None:
        found += _validate_vulture_args(
            v_args, directory, check_excludes=check_excludes
        )
    if (d_args := deptry_command(command)) is not None:
        found += _validate_deptry_args(d_args, directory, check_excludes=check_excludes)
    if found:
        raise ValueError(
            "HE-NO-SWITCH-OFF: A vulture or deptry gate must not weaken or ignore findings: "
            + "; ".join(found)
        )
