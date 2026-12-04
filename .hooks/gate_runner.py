"""Run native gate commands and handle the three agreed hook events."""

import fcntl
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import IO, TYPE_CHECKING, TextIO

import gate_times
import swift_setup
from browser import add_browser_command
from ci_jobs import (
    NO_LANGUAGES,
    LanguageFilter,
    add_language_filters,
    add_scope_options,
    add_shard_option,
    add_text_commands,
    language_filter,
    language_groups,
)
from dart_boundaries import (
    leave_out_copies,
    validate_dart_boundaries,
    validate_dart_typing,
)
from debt import OUTPUTS, remember, without_fixes
from dependency_graph import SOURCE_SUFFIXES, biome_children
from forge import is_ci_env
from gate_config import Gate, GateConfig, Group, Report, nonproduction_source
from generated_marks import generated_sources
from project_files import keeping, stop_keeping
from project_setup import package_script_arguments as test_arguments
from python_setup import (
    leave_out_children,
    pytest_options,
    require_import_contract,
    validate_pyrefly,
)
from tool_setup import gate_scanner, lost_scanner_note, managed_command, provision_tools
from untrusted_input import (
    next_route_types,
    project_command,
    reject_jsdoc_casts,
    typescript_projects,
    validate_typescript,
)

if TYPE_CHECKING:
    from argparse import Namespace

ROOT = Path(__file__).resolve().parents[1]
FAILED_GATES: list[str] = []
CONFIGURED: list[Group] = []
CHANGED_DART: dict[str, list[str]] = {}
RECORDING = threading.Event()
TEST_REPORTS = {"python-tests", "lcov-tests", "dart-tests", "xcode-tests"}
SUITE_FILTERS = {
    "python": "--lf --last-failed --deselect --stepwise --sw --ignore --ignore-glob",
    "javascript": "--test-only --test-name-pattern --test-skip-pattern --testNamePattern "
    "--testPathPattern --testPathPatterns --testPathIgnorePatterns --grep --fgrep "
    "--changed --onlyChanged --findRelatedTests --related --onlyFailures "
    "--shard --project --selectProjects",
    "dart": "--name --plain-name --tags --exclude-tags --total-shards --shard-index",
    "deno": "--filter --ignore --changed --related --shard --retry "
    "--permit-no-files --no-check --no-lock --no-config --no-run --fail-fast "
    "-c --config --lock --lock-write --import-map --doc-only",
}


def validate_typing(
    directory: Path,
    language: str | None,
    sources: list[str] | tuple[str, ...] = (),
    children: frozenset[str] = frozenset(),
    copies: frozenset[str] = frozenset(),
) -> None:
    if language == "python":
        validate_pyrefly(directory, ROOT)
    elif language == "dart":
        validate_dart_typing(directory, sources, None, children, copies)
    elif language == "deno":
        from deno_setup import validate_deno_config

        validate_deno_config(directory, ROOT, children)


def reject_test_filters(
    command: list[str], directory: Path, language: str | None
) -> None:
    if language == "swift":
        return swift_setup.reject_test_filters(command)
    arguments = test_arguments(command, directory)
    short_flags: tuple[str, ...] = ("-n", "-N", "-t", "-x")
    if language == "python":
        short_flags = ()
        for index, argument in enumerate(arguments):
            if Path(argument).name in {"pytest", "py.test"}:
                arguments = arguments[index + 1 :]
                arguments += shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
                arguments += pytest_options(directory)
                short_flags = ("-k", "-m")
                break
    elif language == "javascript":
        short_flags = ("-t", "-g", "-f")
    elif language == "deno":
        short_flags = ()
    long_flags = SUITE_FILTERS.get(language or "", SUITE_FILTERS["dart"]).split()
    for argument in arguments:
        if (
            argument.split("=", 1)[0] in long_flags
            or argument.startswith(short_flags)
            or (language == "python" and "::" in argument)
        ):
            raise ValueError(
                f"Focused test selection is not allowed in the full-suite gate: {argument}"
            )
    if language == "deno":
        from deno_setup import reject_deno_test_targets

        reject_deno_test_targets(command, arguments)


def production_files(
    directory: Path,
    group: Group,
    *,
    include_tests: bool = False,
    groups: list[Group] | None = None,
) -> set[Path]:
    language, sources = group.get("language"), group.get("sources")
    if language not in SOURCE_SUFFIXES or not isinstance(sources, list) or not sources:
        raise ValueError(
            "Test packages must declare their language and production sources"
        )
    files = set()
    for source in sources:
        if not isinstance(source, str) or not source:
            raise ValueError("Production sources must be nonempty paths")
        root = (directory / source).resolve()
        if not root.is_relative_to(directory) or not root.exists():
            raise ValueError(
                f"Production source must exist inside its package: {source}"
            )
        for file in [root] if root.is_file() else root.rglob("*"):
            if file.is_file() and file.suffix in SOURCE_SUFFIXES[language]:
                if file.name.endswith((".d.ts", ".d.mts", ".d.cts")) or (
                    not include_tests
                    and nonproduction_source(file.relative_to(directory))
                ):
                    continue
                resolved = file.resolve()
                if not resolved.is_relative_to(directory):
                    raise ValueError(
                        f"Production source points outside its package: {file}"
                    )
                files.add(resolved)
    from deno_setup import without_child_packages

    files = without_child_packages(
        ROOT, directory, group, every_group(groups), files, include_tests=include_tests
    )
    excluded = generated_sources(
        directory,
        [] if include_tests else [str(file.relative_to(directory)) for file in files],
    )
    files -= {directory / name for name in excluded} | swift_setup.unchanged_starters(
        files
    )
    if not files:
        raise ValueError("Production sources contain no supported source files")
    return files


def every_group(groups: list[Group] | None) -> list[Group]:
    """A run with a base holds only the changed groups, yet a parent needs its child groups to know what they cover."""
    return CONFIGURED or groups or []


def prepare_command(
    group: Group, gate: Gate, timeout: float, groups: list[Group] | None = None
) -> list[str]:
    from deno_setup import prepare_deno_command
    from hot_paths import semgrep_options
    from reports import osv_lockfiles
    from shellcheck_rc import ignoring_settings

    directory = ROOT / group["path"]
    command = osv_lockfiles(managed_command(gate["command"], directory), directory)
    if not command:
        return []
    command = prepare_deno_command(
        directory, command, gate.get("role"), group, every_group(groups)
    )
    command = semgrep_options(ROOT, group, gate, command, every_group(groups), groups)
    if not command:
        return []
    command = ignoring_settings(without_fixes(command))
    if command[0] == "biome" and "." in command:
        from project_setup import javascript_files

        files = javascript_files(
            ROOT / group["path"],
            biome_children(ROOT, group, gate, groups or [], every_group(groups)),
        )
        if not files:
            return []
        if gate.get("role") == "typing-style":
            reject_jsdoc_casts(ROOT / group["path"], files)
        command = [
            value
            for argument in command
            for value in (files if argument == "." else [argument])
        ]
    if gate.get("role") == "types":
        directory = ROOT / group["path"]
        language = group.get("language")
        from dart_boundaries import typing_scope

        children, copies = typing_scope(ROOT, group, every_group(groups), timeout)
        validate_typing(directory, language, group.get("sources", []), children, copies)
        if language == "python":
            from project_setup import python_interpreter

            native = (
                "pyrefly.toml"
                if (directory / "pyrefly.toml").exists()
                else "pyproject.toml"
            )
            scope: Group = {
                **group,
                "sources": [
                    *group.get("sources", []),
                    *(
                        name
                        for name in ("test", "tests")
                        if (directory / name).is_dir()
                    ),
                ],
            }
            command = [
                *command,
                "--config",
                native,
                "--python-interpreter-path",
                python_interpreter(directory, timeout),
                *map(
                    str, sorted(production_files(directory, scope, include_tests=True))
                ),
            ]
        elif language == "javascript":
            next_route_types(directory, timeout)
            expected = production_files(directory, group, groups=groups)
            validate_typescript(ROOT, command, directory, expected, timeout)
    validate_dart_boundaries(command, ROOT / group["path"], timeout)
    require_import_contract(ROOT / group["path"], group, gate)
    return command


def prepare_reports(
    group: Group,
    report: Report,
    kind: str | None,
    tests: bool,
    scanner: str | None,
    command: list[str],
    groups: list[Group] | None = None,
) -> tuple[Path, Path | None, Path, set[Path], list[str]]:
    coverage_path = None
    expected_sources = set()
    supported = TEST_REPORTS if tests else {scanner}
    names = ("tests", "coverage") if tests else ("path",)
    if kind not in supported or any(
        not isinstance(report.get(name), str) or not report[name] for name in names
    ):
        raise ValueError("Check must declare complete supported reports")
    directory = (ROOT / group["path"]).resolve()
    paths = [(directory / report[name]).resolve() for name in names]
    if len(set(paths)) != len(paths) or any(
        not path.is_relative_to(directory) or path == directory for path in paths
    ):
        raise ValueError("Reports must be separate package files")
    report_path = paths[0]
    if tests:
        coverage_path = paths[1]
        expected_sources = production_files(directory, group, groups=groups)
        reject_test_filters(command, directory, group["language"])
    elif scanner == "import-linter" and any(
        argument.split("=", 1)[0] == "--contract" for argument in command
    ):
        raise ValueError("Import Linter must run all configured contracts")
    if scanner in {"performance-junit", "performance-dart", "performance-xcode"}:
        from performance_reports import prepare_performance_gate

        command = prepare_performance_gate(
            scanner, command, directory, group.get("language"), reject_test_filters
        )
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
    return report_path, coverage_path, directory, expected_sources, command


def run_gate(
    group: Group,
    gate: Gate,
    timeout: float,
    output_lock: AbstractContextManager[object],
    groups: list[Group] | None = None,
    related_base: str | None = None,
) -> bool:
    """Run a gate under its own limit and record how long a pass took."""
    from process_group import install_key, note_install

    key = gate_times.gate_key(group, gate, related_base)
    limit = gate_times.gate_limit(ROOT, key, timeout)
    name = f"{group['path']}/{gate['name']}"
    OUTPUTS.pop(name, None)
    gate_times.STOPPED_AT_LIMIT.discard(key)
    files = CHANGED_DART.get(name)
    if files is not None and changed_dart_pass(group, gate, files, limit, groups):
        return False
    started = time.monotonic()
    failed = run_limited_gate(group, gate, limit, output_lock, groups, related_base)
    if not RECORDING.is_set():
        from debt import judge

        failed = judge(ROOT, group, gate, failed, OUTPUTS.get(name, ""))
    failed = gate_times.settle_gate_time(ROOT, key, failed, time.monotonic() - started)
    note_install(install_key(group), gate.get("role"), failed)
    if failed:
        FAILED_GATES.append(key)
        if note := lost_scanner_note(OUTPUTS.get(name, "")):
            with output_lock:
                print(note, flush=True)
    return failed


def changed_dart_pass(
    group: Group,
    gate: Gate,
    files: list[str],
    timeout: float,
    groups: list[Group] | None,
) -> bool:
    """A quick check passes the Dart analysis on its changed files alone; a finding there leaves the verdict, and each record, to the package run."""
    from gate_schedule import DART_ANALYSIS

    if gate["command"] not in DART_ANALYSIS:
        return False
    started = time.monotonic()
    first: Gate = {**gate, "command": [*DART_ANALYSIS[0], *files]}
    try:
        command = prepare_command(group, first, timeout, groups)
        with tempfile.TemporaryFile(mode="w+") as log:
            passed = (
                not files
                or not run_projects(
                    group, first, command, ROOT / group["path"], timeout, log, log
                ).returncode
            )
    except (ImportError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        passed = False
    if not passed:
        print(
            f"Dart analysis of the changed files @ {group['path']} did not pass; "
            "the package analysis decides.",
            flush=True,
        )
        return False
    print(
        f"PASS {gate['name']} (changed Dart files only: {len(files)}; elapsed "
        f"{time.monotonic() - started:.3f}s) @ {group['path']}; "
        "the full check analyses the package.",
        flush=True,
    )
    return True


def run_projects(
    group: Group,
    gate: Gate,
    command: list[str],
    directory: Path,
    timeout: float,
    stdout: IO[str] | None,
    stderr: IO[str],
) -> subprocess.CompletedProcess[bytes]:
    """Run the gate once, or a TypeScript types gate once per referenced config."""
    if not command:
        return subprocess.CompletedProcess(command, 0)
    from gitleaks_scan import run_gate_command

    projects: list[list[str]] = [[]]
    if gate.get("role") == "types" and group.get("language") == "javascript":
        projects = typescript_projects(ROOT, command, directory)
    results = [
        run_gate_command(
            gate.get("role"),
            project_command(command, project),
            directory,
            timeout,
            stdout,
            stderr,
        )
        for project in projects
    ]
    return next((result for result in results if result.returncode), results[-1])


def shard_command(
    group: Group,
    gate: Gate,
    command: list[str],
    coverage: Path | None,
    timeout: float,
) -> tuple[list[str], Path | None]:
    """A shard gate runs its own files and skips the coverage minimum; others pass through."""
    if not gate.get("part"):
        if gate.get("shards"):
            from shards import require_default_settings, require_no_path

            require_default_settings(ROOT, group, gate, command, variables=False)
            require_no_path(ROOT, group, gate, command)
        return command, coverage
    from shards import part_command

    return part_command(ROOT, group, gate, command, coverage, timeout)


def shard_reports(group: Group, gate: Gate) -> None:
    if gate.get("part"):
        from shards import keep_reports

        keep_reports(ROOT, group, gate)


def remembered_output(
    group: Group,
    gate: Gate,
    command: list[str],
    result: subprocess.CompletedProcess[bytes] | None,
    log: IO[str],
) -> str:
    """The text of a gate log, with the step to take first when a Dart analysis lacks generated files."""
    from process_group import generated_files_note

    log.seek(0)
    text = log.read()
    note = generated_files_note(command, result.returncode, text) if result else ""
    return note + remember(group, gate, text)


def prepared_command(
    group: Group, gate: Gate, timeout: float, groups: list[Group] | None
) -> list[str]:
    """The command to run, after the settings its tool will read are judged."""
    command = prepare_command(group, gate, timeout, groups)
    if command:
        from resolved_settings import judge_before_run

        judge_before_run(ROOT, group, gate, every_group(groups), timeout)
    return command


def judge_scanner_log(scanner: str | None, log: TextIO, code: int) -> None:
    """A gate that the stop killed left no complete log to judge."""
    from process_group import stopped_note
    from reports import validate_scanner_log

    if not stopped_note(code):
        validate_scanner_log(scanner, log)


def complete_log(log: TextIO) -> bool:
    try:
        judge_scanner_log("semgrep", log, 0)
    except ValueError:
        return False
    return True


def run_settled(
    owner: tuple[Group, Gate],
    command: list[str],
    directory: Path,
    timeout: float,
    streams: tuple[IO[str] | None, TextIO],
    report_path: Path | None,
) -> subprocess.CompletedProcess[bytes]:
    """Run the gate. A Semgrep scan that is complete but for named files that it ran out of time on runs again, unchanged, up to three scans; a file fails only when no scan analysed it in full."""
    from semgrep_report import SCANS, settle, timed_out

    result = run_projects(*owner, command, directory, timeout, *streams)
    analysed: set[str] = set()
    scan = 1
    while (
        report_path is not None
        and not result.returncode
        and (state := timed_out(report_path, directory))
        and complete_log(streams[1])
    ):
        left = state[0] - analysed
        analysed |= state[1]
        if not left or scan == SCANS:
            settle(report_path, left)
            if left:
                print(
                    f"Semgrep ran out of time on {', '.join(sorted(left))} in all {SCANS} scans",
                    flush=True,
                )
            break
        scan += 1
        print(
            f"Semgrep ran out of time on {', '.join(sorted(left))}; "
            f"scan {scan} of {SCANS} with the same command",
            flush=True,
        )
        streams[1].seek(0)
        streams[1].truncate()
        report_path.unlink()
        result = run_projects(*owner, command, directory, timeout, *streams)
    return result


def run_limited_gate(
    group: Group,
    gate: Gate,
    timeout: float,
    output_lock: AbstractContextManager[object],
    groups: list[Group] | None = None,
    related_base: str | None = None,
) -> bool:
    started = time.monotonic()
    print(f"CHECK {group['path']}/{gate['name']}", flush=True)
    try:
        report_path = coverage_path = None
        directory = ROOT / group["path"]
        expected_sources: set[Path] = set()
        command = prepared_command(group, gate, timeout, groups)
        if not command:
            reason = (
                ": uv.lock locks no third-party package to scan"
                if gate.get("role") == "vulnerabilities"
                else " by selected child checks"
            )
            print(
                f"COVERED {gate['name']}{reason}; elapsed {time.monotonic() - started:.3f}s"
            )
            return False
        from reports import (
            SCANNERS,
            emit_dart_test_failure,
            related_command,
            scanner_result,
        )

        report = gate.get("report", {})
        kind = report.get("type", "")
        tests = gate.get("role") == "tests"
        scanner = gate_scanner(group, gate, kind if kind in SCANNERS else None)
        if tests or scanner:
            report_path, coverage_path, directory, expected_sources, command = (
                prepare_reports(group, report, kind, tests, scanner, command, groups)
            )
        command = leave_out_copies(
            ROOT,
            leave_out_children(ROOT, command, group, gate),
            group,
            every_group(groups),
            timeout,
        )
        command, coverage_path = related_command(
            command, coverage_path, gate, groups or [group], directory, related_base
        )
        command, coverage_path = shard_command(
            group, gate, command, coverage_path, timeout
        )
        capture = (tests and kind == "dart-tests" and report.get("stdout", True)) or (
            scanner and report.get("stdout") is True
        )
        result = None
        with tempfile.TemporaryFile(
            mode="w+", encoding="utf-8", errors="replace"
        ) as log:
            try:
                with (
                    report_path.open("w")
                    if capture and report_path is not None
                    else nullcontext()
                ) as output:
                    result = run_settled(
                        (group, gate),
                        command,
                        directory,
                        timeout,
                        (output if capture else log, log),
                        report_path if scanner == "semgrep" and not capture else None,
                    )
            finally:
                with output_lock:
                    print(f"OUTPUT {group['path']}/{gate['name']}", flush=True)
                    sys.stdout.write(
                        remembered_output(group, gate, command, result, log)
                    )
                    emit_dart_test_failure(result, tests, kind, report_path)
            judge_scanner_log(scanner, log, result.returncode)
        shard_reports(group, gate)
        unfixed = False
        if scanner and report_path is not None:
            report_args = (gate, report_path, command, directory, timeout)
            unfixed = scanner_result(result.returncode, scanner, *report_args)
        from process_group import parallel_hint, stopped_note
        from reports import check_coverage, completed_tests

        if (
            result.returncode == 0
            and tests
            and coverage_path is not None
            and report_path is not None
            and not completed_tests(report_path, kind)
        ):
            raise ValueError("No tests actually ran (empty or entirely skipped report)")
        if result.returncode == 0 and coverage_path is not None:
            check_coverage(coverage_path, kind, directory, expected_sources)
        stop = stopped_note(result.returncode)
        print(
            f"{'PASS' if result.returncode == 0 or unfixed else 'FAIL'} {gate['name']} "
            f"(exit {result.returncode}; elapsed {time.monotonic() - started:.3f}s)"
            f" @ {group['path']}"
            + (stop or parallel_hint(result.returncode, tests, command, report_path)),
            flush=True,
        )
        return result.returncode != 0 and not unfixed
    except (
        ImportError,
        OSError,
        TypeError,
        ValueError,
        ET.ParseError,
        subprocess.TimeoutExpired,
        subprocess.CalledProcessError,
    ) as error:
        unrun = gate_times.run_not_finished(error, group, gate, related_base)
        text = str(error) if unrun else remember(group, gate, str(error))
        print(
            f"FAIL {gate['name']}: {text}; "
            f"elapsed {time.monotonic() - started:.3f}s @ {group['path']}"
        )
        return True


@contextmanager
def check_lock(root: Path) -> Generator[IO[str]]:
    """Gates write fixed report paths, so one check runs per checkout at a time."""
    from process_group import check_lock_file

    with check_lock_file(root) as (lock, held):
        if held:
            print("Waiting for another Hard Eng check in this checkout", flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def proven_elsewhere(base: str | None, quick: bool = False) -> bool:
    """A merged PR or verified upstream release already proved this change."""
    from update import check_scaffold_update

    if base is None:
        return False
    if is_ci_env():
        from ci_usage import reused_pull_request

        if head := reused_pull_request(ROOT, base):
            print(
                f"Commit {head} passed the required checks on this exact tree; "
                "not repeating them.",
                flush=True,
            )
            return True
    return check_scaffold_update(ROOT, base, sources=not quick, rules_proven=False)


@keeping("freshness")
def run_gates(groups: list[Group], timeout: float, related: str | None) -> bool | None:
    """Gate chains of separate packages overlap; None when dependency setup failed."""
    from gate_config import parse_config
    from gate_schedule import run_checks

    output_lock = threading.Lock()
    FAILED_GATES.clear()
    config = parse_config((ROOT / "hard-eng.gates.json").read_text())
    CONFIGURED[:] = config["packages"]
    return run_checks(
        [(group, gate) for group in groups for gate in group["checks"]],
        lambda group, gate: run_gate(
            group, gate, timeout, output_lock, groups, related
        ),
        config["packages"],
    )


def merging_in_workflow(shard: str | None) -> bool:
    return shard == "merge" and is_ci_env()


@keeping("references", "listings")
def check(
    timeout: float | None = None,
    base: str | None = None,
    plan_stage: str | None = None,
    *,
    verify_plan: bool = True,
    dependents: bool = True,
    related_tests: bool = False,
    quick: bool = False,
    languages: LanguageFilter = NO_LANGUAGES,
    shard: str | None = None,
    static: bool = False,
) -> int:
    import plans
    from ci_setup import push_base, require_ci_base
    from gate_config import load_groups, parse_config
    from gate_times import gate_budget
    from process_group import (
        ci_edits,
        clean_start,
        read_installed,
        record_pass,
        save_installed,
    )
    from reports import quick_groups

    require_ci_base(base, ROOT)
    base = push_base(ROOT, base)
    config = parse_config((ROOT / "hard-eng.gates.json").read_text())
    if shard == "merge":
        from shards import proven_shard

        if proven_shard(ROOT):
            return 0
    elif proven_elsewhere(base, quick):
        if shard:
            from shards import mark_shard

            mark_shard(ROOT, shard, True)
        return 0

    with check_lock(ROOT) as lock:
        installed = read_installed(lock, ROOT)
        partial = (
            quick
            or languages != NO_LANGUAGES
            or not dependents
            or related_tests
            or shard is not None
        )
        start = clean_start(lock, ROOT, base, plan_stage, partial)
        every = load_groups(
            ROOT,
            plans.plan_base(ROOT, base, plan_stage),
            dependents=dependents,
            workflow_checked=merging_in_workflow(shard),
        )
        groups = quick_groups(
            language_groups(every, languages), quick, installed, static
        )
        if shard:
            from shards import shard_groups

            groups = shard_groups(groups, shard)
        from debt import require_shrink

        require_shrink(ROOT, base)
        timeout = timeout or gate_budget(ROOT)
        import change_size
        from comments import validate_rules

        if verify_plan:
            plan_stage = change_size.judged_stage(ROOT, base, plan_stage)
        validate_rules(ROOT, base, shard != "merge", full=not quick, stage=plan_stage)
        plans.validate_records(ROOT, base)
        before_gates(groups, quick, base)
        stop_keeping("listings")
        if shard != "merge":
            provision_tools(ROOT, groups, timeout)
            if not quick:
                judge_settings(groups, timeout, config)
        related = base if related_tests else None
        started, failed = time.time(), run_gates(groups, timeout, related) is not False
        save_installed(lock, installed, ROOT)
        failed |= verify_plan and change_size.plan_skips(
            ROOT, base, groups, int(started)
        )
        failed |= not quick and ci_edits(ROOT, base)
        plans.report_stage(failed, plan_stage, FAILED_GATES, quick)
        record_pass(lock, ROOT, start, failed, groups)
        if shard:
            from shards import mark_shard

            mark_shard(ROOT, shard, False)
        return int(failed)


def judge_settings(groups: list[Group], timeout: float, config: GateConfig) -> None:
    """The full check judges what the tools print and what the ignore file hides, once they are installed; each group is judged against every group of the project, not only the changed ones."""
    from gitleaks_entries import validate_entries
    from resolved_settings import validate_resolved

    all_groups: list[Group] = [
        *config["packages"],
        {"path": ".", "checks": config["shared"]},
    ]
    validate_entries(ROOT, timeout)
    validate_resolved(ROOT, groups, timeout, all_groups, defer_gate_judges=True)


def before_gates(groups: list[Group], quick: bool, base: str | None) -> None:
    """A full check prints the commit note; a quick check with a base names the changed Dart files of its first runs."""
    CHANGED_DART.clear()
    if not quick:
        import change_size

        if note := change_size.commit_note(ROOT):
            print(note)
    elif base:
        from gate_config import changed_files
        from gate_schedule import changed_dart

        CHANGED_DART.update(changed_dart(ROOT, groups, changed_files(ROOT, base)))


def impact(
    base: str, languages: LanguageFilter = NO_LANGUAGES, shard: str | None = None
) -> int:
    """Tell CI the runner, the tools and whether Swift is affected, before tools."""
    from ci_jobs import impact_outputs

    return impact_outputs(ROOT, base, proven_elsewhere, languages, shard)


def pre_push() -> int:
    from ship_actions import pre_push as verify_push

    return verify_push(ROOT)


def deliver(args: "Namespace") -> int:
    from deliver import deliver as run_command

    return run_command(ROOT, args, adopt)


def adopt() -> int:
    """Record the findings the existing code fails with as shrink-only debt."""
    from debt import record, settled_run
    from gate_config import load_groups
    from gate_times import gate_budget
    from tool_setup import ensure_python_runtime

    ensure_python_runtime()
    with check_lock(ROOT):
        groups = load_groups(ROOT)
        timeout = gate_budget(ROOT)
        provision_tools(ROOT, groups, timeout)
        RECORDING.set()
        try:
            settled_run(ROOT, lambda: run_gates(groups, timeout, None))
        finally:
            RECORDING.clear()
        return record(ROOT, groups, set(FAILED_GATES), OUTPUTS)


def check_command(args: "Namespace") -> int:
    from process_group import exit_when_stopped
    from tool_setup import ensure_python_runtime

    if not merging_in_workflow(args.shard):
        ensure_python_runtime()
    exit_when_stopped()
    if args.commit_secrets:
        from push_text import commit_secrets_check

        return commit_secrets_check(ROOT, args.base)
    return check(
        base=args.base,
        plan_stage=args.plan_stage,
        dependents=not args.without_dependents,
        related_tests=args.related_tests,
        quick=args.quick or args.static,
        languages=language_filter(args),
        shard=args.shard,
        static=args.static,
    )


def main() -> int:
    import argparse

    if "pre-push" in (Path(sys.argv[0]).name, *sys.argv[1:2]) and not {
        "-h",
        "--help",
    } & set(sys.argv[1:]):
        return pre_push()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(apply=False, merge=True)
    commands = parser.add_subparsers(dest="command", required=True)
    checks = add_shard_option(
        add_language_filters(
            commands.add_parser("check", help="Run applicable native checks")
        )
    )
    checks.add_argument("--base", help="Git base; unknown impact runs all checks")
    checks.add_argument("--plan-stage", choices=("Draft", "Ready", "Complete"))
    add_scope_options(checks)
    impacts = add_shard_option(
        add_language_filters(
            commands.add_parser(
                "impact",
                help="Print docs_only, tools, runner and apple for the change, for CI jobs",
            )
        )
    )
    impacts.add_argument("--base", required=True)
    from deliver import add_deliver_commands

    add_deliver_commands(commands.add_parser)
    add_text_commands(commands.add_parser)
    add_browser_command(commands.add_parser)
    for event in ("session", "stop"):
        hook = commands.add_parser(event, help=f"Handle a native {event} hook")
        hook.add_argument("agent", choices=("claude", "codex", "agy"))
    args = parser.parse_args()
    if args.command == "check":
        return check_command(args)
    if args.command == "impact":
        return impact(args.base, language_filter(args), args.shard)
    if args.command == "mutation":
        from ship_actions import mutate

        return mutate(ROOT, args.base, args.seconds, args.in_place, production_files)
    if args.command in {"update", "update-pr"}:
        from update_runner import update_main

        return update_main(ROOT, args.command == "update-pr", args.apply, args.merge)
    if args.command in DELIVER_COMMANDS:
        return deliver(args)
    from agent_hooks import handle_event

    return handle_event(ROOT, args.command, args.agent)


DELIVER_COMMANDS = frozenset(
    {
        "adopt",
        "bloat-audit",
        "bug-audit",
        "challenge",
        "env-config",
        "ship",
        "gap-issue",
        "ci-usage",
        "hot-paths",
        "pr-text",
        "text-walls",
        "ui-library",
    }
)


def run() -> None:
    """Run the command line; print one `Hard Eng:` line and exit 1 on an error."""
    try:
        # ssh under `git push` shares this pipe and leaves it non-blocking.
        for stream in (sys.stdout, sys.stderr):
            os.set_blocking(stream.fileno(), True)
        raise SystemExit(main())
    except (
        ImportError,
        OSError,
        TypeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        print(f"Hard Eng: {error}", file=sys.stderr)
        raise SystemExit(1) from error
