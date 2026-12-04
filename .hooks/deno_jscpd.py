"""Deno jscpd duplicates gate allowlist, config override, and ignore-file guards."""

import json
import re
import subprocess
from pathlib import Path, PurePosixPath

from gate_config import Group

JSCPD_ALLOWED_FLAGS = frozenset(
    {
        "--format",
        "--threshold",
        "--max-size",
        "--max-lines",
        "--ignore",
        "-i",
        "--reporters",
        "--output",
        "-o",
        "--silent",
        "-s",
    }
)
JSCPD_VALUE_FLAGS = frozenset(
    {
        "--format",
        "--threshold",
        "--max-size",
        "--max-lines",
        "--ignore",
        "-i",
        "--reporters",
        "--output",
        "-o",
    }
)
JSCPD_SIZE_UNITS: dict[str, int] = {
    "": 1,
    "b": 1,
    "kb": 1024,
    "mb": 1024**2,
    "gb": 1024**3,
    "tb": 1024**4,
}
JSCPD_FORMAT_BY_SUFFIX: dict[str, str] = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "jsx",
}


def reject_jscpd_project_config(directory: Path) -> None:
    """Reject .jscpd.json or package.json jscpd config in the Deno package's own working directory."""
    folder = directory.resolve()
    if (folder / ".jscpd.json").exists():
        raise ValueError(
            f"HE-NO-SWITCH-OFF: {folder / '.jscpd.json'} overrides Deno jscpd scope; "
            "remove .jscpd.json so hard-eng.gates.json controls duplicates scanning"
        )
    pkg = folder / "package.json"
    if pkg.is_file():
        try:
            parsed = json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and parsed.get("jscpd"):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: {pkg} configures jscpd; remove its 'jscpd' key "
                "so hard-eng.gates.json controls duplicates scanning"
            )


def _split_jscpd_flag(command: list[str], index: int) -> tuple[str, str, int]:
    arg = command[index]
    if arg.startswith(("-i=", "-o=")):
        return arg[:2], arg[3:], index + 1
    if arg.startswith(("-i", "-o")) and len(arg) > 2:
        return arg[:2], arg[2:], index + 1
    flag, has_eq, value = arg.partition("=")
    if has_eq:
        return flag, value, index + 1
    if flag in JSCPD_VALUE_FLAGS:
        if index + 1 >= len(command):
            raise ValueError(f"HE-NO-SWITCH-OFF: jscpd {flag} requires a value")
        return flag, command[index + 1], index + 2
    return flag, "", index + 1


JSCPD_SIZE_VALUE = re.compile(r"(\d+(?:\.\d+)?)([a-zA-Z]*)")


def _parse_jscpd_bytes(raw: str) -> int | None:
    match = JSCPD_SIZE_VALUE.fullmatch(raw)
    if not match:
        return None
    factor = JSCPD_SIZE_UNITS.get(match[2].lower())
    return None if factor is None else int(float(match[1]) * factor)


def _expand_braces(pattern: str) -> list[str]:
    start = pattern.find("{")
    if start < 0:
        return [pattern]
    end = pattern.find("}", start)
    if end < 0:
        return [pattern]
    prefix, suffix = pattern[:start], pattern[end + 1 :]
    out: list[str] = []
    for option in pattern[start + 1 : end].split(","):
        out.extend(_expand_braces(f"{prefix}{option}{suffix}"))
    return out


def jscpd_ignore_matches(pattern: str, rel: str) -> bool:
    from deno_setup import _segment_glob_regex

    for expanded in _expand_braces(pattern):
        clean = expanded.lstrip("/")
        target = clean + "**" if clean.endswith("/") else clean
        if not target:
            continue
        if "/" not in target:
            target = f"**/{target}"
        if _segment_glob_regex(target).fullmatch(rel) is not None:
            return True
    return False


def _balanced_brace_spans(raw: str) -> list[tuple[int, int]]:
    stack: list[int] = []
    spans: list[tuple[int, int]] = []
    for idx, ch in enumerate(raw):
        if ch == "{":
            stack.append(idx)
        elif ch == "}" and stack:
            spans.append((stack.pop(), idx))
    return spans


def _split_ignore_patterns(raw: str) -> list[str]:
    spans = _balanced_brace_spans(raw)
    parts: list[str] = []
    start = 0
    for idx, ch in enumerate(raw):
        if ch == "," and not any(open_i < idx < close_i for open_i, close_i in spans):
            if piece := raw[start:idx].strip():
                parts.append(piece)
            start = idx + 1
    if tail := raw[start:].strip():
        parts.append(tail)
    return parts


def _validate_jscpd_flag_value(
    flag: str,
    value: str,
    ignores: list[str],
    formats: set[str],
    limits: dict[str, int],
) -> None:
    if flag in {"--ignore", "-i"}:
        ignores.extend(_split_ignore_patterns(value))
    elif flag == "--threshold":
        if value != "0":
            raise ValueError(
                f"HE-NO-SWITCH-OFF: Deno jscpd --threshold must be 0, not {value!r}"
            )
        limits["threshold"] = 0
    elif flag == "--max-size":
        size = _parse_jscpd_bytes(value)
        if size is None or size < 100 * 1024 * 1024:
            raise ValueError(
                f"HE-NO-SWITCH-OFF: Deno jscpd --max-size must be at least 100mb (b/kb/mb/gb/tb), not {value!r}"
            )
        limits["max_size"] = size
    elif flag == "--max-lines":
        if not value.isdigit() or int(value) < 1_000_000:
            raise ValueError(
                f"HE-NO-SWITCH-OFF: Deno jscpd --max-lines must be at least 1000000, not {value!r}"
            )
        limits["max_lines"] = int(value)
    elif flag == "--format":
        formats.update(p.strip().lower() for p in value.split(",") if p.strip())


def _parse_deno_jscpd_full(
    command: list[str],
) -> tuple[list[str], list[str], set[str], dict[str, int]]:
    roots: list[str] = []
    ignores: list[str] = []
    formats: set[str] = set()
    limits: dict[str, int] = {}
    index = 1
    while index < len(command):
        arg = command[index]
        if arg == "--":
            raise ValueError("HE-NO-SWITCH-OFF: Deno jscpd gate cannot pass `--`")
        if not arg.startswith("-"):
            roots.append(arg)
            index += 1
            continue
        flag, value, index = _split_jscpd_flag(command, index)
        if flag not in JSCPD_ALLOWED_FLAGS:
            raise ValueError(f"HE-NO-SWITCH-OFF: Deno jscpd gate cannot pass {flag}")
        _validate_jscpd_flag_value(flag, value, ignores, formats, limits)
    if "threshold" not in limits:
        raise ValueError("HE-NO-SWITCH-OFF: Deno jscpd gate must pass --threshold 0")
    if "max_size" not in limits:
        raise ValueError(
            "HE-NO-SWITCH-OFF: Deno jscpd gate must pass --max-size (at least 100mb)"
        )
    if "max_lines" not in limits:
        raise ValueError(
            "HE-NO-SWITCH-OFF: Deno jscpd gate must pass --max-lines (at least 1000000)"
        )
    return roots, ignores, formats, limits


def parse_deno_jscpd(command: list[str]) -> tuple[list[str], list[str], set[str]]:
    roots, ignores, formats, _ = _parse_deno_jscpd_full(command)
    return roots, ignores, formats


def _dot_ignore_pattern_matches(
    pattern: str, rel: str, *, is_dir: bool = False
) -> bool:
    from deno_setup import _segment_glob_regex

    anchored = pattern.startswith("/")
    dir_only = pattern.endswith("/")
    clean = pattern.lstrip("/").rstrip("/")
    if not clean:
        return False
    target = clean if anchored or "/" in clean else f"**/{clean}"
    regex = _segment_glob_regex(target)
    if is_dir:
        return regex.fullmatch(rel) is not None
    ancestors = [
        parent.as_posix()
        for parent in PurePosixPath(rel).parents
        if parent.as_posix() != "."
    ]
    if any(regex.fullmatch(ancestor) is not None for ancestor in ancestors):
        return True
    return not dir_only and regex.fullmatch(rel) is not None


def _dot_ignore_eval_step(
    rules: list[str],
    target: str,
    *,
    is_dir: bool,
    ignored: bool,
    source: Path,
    blocker: Path | None,
) -> tuple[bool, Path | None]:
    for line in rules:
        if line.startswith("!"):
            if _dot_ignore_pattern_matches(line[1:], target, is_dir=is_dir):
                ignored, blocker = False, None
        elif _dot_ignore_pattern_matches(line, target, is_dir=is_dir):
            ignored, blocker = True, source
    return ignored, blocker


def _load_ignore_files(directory: Path) -> list[tuple[Path, Path, list[str]]]:
    loaded: list[tuple[Path, Path, list[str]]] = []
    for ignore_file in _ancestor_ignore_files(directory):
        rules = [
            line
            for raw in ignore_file.read_text(errors="replace").splitlines()
            if (line := raw.strip()) and not line.startswith("#")
        ]
        if rules:
            loaded.append((ignore_file.parent.resolve(), ignore_file, rules))
    loaded.sort(key=lambda item: len(item[0].parts))
    return loaded


def _dot_ignore_blocker(
    prod: Path, ignore_files: list[tuple[Path, Path, list[str]]]
) -> Path | None:
    applicable = [item for item in ignore_files if prod.is_relative_to(item[0])]
    if not applicable:
        return None
    top_anchor = applicable[0][0]
    ancestors = [
        parent
        for parent in reversed(prod.parents)
        if parent != top_anchor and parent.is_relative_to(top_anchor)
    ]
    for ancestor in ancestors:
        ignored, blocker = False, None
        for anchor, ignore_file, rules in applicable:
            if ancestor != anchor and ancestor.is_relative_to(anchor):
                ignored, blocker = _dot_ignore_eval_step(
                    rules,
                    ancestor.relative_to(anchor).as_posix(),
                    is_dir=True,
                    ignored=ignored,
                    source=ignore_file,
                    blocker=blocker,
                )
        if ignored:
            return blocker
    ignored, blocker = False, None
    for anchor, ignore_file, rules in applicable:
        ignored, blocker = _dot_ignore_eval_step(
            rules,
            prod.relative_to(anchor).as_posix(),
            is_dir=False,
            ignored=ignored,
            source=ignore_file,
            blocker=blocker,
        )
    return blocker if ignored else None


def _ancestor_ignore_files(directory: Path) -> list[Path]:
    found: list[Path] = []
    resolved = directory.resolve()
    for folder in (resolved, *resolved.parents):
        candidate = folder / ".ignore"
        if candidate.is_file():
            found.append(candidate)
        if (folder / ".git").exists():
            break
    for nested in sorted(resolved.rglob(".ignore")):
        if nested.is_file() and nested not in found:
            found.append(nested)
    return found


def reject_jscpd_ignored_files(directory: Path, prod_files: set[Path]) -> None:
    """Reject .gitignore, .git/info/exclude, or .ignore rules that cause jscpd to skip production files."""
    if not prod_files:
        return
    base = directory.resolve()
    rels = [prod.relative_to(base).as_posix() for prod in sorted(prod_files)]
    done = subprocess.run(
        ["git", "check-ignore", "--no-index", "-v", "--stdin", "-z"],
        cwd=directory,
        input="\0".join(rels) + "\0",
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode == 0:
        fields = done.stdout.split("\0")
        for idx in range(0, len(fields) - 3, 4):
            source, _, pattern, pathname = fields[idx : idx + 4]
            if pathname and source and not pattern.startswith("!"):
                raise ValueError(
                    f"HE-NO-SWITCH-OFF: tracked Deno production source {pathname} is ignored by {source} ({pattern!r}), so jscpd skips it"
                )
    ignore_files = _load_ignore_files(directory)
    for prod in sorted(prod_files):
        if blocker := _dot_ignore_blocker(prod.resolve(), ignore_files):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: tracked Deno production source {prod.relative_to(base).as_posix()} is ignored by {blocker}, so jscpd skips it"
            )


def validate_deno_jscpd(
    directory: Path, group: Group, command: list[str], prod_files: set[Path]
) -> None:
    """Ensure a Deno jscpd gate has no .jscpd.json/.ignore override, uses allowed flags, and checks every prod file."""
    if not command or command[0] != "jscpd":
        return
    reject_jscpd_project_config(directory)
    reject_jscpd_ignored_files(directory, prod_files)
    roots, ignores, formats, limits = _parse_deno_jscpd_full(command)
    base = directory.resolve()
    resolved_roots = [(base / item).resolve() for item in roots]
    for prod in sorted(prod_files):
        rel = prod.relative_to(base).as_posix()
        if prod.is_file() and prod.stat().st_size > limits["max_size"]:
            raise ValueError(
                f"HE-NO-SWITCH-OFF: jscpd --max-size is smaller than production source {rel}; raise --max-size"
            )
        if (
            formats
            and (need := JSCPD_FORMAT_BY_SUFFIX.get(prod.suffix))
            and need not in formats
        ):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: jscpd --format omits {need} required for {rel}"
            )
        if not any(
            prod == root or prod.is_relative_to(root) for root in resolved_roots
        ):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: jscpd gate omits production source {rel}; include its source root"
            )
        parts = PurePosixPath(rel).parts
        candidates = {"/".join(parts[idx:]) for idx in range(len(parts))} | {
            prod.relative_to(scan_root).as_posix()
            for scan_root in resolved_roots
            if prod != scan_root and prod.is_relative_to(scan_root)
        }
        for pattern in ignores:
            if any(jscpd_ignore_matches(pattern, cand) for cand in candidates):
                raise ValueError(
                    f"HE-NO-SWITCH-OFF: jscpd --ignore {pattern!r} excludes production source {rel}; remove it so jscpd checks every production file"
                )
