"""Order gates and run the gate chains of separate packages at the same time."""

import os
import posixpath
import re
import sys
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path, PurePosixPath

from dependency_graph import reachable
from gate_config import Gate, Group
from process_group import STOPPED, stop_groups

Check = tuple[Group, Gate]
GIB = 1024**3
BYTES_PER_SERIAL_GATE = 6 * GIB
BYTES_PER_SEMGREP_JOB = GIB // 2
MAX_SEMGREP_JOBS = 6
UNKNOWN_MEMORY_SEMGREP_JOBS = 2
UNKNOWN_MEMORY_SERIAL_BUDGET = 2
UNKNOWN_MEMORY_BUDGET_BYTES = UNKNOWN_MEMORY_SERIAL_BUDGET * BYTES_PER_SERIAL_GATE
CGROUP_UNLIMITED = 1 << 60
PROC_MEMINFO = Path("/proc/meminfo")
PROC_CGROUP = Path("/proc/self/cgroup")
PROC_MOUNTINFO = Path("/proc/self/mountinfo")
CGROUP_ROOT = Path("/sys/fs/cgroup")
MOUNTINFO_ESCAPE = re.compile(r"\\([0-7]{3})")

SCAN_ROLES = frozenset(
    {
        "secrets-files",
        "secrets-history",
        "security",
        "vulnerabilities",
        "freshness",
        "workflows",
        "ci-security",
        "shell",
    }
)
QUICK_ROLES = frozenset(
    {
        "format",
        "lint",
        "format-lint",
        "shipped-format",
        "types",
        "annotations",
        "typing-style",
        "imports",
        "focused-tests",
        "secrets-files",
    }
)
STATIC_ROLES = frozenset(
    {
        "complexity",
        "dead-code",
        "duplicates",
        "dead-code-duplicates",
        "dependencies",
        "types-lint",
        "react",
        "security",
    }
)
DART_ANALYSIS = (
    ["dart", "analyze", "--fatal-infos"],
    ["dart", "analyze", "--fatal-infos", "."],
)
ANALYSIS_SETTINGS = (".yaml", ".lock", ".arb")
PART_OF_FILE = re.compile(r"""(?m)^part\s+of\s+(?:'([^'\n]*)'|"([^"\n]*)")\s*;""")
PART_OF_NAME = re.compile(r"(?m)^part\s+of\s+[\w.]+\s*;")
READ_ONLY_ROLES = (
    QUICK_ROLES
    | SCAN_ROLES
    | {
        "tests",
        "performance",
        "complexity",
        "dead-code",
        "duplicates",
        "dead-code-duplicates",
        "dependencies",
        "types-lint",
        "react",
        "deployment",
        "container-vulnerabilities",
        "boundaries",
        "project-typecheck",
        "project-types",
        "project-annotations",
        "project-typing-style",
    }
)
METADATA_SCAN_ROLES = frozenset(
    {
        "secrets-history",
        "vulnerabilities",
        "freshness",
        "workflows",
        "ci-security",
    }
)


def changed_dart(
    root: Path, groups: list[Group], changed: set[str] | None
) -> dict[str, list[str]]:
    """The changed Dart files that a quick check analyses first, for each Dart analysis gate; a gate with no entry analyses its package."""
    if changed is None or any(name.endswith(ANALYSIS_SETTINGS) for name in changed):
        return {}
    gates = [
        (group, gate)
        for group in groups
        for gate in group["checks"]
        if gate["command"] in DART_ANALYSIS
    ]
    # Git names a changed submodule or nested repository by its folder, not by its files.
    if not gates or any(
        not (root / name).is_file()
        if name.endswith(".dart")
        else (root / name).is_dir()
        for name in changed
    ):
        return {}
    files = sorted(PurePosixPath(name) for name in changed if name.endswith(".dart"))
    listed: dict[str, list[PurePosixPath] | None] = {}
    found: dict[str, list[str]] = {}
    for group, gate in gates:
        path = group["path"]
        if not all(file.is_relative_to(path) for file in files):
            continue
        if path not in listed:
            listed[path] = with_libraries(root, path, files)
        if (known := listed[path]) is not None:
            found[f"{path}/{gate['name']}"] = [
                str(file.relative_to(path)) for file in known
            ]
    return found


def with_libraries(
    root: Path, path: str, files: list[PurePosixPath]
) -> list[PurePosixPath] | None:
    """The changed files and the library of each changed part file; None when a library cannot be named."""
    found = set(files)
    for file in files:
        try:
            text = (root / file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if PART_OF_NAME.search(text):
            return None
        if (part := PART_OF_FILE.search(text)) is None:
            continue
        name = part.group(1) or part.group(2)
        if ":" in name:
            return None
        library = PurePosixPath(posixpath.normpath(posixpath.join(file.parent, name)))
        if (
            library.parts[:1] == ("..",)
            or not library.is_relative_to(path)
            or not (root / library).is_file()
        ):
            return None
        found.add(library)
    return sorted(found)


def parallel_gate(gate: Gate) -> bool:
    """True when a gate declared itself safe to run in parallel."""
    return gate.get("parallel", False) is True


def early_scan(gate: Gate) -> bool:
    return gate.get("role") in SCAN_ROLES and parallel_gate(gate) and not writes(gate)


def writes(gate: Gate) -> bool:
    if "writes" in gate:
        return gate["writes"]
    return gate.get("role") not in READ_ONLY_ROLES


def timed(gate: Gate) -> bool:
    return gate.get("role") == "performance"


def inside(group: Group, folder: Group) -> bool:
    path, parent = PurePosixPath(group["path"]), PurePosixPath(folder["path"])
    return path == parent or parent in path.parents


def stays_after(item: Check, earlier: Check) -> bool:
    """A writer may read the results of readers inside its folder."""
    (group, _gate), (other, before) = item, earlier
    return writes(before) or inside(other, group)


def _metadata_vs_build(first: Gate, second: Gate) -> bool:
    return (
        first.get("role") == "build" and second.get("role") in METADATA_SCAN_ROLES
    ) or (second.get("role") == "build" and first.get("role") in METADATA_SCAN_ROLES)


def _disturbs_scan(writer: Check, scan: Check, reach: dict[str, set[str]]) -> bool:
    (wg, wgate), (sg, sgate) = writer, scan
    return (
        writes(wgate)
        and related(wg, sg, reach)
        and not _metadata_vs_build(wgate, sgate)
    )


def gate_order(
    checks: list[Check], reach: dict[str, set[str]] | None = None
) -> list[Check]:
    """Setup first; writers as early as what they read allows; scans once disturbing
    writers and overlapping report cleaners finish; other readers; performance last."""
    links = reach or {}
    setup = [item for item in checks if item[1].get("role") == "lockfiles"]
    perf = [
        item for item in checks if timed(item[1]) and item[1].get("role") != "lockfiles"
    ]
    scans = [item for item in checks if early_scan(item[1])]
    order: list[Check] = []
    for item in checks:
        if item[1].get("role") == "lockfiles" or timed(item[1]) or early_scan(item[1]):
            continue
        if writes(item[1]):
            after = [i + 1 for i, other in enumerate(order) if stays_after(item, other)]
            order.insert(max(after, default=0), item)
        else:
            order.append(item)
    buckets: dict[int, list[Check]] = {}
    for item in scans:
        pos = max(
            (
                i + 1
                for i, other in enumerate(order)
                if _disturbs_scan(other, item, links) or _cleared_by(item, other)
            ),
            default=0,
        )
        buckets.setdefault(pos, []).append(item)
    merged: list[Check] = []
    for i, item in enumerate(order):
        merged.extend(buckets.get(i, ()))
        merged.append(item)
    merged.extend(buckets.get(len(order), ()))
    return setup + merged + perf


def related(first: Group, second: Group, reach: dict[str, set[str]]) -> bool:
    return (
        inside(first, second)
        or inside(second, first)
        or second["path"] in reach.get(first["path"], ())
        or first["path"] in reach.get(second["path"], ())
    )


def clears_reports(group: Group, gate: Gate) -> bool:
    """JavaScript test runners clear coverage/, where other gates in the folder write."""
    return group.get("language") == "javascript" and gate.get("role") == "tests"


def _report_paths(group: Group, gate: Gate) -> list[PurePosixPath]:
    report = gate.get("report")
    if not isinstance(report, dict):
        return []
    return [
        PurePosixPath(posixpath.normpath(posixpath.join(group["path"], value)))
        for key in ("path", "tests", "coverage")
        if isinstance(value := report.get(key), str)
    ]


def _clear_dirs(group: Group, gate: Gate) -> set[PurePosixPath]:
    js_dir = PurePosixPath(group["path"])
    dirs = {js_dir / "coverage"}
    for report in _report_paths(group, gate):
        if report.parent != js_dir:
            dirs.add(report.parent)
    return dirs


def _command_paths(group: Group, gate: Gate) -> list[PurePosixPath]:
    paths: list[PurePosixPath] = []
    for token in gate.get("command", ()):
        candidate = token.partition("=")[2] if token.startswith("-") else token
        if not candidate or "://" in candidate:
            continue
        parts = (
            (candidate, candidate.partition(":")[2])
            if ":" in candidate
            else (candidate,)
        )
        for part in parts:
            if part and not part.startswith(("-", "/")):
                paths.append(
                    PurePosixPath(
                        posixpath.normpath(posixpath.join(group["path"], part))
                    )
                )
    return paths


def _cleared_by(item: Check, cleaner: Check) -> bool:
    (group, gate), (js_group, js_gate) = item, cleaner
    if not clears_reports(js_group, js_gate):
        return False
    dirs = _clear_dirs(js_group, js_gate)
    touched = _report_paths(group, gate) + _command_paths(group, gate)
    return any(path.is_relative_to(folder) for path in touched for folder in dirs)


def reads_coverage(gate: Gate) -> bool:
    """A Fallow gate may reuse the coverage of the packages it depends on."""
    return gate.get("report", {}).get("type") == "fallow"


def waits(earlier: Check, later: Check, reach: dict[str, set[str]]) -> bool:
    """Setup and performance suites run alone; serial gates of a package keep their
    order; a writer keeps its order against related packages, except between two
    parallel gates, which were declared independent."""
    (first, a), (second, b) = earlier, later
    if {a.get("role"), b.get("role")} & {"lockfiles", "performance"}:
        return True
    parallel = parallel_gate(a), parallel_gate(b)
    if first is second and not any(parallel):
        return True
    ordered = early_scan(a) or early_scan(b) or not all(parallel)
    if (
        (writes(a) or writes(b))
        and ordered
        and related(first, second, reach)
        and not _metadata_vs_build(a, b)
    ):
        return True
    if _cleared_by(later, earlier) or _cleared_by(earlier, later):
        return True
    return (
        reads_coverage(b)
        and a.get("role") == "tests"
        and (
            first["path"] == second["path"]
            or first["path"] in reach.get(second["path"], ())
        )
    )


def blocked_by(ordered: list[Check], index: int, failed: set[int]) -> str | None:
    """A Fallow gate cannot read coverage that a failed test gate never wrote."""
    if not reads_coverage(ordered[index][1]):
        return None
    for earlier in sorted(failed):
        group, gate = ordered[earlier]
        if gate.get("role") == "tests":
            return f"{group['path']}/{gate['name']}"
    return None


def start(
    run: Callable[[Group, Gate], bool], source: str | None
) -> Callable[[Group, Gate], bool]:
    if source is None:
        return run

    def blocked(_group: Group, gate: Gate) -> bool:
        print(
            f"BLOCKED {gate['name']}: it reads the coverage of {source}, which failed"
        )
        return True

    return blocked


def _parse_decimal_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return int(text) if text.isascii() and text.isdecimal() else None


def _parse_meminfo_bytes(rest: str) -> int | None:
    parts = rest.split()
    if (
        not parts
        or len(parts) > 2
        or not parts[0].isascii()
        or not parts[0].isdecimal()
    ):
        return None
    amount = int(parts[0])
    unit = parts[1].lower() if len(parts) == 2 else ""
    if unit == "kb":
        return amount * 1024
    return amount if not unit else None


def _read_meminfo(path: Path) -> int | None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    available: int | None = None
    total: int | None = None
    for line in lines:
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        if key == "MemAvailable" and available is None:
            available = _parse_meminfo_bytes(rest)
        elif key == "MemTotal" and total is None:
            parsed = _parse_meminfo_bytes(rest)
            if parsed and parsed > 0:
                total = parsed
    if available is not None and (available > 0 or total is not None):
        return available
    return total


def _cgroup_paths(proc_cgroup: Path) -> tuple[str, str]:
    try:
        lines = proc_cgroup.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "", ""
    v2_rel = ""
    v1_rel = ""
    for line in lines:
        parts = line.rstrip("\r\n").split(":", 2)
        if len(parts) != 3:
            continue
        _, controllers, rel = parts
        if not controllers and not v2_rel:
            v2_rel = rel
        elif "memory" in controllers.split(",") and not v1_rel:
            v1_rel = rel
    return v2_rel, v1_rel


def _unescape_mountinfo(field: str) -> str:
    return MOUNTINFO_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), field)


def _path_segments(raw: str) -> list[str] | None:
    parts = [part for part in raw.strip("/").split("/") if part]
    return None if any(part in {".", ".."} for part in parts) else parts


def _cgroup_mounts(
    mountinfo: Path,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    try:
        lines = mountinfo.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], []
    v2: list[tuple[str, str]] = []
    v1: list[tuple[str, str]] = []
    for line in lines:
        fields = line.split()
        if "-" not in fields:
            continue
        sep = fields.index("-")
        if sep < 5 or len(fields) < sep + 4:
            continue
        entry = (_unescape_mountinfo(fields[3]), _unescape_mountinfo(fields[4]))
        fs_type = fields[sep + 1]
        if fs_type == "cgroup2":
            v2.append(entry)
        elif fs_type == "cgroup" and "memory" in fields[sep + 3].split(","):
            v1.append(entry)
    return v2, v1


def _relative_to_mount(rel: str, mount_root: str) -> str | None:
    rel_parts = _path_segments(rel)
    root_parts = _path_segments(mount_root)
    if (
        rel_parts is None
        or root_parts is None
        or rel_parts[: len(root_parts)] != root_parts
    ):
        return None
    return "/" + "/".join(rel_parts[len(root_parts) :])


def _cgroup_targets(
    default_base: Path,
    rel: str,
    mounts: list[tuple[str, str]],
    cgroup_root: Path,
) -> list[tuple[Path, str]]:
    targets: list[tuple[Path, str]] = []
    for mount_root, mount_point in mounts:
        sub_rel = _relative_to_mount(rel, mount_root)
        if sub_rel is None:
            continue
        mounted = Path(mount_point)
        base = (
            mounted
            if cgroup_root == Path("/sys/fs/cgroup")
            or mounted.is_relative_to(cgroup_root)
            else default_base
        )
        targets.append((base, sub_rel))
    return targets or [(default_base, rel)]


def _is_readable_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _cgroup_folders(
    default_base: Path,
    rel: str,
    mounts: list[tuple[str, str]],
    cgroup_root: Path,
) -> list[Path]:
    folders: list[Path] = []
    for base, sub_rel in _cgroup_targets(default_base, rel, mounts, cgroup_root):
        if _is_readable_dir(base):
            folders.extend(_cgroup_ancestors(base, sub_rel))
    return list(dict.fromkeys(folders))


def _cgroup_ancestors(base: Path, rel: str) -> list[Path]:
    parts = _path_segments(rel)
    if not parts:
        return [base]
    chain = [base]
    current = base
    for part in parts:
        current = current / part
        chain.append(current)
    chain.reverse()
    return chain


def _read_stat_key(path: Path, keys: tuple[str, ...]) -> int | None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    found: dict[str, int] = {}
    for line in lines:
        parts = line.split()
        if (
            len(parts) == 2
            and parts[0] in keys
            and parts[1].isascii()
            and parts[1].isdecimal()
        ):
            found[parts[0]] = int(parts[1])
    for key in keys:
        if key in found:
            return found[key]
    return None


def _cgroup_dir_available(
    folder: Path, limit_file: str, usage_file: str, stat_keys: tuple[str, ...]
) -> int | None:
    limit = _parse_decimal_int(folder / limit_file)
    if limit is None or limit <= 0 or limit >= CGROUP_UNLIMITED:
        return None
    usage = _parse_decimal_int(folder / usage_file)
    reclaimable = _read_stat_key(folder / "memory.stat", stat_keys)
    if usage is None or reclaimable is None:
        return limit
    return max(0, limit - max(0, usage - reclaimable))


def _read_cgroup_memory(
    cgroup_root: Path, proc_cgroup: Path, proc_mountinfo: Path | None = PROC_MOUNTINFO
) -> int | None:
    v2_mounts, v1_mounts = (
        _cgroup_mounts(proc_mountinfo) if proc_mountinfo is not None else ([], [])
    )
    if not _is_readable_dir(cgroup_root) and not (
        cgroup_root == Path("/sys/fs/cgroup") and (v2_mounts or v1_mounts)
    ):
        return None
    v2_rel, v1_rel = _cgroup_paths(proc_cgroup)
    limits = [
        value
        for folder in _cgroup_folders(cgroup_root, v2_rel, v2_mounts, cgroup_root)
        if (
            value := _cgroup_dir_available(
                folder, "memory.max", "memory.current", ("inactive_file",)
            )
        )
        is not None
    ]
    limits.extend(
        value
        for folder in _cgroup_folders(
            cgroup_root / "memory", v1_rel, v1_mounts, cgroup_root
        )
        if (
            value := _cgroup_dir_available(
                folder,
                "memory.limit_in_bytes",
                "memory.usage_in_bytes",
                ("total_inactive_file", "inactive_file"),
            )
        )
        is not None
    )
    return min(limits) if limits else None


def _sysconf_memory_bytes() -> int | None:
    if not hasattr(os, "sysconf"):
        return None
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        phys_pages = os.sysconf("SC_PHYS_PAGES")
    except (OSError, ValueError):
        return None
    if page_size <= 0 or phys_pages <= 0:
        return None
    return page_size * phys_pages


def available_memory_bytes(
    meminfo: Path | None = None,
    cgroup_root: Path | None = None,
    proc_cgroup: Path | None = None,
    mountinfo: Path | None = None,
) -> int | None:
    """Return available memory in bytes via Linux procfs/cgroups or POSIX sysconf."""
    meminfo_path = PROC_MEMINFO if meminfo is None else meminfo
    cg_root = CGROUP_ROOT if cgroup_root is None else cgroup_root
    cg_proc = PROC_CGROUP if proc_cgroup is None else proc_cgroup
    cg_mount = (
        mountinfo
        if mountinfo is not None
        else (None if cgroup_root is not None else PROC_MOUNTINFO)
    )
    candidates = [
        value
        for value in (
            _read_meminfo(meminfo_path),
            _read_cgroup_memory(cg_root, cg_proc, cg_mount),
        )
        if value is not None
    ]
    if candidates:
        return min(candidates)
    if (
        meminfo is not None
        or cgroup_root is not None
        or meminfo_path != Path("/proc/meminfo")
        or cg_root != Path("/sys/fs/cgroup")
        or sys.platform.startswith("linux")
    ):
        return None
    return _sysconf_memory_bytes()


def semgrep_job_budget(cpus: int, memory_bytes: int | None) -> int:
    """Return Semgrep worker count bounded by CPU cores and half of available memory."""
    cpu_cap = max(2, min(max(1, cpus), MAX_SEMGREP_JOBS))
    if memory_bytes is None:
        return UNKNOWN_MEMORY_SEMGREP_JOBS
    return max(1, min(cpu_cap, (memory_bytes // 2) // BYTES_PER_SEMGREP_JOB))


def _parse_positive_int(raw: str) -> int | None:
    return int(raw) if raw.isascii() and raw.isdecimal() and int(raw) > 0 else None


def _semgrep_job_token(
    command: list[str], index: int, default_jobs: int
) -> tuple[int | None, int]:
    part = command[index]
    if part in {"--jobs", "-j"} and index + 1 < len(command):
        raw = command[index + 1]
        return (
            default_jobs
            if part == "--jobs" and raw == "2"
            else _parse_positive_int(raw),
            index + 2,
        )
    if part.startswith("--jobs="):
        return (
            default_jobs if part == "--jobs=2" else _parse_positive_int(part[7:]),
            index + 1,
        )
    if part.startswith("-j") and len(part) > 2:
        return _parse_positive_int(part[2:]), index + 1
    return None, index + 1


def _is_semgrep_token(token: str) -> bool:
    return (
        "*" not in token
        and "?" not in token
        and Path(token).name.split("@")[0] == "semgrep"
    )


def _semgrep_executable_index(command: list[str]) -> int | None:
    if not command:
        return None
    if _is_semgrep_token(command[0]):
        return 0
    if len(command) > 1 and command[0] == "uvx" and _is_semgrep_token(command[1]):
        return 1
    stop = command.index("--") if "--" in command else len(command)
    for index in range(1, stop - 1):
        if _is_semgrep_token(command[index]) and command[index + 1] == "scan":
            return index
    if stop < len(command):
        pos = stop + 1
        while pos < len(command) and "=" in command[pos]:
            pos += 1
        if pos < len(command) and _is_semgrep_token(command[pos]):
            return pos
    return None


def _semgrep_args_start(command: list[str]) -> int:
    exe = _semgrep_executable_index(command)
    if exe is None:
        return 0
    if exe + 1 < len(command) and command[exe + 1] == "scan":
        return exe + 2
    return exe + 1


def _semgrep_command_jobs(command: list[str], default_jobs: int) -> int:
    jobs = default_jobs
    index = _semgrep_args_start(command)
    while index < len(command) and command[index] != "--":
        parsed, index = _semgrep_job_token(command, index, default_jobs)
        if parsed is not None:
            jobs = parsed
    return jobs


def gate_memory_bytes(gate: Gate, default_semgrep_jobs: int | None = None) -> int:
    """Memory reserved by a running gate; lightweight parallel gates reserve 0."""
    if not parallel_gate(gate):
        return BYTES_PER_SERIAL_GATE
    if gate.get("role") == "security":
        base_jobs = (
            MAX_SEMGREP_JOBS if default_semgrep_jobs is None else default_semgrep_jobs
        )
        jobs = _semgrep_command_jobs(gate.get("command", []), base_jobs)
        return jobs * BYTES_PER_SEMGREP_JOB
    return 0


def serial_budget(workers: int, memory_bytes: int | None) -> int:
    """Return max concurrent serial gates bounded by CPU cores and available memory."""
    cpu_count = max(1, workers)
    cpu_budget = max(2, min(8, cpu_count // 2))
    if memory_bytes is None:
        return min(cpu_count, cpu_budget, UNKNOWN_MEMORY_SERIAL_BUDGET)
    return max(1, min(cpu_count, cpu_budget, memory_bytes // BYTES_PER_SERIAL_GATE))


def _can_admit(
    gate: Gate,
    serial: int,
    budget: int,
    reserved: int,
    memory_limit: int,
    default_semgrep_jobs: int,
) -> bool:
    if not parallel_gate(gate) and serial >= budget:
        return False
    cost = gate_memory_bytes(gate, default_semgrep_jobs)
    return cost == 0 or reserved == 0 or reserved + cost <= memory_limit


def run_checks(
    checks: list[Check], run: Callable[[Group, Gate], bool], packages: list[Group]
) -> bool | None:
    """Start each gate once the gates it waits for finish; heavy serial gates and
    security scans share a memory budget bounded by CPU cores and available memory.
    None when dependency setup failed."""
    reach = reachable([group for group in packages if "depends_on" in group])
    ordered = gate_order(checks, reach)
    needs = [
        {i for i in range(index) if waits(ordered[i], item, reach)}
        for index, item in enumerate(ordered)
    ]
    workers = os.cpu_count() or 2
    memory_bytes = available_memory_bytes()
    budget = serial_budget(workers, memory_bytes)
    default_semgrep_jobs = semgrep_job_budget(workers, memory_bytes)
    memory_limit = UNKNOWN_MEMORY_BUDGET_BYTES if memory_bytes is None else memory_bytes
    waiting = list(range(len(ordered)))
    running: dict[Future[bool], int] = {}
    finished: set[int] = set()
    broken: set[int] = set()
    failed = False
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                while waiting or running:
                    serial = sum(
                        not parallel_gate(ordered[i][1]) for i in running.values()
                    )
                    reserved = sum(
                        gate_memory_bytes(ordered[i][1], default_semgrep_jobs)
                        for i in running.values()
                    )
                    for index in list(waiting):
                        group, gate = ordered[index]
                        if len(running) == workers:
                            break
                        if not needs[index] <= finished or not _can_admit(
                            gate,
                            serial,
                            budget,
                            reserved,
                            memory_limit,
                            default_semgrep_jobs,
                        ):
                            continue
                        if not parallel_gate(gate):
                            serial += 1
                        reserved += gate_memory_bytes(gate, default_semgrep_jobs)
                        waiting.remove(index)
                        source = blocked_by(ordered, index, needs[index] & broken)
                        running[pool.submit(start(run, source), group, gate)] = index
                    done, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in done:
                        index = running.pop(future)
                        finished.add(index)
                        if future.result():
                            failed = True
                            broken.add(index)
                            if ordered[index][1].get("role") == "lockfiles":
                                print(
                                    "Dependency setup failed; remaining checks were not run."
                                )
                                return None
            except BaseException:
                stop_groups()
                raise
    finally:
        STOPPED.clear()
    return failed
