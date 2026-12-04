"""HE-HOT-PATH: Hard Eng's Semgrep rules join every security gate; `hot-paths` lists findings."""

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
from collections import Counter
from collections.abc import Iterable
from pathlib import Path, PurePath, PurePosixPath
from typing import NamedTuple

import gate_schedule
from gate_config import (
    SOURCE_FILE,
    Gate,
    Group,
    listed_names,
    nonproduction_source,
)
from generated_marks import generated_sources
from semgrep_report import JS_SUFFIXES, require_parsed
from tool_setup import command_uv_env, managed_command

RULES = (
    Path(__file__).resolve().parents[1] / ".agents/skills/he/semgrep/performance.yaml"
)
PYTHON_RULES = RULES.with_name("python.yaml")
GLOB_SPECIAL = re.compile(r"[][*?]")
EXCLUDED_LIST = "&excluded [\n"
EXCLUDED_ITEMS = re.compile(r"^( +)exclude:\n( +)(?=- )", re.MULTILINE)

# A per-rule wall clock fails a slow or loaded machine; the whole-scan limit still ends a runaway scan.
RULE_CLOCK = "0"


def findings(root: Path, targets: list[str], timeout: float) -> list[dict[str, object]]:
    command = managed_command(
        ["semgrep", "scan", "--config", rules_skipping([], root), "--metrics=off"]
    )
    try:
        result = subprocess.run(
            [*command, "--quiet", "--json", "--timeout", RULE_CLOCK, *targets],
            cwd=root,
            env=command_uv_env(command),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"HE-HOT-PATH scan ran over {timeout:.0f}s") from error
    try:
        report = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError(
            "HE-HOT-PATH scan failed: Semgrep gave no report. If the text below says uv "
            "cannot write its cache or reach the package index, run the same "
            "`python3 .hooks/hard-eng.py hot-paths` command where it can; in an agent "
            f"sandbox, ask approval to run it outside the sandbox. Output: {result.stderr[-500:]}"
        ) from error
    require_parsed(report.get("errors", []), root)
    return report["results"]


def describe(result: dict[str, object]) -> str:
    start, extra = result["start"], result["extra"]
    assert isinstance(start, dict) and isinstance(extra, dict)
    return f"{result['path']}:{start['line']} {extra['message']}"


SQL_SKIP_DIRS = frozenset(
    {
        ".git",
        ".agents",
        ".hooks",
        ".venv",
        "venv",
        "node_modules",
        "coverage",
        ".hard-eng",
    }
)


def _walk_sql_files(root: Path, paths: list[str] | None) -> list[str]:
    base = root.resolve()
    candidates: set[str] = set()
    for raw in paths or ["."]:
        target = (base / raw).resolve()
        if not target.is_relative_to(base) or not target.exists():
            continue
        items = [target] if target.is_file() else target.rglob("*.sql")
        for item in items:
            if not item.is_file() or item.is_symlink() or item.suffix != ".sql":
                continue
            rel = item.relative_to(base)
            if SQL_SKIP_DIRS & set(rel.parts) or nonproduction_source(rel):
                continue
            candidates.add(rel.as_posix())
    return sorted(candidates)


def sql_rls_results(root: Path, paths: list[str] | None) -> list[dict[str, object]]:
    sql_files = _walk_sql_files(root, paths)
    if not sql_files:
        return []
    from supabase_rls import RLS_AUTH_HEADER, rls_hits_for_files

    all_sql = _walk_sql_files(root, None)
    skipped = generated_sources(root, all_sql) if (root / ".git").exists() else set()
    ordered = [
        (name, (root / name).read_text(errors="replace"))
        for name in all_sql
        if name not in skipped
    ]
    wanted = {name for name in sql_files if name not in skipped}
    return [
        {
            "check_id": "uncached-rls-auth-sql",
            "path": name,
            "start": {"line": line, "col": 1},
            "extra": {"message": f"{RLS_AUTH_HEADER} ({call})"},
        }
        for name, line, call in rls_hits_for_files(ordered, wanted=wanted)
    ]


def scan_all(root: Path, timeout: float = 600, paths: list[str] | None = None) -> int:
    """List every finding in the named files, else the whole repository."""
    results = [*findings(root, paths or ["."], timeout), *sql_rls_results(root, paths)]
    for result in results:
        print(describe(result))
    print(f"HE-HOT-PATH: {len(results)} findings")
    return 1 if results else 0


def unowned_paths(names: list[str], generated: set[str]) -> list[str]:
    """Generated files, as their highest folder that holds nothing else."""
    files: Counter[PurePosixPath] = Counter()
    made: Counter[PurePosixPath] = Counter()
    for name in names:
        for folder in PurePosixPath(name).parents[:-1]:
            files[folder] += 1
            made[folder] += name in generated
    paths = set()
    for name in generated:
        folders = [
            folder
            for folder in PurePosixPath(name).parents[:-1]
            if made[folder] == files[folder]
        ]
        paths.add(f"{folders[-1]}/" if folders else name)
    return sorted(paths)


def git_prefix(directory: Path) -> str:
    """The folder's path from the Git root, which Semgrep anchors excludes to."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-prefix"],
        cwd=directory,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


LANGUAGE_FILES: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {
    "python": (frozenset({".py", ".pyi"}), ("python",)),
    "javascript": (frozenset(JS_SUFFIXES), ("node", "js")),
    "typescript": (frozenset(JS_SUFFIXES), ("node", "js")),
    "dart": (frozenset({".dart"}), ()),
    "swift": (frozenset({".swift"}), ()),
    "rust": (frozenset({".rs"}), ("run-cargo-script",)),
}
LANGUAGE_ALIASES = {"py": "python", "js": "javascript", "ts": "typescript"}
SPEED_SUFFIXES = frozenset(
    {".sql", ".prisma"}.union(*(known for known, _ in LANGUAGE_FILES.values()))
)
RULE_START = "\n  - id: "
SHEBANG_BYTES = 256
ANCHOR = re.compile(r"&([\w-]+)")
ALIAS = re.compile(r"\*([\w-]+)")


class Present(NamedTuple):
    languages: frozenset[str]
    suffixes: frozenset[str]


class RuleBlock(NamedTuple):
    text: str
    languages: tuple[str, ...] | None
    suffixes: frozenset[str] | None
    defines: frozenset[str]
    uses: frozenset[str]
    ident: str


class Reach:
    """The regular files that a scan can reach, and whether a nested repository sits in range; Semgrep scans no symlink."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self.suffixes: set[str] = set()
        self.heads: set[str] = set()
        self.mixed = False

    def add(self, name: str, mode: int) -> None:
        if stat.S_ISREG(mode):
            suffix = os.path.splitext(name)[1].lower()
            self.names.append(name)
            self.suffixes.add(suffix)
            if not suffix or mode & 0o111:
                self.heads.add(name)
        elif stat.S_ISDIR(mode):
            self.mixed = True


def scanned_files(directory: Path) -> Reach:
    """The files that Git lists in a folder, read from the one listing that the scan already makes."""
    reach = Reach()
    base = f"{directory}/"
    for name in listed_names(directory):
        try:
            mode = os.lstat(base + name).st_mode
        except OSError:
            continue
        reach.add(name, mode)
    return reach


def shebang_languages(path: Path) -> set[str]:
    """The speed languages that the first line of a file names as its interpreter."""
    try:
        with open(path, "rb") as handle:
            line = handle.readline(SHEBANG_BYTES)
    except OSError:
        return set()
    if not line.startswith(b"#!"):
        return set()
    text = line.decode(errors="replace").lower()
    return {
        language
        for language, (_, words) in LANGUAGE_FILES.items()
        if any(word in text for word in words)
    }


def present_in(directory: Path, reach: Reach) -> Present:
    """The speed languages of the reachable files: by suffix, and by a shebang line in an executable or extensionless file."""
    found = {
        language
        for language, (known, _) in LANGUAGE_FILES.items()
        if known & reach.suffixes
    }
    for name in reach.heads:
        if len(found) == len(LANGUAGE_FILES):
            break
        found |= shebang_languages(directory / name)
    return Present(frozenset(found), frozenset(reach.suffixes))


def reach_present(directory: Path, reach: Reach, command: list[str]) -> Present | None:
    """What the scan holds, or None when every rule must stay: it scans ignored files, reaches outside the folder, names a target that Git does not list, or a symlink or nested repository sits in range."""
    if reach.mixed:
        return None
    found = _semgrep_scan_args(command, directory)
    base = directory.resolve()
    if found.no_git_ignore or any(
        not (base / target).resolve().is_relative_to(base) for target in found.targets
    ):
        return None
    if names_unlisted(found.targets, reach):
        return None
    return present_in(directory, reach)


def names_unlisted(targets: list[str], reach: Reach) -> bool:
    """Whether the scan names a target that Git does not list, such as an ignored file."""
    named = [os.path.normpath(target) for target in targets]
    if all(target == "." for target in named):
        return False
    listed = set(reach.names)
    return any(
        target != "."
        and target not in listed
        and not any(name.startswith(f"{target}/") for name in reach.names)
        for target in named
    )


def field_values(lines: list[str], key: str) -> list[str] | None:
    """The values of one field of a rule block, in `[a, b]` form or as a `- a` list; None when the field is missing or not a list."""
    for number, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith(f"{key}:"):
            continue
        rest = stripped.removeprefix(f"{key}:").strip()
        if rest.startswith("["):
            items = rest.strip("[]").split(",")
        else:
            items = []
            for follow in lines[number + 1 :]:
                if not follow.strip().startswith("- "):
                    break
                items.append(follow.strip()[2:])
        values = [item.strip().strip("\"'") for item in items if item.strip()]
        return values or None
    return None


def include_suffixes(lines: list[str]) -> frozenset[str] | None:
    """The suffixes that a rule's `paths.include` lists, or None when it lists anything else or nothing."""
    patterns = field_values(lines, "include")
    if patterns is None or not all(
        pattern.startswith("*.") and not GLOB_SPECIAL.search(pattern[1:])
        for pattern in patterns
    ):
        return None
    return frozenset(pattern[1:].lower() for pattern in patterns)


def rule_blocks(text: str) -> tuple[str, tuple[RuleBlock, ...]]:
    head, *parts = text.split(RULE_START)
    blocks = []
    for part in parts:
        lines = part.split("\n")
        languages = field_values(lines, "languages")
        blocks.append(
            RuleBlock(
                part,
                None if languages is None else tuple(languages),
                include_suffixes(lines),
                frozenset(ANCHOR.findall(part)),
                frozenset(ALIAS.findall(part)),
                lines[0].strip(),
            )
        )
    return head, tuple(blocks)


def wanted(block: RuleBlock, present: Present) -> bool:
    """A rule stays when one of its languages occurs in the files; a rule of a language that this table does not name stays always."""
    if block.languages is None:
        return True
    for name in block.languages:
        language = LANGUAGE_ALIASES.get(name, name)
        if language == "generic":
            if block.suffixes is None or block.suffixes & present.suffixes:
                return True
        elif language not in LANGUAGE_FILES or language in present.languages:
            return True
    return False


def filtered_rules(text: str, present: Present) -> str:
    """The rules text with only the rules for the present languages, plus each rule block that defines a YAML anchor that a kept block reuses; the whole text when no rule would stay."""
    head, blocks = rule_blocks(text)
    keep = [wanted(block, present) for block in blocks]
    if not any(keep) or all(keep):
        return text
    definers: dict[str, list[int]] = {}
    for number, block in enumerate(blocks):
        for name in block.defines:
            definers.setdefault(name, []).append(number)
    pending = [number for number, kept in enumerate(keep) if kept]
    while pending:
        number = pending.pop()
        for name in blocks[number].uses & definers.keys():
            earlier = [other for other in definers[name] if other < number]
            if earlier and not keep[earlier[-1]]:
                keep[earlier[-1]] = True
                pending.append(earlier[-1])
    return head + "".join(
        RULE_START + block.text
        for block, kept in zip(blocks, keep, strict=True)
        if kept
    )


def rules_skipping(
    skipped: list[str], directory: Path, present: Present | None = None
) -> str:
    """Hard Eng's rules with generated paths excluded, so registry packs still scan them; the installed file when nothing is skipped, because Semgrep prints the folder of the rules path in each rule id."""
    if not skipped:
        return os.path.relpath(RULES, directory)
    source = RULES.read_text()
    text = source if present is None else filtered_rules(source, present)
    entries = [json.dumps(name) for name in skipped]
    text = text.replace(
        EXCLUDED_LIST,
        EXCLUDED_LIST + "".join(f"          {entry},\n" for entry in entries),
        1,
    )
    text = EXCLUDED_ITEMS.sub(
        lambda found: (
            found[1]
            + "exclude:\n"
            + "".join(f"{found[2]}- {entry}\n" for entry in entries)
            + found[2]
        ),
        text,
    )
    target = Path(tempfile.gettempdir()) / "hard-eng-rules"
    target.mkdir(exist_ok=True)
    target /= hashlib.sha256(text.encode()).hexdigest()[:16] + ".yaml"
    if not target.exists():
        descriptor, partial = tempfile.mkstemp(dir=target.parent, suffix=".partial")
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
        os.replace(partial, target)
    return str(target)


def absent_rule_ids(directory: Path, present: Present | None) -> list[str]:
    """The id that Semgrep prints for each speed rule of a language that the scanned files lack: the folder of the rules path as given, dotted, then the rule's own id; a wrong prefix leaves the rule on."""
    if present is None:
        return []
    _, blocks = rule_blocks(RULES.read_text())
    keep = [wanted(block, present) for block in blocks]
    if not any(keep):
        return []
    folder = PurePath(os.path.relpath(RULES, directory)).parent.parts
    prefix = ".".join(folder).lstrip(".")
    return [
        f"{prefix}.{block.ident}"
        for block, kept in zip(blocks, keep, strict=True)
        if not kept
    ]


def installed_paths(root: Path) -> list[str]:
    """Folders Hard Eng installed at the repository root, as its install record lists them; an older record lists no skills."""
    marker = root / SOURCE_FILE
    if not marker.is_file():
        return []
    try:
        record: object = json.loads(marker.read_text())
    except (OSError, ValueError):
        record = None
    skills = record.get("skills") if isinstance(record, dict) else None
    names: list[object] = skills if isinstance(skills, list) else []
    return [
        ".hooks/",
        *(
            f".agents/skills/{name}/"
            for name in names
            if isinstance(name, str) and "/" not in name
        ),
    ]


def semgrep_jobs() -> int:
    """Scale Semgrep's default worker count with CPU cores and available memory."""
    return gate_schedule.semgrep_job_budget(
        os.cpu_count() or 2, gate_schedule.available_memory_bytes()
    )


def scaled_semgrep_jobs(command: list[str]) -> list[str]:
    """Upgrade the template default `--jobs 2` without overriding custom job counts."""
    jobs = str(semgrep_jobs())
    scaled: list[str] = []
    index = 0
    while index < len(command):
        part = command[index]
        if part == "--jobs" and index + 1 < len(command) and command[index + 1] == "2":
            scaled.extend(["--jobs", jobs])
            index += 2
            continue
        scaled.append(f"--jobs={jobs}" if part == "--jobs=2" else part)
        index += 1
    return scaled


SEMGREP_VALUE_OPTIONS = frozenset(
    {
        "--config",
        "-c",
        "--jobs",
        "-j",
        "--output",
        "-o",
        "--timeout",
        "--exclude",
        "--include",
        "--exclude-rule",
        "--severity",
        "--lang",
        "-l",
        "--max-memory",
        "--max-target-bytes",
        "--metrics",
        "--baseline-commit",
        "--timeout-threshold",
        "--interfile-timeout",
        "--max-lines-per-finding",
        "--max-chars-per-line",
        "--exclude-product",
    }
)
NARROW_SEMGREP_OPTIONS = frozenset(
    {
        "--include",
        "--exclude",
        "--severity",
        "--lang",
        "-l",
        "--baseline-commit",
        "--exclude-minified-files",
        "--exclude-product",
    }
)
SEMGREP_DEFAULT_MAX_TARGET_BYTES = 1_000_000
SECURITY_DIR = ".agents/skills/he/security"
PACK_SUFFIXES = {
    "p/python": frozenset({".py", ".pyi"}),
    **dict.fromkeys(
        ("p/javascript", "p/typescript", "p/react", "p/nextjs"),
        frozenset({*JS_SUFFIXES, ".html", ".htm", ".vue", ".svelte"}),
    ),
}
SECURITY_SUFFIXES = frozenset({".dart", ".swift", ".plist"})
STANDARD_SEMGREP_PACKS = frozenset(PACK_SUFFIXES)
SCANNABLE_SUFFIXES = frozenset(
    {
        ".py",
        ".pyi",
        *JS_SUFFIXES,
        ".html",
        ".htm",
        ".vue",
        ".svelte",
        ".dart",
        ".swift",
        ".rs",
        ".sql",
        ".prisma",
        ".plist",
    }
)


def _semgrep_scan_index(command: list[str]) -> int:
    index = command.index("scan") if "scan" in command else 0
    if not index or Path(command[index - 1]).name.split("@")[0] != "semgrep":
        return 0
    return index


def _normalize_semgrep_config(value: str, directory: Path) -> str:
    if value == "auto" or value.startswith(("p/", "r/", "s/", "http://", "https://")):
        return value
    return str((directory / value).resolve())


class _SemgrepArgs(NamedTuple):
    configs: set[str]
    targets: list[str]
    excluded_rules: set[str]
    narrowed: bool
    max_target_bytes: float | None
    no_git_ignore: bool


def _parse_max_target_bytes(value: str) -> float | None:
    text = value.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return None
    limit = int(text)
    return math.inf if limit == 0 else float(limit)


def _semgrep_scan_args(command: list[str], directory: Path) -> _SemgrepArgs:
    start = _semgrep_scan_index(command)
    configs: set[str] = set()
    targets: list[str] = []
    excluded_rules: set[str] = set()
    narrowed = False
    max_target_bytes: float | None = float(SEMGREP_DEFAULT_MAX_TARGET_BYTES)
    no_git_ignore = False
    args = command[start + 1 :] if start else []
    index = 0
    while index < len(args):
        part = args[index]
        if part == "--":
            targets.extend(args[index + 1 :])
            break
        if not part.startswith("-") or part == "-":
            targets.append(part)
            index += 1
            continue
        flag, has_eq, value = part.partition("=")
        take_next = (
            not has_eq
            and flag in SEMGREP_VALUE_OPTIONS
            and index + 1 < len(args)
            and not args[index + 1].startswith("-")
        )
        value = args[index + 1] if take_next else value
        index += 2 if take_next else 1
        if flag in {"--config", "-c"}:
            configs.add(_normalize_semgrep_config(value, directory))
        elif flag == "--exclude-rule":
            excluded_rules.add(value)
        elif flag == "--max-target-bytes":
            if max_target_bytes is not None:
                max_target_bytes = (
                    _parse_max_target_bytes(value) if (has_eq or take_next) else None
                )
        elif flag == "--no-git-ignore":
            no_git_ignore = True
        elif flag in NARROW_SEMGREP_OPTIONS:
            narrowed = True
    return _SemgrepArgs(
        configs, targets, excluded_rules, narrowed, max_target_bytes, no_git_ignore
    )


def _covering_gap(
    parent: _SemgrepArgs, child: Group, child_dir: Path, root: Path
) -> frozenset[str] | None:
    """The packs of the parent gate that no scan of the child runs, or None when the child has no gate that covers the parent's scan of its folder."""
    if parent.max_target_bytes is None:
        return None
    gaps = []
    for gate in child["checks"]:
        if gate.get("role") != "security":
            continue
        found = _semgrep_scan_args(gate["command"], child_dir)
        missing = parent.configs - found.configs
        if (
            found.targets == ["."]
            and not found.narrowed
            and (not missing or _standard_configs_only(missing, root))
            and found.excluded_rules <= parent.excluded_rules
            and found.max_target_bytes is not None
            and found.max_target_bytes >= parent.max_target_bytes
            and (not parent.no_git_ignore or (found.no_git_ignore and not missing))
        ):
            gaps.append(frozenset(missing))
    return min(gaps, key=len, default=None)


def _covered_semgrep_children(
    root: Path, base: Path, parent: _SemgrepArgs, groups: list[Group]
) -> dict[Path, frozenset[str]]:
    matches: dict[Path, frozenset[str]] = {}
    for child in groups:
        child_dir = (root / child["path"]).resolve()
        if child_dir == base or not child_dir.is_relative_to(base):
            continue
        gap = _covering_gap(parent, child, child_dir, root)
        if gap is not None:
            matches[child_dir] = min(gap, matches.get(child_dir, gap), key=len)
    return {
        child: gap
        for child, gap in sorted(matches.items())
        if not any(other != child and child.is_relative_to(other) for other in matches)
    }


def _standard_configs_only(configs: set[str], root: Path) -> bool:
    security_dir = str((root / SECURITY_DIR).resolve())
    return all(
        config in STANDARD_SEMGREP_PACKS or config == security_dir for config in configs
    )


def _pack_suffixes(configs: Iterable[str], root: Path) -> frozenset[str]:
    """The suffixes that the standard packs scan; a config that this table does not name may scan any suffix that a scan can reach."""
    security_dir = str((root / SECURITY_DIR).resolve())
    return frozenset(
        suffix
        for config in configs
        for suffix in (
            SECURITY_SUFFIXES
            if config == security_dir
            else PACK_SUFFIXES.get(config, SCANNABLE_SUFFIXES)
        )
    )


def _has_scannable_files(
    root: Path,
    directory: Path,
    reach: Reach,
    excluded: tuple[str, ...],
    configs: set[str],
    partial: tuple[tuple[str, frozenset[str]], ...] = (),
) -> bool:
    known_only = _standard_configs_only(configs, root)
    interpreted = {
        language
        for language, (known, _) in LANGUAGE_FILES.items()
        if known & _pack_suffixes(configs, root)
    }
    for name in reach.names:
        suffix = Path(name).suffix
        if any(name.startswith(prefix) for prefix in excluded):
            continue
        if any(
            name.startswith(folder) and suffix in kinds for folder, kinds in partial
        ):
            continue
        if (
            known_only
            and suffix not in SCANNABLE_SUFFIXES
            and not (
                name in reach.heads
                and shebang_languages(directory / name) & interpreted
            )
        ):
            continue
        try:
            if (directory / name).stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _child_reaches(
    base: Path, reach: Reach, children: Iterable[Path]
) -> dict[Path, Reach]:
    """The files and shebang candidates of each child folder, grouped in one pass over the listing."""
    owner = {
        child.relative_to(base).as_posix().rstrip("/") + "/": child
        for child in children
    }
    inside = {child: Reach() for child in owner.values()}
    for name in reach.names:
        parts = name.split("/")
        for depth in range(1, len(parts)):
            child = owner.get("/".join(parts[:depth]) + "/")
            if child is not None:
                part = inside[child]
                part.names.append(name)
                part.suffixes.add(os.path.splitext(name)[1].lower())
                if name in reach.heads:
                    part.heads.add(name)
                break
    return inside


def _child_cuts(
    root: Path,
    directory: Path,
    reach: Reach,
    covered: dict[Path, frozenset[str]],
    configs: set[str],
) -> dict[Path, frozenset[str] | None]:
    """What the root scan skips in each covered child: None for the whole folder, else the suffixes of the child's files that the child's own packs and the speed rules cover and no pack of the root's gap scans."""
    base = directory.resolve()
    cuts: dict[Path, frozenset[str] | None] = {}
    inside_of = _child_reaches(
        base, reach, [child for child, gap in covered.items() if gap]
    )
    for child, gap in covered.items():
        if not gap:
            cuts[child] = None
            continue
        inside = inside_of[child]
        scanned = _pack_suffixes(gap, root)
        needed = {
            language
            for language, (known, _) in LANGUAGE_FILES.items()
            if known & scanned
        }
        if not inside.suffixes & scanned and not (
            present_in(directory, inside).languages & needed
        ):
            cuts[child] = None
            continue
        covers = (SPEED_SUFFIXES | _pack_suffixes(configs - gap, root)) - scanned
        cuts[child] = frozenset(inside.suffixes & covers)
    return cuts


def _cut_prefixes(
    base: Path, cuts: dict[Path, frozenset[str] | None]
) -> tuple[tuple[str, ...], tuple[tuple[str, frozenset[str]], ...]]:
    whole: list[str] = []
    partial: list[tuple[str, frozenset[str]]] = []
    for child, suffixes in cuts.items():
        prefix = child.relative_to(base).as_posix().rstrip("/") + "/"
        if suffixes is None:
            whole.append(prefix)
        elif suffixes:
            partial.append((prefix, suffixes))
    return tuple(whole), tuple(partial)


def _exclude_options(
    prefix: str, base: Path, cuts: dict[Path, frozenset[str] | None]
) -> list[str]:
    options: list[str] = []
    for child, suffixes in cuts.items():
        folder = GLOB_SPECIAL.sub(
            r"\\\g<0>", prefix + child.relative_to(base).as_posix().rstrip("/") + "/"
        )
        if suffixes is None:
            options.append(f"--exclude=/{folder}")
        else:
            options += [
                f"--exclude=/{folder}**/*{suffix}" for suffix in sorted(suffixes)
            ]
    return options


def _semgrep_child_excludes(
    root: Path,
    directory: Path,
    gate: Gate,
    reach: Reach,
    installed: list[str],
    prefix: str,
    every: list[Group] | None,
    selected: list[Group] | None,
) -> list[str] | None:
    if not every:
        return []
    base = directory.resolve()
    parent = _semgrep_scan_args(gate["command"], base)
    if names_unlisted(parent.targets, reach):
        return []
    found = _covered_semgrep_children(root, base, parent, every)
    if not found:
        return []
    chosen = set(
        found
        if selected is None
        else _covered_semgrep_children(root, base, parent, selected)
    )
    covered = {child: gap for child, gap in found.items() if not gap or child in chosen}
    if not covered:
        return []
    cuts = _child_cuts(root, directory, reach, covered, parent.configs)
    installed_prefixes = tuple(installed) if base == root.resolve() else ()
    whole, partial = _cut_prefixes(base, cuts)
    if not _has_scannable_files(
        root, directory, reach, (*installed_prefixes, *whole), parent.configs, partial
    ):
        if set(covered) <= chosen:
            return None
        cuts = {child: cut for child, cut in cuts.items() if child in chosen}
        whole, partial = _cut_prefixes(base, cuts)
        if not cuts or not _has_scannable_files(
            root,
            directory,
            reach,
            (*installed_prefixes, *whole),
            parent.configs,
            partial,
        ):
            return []
    return _exclude_options(prefix, base, cuts)


def semgrep_options(
    root: Path,
    group: Group,
    gate: Gate,
    command: list[str],
    every: list[Group] | None = None,
    selected: list[Group] | None = None,
) -> list[str]:
    """Add Hard Eng's rules to security scans, skip generated files and covered child packages, scale default jobs, give each rule no clock of its own."""
    directory = root / group["path"]
    if gate.get("role") == "security" and "p/python" in command:
        index = command.index("p/python") + 1
        command = [
            *command[:index],
            "--config",
            os.path.relpath(PYTHON_RULES, directory),
            "--exclude-rule",
            "python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1",
            *command[index:],
        ]
    index = _semgrep_scan_index(command)
    if not index:
        return command
    if gate.get("role") == "security":
        reach = scanned_files(directory)
        names = reach.names
        unowned = unowned_paths(names, generated_sources(directory, names))
        prefix = git_prefix(directory)
        skipped = [
            "/" + GLOB_SPECIAL.sub(r"\\\g<0>", prefix + name) for name in unowned
        ]
        installed_list = installed_paths(root)
        child_excludes = _semgrep_child_excludes(
            root, directory, gate, reach, installed_list, prefix, every, selected
        )
        if child_excludes is None:
            return []
        installed = [f"--exclude=/{name}" for name in installed_list]
        present = reach_present(directory, reach, command)
        absent: list[str] = [] if skipped else absent_rule_ids(directory, present)
        rules = [
            "--config",
            rules_skipping(skipped, directory, present),
            *(part for name in absent for part in ("--exclude-rule", name)),
            *installed,
            *child_excludes,
        ]
        # --strict fails valid code Semgrep parses only in part; the report check prints those gaps.
        rest = [part for part in command[index + 1 :] if part != "--strict"]
        command = [*command[: index + 1], *rules, *rest]
    if "--timeout" not in command:
        command = [
            *command[: index + 1],
            "--timeout",
            RULE_CLOCK,
            *command[index + 1 :],
        ]
    return scaled_semgrep_jobs(command)
