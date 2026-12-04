"""Validate performance test and deterministic budget reports."""

import json
import math
import os
import shlex
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path, PurePosixPath

type Env = Mapping[str, str] | None
type FilterGuard = Callable[[list[str], Path, str | None], None]

BUDGET_UNITS = frozenset(
    {"queries", "requests", "ops", "bytes", "allocations"}
    | {"calls", "ratio", "cpu_ms", "wall_ms"}
)
PERFORMANCE_TEST_REPORTS = {
    "performance-junit": "junit",
    "performance-dart": "dart-tests",
    "performance-xcode": "xcode-tests",
}
XCODE_SUMMARY_KEYS = frozenset(
    {"result", "passedTests", "failedTests"}
    | {"skippedTests", "expectedFailures", "testFailures"}
)
XCODE_SHELL_FORBIDDEN = ("$", "`", "\n", "\r", "(", ")", "{", "}", "|", "<")
XCODE_DIRECT_XCODEBUILD = frozenset({"xcodebuild", "/usr/bin/xcodebuild"})
XCODE_DIRECT_XCRUN = frozenset({"xcrun", "/usr/bin/xcrun"})
XCODE_DIRECT_SH = frozenset({"sh", "/bin/sh"})
XCODE_SYSTEM_BINARIES = {
    "xcodebuild": "/usr/bin/xcodebuild",
    "xcrun": "/usr/bin/xcrun",
    "sh": "/bin/sh",
    "rm": "/bin/rm",
    "mkdir": "/bin/mkdir",
}
XCODE_SHELL_TOOLS = {
    "set": "set",
    **{name: name for name in XCODE_SYSTEM_BINARIES if name != "sh"},
    **{path: name for name, path in XCODE_SYSTEM_BINARIES.items() if name != "sh"},
}
GIT_ENV_STRIP = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"}
    | {"GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
    | {"GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS"}
    | {"GIT_ICASE_PATHSPECS"}
)
XCODE_TEST_ACTIONS = frozenset({"test", "test-without-building"})
XCODE_NON_TEST_FLAGS = frozenset(
    {"-version", "-help", "-usage", "-list", "-showsdks", "-dry-run", "-n"}
    | {"-checkFirstLaunchStatus", "-showBuildSettings", "-showBuildSettingsForIndex"}
    | {"-showdestinations", "-showTestPlans", "-license", "-runFirstLaunch"}
)
RM_ALLOWED_SHORT = frozenset({"r", "R", "f", "v"})
RM_ALLOWED_LONG = frozenset({"--recursive", "--force", "--verbose"})
XCODE_VALUE_FLAGS = frozenset(
    {"-project", "-workspace", "-scheme", "-target", "-configuration", "-destination"}
    | {"-resultBundlePath", "-derivedDataPath", "-sdk", "-arch", "-xcconfig"}
    | {"-toolchain", "-jobs", "-enableCodeCoverage", "-parallel-testing-enabled"}
    | {"-clonedSourcePackagesDirPath", "-packageCachePath", "-destination-timeout"}
)


def _pin_executable(exe: str) -> str:
    target = XCODE_SYSTEM_BINARIES.get(exe)
    return target if target is not None and os.path.isfile(target) else exe


def _xcode_command_error(reason: str) -> ValueError:
    return ValueError(
        "HE-NO-SWITCH-OFF: performance-xcode must run xcodebuild directly "
        f"(or inline `sh -c` with xcodebuild and xcrun xcresulttool): {reason}"
    )


def _unquoted_positions(text: str, targets: str) -> list[int]:
    positions: list[int] = []
    quote, index, length = "", 0, len(text)
    while index < length:
        char = text[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in {"'", '"'}:
            quote = char
        elif char == "\\" and index + 1 < length:
            index += 2
            continue
        elif char in targets:
            positions.append(index)
        index += 1
    if quote:
        raise _xcode_command_error("unclosed quote")
    return positions


def _split_shell_segments(script: str) -> tuple[list[str], bool]:
    if any(char in script for char in XCODE_SHELL_FORBIDDEN):
        raise _xcode_command_error(
            "shell variables, subshells, and pipes are forbidden"
        )
    parts: list[str] = []
    start, skip_until = 0, -1
    used_semicolon, used_and = False, False
    for pos in _unquoted_positions(script, ";&"):
        if pos < skip_until:
            continue
        if script[pos] == "&":
            if script[pos : pos + 2] != "&&":
                raise _xcode_command_error("unsupported shell operator '&'")
            used_and = True
            skip_until = pos + 2
        else:
            used_semicolon = True
            skip_until = pos + 1
        parts.append(script[start:pos])
        start = skip_until
    if used_semicolon and used_and:
        raise _xcode_command_error(
            "inline sh -c must not mix `;` and `&&`; use `set -e` with `;` only, or `&&` only"
        )
    parts.append(script[start:])
    return parts, used_semicolon


def _repo_root(directory: Path) -> Path:
    resolved = directory.resolve()
    for candidate in (resolved, *resolved.parents):
        if (candidate / ".git").exists() or (
            candidate / "hard-eng.gates.json"
        ).is_file():
            return candidate
    return resolved


def _expand_path_entry(entry: str, directory: Path) -> Path:
    if not entry or entry in {".", "~+"}:
        return directory
    if entry.startswith("~+/"):
        return directory / entry[3:]
    if (entry == "~-" or entry.startswith("~-/")) and (
        oldpwd := os.environ.get("OLDPWD")
    ):
        base = Path(oldpwd)
        return base / entry[3:] if entry.startswith("~-/") else base
    if entry.startswith("~"):
        entry = os.path.expanduser(entry)
    return Path(entry) if os.path.isabs(entry) else directory / entry


def _first_on_path(exe: str, directory: Path) -> Path | None:
    path_env = os.environ.get("PATH")
    entries = (os.defpath if path_env is None else path_env).split(os.pathsep)
    for entry in entries:
        candidate = _expand_path_entry(entry, directory) / exe
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _reject_shadowed_executable(exe: str, directory: Path) -> None:
    if "/" in exe or exe == "set":
        return
    found = _first_on_path(exe, directory)
    if found is None:
        return
    repo_root = _repo_root(directory)
    resolved = found.resolve()
    if any(p.is_relative_to(repo_root) for p in (resolved, found.parent.resolve())):
        raise _xcode_command_error(
            f"{exe!r} resolves inside the repository ({found}); use the system binary"
        )
    if exe in {"xcodebuild", "xcrun"}:
        system = Path(f"/usr/bin/{exe}")
        if system.is_file() and resolved != system.resolve():
            raise _xcode_command_error(
                f"{exe!r} on PATH resolves to {found}, not {system}"
            )


def _tilde_prefix(raw: str) -> str:
    if not raw.startswith("~"):
        return ""
    slash = raw.find("/")
    head = raw if slash < 0 else raw[:slash]
    if head in {"~", "~+", "~-"} or all(
        ch.isalnum() or ch in {"_", "-", "."} for ch in head[1:]
    ):
        return head if slash < 0 else f"{head}/"
    return ""


def _expand_unquoted_tilde(
    token: str, tilde_prefix: str, directory: Path, env: Env = None
) -> str:
    if not tilde_prefix:
        return token
    rest = token[len(tilde_prefix) :]
    trailing = tilde_prefix.endswith("/")
    head = tilde_prefix[:-1] if trailing else tilde_prefix
    if head == "~-":
        raise _xcode_command_error("ambiguous unquoted `~-` is not allowed")
    if head == "~":
        base = (os.environ if env is None else env).get("HOME", "")
        if not base:
            raise _xcode_command_error("HOME must be set to expand unquoted `~`")
    elif head == "~+":
        base = str(directory.resolve())
    else:
        base = os.path.expanduser(head)
        if base == head or not os.path.isabs(base):
            return token
    base = base.rstrip("/") or "/"
    if not trailing:
        return base
    return f"/{rest}" if base == "/" else f"{base}/{rest}"


def _split_shell_words(text: str, directory: Path, env: Env = None) -> list[str]:
    words: list[str] = []
    start = 0
    for pos in (*_unquoted_positions(text, " \t"), len(text)):
        if raw := text[start:pos]:
            prefix = _tilde_prefix(raw)
            for token in shlex.split(raw):
                active = prefix if token.startswith(prefix) else ""
                words.append(_expand_unquoted_tilde(token, active, directory, env))
        start = pos + 1
    return words


def _split_redirect(
    chunk: str, directory: Path, env: Env = None
) -> tuple[list[str], tuple[str, str] | None]:
    positions = _unquoted_positions(chunk, ">")
    if not positions:
        return _split_shell_words(chunk, directory, env), None
    if len(positions) != 1:
        raise _xcode_command_error("invalid output redirection")
    pos = start = positions[0]
    while start > 0 and chunk[start - 1].isdigit():
        start -= 1
    if start == pos or (start > 0 and not chunk[start - 1].isspace()):
        start = pos
    fd, before, after = chunk[start:pos], chunk[:start], chunk[pos + 1 :]
    targets = _split_shell_words(after, directory, env)
    if len(targets) != 1:
        raise _xcode_command_error("invalid output redirection")
    return _split_shell_words(before, directory, env), (fd, targets[0])


def _format_redirect(redirect: tuple[str, str]) -> str:
    fd, target = redirect
    return f"{fd}>{'' if fd else ' '}{shlex.quote(target)}"


def _check_no_symlinks_under(base: Path, parts: tuple[str, ...], raw: str) -> Path:
    current = base
    for part in parts:
        if part in {"", "."}:
            continue
        current = current / part
        if current.is_symlink():
            raise _xcode_command_error(
                f"bundle path {raw!r} must not traverse symlink {part!r}"
            )
    return current


def _safe_home(env: Env = None) -> Path | None:
    raw_home = (os.environ if env is None else env).get("HOME", "")
    if raw_home and os.path.isabs(raw_home):
        return Path(raw_home).resolve()
    try:
        return Path.home().resolve()
    except RuntimeError:
        return None


def _is_protected_path(bundle: Path, protected: set[Path]) -> bool:
    if bundle in protected:
        return True
    if not bundle.exists():
        return False
    for entry in protected:
        try:
            if entry.exists() and os.path.samefile(bundle, entry):
                return True
        except OSError:
            continue
    return False


def _assert_safe_bundle_path(
    bundle: Path,
    raw: str,
    base_dir: Path,
    env: Env = None,
    *,
    require_xcresult: bool = True,
) -> None:
    if ".." in bundle.parts:
        raise _xcode_command_error(f"bundle path {raw!r} must not contain '..'")
    if require_xcresult and (
        bundle.suffix != ".xcresult" or not bundle.stem.strip(".")
    ):
        raise _xcode_command_error(
            f"bundle path {raw!r} must point to a dedicated .xcresult bundle"
        )
    protected = {base_dir, *base_dir.parents, Path("/tmp").resolve()}
    protected.add(Path("/var").resolve())
    home = _safe_home(env)
    if home is not None:
        protected.update({home, *home.parents})
    if (
        len(bundle.parts) <= 2
        or any(part.lower() == ".git" for part in bundle.parts)
        or _is_protected_path(bundle, protected)
        or (bundle.is_dir() and (bundle / ".git").exists())
    ):
        raise _xcode_command_error(
            f"bundle path {raw!r} must not point to the project, home, or an ancestor directory"
        )


def _resolve_absolute_bundle(raw: str, candidate: Path, base_dir: Path) -> Path:
    if candidate.is_relative_to(base_dir):
        rel = candidate.relative_to(base_dir)
        return _check_no_symlinks_under(base_dir, rel.parts, raw)
    cursor = candidate
    trailing: list[str] = []
    while not cursor.exists() and not cursor.is_symlink():
        if cursor.parent == cursor:
            break
        trailing.append(cursor.name)
        cursor = cursor.parent
    check = cursor
    while len(check.parts) > 2:
        if check.is_symlink():
            raise _xcode_command_error(
                f"bundle path {raw!r} must not traverse symlink {check.name!r}"
            )
        check = check.parent
    canonical = cursor.resolve()
    for part in reversed(trailing):
        canonical = canonical / part
    return canonical


def _resolve_bundle_path(
    value: str, directory: Path, env: Env = None, *, require_xcresult: bool = True
) -> str:
    posix = PurePosixPath(value)
    if ".." in posix.parts:
        raise _xcode_command_error(f"bundle path {value!r} must not contain '..'")
    base_dir = directory.resolve()
    if not os.path.isabs(value):
        resolved = _check_no_symlinks_under(base_dir, posix.parts, value)
    else:
        candidate = Path(value)
        if candidate.is_relative_to(directory):
            rel = candidate.relative_to(directory)
            resolved = _check_no_symlinks_under(base_dir, rel.parts, value)
        else:
            resolved = _resolve_absolute_bundle(value, candidate, base_dir)
    _assert_safe_bundle_path(
        resolved, value, base_dir, env, require_xcresult=require_xcresult
    )
    return str(resolved)


def _require_xcode_test_action(segment: list[str]) -> None:
    start = 2 if segment[:1] and segment[0] in XCODE_DIRECT_XCRUN else 1
    args = segment[start:]
    has_action = False
    index, length = 0, len(args)
    while index < length:
        arg = args[index]
        if arg in XCODE_NON_TEST_FLAGS:
            raise _xcode_command_error(f"non-test flag {arg!r} is not allowed")
        if arg in XCODE_VALUE_FLAGS:
            index += 2
            continue
        if arg in XCODE_TEST_ACTIONS:
            has_action = True
        index += 1
    if not has_action:
        raise _xcode_command_error(
            "xcodebuild must include a `test` or `test-without-building` action"
        )


def _flag_value(
    segment: list[str],
    flag: str,
    directory: Path,
    env: Env = None,
    *,
    allow_equals: bool = True,
) -> str | None:
    found: str | None = None
    index, length = 1, len(segment)
    while index < length:
        argument = segment[index]
        if argument == flag:
            if index + 1 >= length:
                raise _xcode_command_error(f"missing value for {flag}")
            value = segment[index + 1]
            index += 2
        elif argument.startswith(f"{flag}="):
            if not allow_equals:
                raise _xcode_command_error(
                    f"use space-separated `{flag} <path>`, not `{flag}=...`"
                )
            value = argument.split("=", 1)[1]
            index += 1
        else:
            index += 1
            continue
        if found is not None or not value:
            raise _xcode_command_error(f"invalid {flag} argument")
        found = _resolve_bundle_path(value, directory, env)
    return found


def _rm_flag_modes(argument: str) -> tuple[bool, bool]:
    if argument.startswith("--"):
        if argument not in RM_ALLOWED_LONG:
            raise _xcode_command_error(f"unsupported rm flag {argument!r}")
        return argument == "--recursive", argument == "--force"
    flags = set(argument[1:])
    if not flags <= RM_ALLOWED_SHORT:
        raise _xcode_command_error(f"unsupported rm flag {argument!r}")
    return bool(flags & {"r", "R"}), "f" in flags


def _rm_recursive_targets(
    segment: list[str], directory: Path, env: Env = None
) -> tuple[set[str], set[str]]:
    recursive, force, options = False, False, True
    raw_targets: list[str] = []
    for argument in segment[1:]:
        if options and argument == "--":
            options = False
        elif options and argument.startswith("-") and len(argument) > 1:
            is_recursive, is_force = _rm_flag_modes(argument)
            recursive |= is_recursive
            force |= is_force
        else:
            raw_targets.append(argument)
    resolved = {
        _resolve_bundle_path(target, directory, env, require_xcresult=False)
        for target in raw_targets
    }
    return (resolved if recursive and force else set()), resolved


def _validate_xcode_invocation(
    segment: list[str],
    directory: Path,
    reject_filters: FilterGuard,
    removed_bundles: set[str],
    produced_bundles: set[str],
    env: Env = None,
) -> None:
    _require_xcode_test_action(segment)
    reject_filters(segment, directory, "swift")
    bundle = _flag_value(
        segment, "-resultBundlePath", directory, env, allow_equals=False
    )
    if bundle is not None:
        if bundle not in removed_bundles:
            base_dir = directory.resolve()
            shown = (
                os.path.relpath(bundle, base_dir)
                if Path(bundle).is_relative_to(base_dir)
                else bundle
            )
            raise _xcode_command_error(
                f"remove {shown} with `rm -rf` before xcodebuild writes -resultBundlePath"
            )
        removed_bundles.discard(bundle)
        produced_bundles.add(bundle)


def _validate_xcode_shell_segment(
    segment: list[str],
    redirected: bool,
    reject_filters: FilterGuard,
    directory: Path,
    removed_bundles: set[str],
    produced_bundles: set[str],
    rm_targets: set[str],
    env: Env = None,
) -> bool:
    if not segment:
        raise _xcode_command_error("empty shell command")
    tool = XCODE_SHELL_TOOLS.get(segment[0])
    if tool is None:
        raise _xcode_command_error(f"unsupported command {segment[0]!r}")
    _reject_shadowed_executable(segment[0], directory)
    if tool == "set" and (redirected or segment != ["set", "-e"]):
        raise _xcode_command_error("only `set -e` is allowed")
    if tool == "rm":
        forced, targets = _rm_recursive_targets(segment, directory, env)
        removed_bundles.update(forced)
        rm_targets.update(targets)
        return False
    if tool == "xcodebuild" or (tool == "xcrun" and segment[1:2] == ["xcodebuild"]):
        _validate_xcode_invocation(
            segment, directory, reject_filters, removed_bundles, produced_bundles, env
        )
        return True
    if tool == "xcrun":
        if segment[1:5] != ["xcresulttool", "get", "test-results", "summary"]:
            raise _xcode_command_error(
                "xcrun may only run xcodebuild or xcresulttool summary"
            )
        summary_path = _flag_value(segment, "--path", directory, env)
        if summary_path is None or summary_path not in produced_bundles:
            raise _xcode_command_error(
                "xcresulttool --path must match a prior xcodebuild -resultBundlePath"
            )
    return False


def _validate_xcode_shell_script(
    script: str, directory: Path, reject_filters: FilterGuard, env: Env = None
) -> tuple[str, set[str], set[str]]:
    chunks, used_semicolon = _split_shell_segments(script)
    parsed = [_split_redirect(chunk, directory, env) for chunk in chunks]
    if used_semicolon and (not parsed or parsed[0] != (["set", "-e"], None)):
        raise _xcode_command_error("inline sh -c using `;` must start with `set -e`")
    removed_bundles: set[str] = set()
    produced_bundles: set[str] = set()
    rm_targets: set[str] = set()
    ran_xcodebuild = False
    pinned_parts: list[str] = []
    for segment, redirect in parsed:
        ran_xcodebuild |= _validate_xcode_shell_segment(
            segment,
            redirect is not None,
            reject_filters,
            directory,
            removed_bundles,
            produced_bundles,
            rm_targets,
            env,
        )
        part = shlex.join([_pin_executable(segment[0]), *segment[1:]])
        if redirect is not None:
            part = f"{part} {_format_redirect(redirect)}"
        pinned_parts.append(part)
    if not ran_xcodebuild:
        raise _xcode_command_error("inline sh -c must invoke xcodebuild")
    joined = ("; " if used_semicolon else " && ").join(pinned_parts)
    return joined, produced_bundles, rm_targets


def _disk_entry_names(parent: Path, key: tuple[int, int], fallback: str) -> list[str]:
    matches: list[str] = []
    with os.scandir(parent) as entries:
        for entry in entries:
            try:
                if (entry.stat(follow_symlinks=False).st_dev, entry.inode()) == key:
                    matches.append(entry.name)
            except OSError:
                continue
    if not matches:
        return [fallback]
    if fallback in matches:
        matches.remove(fallback)
        matches.insert(0, fallback)
    return matches


def _canonical_disk_paths(path: Path, anchor: Path) -> list[Path]:
    current = anchor
    parts = path.relative_to(anchor).parts
    for index, part in enumerate(parts):
        try:
            stat = os.lstat(current / part)
        except (FileNotFoundError, NotADirectoryError):
            return [current.joinpath(*parts[index:])]
        names = _disk_entry_names(current, (stat.st_dev, stat.st_ino), part)
        if index == len(parts) - 1:
            return [current / name for name in names]
        current = current / names[0]
    return [current]


def _reject_tracked_bundle(path: Path) -> None:
    git_root = next((p for p in path.parents if (p / ".git").exists()), None)
    if git_root is None:
        return
    import subprocess

    try:
        candidates = _canonical_disk_paths(path, git_root)
    except OSError as error:
        raise _xcode_command_error(
            f"cannot verify whether bundle {path} is git-tracked: {error}"
        ) from None
    if any(
        part.lower() == ".git" for candidate in candidates for part in candidate.parts
    ):
        raise _xcode_command_error(
            f"bundle path {str(path)!r} must not point to the project, home, or an ancestor directory"
        )
    specs = [
        f":(literal,icase){candidate.relative_to(git_root).as_posix()}"
        for candidate in candidates
    ]
    git_env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
    git_prefix = ("git", "-c", "core.fsmonitor=", "-C")
    cmd = [*git_prefix, str(git_root), "ls-files", "-z", "--", *specs]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, check=False, env=git_env
        )
    except OSError as error:
        raise _xcode_command_error(
            f"cannot verify whether bundle {path} is git-tracked: {error}"
        ) from None
    if result.returncode != 0 or result.stdout:
        raise _xcode_command_error(f"refusing to delete git-tracked bundle {path}")


def _clean_xcode_bundles(bundles: set[str], directory: Path, env: Env = None) -> None:
    if not bundles:
        return
    import shutil

    base_dir = directory.resolve()
    targets: list[Path] = []
    for bundle in sorted(bundles):
        path = Path(bundle)
        if not path.is_absolute() or path.is_symlink():
            raise _xcode_command_error(
                f"bundle path {bundle!r} must be an absolute non-symlink .xcresult bundle"
            )
        _assert_safe_bundle_path(path, bundle, base_dir, env)
        _reject_tracked_bundle(path)
        if path.exists():
            targets.append(path)
    for path in targets:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()


def _validate_xcode_with_bundles(
    command: list[str], directory: Path, reject_filters: FilterGuard, env: Env = None
) -> tuple[list[str], set[str], set[str]]:
    if not command:
        raise _xcode_command_error("command is empty")
    exe = command[0]
    if exe in XCODE_DIRECT_XCODEBUILD or (
        exe in XCODE_DIRECT_XCRUN and command[1:2] == ["xcodebuild"]
    ):
        _reject_shadowed_executable(exe, directory)
        _require_xcode_test_action(command)
        reject_filters(command, directory, "swift")
        bundle = _flag_value(
            command, "-resultBundlePath", directory, env, allow_equals=False
        )
        bundles = {bundle} if bundle is not None else set()
        return [_pin_executable(exe), *command[1:]], bundles, set()
    if exe in XCODE_DIRECT_SH and len(command) == 3 and command[1] == "-c":
        _reject_shadowed_executable(exe, directory)
        pinned_script, bundles, rm_targets = _validate_xcode_shell_script(
            command[2], directory, reject_filters, env
        )
        return [_pin_executable(exe), "-c", pinned_script], bundles, rm_targets
    raise _xcode_command_error(f"wrapper command {command[0]!r} is not allowed")


def validate_xcode_performance_command(
    command: list[str], directory: Path, reject_filters: FilterGuard, env: Env = None
) -> list[str]:
    pinned, _, _ = _validate_xcode_with_bundles(command, directory, reject_filters, env)
    return pinned


def prepare_performance_gate(
    scanner: str,
    command: list[str],
    directory: Path,
    language: str | None,
    reject_filters: FilterGuard,
    env: Env = None,
    *,
    clean_bundles: bool = True,
) -> list[str]:
    if scanner == "performance-xcode":
        pinned, bundles, rm_targets = _validate_xcode_with_bundles(
            command, directory, reject_filters, env
        )
        if clean_bundles:
            for target in sorted(rm_targets - bundles):
                _reject_tracked_bundle(Path(target))
            _clean_xcode_bundles(bundles, directory, env)
        return pinned
    reject_filters(command, directory, language)
    from gate_config import performance_suites

    for suite in performance_suites(command):
        if not (directory / suite).is_dir():
            raise ValueError(
                f"HE-PERFORMANCE-SUITE: {suite} does not exist; add a test there "
                "with a real workload and a time budget, or, after review, record a "
                "performance_exception and remove this check "
                "(.agents/skills/he/references/gates.md). "
                "A new project starts without one: the first code change adds it"
            )
    return command


def has_skipped_performance_tests(path: Path, report_type: str) -> bool:
    kind = PERFORMANCE_TEST_REPORTS.get(report_type)
    if kind is None or not path.is_file():
        return False
    from reports import reported_skips

    try:
        return bool(reported_skips(path, kind))
    except (OSError, ValueError, ET.ParseError):
        return False


def _load_json_object(path: Path, label: str) -> dict[str, object]:
    try:
        raw = path.read_text()
    except FileNotFoundError:
        raise ValueError(f"{label} is missing: {'/'.join(path.parts[-2:])}") from None
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError(f"{label} must be a JSON object")
    return data


def _validate_test_performance(path: Path, kind: str) -> None:
    from reports import completed_tests, reported_skips

    if not completed_tests(path, kind):
        raise ValueError("No performance tests ran")
    if skipped := sorted(reported_skips(path, kind)):
        names = [name or "<unnamed>" for name in skipped]
        raise ValueError(
            f"HE-PERFORMANCE-SUITE: Performance tests must not be skipped: {', '.join(names)}"
        )


def validate_performance_junit(path: Path) -> None:
    _validate_test_performance(path, "junit")


def validate_performance_dart(path: Path) -> None:
    _validate_test_performance(path, "dart-tests")


def _xcode_failure_line(item: object) -> str | None:
    if not isinstance(item, dict):
        return None
    name = str(item.get("testName") or item.get("testIdentifierString") or "").strip()
    target = str(item.get("targetName") or "").strip()
    text = " ".join(str(item.get("failureText") or "").split())
    label = f"{target} {name}".strip() or "XCTest failure"
    return f"{label}: {text}" if text else label


def _collect_xcode_result_issues(
    summary: dict[str, object], has_failure_lines: bool
) -> list[str]:
    issues: list[str] = []
    passed = summary.get("passedTests")
    if type(passed) is not int or passed < 0:
        issues.append(
            "Xcode performance report passedTests must be a non-negative integer (not a successful completed run)"
        )
    elif passed == 0 and not has_failure_lines:
        issues.append("No performance tests ran")
    failed = summary.get("failedTests")
    if type(failed) is not int or failed < 0:
        issues.append(
            "Xcode performance report failedTests must be a non-negative integer (not a successful completed run)"
        )
    elif failed > 0 and not has_failure_lines:
        issues.append(f"failed tests: {failed} (not a successful completed run)")
    if summary.get("result") != "Passed" and not has_failure_lines and failed == 0:
        issues.append("Test report does not contain a successful completed run")
    return issues


def _collect_xcode_count_issues(summary: dict[str, object]) -> list[str]:
    issues: list[str] = []
    if "skippedTests" not in summary:
        issues.append("Xcode performance report is missing required skippedTests")
    elif type(skipped := summary["skippedTests"]) is not int:
        issues.append("Xcode performance report skippedTests must be an integer")
    elif skipped < 0:
        issues.append("Xcode performance report has invalid skippedTests count")
    elif skipped > 0:
        issues.append(
            f"HE-PERFORMANCE-SUITE: Performance tests must not be skipped: {skipped} skipped"
        )
    if "expectedFailures" not in summary:
        issues.append("Xcode performance report is missing required expectedFailures")
    elif type(expected := summary["expectedFailures"]) is not int:
        issues.append("Xcode performance report expectedFailures must be an integer")
    elif expected != 0:
        issues.append("Xcode performance report must not contain expected failures")
    return issues


def _collect_xcode_issues(summary: dict[str, object]) -> list[str]:
    issues: list[str] = []
    failures = summary.get("testFailures")
    failure_lines: list[str] = []
    if failures is not None:
        if isinstance(failures, list):
            failure_lines = [
                line for item in failures if (line := _xcode_failure_line(item))
            ]
            issues.extend(failure_lines)
        else:
            issues.append("Xcode performance report testFailures must be a list")
    issues.extend(_collect_xcode_result_issues(summary, bool(failure_lines)))
    issues.extend(_collect_xcode_count_issues(summary))
    return issues


def validate_performance_xcode(path: Path) -> None:
    summary = _load_json_object(path, "Xcode performance report")
    if issues := _collect_xcode_issues(summary):
        raise ValueError("Xcode performance report failed: " + "; ".join(issues))


def performance_xcode_findings(path: Path) -> list[str]:
    try:
        summary = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(summary, dict) or not (XCODE_SUMMARY_KEYS & summary.keys()):
        return []
    return _collect_xcode_issues(summary)


def _parse_number(
    value: object, field: str, *, positive: bool = False
) -> tuple[Decimal | None, str | None]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{field} must be a finite number"
    if isinstance(value, float) and not math.isfinite(value):
        return None, f"{field} must be a finite number"
    number = Decimal(str(value))
    if positive and number <= 0:
        return None, f"{field} must be positive"
    if number < 0:
        return None, f"{field} must be non-negative"
    return number, None


def _format_ratio(ratio: Decimal, max_ratio: Decimal) -> str:
    rounded = f"{ratio:.2f}"
    return rounded if Decimal(rounded) > max_ratio else f"{ratio:.6g}"


def _scale_ratio_violation(
    name: str,
    unit: str,
    small_n: Decimal,
    small_actual: Decimal,
    large_n: Decimal,
    large_actual: Decimal,
    max_ratio: Decimal,
) -> list[str]:
    prefix = f"{name}: scaling N={small_n:g}->{large_n:g}"
    if small_actual == 0:
        if large_actual > 0:
            return [
                f"{prefix} grew from 0 to {large_actual:g} {unit} (max_ratio {max_ratio:g}x)"
            ]
        if Decimal(1) > max_ratio:
            return [
                f"{prefix} ratio 1.00x exceeds max_ratio {max_ratio:g}x (0 -> 0 {unit})"
            ]
        return []
    if large_actual > small_actual * max_ratio:
        shown = _format_ratio(large_actual / small_actual, max_ratio)
        return [
            f"{prefix} ratio {shown}x exceeds max_ratio {max_ratio:g}x ({small_actual:g} -> {large_actual:g} {unit})"
        ]
    return []


def _collect_scale_issues(name: str, unit: str, entry: dict[str, object]) -> list[str]:
    has_small, has_large = "scale_small" in entry, "scale_large" in entry
    if not has_small and not has_large:
        return []
    if has_small != has_large:
        return [f"{name}: scale_small and scale_large must both be present"]
    small, large = entry["scale_small"], entry["scale_large"]
    if not isinstance(small, dict) or not isinstance(large, dict):
        return [f"{name}: scale_small and scale_large must be objects"]
    parsed = (
        _parse_number(small.get("n"), f"{name}.scale_small.n", positive=True),
        _parse_number(small.get("actual"), f"{name}.scale_small.actual"),
        _parse_number(large.get("n"), f"{name}.scale_large.n", positive=True),
        _parse_number(large.get("actual"), f"{name}.scale_large.actual"),
        _parse_number(
            large.get("max_ratio"), f"{name}.scale_large.max_ratio", positive=True
        ),
    )
    if errors := [error for _, error in parsed if error is not None]:
        return errors
    small_n, small_actual, large_n, large_actual, max_ratio = (
        value for value, _ in parsed if value is not None
    )
    if large_n <= small_n:
        return [f"{name}: scale_large.n must exceed scale_small.n"]
    return _scale_ratio_violation(
        name, unit, small_n, small_actual, large_n, large_actual, max_ratio
    )


def _metric_identity(
    entry: dict[str, object], index: int, seen: set[str]
) -> tuple[str, list[str]]:
    raw_name = entry.get("name")
    if not isinstance(raw_name, str) or not (name := raw_name.strip()):
        return f"metric[{index}]", [
            "Performance budget metric requires a nonblank name"
        ]
    if name in seen:
        return name, [f"Duplicate performance budget metric: {name}"]
    seen.add(name)
    return name, []


def _collect_metric_issues(entry: object, index: int, seen: set[str]) -> list[str]:
    if not isinstance(entry, dict):
        return ["Each performance budget metric must be an object"]
    name, issues = _metric_identity(entry, index, seen)
    unit = entry.get("unit")
    if isinstance(unit, str) and unit in BUDGET_UNITS:
        unit_text = unit
    else:
        issues.append(f"{name}: unsupported performance budget unit {unit!r}")
        unit_text = "units"
    actual, actual_error = _parse_number(entry.get("actual"), f"{name}.actual")
    budget, budget_error = _parse_number(entry.get("budget"), f"{name}.budget")
    issues.extend(err for err in (actual_error, budget_error) if err is not None)
    if actual is not None and budget is not None and actual > budget:
        issues.append(
            f"{name}: {actual:g} {unit_text} exceeds budget {budget:g} {unit_text}"
        )
    issues.extend(_collect_scale_issues(name, unit_text, entry))
    return issues


def _collect_budget_issues(metrics: list[object]) -> list[str]:
    seen: set[str] = set()
    return [
        issue
        for index, entry in enumerate(metrics)
        for issue in _collect_metric_issues(entry, index, seen)
    ]


def validate_performance_budget(path: Path) -> None:
    report = _load_json_object(path, "Performance budget report")
    version = report.get("version")
    if type(version) is not int or version != 1:
        raise ValueError("Performance budget report requires version 1")
    metrics = report.get("metrics")
    if not isinstance(metrics, list) or not metrics:
        raise ValueError("Performance budget report requires a nonempty metrics list")
    if issues := _collect_budget_issues(metrics):
        raise ValueError("Performance budget failed: " + "; ".join(issues))


def performance_budget_findings(path: Path) -> list[str]:
    try:
        report = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(report, dict) or type(report.get("version")) is not int:
        return []
    metrics = report.get("metrics") if report["version"] == 1 else None
    return _collect_budget_issues(metrics) if isinstance(metrics, list) else []
