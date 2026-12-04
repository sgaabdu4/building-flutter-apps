"""Guard the mutations following verified PR delivery."""

import os
import plistlib
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext, suppress
from functools import partial
from pathlib import Path, PurePosixPath
from xml.parsers.expat import ExpatError

from challenge import known, shipping_note
from gate_config import Group
from merge_landing import (
    SENT,
    authorize_merge,
    merge_gitlab,
    prove_merged,
    request,
    send_merge,
    stage_proof,
)
from process_group import (
    STOP_SIGNAL,
    exit_when_stopped,
    policy_at,
    report_gate_edits,
)
from push_text import (
    PUSH_REF,
    PUSH_TARGET,
    enforce_push_challenge,
    package_in_submodule,
    push_check,
    runner_text,
    spared,
    warn_push_budget,
)
from ship_record import forget_ship, record_ship
from shipping import (
    FETCH_TIMEOUT,
    Shipment,
    ShippingError,
    ShippingPolicy,
    _pr_url,
    _pull,
    gh,
    git,
    load_policy,
    pushed_policy,
    reading_newer_policy_keys,
    verify,
)
from submodules import update_submodules
from tool_setup import DART_CACHE, TOOL_OWNER
from update import require_current

OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
GITHUB_SSH_PREFIX = re.compile(r"(?:ssh://)?git@github\.com[:/]")

DERIVED_DATA = Path.home() / "Library/Developer/Xcode/DerivedData"


def remote_base(root: Path, branch: str | None) -> str | None:
    """The remote base revision, or None when the remote has no branches yet."""
    push_url = git(root, "remote", "get-url", "--push", "origin").strip()
    reference = f"refs/heads/{branch}" if branch else "HEAD"
    same_remote = bool(branch) and (
        git(root, "remote", "get-url", "origin").strip() == push_url
    )
    advertised = (
        git(root, "ls-remote", "--heads", "origin", reference).split()
        if same_remote
        else []
    )
    if not advertised:
        if not git(root, "ls-remote", "--heads", push_url).strip():
            return None
        if same_remote:
            raise ShippingError(f"git query failed: {reference} not found")
        advertised = git(root, "ls-remote", "--exit-code", "origin", reference).split()
    if (
        len(advertised) != 2
        or advertised[1] != reference
        or OBJECT_ID.fullmatch(advertised[0]) is None
    ):
        raise ValueError("Cannot resolve the current remote base")
    revision = advertised[0]
    if not known(root, revision):
        git(
            root,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "origin",
            revision,
            timeout=FETCH_TIMEOUT,
        )
    return revision


def _cached_remote_base(
    root: Path, branch: str, cache: dict[str, str | None] | None
) -> str | None:
    if cache is None:
        return remote_base(root, branch)
    if branch not in cache:
        cache[branch] = remote_base(root, branch)
    return cache[branch]


def stop_number(code: int) -> int | None:
    """The signal that ended a check, from its exit code or its wait status."""
    return next(
        (
            int(number)
            for number in (signal.SIGTERM, signal.SIGHUP)
            if code in {128 + number, -number}
        ),
        None,
    )


STOP_MARK = "the pre-push check was stopped by"


def stopped_line(number: int) -> str:
    return (
        f"Hard Eng: {STOP_MARK} {signal.Signals(number).name} "
        "before it finished. The stop is not a fault in the project, and neither is "
        "a gate that the stop ended. Fix any other failure printed above, then run "
        "the push again."
    )


def run_hard_eng(
    checkout: Path, arguments: list[str], environment: dict[str, str]
) -> int:
    """Run the snapshot's command in its own group so an interrupt stops every child first."""
    command = subprocess.Popen(
        [sys.executable, str(checkout / ".hooks/hard-eng.py"), *arguments],
        cwd=checkout,
        env=environment,
        start_new_session=True,
    )
    try:
        return command.wait()
    finally:
        if command.poll() is None:
            os.killpg(command.pid, signal.SIGTERM)
            with suppress(subprocess.TimeoutExpired):
                command.wait(timeout=10)
            with suppress(ProcessLookupError):
                os.killpg(command.pid, signal.SIGKILL)
            command.wait()


def snapshot_environment(root: Path) -> dict[str, str]:
    environment = os.environ.copy()
    kept = {"GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"}
    for name in git(root, "rev-parse", "--local-env-vars").splitlines():
        if name not in kept:
            environment.pop(name, None)
    return environment


LOCAL_FILES = {".claude/settings.local.json", "CLAUDE.local.md"}


def local_files(root: Path) -> Iterator[tuple[str, bool]]:
    """Ignored paths of the main checkout that a new worktree gets: (name, copied)."""
    ignored = git(
        root,
        "ls-files",
        "-z",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
    )
    hooks = Path(
        git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks").strip()
    )
    for name in filter(None, ignored.split("\0")):
        source = root / name
        if name in LOCAL_FILES or (
            (Path(name).name.startswith(".env") or name.endswith(".dart"))
            and source.is_file()
        ):
            yield name, False
        elif source.resolve() == hooks.resolve():
            # Git ignores files inside a linked folder, not the link; Husky's folder holds only shims.
            yield name, True


DIRECTIVE = re.compile(r"^[ \t]*(?:import|export|part)\s+([^;]*);", re.MULTILINE)
QUOTED = re.compile(r"""['"]([^'"]+)['"]""")
PACKAGE_NAME = re.compile(r"""^name:\s*["']?([^\s"']+)""", re.MULTILINE)


type LocalizationOutput = tuple[PurePosixPath | None, str] | None


def written_by_generator(
    checkout: Path, name: str, mains: dict[Path, LocalizationOutput]
) -> bool:
    """A file that a tool of the project writes again; a link would let that tool write into the main checkout. `mains` holds each package's main gen-l10n file, read once."""
    path = PurePosixPath(name)
    if path.name.count(".") > 1:
        return True
    for folder in path.parents:
        package = checkout / folder
        if (package / "l10n.yaml").is_file():
            if package not in mains:
                mains[package] = main_localization_file(package)
            main = mains[package]
            if main is None:
                return False
            output, file = main
            relative = path.relative_to(folder)
            stem, _, extension = file.partition(".")
            # gen-l10n writes `<stem>_<language>.<extension>` only for each bare language code.
            return output in (None, relative.parent) and (
                relative.name == file
                or re.fullmatch(
                    rf"{re.escape(stem)}_[a-z]{{2,3}}\.{re.escape(extension)}",
                    relative.name,
                )
                is not None
            )
    return False


def main_localization_file(package: Path) -> LocalizationOutput:
    """The output folder and main file of gen-l10n; a python3 without PyYAML cannot read l10n.yaml, so the default name stands in any folder (None)."""
    from dart_boundaries import localization_file, localization_main

    try:
        main = localization_main(package)
    except ImportError:
        default = localization_file({})
        return None if default is None else (None, default.name)
    return None if main is None else (main.parent, main.name)


def dart_target(uri: str, folder: str, package: tuple[str, str] | None) -> str | None:
    """The project path that a Dart import names, or None for a library of another package."""
    if uri.startswith("package:"):
        name, _, rest = uri.removeprefix("package:").partition("/")
        if package is None or name != package[1]:
            return None
        return posixpath.normpath(posixpath.join(package[0], "lib", rest))
    if ":" in uri:
        return None
    return posixpath.normpath(posixpath.join(folder, uri))


def imported_files(checkout: Path, candidates: set[str]) -> set[str]:
    """The candidates that a Dart file of this commit imports, exports or takes as a part by path."""
    packages: dict[str, tuple[str, str] | None] = {}

    def package_of(folder: str) -> tuple[str, str] | None:
        if folder not in packages:
            pubspec = checkout / folder / "pubspec.yaml"
            match = (
                PACKAGE_NAME.search(pubspec.read_text()) if pubspec.is_file() else None
            )
            if match:
                packages[folder] = (folder, match.group(1))
            else:
                packages[folder] = (
                    None
                    if folder == "."
                    else package_of(posixpath.dirname(folder) or ".")
                )
        return packages[folder]

    found: set[str] = set()
    for name in filter(
        None, git(checkout, "ls-files", "-z", "--", "*.dart").split("\0")
    ):
        text = (checkout / name).read_text(errors="replace")
        folder = posixpath.dirname(name) or "."
        for directive in DIRECTIVE.findall(text):
            for uri in QUOTED.findall(directive):
                target = dart_target(uri, folder, package_of(folder))
                if target in candidates:
                    found.add(target)
    return found


def link_local_files(root: Path, checkout: Path) -> None:
    """Builds read ignored local .env* files and ignored Dart files that tracked code imports; link them and local settings without reading them."""
    wanted = list(local_files(root))
    dart = {
        name
        for name, _ in wanted
        if name.endswith(".dart") and not Path(name).name.startswith(".env")
    }
    mains: dict[Path, LocalizationOutput] = {}
    missing = {
        name
        for name in dart
        if not (checkout / name).exists()
        and not (checkout / name).is_symlink()
        and not written_by_generator(checkout, name, mains)
    }
    imported = imported_files(checkout, missing) if missing else set()
    for name, copied in wanted:
        if name in dart and name not in imported:
            continue
        source = root / name
        target = checkout / name
        if name in dart:
            target.parent.mkdir(parents=True, exist_ok=True)
        if not target.parent.is_dir() or target.exists() or target.is_symlink():
            continue
        if copied:
            shutil.copytree(source, target, symlinks=True)
        else:
            target.symlink_to(source)


COMPILED_HOOKS = "!! .hooks/__pycache__/"
PROOF_FOLDER = "!! .hard-eng/"


def placed_by_hard_eng(root: Path, checkout: Path) -> set[str]:
    """Status lines for what link_local_files put in this worktree."""
    return {
        f"!! {name}"
        for name, copied in local_files(root)
        if copied or (checkout / name).resolve() == (root / name).resolve()
    }


def changed_copies(root: Path, checkout: Path, folder: str) -> list[str]:
    """Paths in a copied folder that the main checkout does not hold with the same content."""
    changed = []
    for path in sorted((checkout / folder).rglob("*")):
        name = path.relative_to(checkout)
        source = root / name
        if path.is_symlink() or source.is_symlink():
            same = (
                path.is_symlink()
                and source.is_symlink()
                and path.readlink() == source.readlink()
            )
        else:
            same = path.is_dir() or (
                source.is_file() and path.read_bytes() == source.read_bytes()
            )
        if not same:
            changed.append(str(name))
    return changed


def prepare_checkout(root: Path, checkout: Path, environment: dict[str, str]) -> None:
    link_local_files(root, checkout)
    update_submodules(checkout, root, environment)


def post_checkout(checkout: Path) -> int:
    """A new linked worktree gets the main checkout's local files, hooks and submodules."""
    environment = snapshot_environment(checkout)
    os.environ.clear()
    os.environ.update(environment)
    main = worktrees(checkout)[0]
    if "bare" not in main and Path(main["worktree"]).resolve() != checkout.resolve():
        prepare_checkout(Path(main["worktree"]), checkout, environment)
    return 0


@contextmanager
def snapshot(
    root: Path,
    revision: str,
    environment: dict[str, str],
    prepare: bool = True,
    ref: str = "",
) -> Generator[Path]:
    """A copy of a revision; without `prepare` it holds only tracked files, and no hook runs; `ref` is the local ref that the push names."""
    from tidy_guards import copies_folder, owned

    with (
        tempfile.TemporaryDirectory(
            prefix="hard-eng-push-", dir=copies_folder(root, environment)
        ) as temporary,
        owned(Path(temporary)),
    ):
        checkout = Path(temporary) / "project"
        hooks = [] if prepare else ["-c", "core.hooksPath=/dev/null"]
        subprocess.run(
            ["git", *hooks, "worktree", "add", "--detach", str(checkout), revision],
            cwd=root,
            env=environment,
            check=True,
        )
        try:
            environment[TOOL_OWNER] = os.pathsep.join(
                [str(checkout.resolve()), str(root.resolve())]
            )
            environment[PUSH_REF] = ref
            dart_cache = str(Path(temporary) / "dart-cache")
            environment[DART_CACHE] = dart_cache
            environment["ANALYZER_STATE_LOCATION_OVERRIDE"] = dart_cache
            if prepare:
                prepare_checkout(root, checkout, environment)
            yield checkout
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(checkout)],
                cwd=root,
                env=environment,
                check=True,
            )
            if prepare:
                drop_derived_data(checkout)


def drop_derived_data(checkout: Path) -> None:
    """Xcode keys its build cache by project path, so a removed snapshot's cache is never reused."""
    roots = {checkout, checkout.resolve()}
    for info in DERIVED_DATA.glob("*/info.plist"):
        with suppress(OSError, ValueError, ExpatError):
            workspace = plistlib.loads(info.read_bytes()).get("WorkspacePath")
            if isinstance(workspace, str) and any(
                Path(workspace).is_relative_to(root) for root in roots
            ):
                shutil.rmtree(info.parent, ignore_errors=True)


def mutate(
    root: Path,
    base: str,
    seconds: float | None,
    in_place: bool,
    production: Callable[[Path, Group], set[Path]],
) -> int:
    """Mutate committed changes in a snapshot, since Dart mutates source in place."""
    exit_when_stopped()
    if in_place:
        from mutation import report

        return report(root, base, seconds, production)
    environment = snapshot_environment(root)
    revision = git(root, "rev-parse", "HEAD").strip()
    limit = [] if seconds is None else ["--seconds", str(seconds)]
    with snapshot(root, revision, environment) as checkout:
        if run_hard_eng(checkout, ["check", "--base", base], environment):
            print(
                "Mutation testing needs passing checks; fix the failures above first."
            )
            return 1
        arguments = ["mutation", "--base", base, "--in-place", *limit]
        return run_hard_eng(checkout, arguments, environment)


def landed_base(root: Path, remote: str, branch: str, revision: str) -> str | None:
    """The diff base of a push whose remote tip is already in the base branch: the point where the pushed commit leaves the base branch as this checkout last fetched it. A reused branch name (a merged update branch) then owns only what it adds to the base, however it was merged. None when the tip has not landed or the base branch is not known here. No network call: a stale view of the base branch gives a wider range, never a narrower one."""
    seen = f"refs/remotes/origin/{branch}"
    with suppress(ShippingError):
        git(root, "merge-base", "--is-ancestor", remote, seen)
        point = git(root, "merge-base", seen, revision).strip()
        return point if OBJECT_ID.fullmatch(point) else None
    return None


def push_base(
    root: Path,
    branch: str,
    target: str,
    remote: str,
    revision: str,
    remote_tips: dict[str, str | None] | None = None,
) -> str | None:
    """Diff base for one pushed ref; None checks everything on a remote's first push."""
    if set(remote) != {"0"}:
        if target == f"refs/heads/{branch}":
            raise ValueError(
                "Push a task branch and use a PR; direct base updates are blocked"
            )
        if set(revision) == {"0"}:
            return remote
        if base := landed_base(root, remote, branch, revision):
            return base
        with suppress(ShippingError):
            git(root, "merge-base", "--is-ancestor", remote, revision)
            return remote
    base = _cached_remote_base(root, branch, remote_tips)
    if base is None:
        print("The remote has no branches yet; checking everything for its first push.")
    elif target == f"refs/heads/{branch}":
        raise ValueError(
            "Push a task branch and use a PR; direct base updates are blocked"
        )
    else:
        # A new branch owns only what it added since leaving the base, not later base edits.
        with suppress(ShippingError):
            base = git(root, "merge-base", base, revision).strip()
    return base


def warn_ssh(root: Path) -> None:
    from forge import GITLAB_SSH_PREFIX

    with suppress(ShippingError):
        remote = git(root, "remote", "get-url", "--push", "origin")
        if GITHUB_SSH_PREFIX.match(remote):
            forge, url = "GitHub", "https://github.com/<owner>/<repo>.git"
        elif GITLAB_SSH_PREFIX.match(remote):
            forge, url = "GitLab", "https://<host>/<group>/<repo>.git"
        else:
            return
        print(
            f"Hard Eng: origin pushes to {forge} over SSH, which can drop the idle "
            "connection while these checks run (push exit 141 after they pass). "
            f"Switch to HTTPS: git remote set-url origin {url}",
            flush=True,
        )


def base_leaves_checks_to_ci(
    root: Path,
    policy: ShippingPolicy,
    remote_tips: dict[str, str | None] | None = None,
) -> bool:
    """True only when the remote base tip's own policy also says "ci" for this base; the pushed commit cannot switch itself on."""
    if policy["pre_push_checks"] != "ci":
        return False
    try:
        tip = _cached_remote_base(root, policy["base"], remote_tips)
    except (ShippingError, ValueError):
        return False
    held = None if tip is None else policy_at(root, tip)
    return (
        held is not None
        and held["pre_push_checks"] == "ci"
        and held["base"] == policy["base"]
    )


def push_checks(
    checkout: Path,
    environment: dict[str, str],
    base: str | None,
    policy: ShippingPolicy,
    ci: bool,
    passed: bool,
    target: str | None = None,
) -> int:
    """The checks of one pushed revision; CI runs the full check when the base leaves it there, so only the commit secret scan stays."""
    if ci:
        scan = ["check", "--commit-secrets", *(["--base", base] if base else [])]
        named = {PUSH_TARGET: target} if target and target != base else {}
        if returncode := run_hard_eng(checkout, scan, environment | named):
            return returncode
        print(
            'Hard Eng: the full check is left to CI (shipping pre_push_checks "ci"); '
            "the pushed commits passed the secret scan.",
            flush=True,
        )
        # Mutation runs on installed dependencies, which the quick check installs.
        if base is None or not policy["pre_push_mutation_seconds"]:
            return 0
        check = push_check("", base, True)
    else:
        check = push_check(runner_text(checkout), base, passed)
    if returncode := run_hard_eng(checkout, check, environment):
        return returncode
    return int(report_gate_edits(checkout, environment))


def pre_push(root: Path) -> int:
    exit_when_stopped()
    try:
        return check_pushes(root)
    except SystemExit as stop:
        if STOP_SIGNAL and stop.code == 128 + STOP_SIGNAL[0]:
            print(stopped_line(STOP_SIGNAL[0]), flush=True)
        raise


def with_look_problem(
    root: Path, revision: str, base: str | None, error: ValueError
) -> str:
    """The missing review, plus the missing look records when this checkout is the pushed revision and clean."""
    if os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI"):
        return str(error)
    from local_ui_proof import local_ui_proof_problem

    with suppress(ShippingError, ValueError, OSError):
        if (
            git(root, "rev-parse", "HEAD").strip() == revision
            and not git(root, "status", "--porcelain").strip()
            and (problem := local_ui_proof_problem(root, base))
        ):
            return f"{error}\nUI evidence: {problem}"
    return str(error)


def check_pushes(root: Path) -> int:
    started, mutating = time.monotonic(), 0.0
    remote_tips: dict[str, str | None] = {}
    base_environment: dict[str, str] | None = None
    for line in sys.stdin:
        fields = line.split()
        if len(fields) != 4:
            raise ValueError("Invalid pre-push input")
        revision = fields[1]
        policy = (
            load_policy(root)
            if set(revision) == {"0"}
            else pushed_policy(root, revision)
        )
        assert policy is not None
        base = push_base(
            root, policy["base"], fields[2], fields[3], revision, remote_tips
        )
        if set(revision) == {"0"}:
            continue
        resolve_tip = partial(_cached_remote_base, root, policy["base"], remote_tips)
        try:
            enforce_push_challenge(root, revision, fields[2], policy, base, resolve_tip)
        except ValueError as error:
            raise ValueError(with_look_problem(root, revision, base, error)) from error
        passed, earlier = spared(root, revision, base)
        if passed and not earlier and not policy["pre_push_mutation_seconds"]:
            continue
        if base_environment is None:
            warn_ssh(root)
            base_environment = snapshot_environment(root)
        environment = base_environment.copy()
        ci = base_leaves_checks_to_ci(root, policy, remote_tips)
        scan_only = (
            ci
            and (base is None or not policy["pre_push_mutation_seconds"])
            and not package_in_submodule(root, revision)
        )
        with snapshot(
            root, revision, environment, not scan_only, fields[0]
        ) as checkout:
            if returncode := push_checks(
                checkout,
                environment,
                base,
                policy,
                ci,
                passed,
                remote_tips.get(policy["base"]) if ci else None,
            ):
                if (number := stop_number(returncode)) is not None:
                    print(stopped_line(number), flush=True)
                return returncode
            if base is not None and (limit := policy["pre_push_mutation_seconds"]):
                began = time.monotonic()
                arguments = ["mutation", "--base", base, "--in-place"]
                run_hard_eng(
                    checkout, [*arguments, "--seconds", str(limit)], environment
                )
                mutating += time.monotonic() - began
        warn_push_budget(time.monotonic() - started - mutating, policy)
    print(f"Pre-push verification: {time.monotonic() - started:.2f}s")
    return 0


def worktrees(root: Path) -> list[dict[str, str]]:
    records = git(root, "worktree", "list", "--porcelain", "-z")
    return [
        {
            key: value
            for key, _, value in (
                field.partition(" ") for field in record.split("\0") if field
            )
        }
        for record in records.split("\0\0")
        if record
    ]


def common_directory(root: Path) -> Path:
    return Path(
        git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    ).resolve()


def kept_groups(kept: list[str]) -> list[str]:
    """Each kept top-level path once; Git lists an ignored folder as one entry, so a file count would mislead."""
    return list(dict.fromkeys("".join(name.partition("/")[:2]) for name in kept))


def other_proof_files(target: Path) -> list[str]:
    """What `.hard-eng/` holds besides the proof, session and update files that Hard Eng writes; Git lists the ignored folder as one entry."""
    from update_runner import FAILURE_FILE, LOG_FILE, RESULT_FILE

    own = {
        "browser",
        "sessions",
        "failures.json",
        *(Path(name).name for name in (FAILURE_FILE, LOG_FILE, RESULT_FILE)),
    }
    return [
        f".hard-eng/{path.name}"
        for path in sorted((target / ".hard-eng").iterdir())
        if path.name not in own
    ]


def unchanged_checkout(shipment: Shipment) -> None:
    target = shipment.root.resolve()
    index_lock = Path(git(target, "rev-parse", "--git-path", "index.lock").strip())
    if (target / index_lock).exists():
        raise ValueError("Cleanup preserves a task with an active Git index lock")
    main = Path(worktrees(target)[0]["worktree"])
    own = placed_by_hard_eng(main, target)
    status = git(
        target,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignored=matching",
        "--ignore-submodules=none",
    )
    folders = tuple(line for line in own if line.endswith("/"))
    kept = [
        line[3:]
        for line in status.splitlines()
        if line not in own | {COMPILED_HOOKS, PROOF_FOLDER}
        and not line.startswith(folders)
    ]
    if PROOF_FOLDER in status.splitlines():
        kept += other_proof_files(target)
    for folder in folders:
        kept += changed_copies(main, target, folder[3:])
    if kept:
        raise ValueError(
            "Cleanup preserves modified, untracked or ignored work: "
            + ", ".join(kept_groups(kept))
            + ". In that worktree, `git status --ignored --untracked-files=all` lists "
            "each file under those paths. Delete the generated files that nobody "
            "needs and move the others out of the worktree. Copy an edited tracked file "
            "out, then undo its edit. Then run cleanup again."
        )
    if git(target, "rev-parse", "HEAD").strip() != shipment.head_sha:
        raise ValueError("Cleanup preserves commits added after the verified PR")


SUBMODULE_STATUS = re.compile(r"^(.)[0-9a-f]+ (.+?)(?: \(.*\))?$")


def submodule_work(target: Path) -> list[str]:
    """Each initialized submodule that holds work no remote has: a moved commit, a local branch commit, a stash, or untracked or ignored files. A shallow clone has no remote ref for the recorded commit, so that commit is not tested against the remotes."""
    kept = []
    for line in git(target, "submodule", "status", "--recursive").splitlines():
        found = SUBMODULE_STATUS.match(line)
        if found is None or found[1] == "-":
            continue
        inner = target / found[2]
        if (
            found[1] != " "
            or git(inner, "rev-list", "--branches", "--not", "--remotes").strip()
            or git(inner, "stash", "list").strip()
            or git(
                inner,
                "status",
                "--porcelain",
                "--untracked-files=all",
                "--ignored=matching",
            ).strip()
        ):
            kept.append(found[2])
    return kept


def cleanup_guard(coordinator: Path, shipment: Shipment) -> None:
    target = shipment.root.resolve()
    if common_directory(coordinator) != common_directory(target):
        raise ValueError("Cleanup target is not in the coordinator's repository")
    if Path.cwd().resolve().is_relative_to(target):
        raise ValueError("Run cleanup outside the task's current worktree")
    records = worktrees(coordinator)
    if not records or Path(records[0]["worktree"]).resolve() == target:
        raise ValueError("The main worktree must be preserved")
    matches = [
        record for record in records if Path(record["worktree"]).resolve() == target
    ]
    if len(matches) != 1 or "locked" in matches[0] or "prunable" in matches[0]:
        raise ValueError("Cleanup needs one available, unlocked task worktree")
    branch = f"refs/heads/{shipment.branch}"
    if matches[0].get("branch") != branch:
        raise ValueError("Cleanup target no longer owns the verified task branch")
    if sum(record.get("branch") == branch for record in records) != 1:
        raise ValueError("Another worktree uses the task branch")
    unchanged_checkout(shipment)
    if kept := submodule_work(target):
        raise ValueError(
            "Cleanup preserves submodule work that no remote holds: "
            + ", ".join(kept)
            + ". In each, check out the recorded commit, push local commits, and "
            "delete or move files and stashes that nobody needs. Then run cleanup again."
        )
    if shipment.branch == shipment.base or not shipment.merged_sha:
        raise ValueError("Cleanup requires a merged task branch, never the base")


def remote_branch(root: Path, remote: str, branch: str) -> str | None:
    lines = git(root, "ls-remote", "--heads", remote, f"refs/heads/{branch}")
    rows = [line.split() for line in lines.splitlines() if line.strip()]
    if not rows:
        return None
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != f"refs/heads/{branch}":
        raise ValueError("Task remote branch is ambiguous")
    return rows[0][0]


def cleanup(coordinator: Path, shipment: Shipment) -> None:
    cleanup_guard(coordinator, shipment)
    if (
        git(shipment.root, "remote", "get-url", shipment.remote).strip()
        != shipment.remote_url
    ):
        raise ValueError(
            "Cleanup preserves a task whose remote changed after verification"
        )
    push_urls = git(
        shipment.root, "remote", "get-url", "--push", "--all", shipment.remote
    ).splitlines()
    if push_urls != [shipment.remote_url]:
        raise ValueError("Cleanup preserves a task with a different push endpoint")
    remote_head = remote_branch(shipment.root, shipment.remote_url, shipment.branch)
    if remote_head not in (None, shipment.head_sha):
        raise ValueError("Cleanup preserves a remote branch with additional work")
    if remote_head is not None:
        reference = f"refs/heads/{shipment.branch}"
        git(
            shipment.root,
            "push",
            f"--force-with-lease={reference}:{shipment.head_sha}",
            shipment.remote_url,
            f":{reference}",
        )
        if (
            remote_branch(shipment.root, shipment.remote_url, shipment.branch)
            is not None
        ):
            raise ValueError("Remote branch still exists; local worktree retained")
        print(f"Removed remote task branch {shipment.branch}", flush=True)
    tracking = f"refs/remotes/{shipment.remote}/{shipment.branch}"
    references = git(coordinator, "for-each-ref", "--format=%(refname)", tracking)
    if tracking in references.splitlines():
        git(coordinator, "update-ref", "-d", tracking, shipment.head_sha)
    cleanup_guard(coordinator, shipment)
    # Git refuses any worktree with a submodule gitlink; the guard proved it clean.
    git(coordinator, "worktree", "remove", "--force", str(shipment.root))
    print(f"Removed task worktree {shipment.root}", flush=True)
    git(
        coordinator,
        "update-ref",
        "-d",
        f"refs/heads/{shipment.branch}",
        shipment.head_sha,
    )
    print(f"Removed local task branch {shipment.branch}", flush=True)


def merge(target: Path, plan: Path | None, shipment: Shipment, method: str) -> Shipment:
    """Merge the verified head, then prove the merged revision."""
    from forge import is_gitlab_mr_url

    if is_gitlab_mr_url(shipment.pr_url):
        from gitlab_ship import verify_gitlab

        return merge_gitlab(target, plan, shipment, method, verify_gitlab)
    authorize_merge(shipment.delivery_target)
    found, how = request(shipment.pr_url), SENT
    try:
        if method == "join":
            from join_merge import merge_join

            merge_join(shipment)
        else:
            how = send_merge(
                target,
                found,
                shipment.head_sha,
                lambda: gh(
                    target,
                    "pr",
                    "merge",
                    shipment.pr_url,
                    f"--{method}",
                    *(["--admin"] if shipment.review_bypass else []),
                    "--match-head-commit",
                    shipment.head_sha,
                ),
            )
    except ShippingError as failure:
        from ship_scope import rebase_problem

        if (
            method != "join"
            and _pull(target, *_pr_url(shipment.pr_url)).rebaseable is False
            and (
                problem := rebase_problem(
                    target, shipment.repository, shipment.base, shipment.head_sha
                )
            )
        ):
            raise ShippingError(problem) from failure
        raise
    return prove_merged(target, plan, found, verify, how)


def require_stage_options(
    stage: str, worktree: str | None, merge_method: str | None
) -> None:
    if stage not in {"ready", "merge", "delivered", "cleanup"}:
        raise ValueError("Unknown shipping stage")
    if stage == "merge" and merge_method != "rebase":
        raise ValueError(
            "Hard Eng merges by rebase only; squash and merge commits are refused"
        )
    if stage == "cleanup" and not worktree:
        raise ValueError(
            "Cleanup needs --worktree <path of the task's worktree>; "
            "run it from the repository's main checkout."
        )


def pass_review(shipment: Shipment) -> None:
    """Print the review line, then leave the record that `ship ready` passed for the merge hook."""
    number = int(shipment.pr_url.rsplit("/", 1)[1])
    forget_ship(shipment.root, number)
    if note := shipping_note(shipment.root, shipment.head_sha):
        print(note)
    record_ship(
        shipment.root,
        number,
        shipment.head_sha,
        shipment.method,
        shipment.delivery_target,
    )


def run(
    coordinator: Path,
    plan: str | None,
    pr_url: str,
    stage: str,
    worktree: str | None,
    merge_method: str | None,
) -> int:
    require_stage_options(stage, worktree, merge_method)
    target = Path(worktree).resolve() if worktree else coordinator.resolve()
    if common_directory(coordinator) != common_directory(target):
        raise ValueError("Shipping target belongs to a different repository")
    plan_path = (target / plan).resolve() if plan else None
    if plan_path is not None and not plan_path.is_relative_to(target):
        raise ValueError("Use the selected task's plan inside its worktree")
    if stage in {"ready", "merge"}:
        require_current(target)
    with reading_newer_policy_keys() if stage == "cleanup" else nullcontext():
        shipment, landed = stage_proof(target, plan_path, pr_url, stage, verify)
    if stage in {"ready", "merge"} and not landed:
        pass_review(shipment)
    if shipment.rule_note:
        print(shipment.rule_note)
    bypassed = shipment.review_bypass
    if stage == "merge" and not landed:
        shipment = merge(target, plan_path, shipment, shipment.method)
    if stage == "cleanup":
        cleanup(coordinator, shipment)
    revision = shipment.merged_sha or shipment.head_sha
    if bypassed:
        print(
            "Review bypass: only the author can give the required review, so the "
            "merge uses admin rights once every other requirement passes."
        )
    print(f"PASS ship {stage}: {pr_url} at {revision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(post_checkout(Path(sys.argv[1])))
