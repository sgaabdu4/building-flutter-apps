"""Decide whether a branch change is small enough to need no plan."""

import json
import os
import subprocess
from pathlib import Path, PurePosixPath

from dependency_graph import owner_language
from gate_config import SOURCE_FILE, Group, changed_files, parse_config
from plan_tests import (
    acceptance_rows,
    plan_text_unchanged,
    plan_words,
    repo_paths,
    words_without_acceptance_refs,
)
from plans import (
    SMALL_SIZE,
    _git_output,
    _is_test,
    _validate_shipping,
    acceptance_tests,
    default_branch_point,
    is_documentation,
    is_plan_path,
    plan_files,
    plan_sections,
    plan_status,
    release_references,
    validate_plan,
)
from project_files import GIT_LISTING, KEPT, keep, keeping

NO_CHANGE = "no change"
MAX_SMALL_LINES = 20
MAX_SMALL_FILES = 3
PROTECTED_NAMES = {
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "package.json",
    "pnpm-lock.yaml",
    "package-lock.json",
    "yarn.lock",
    "pubspec.yaml",
    "pubspec.lock",
    "hard-eng.gates.json",
    "AGENTS.md",
    "AGENTS.override.md",
    "schema.prisma",
    "appwrite.json",
    "appwrite.config.json",
    "deno.json",
    "deno.jsonc",
    "deno.lock",
    ".gitlab-ci.yml",
}
PROTECTED_DIRECTORIES = {
    ".github",
    ".gitlab",
    ".hooks",
    ".agents",
    ".claude",
    "environments",
    "migrations",
}


def _is_protected(path: PurePosixPath) -> bool:
    from supabase_setup import is_supabase_config

    return (
        path.name in PROTECTED_NAMES
        or path.name == "environments"
        or is_supabase_config(path)
        or (path.name.startswith("requirements") and path.suffix == ".txt")
        or path.name.startswith("bun.lock")
        or path.suffix == ".sql"
        or bool(PROTECTED_DIRECTORIES.intersection(path.parts[:-1]))
    )


def _file_reason(name: str, added: str, removed: str) -> str | None:
    path = PurePosixPath(name)
    if added == "-":
        return f"it changes the binary file {name}"
    if _is_protected(path):
        return f"it changes {name}, which always needs a plan"
    return None


def _branch_change(root: Path, point: str) -> tuple[list[str], list[str], list[str]]:
    status = _git_output(
        root, "diff", "--name-status", "--no-renames", "-z", point, "--"
    ).split("\0")
    counts = _git_output(
        root, "diff", "--numstat", "--no-renames", "-z", point, "--"
    ).split("\0")
    # The Linux sandbox binds /dev/null over missing protected paths; Git lists them but cannot add them.
    untracked = [
        name
        for name in _git_output(
            root, *GIT_LISTING[1:], "ls-files", "--others", "--exclude-standard", "-z"
        ).split("\0")
        if (root / name).is_file() or (root / name).is_symlink()
    ]
    return status, counts, untracked


def _committed_change(
    root: Path, point: str, revision: str
) -> tuple[list[str], list[str]]:
    parts = _git_output(
        root, "diff", "--raw", "--numstat", "--no-renames", "-z", point, revision, "--"
    ).split("\0")
    status: list[str] = []
    index = 0
    while index + 1 < len(parts) and parts[index].startswith(":"):
        status.extend((parts[index].rsplit(" ", 1)[-1], parts[index + 1]))
        index += 2
    return status, [entry for entry in parts[index:] if entry]


def _resolve_change(
    root: Path,
    point: str,
    revision: str | None,
    diff: tuple[list[str], list[str]] | None,
) -> tuple[list[str], list[str], list[str]]:
    if diff is not None:
        return diff[0], diff[1], []
    if revision is not None:
        return *_committed_change(root, point, revision), []
    return _branch_change(root, point)


def _counted_lines(counts: list[str], names: set[str]) -> tuple[int, list[str]] | str:
    """Changed lines, the test files that lose lines, or the first reason a file needs a plan."""
    total = 0
    losing: list[str] = []
    for entry in filter(None, counts):
        added, removed, name = entry.split("\t", 2)
        if name not in names:
            continue
        if reason := _file_reason(name, added, removed):
            return reason
        total += int(added) + int(removed)
        if int(removed) and _is_test(PurePosixPath(name)):
            losing.append(name)
    return total, sorted(losing)


def _removed_check(
    root: Path, point: str, names: list[str], *, revision: str | None = None
) -> str | None:
    """The reason a test file loses more than import lines and empty lines, or None."""
    from comments import DIFF, HASH, SLASH, changed_lines, import_or_empty

    for name in names:
        if Path(name).suffix not in HASH | SLASH:
            return f"it removes lines from the test file {name}"
    target = [point, revision] if revision is not None else [point]
    try:
        diff = subprocess.check_output(
            [*DIFF, *target, "--", *(f":(literal){name}" for name in names)],
            cwd=root,
            text=True,
            errors="replace",
        )
    except (subprocess.CalledProcessError, OSError):
        return "the change cannot be measured"
    removed = changed_lines(diff)[1]
    for name in names:
        if not all(import_or_empty(text) for _, text in removed.get(name, [])):
            return f"it removes lines from the test file {name}"
    return None


def configured_packages(root: Path, *, revision: str | None = None) -> dict[str, Group]:
    try:
        text = (
            (root / "hard-eng.gates.json").read_text()
            if revision is None
            else _git_output(
                root, "cat-file", "blob", f"{revision}:hard-eng.gates.json"
            )
        )
        config = parse_config(text, require_impact_review=False)
    except (OSError, ValueError, TypeError, subprocess.CalledProcessError):
        return {}
    return {group["path"]: group for group in config["packages"]}


def _revision_source_id(root: Path, ref: str) -> str | None:
    from update import COMMIT_ID

    text = held_text(root, ref, SOURCE_FILE)
    if text is None:
        return None
    try:
        value = json.loads(text).get("revision")
    except (ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and COMMIT_ID.fullmatch(value) else None


def _revision_update_since(
    root: Path, point: str, revision: str
) -> tuple[str, str] | None:
    from update import REPAIR_SUBJECT

    installed = _revision_source_id(root, revision)
    previous = _revision_source_id(root, point)
    if installed is None or previous is None:
        return None
    if installed != previous:
        return installed, previous
    try:
        subjects = _git_output(
            root, "log", "--format=%s", f"{point}..{revision}"
        ).splitlines()
    except (subprocess.CalledProcessError, OSError):
        return None
    return (installed, previous) if REPAIR_SUBJECT in subjects else None


def _revision_update_written(
    root: Path,
    point: str,
    names: set[str],
    found: tuple[str, str],
    revision: str,
) -> set[str]:
    import tempfile

    from ci_setup import setup_written
    from update import proven_installed, shared_sources

    with tempfile.TemporaryDirectory(prefix="hard-eng-rev-update-") as temporary:
        tree = Path(temporary) / "rev"
        worktree = ["git", "-c", "core.hooksPath=/dev/null", "worktree"]
        try:
            subprocess.run(
                [*worktree, "add", "--quiet", "--detach", str(tree), revision],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except (subprocess.CalledProcessError, OSError):
            return set()
        try:
            installed = proven_installed(tree, point, names, *found)
            if not installed:
                return set()
            sources = shared_sources(*found)
            return installed | setup_written(tree, point, names - installed, sources)
        finally:
            subprocess.run(
                [*worktree, "remove", "--force", str(tree)],
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def update_written(
    root: Path,
    point: str,
    names: set[str],
    found: tuple[str, str] | None = None,
    *,
    revision: str | None = None,
) -> set[str]:
    """Paths a verified Hard Eng update in this branch wrote, scaffold and setup edits alike."""
    from ci_setup import setup_written
    from update import (
        maybe_installed,
        proven_installed,
        shared_sources,
        update_since,
    )

    if not any(maybe_installed(name) for name in names):
        return set()
    if revision is not None:
        found = found or _revision_update_since(root, point, revision)
        if found is None:
            return set()
        return _revision_update_written(root, point, names, found, revision)
    if (found := found or update_since(root, point)) is None:
        return set()
    installed = proven_installed(root, point, names, *found)
    if not installed:
        return set()
    sources = shared_sources(*found)
    return installed | setup_written(root, point, names - installed, sources)


def update_only(root: Path, base: str, changed: set[str]) -> bool:
    """Whether a clean tree holds only files a verified Hard Eng update wrote."""
    from update import maybe_installed, update_since

    if not any(maybe_installed(name) for name in changed):
        return False
    if (found := update_since(root, base)) is None:
        return False
    if _git_output(root, "status", "--porcelain"):
        return False
    return not changed - update_written(root, base, changed, found)


def update_needs_no_plan(
    root: Path, base: str | None, changed: set[str], explicit_stage: bool
) -> bool:
    """Say so and return True when only files that a verified Hard Eng update wrote changed and no stage was asked for."""
    if (
        base is None
        or explicit_stage
        or not changed
        or not update_only(root, base, changed)
    ):
        return False
    print("Plan: only files the verified Hard Eng update wrote; no plan needed.")
    return True


DEPENDENCY_MANIFEST_FILES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "pyproject.toml",
        "uv.lock",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "setup.cfg",
        "pubspec.yaml",
        "pubspec.lock",
        "deno.json",
        "deno.jsonc",
        "deno.lock",
        "Cargo.toml",
        "Cargo.lock",
        "go.mod",
        "go.sum",
        "Package.swift",
        "Package.resolved",
        "Podfile",
        "Podfile.lock",
        "Gemfile",
        "Gemfile.lock",
        "composer.json",
        "composer.lock",
    }
)


def _is_dependency_file(path: PurePosixPath) -> bool:
    if PROTECTED_DIRECTORIES.intersection(path.parts[:-1]):
        return False
    return path.name in DEPENDENCY_MANIFEST_FILES or (
        path.suffix == ".txt" and path.name.startswith(("requirements", "constraints"))
    )


def _ci_dependency_bot() -> bool:
    from pr_text import DEPENDENCY_BOTS

    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get(
        "GITHUB_EVENT_NAME"
    ) not in {"pull_request", "pull_request_target"}:
        return False
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if not event_path:
        return False
    try:
        event = json.loads(Path(event_path).read_text())
    except (OSError, ValueError):
        return False
    pull = event.get("pull_request") if isinstance(event, dict) else None
    user = pull.get("user") if isinstance(pull, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    return isinstance(login, str) and login in DEPENDENCY_BOTS


def dependency_bot_needs_no_plan(changed: set[str], explicit_stage: bool) -> bool:
    """Exempt verified dependency bots in CI when every changed file is a dependency manifest or lockfile."""
    if (
        explicit_stage
        or not changed
        or not _ci_dependency_bot()
        or not all(_is_dependency_file(PurePosixPath(name)) for name in changed)
    ):
        return False
    print(
        "Plan: dependency bot changed only dependency manifests/lockfiles; no plan needed."
    )
    return True


def _verdict(
    root: Path,
    point: str,
    status: list[str],
    counts: list[str],
    untracked: list[str],
    names: set[str],
    packages: dict[str, Group],
    *,
    revision: str | None = None,
) -> tuple[bool, str]:
    def documentation(name: str) -> bool:
        return is_documentation(Path(name), owner_language(packages, name))

    if all(documentation(name) for name in names):
        return True, "documentation only"

    names = {
        name
        for name in names
        if name != "hard-eng.debt.json"
        and (not documentation(name) or _is_protected(PurePosixPath(name)))
    }
    added = sorted(
        {
            name
            for kind, name in zip(status[0::2], status[1::2], strict=False)
            if kind[:1] in {"A", "D", "T"} and name in names
        }
        | names.intersection(untracked)
    )
    if SOURCE_FILE in added:
        return False, "this branch installs Hard Eng"
    if added:
        return False, f"it adds, deletes or renames the file {added[0]}"
    counted = _counted_lines(counts, names)
    if isinstance(counted, str):
        return False, counted
    total, losing = counted
    if len(names) > MAX_SMALL_FILES:
        return False, f"it changes {len(names)} files, more than {MAX_SMALL_FILES}"
    if total > MAX_SMALL_LINES:
        return False, f"it changes {total} lines, more than {MAX_SMALL_LINES}"
    if losing and (reason := _removed_check(root, point, losing, revision=revision)):
        return False, reason
    plural = "file" if len(names) == 1 else "files"
    return True, f"{len(names)} {plural}, {total} changed lines"


def merge_point(root: Path) -> str | None:
    """While a merge is in progress: the merge base of the release reference with both merge parents."""
    folder = root / ".git"
    try:
        if folder.is_file():
            folder = root / folder.read_text().split("gitdir:", 1)[1].strip()
        merging = (folder / "MERGE_HEAD").is_file()
    except (OSError, IndexError):
        return None
    for reference in release_references(root) if merging else ():
        try:
            return _git_output(
                root, "merge-base", reference, "HEAD", "MERGE_HEAD"
            ).strip()
        except (subprocess.CalledProcessError, OSError):
            continue
    return None


def _big_subset(
    root: Path,
    point: str,
    status: list[str],
    counts: list[str],
    untracked: list[str],
    subset: set[str],
    packages: dict[str, Group],
    revision: str,
) -> tuple[bool, str] | None:
    if not subset:
        return None
    verdict = _verdict(
        root, point, status, counts, untracked, subset, packages, revision=revision
    )
    return None if verdict[0] else verdict


def _big_without_update(
    root: Path,
    point: str,
    status: list[str],
    counts: list[str],
    untracked: list[str],
    names: set[str],
    packages: dict[str, Group],
    revision: str,
) -> tuple[bool, str] | None:
    from local_edits import (
        is_ambiguous_setup_yaml,
        matched_setup_yaml,
        maybe_setup_written,
    )

    kinds = dict(zip(status[1::2], status[0::2], strict=False))
    has_dart = any(g.get("language") == "dart" for g in packages.values()) or any(
        PurePosixPath(name).name == "pubspec.yaml" for name in names
    )
    definite = {
        name
        for name in names
        if not maybe_setup_written(name, kinds.get(name, ""), has_dart=has_dart)
    }
    if big := _big_subset(
        root, point, status, counts, untracked, definite, packages, revision
    ):
        return big
    ambiguous = sorted(
        name
        for name in names - definite
        if is_ambiguous_setup_yaml(name, kinds.get(name, ""), has_dart=has_dart)
    )
    extra = set(ambiguous) - matched_setup_yaml(root, point, revision, ambiguous)
    return (
        _big_subset(
            root, point, status, counts, untracked, definite | extra, packages, revision
        )
        if extra
        else None
    )


def size_verdict(
    root: Path,
    *,
    revision: str | None = None,
    point: str | None = None,
    packages: dict[str, Group] | None = None,
    diff: tuple[list[str], list[str]] | None = None,
) -> tuple[bool, str]:
    """Whether the whole branch change, not just this session's, is small, and the first reason."""
    base_point = (
        point
        or (merge_point(root) if revision is None else None)
        or default_branch_point(root)
    )
    if base_point is None:
        return False, "the branch point with the default branch cannot be found"
    try:
        status, counts, untracked = _resolve_change(root, base_point, revision, diff)
    except (subprocess.CalledProcessError, OSError):
        return False, "the change cannot be measured"
    names = {name for name in status[1::2] + untracked if name}
    if not names:
        return True, NO_CHANGE
    resolved_packages = (
        configured_packages(root, revision=revision) if packages is None else packages
    )
    if revision is not None and (
        big := _big_without_update(
            root,
            base_point,
            status,
            counts,
            untracked,
            names,
            resolved_packages,
            revision,
        )
    ):
        return big
    names -= update_written(root, base_point, names, revision=revision)
    if not names:
        return True, "only files the verified Hard Eng update wrote"
    return _verdict(
        root,
        base_point,
        status,
        counts,
        untracked,
        names,
        resolved_packages,
        revision=revision,
    )


def judged_point(root: Path) -> str | None:
    """The branch point that a check with no base judges from, once Hard Eng is on it; a first install keeps its own check."""
    point = default_branch_point(root)
    if point is None:
        return None
    try:
        _git_output(root, "cat-file", "-e", f"{point}:.hooks/hard-eng.py")
    except (subprocess.CalledProcessError, OSError):
        return None
    return point


def _revision(root: Path, reference: str) -> str | None:
    return keep(
        "references", ("revision", str(root), reference), lambda: _tip(root, reference)
    )


def _tip(root: Path, reference: str) -> str | None:
    try:
        return _git_output(
            root, "rev-parse", "--verify", "-q", f"{reference}^{{commit}}"
        )
    except (subprocess.CalledProcessError, OSError):
        return None


def released_plans(root: Path, base: str | None) -> set[str]:
    """Plans changed since the release base, so a feature check sees what the release checks."""
    references = release_references(root)
    revisions = {name: _revision(root, name) for name in references}
    tips = set(revisions.values())
    remote = {tip for name, tip in revisions.items() if name.startswith("origin/")}
    if base is None and remote - {None}:
        # A caller's base names what is released; without one, origin does.
        tips = remote
    point = default_branch_point(root)
    if point is None:
        # No branch point: a base that resolves to another commit scopes the diff, else each plan is the branch's own, as in held_by_base.
        if base and _revision(root, base) not in {None, _revision(root, "HEAD")}:
            return set()
        return {str(path.relative_to(root)) for path in plan_files(root)}
    if _revision(root, base or "HEAD") in tips:
        return set()
    return {
        name for name in changed_files(root, point) or () if is_plan_path(Path(name))
    }


def held_by_base(root: Path, path: Path) -> bool:
    """A remote base holds the plan and the branch did not change it; with no remote base each plan is the branch's own."""
    with keeping("references"):
        remote = any(
            _revision(root, name)
            for name in release_references(root)
            if name.startswith("origin/")
        )
        return remote and str(path.relative_to(root)) not in released_plans(root, None)


def moved_plans(root: Path, base: str | None, changed: set[str]) -> set[str]:
    """Changed plan paths that only moved a plan the base holds."""
    gone = [
        name
        for name in changed
        if is_plan_path(Path(name)) and not (root / name).exists()
    ]
    if not gone:
        return set()
    references = [
        reference for reference in (base, default_branch_point(root)) if reference
    ]
    held: dict[str, str] = {}
    for name in gone:
        for reference in references:
            try:
                held[_git_output(root, "show", f"{reference}:{name}")] = name
                break
            except (subprocess.CalledProcessError, OSError):
                continue
    moved = {
        name
        for name in changed
        if held
        and is_plan_path(Path(name))
        and (root / name).is_file()
        and (root / name).read_text() in held
    }
    return moved


def held_text(root: Path, reference: str, name: str) -> str | None:
    try:
        return _git_output(root, "show", f"{reference}:{name}")
    except (subprocess.CalledProcessError, OSError):
        return None


def fails_todays_rules(root: Path, path: Path) -> bool:
    if plan_status(path.read_text()) != "Complete":
        return False
    try:
        validate_plan(path)
        _validate_shipping(root, path, "Complete")
    except ValueError:
        return True
    return False


def held_words(root: Path, reference: str, name: str) -> list[str] | None:
    text = held_text(root, reference, name)
    return None if text is None else plan_words(text)


def verified_test_ref_repair(
    root: Path, references: set[str], name: str, changed: set[str]
) -> bool:
    """True when an old Complete plan changed only the proof targets on its checkboxes, whatever the form of the plan, and every new or affected target exists."""
    from plan_tests import missing_tests

    current = (root / name).read_text()
    normalized = words_without_acceptance_refs(current)
    if normalized is None:
        return False
    base_texts = [held_text(root, reference, name) for reference in references]
    if not base_texts or any(
        text is None or words_without_acceptance_refs(text) != normalized
        for text in base_texts
    ):
        return False
    new_rows = [references for _, references in acceptance_rows(current)]
    base_rows = [
        [references for _, references in acceptance_rows(text)]
        for text in base_texts
        if text is not None
    ]
    checked: list[tuple[str, str]] = []
    for index, row in enumerate(new_rows):
        common = (
            set.intersection(*(set(rows[index]) for rows in base_rows))
            if base_rows and all(index < len(rows) for rows in base_rows)
            else set()
        )
        checked.extend(
            ref
            for ref in row
            if ref not in common or (repo_paths(root, ref[0]) & changed)
        )
    if missing := missing_tests(root, checked):
        raise ValueError(
            f"{name}: acceptance names tests that do not exist: "
            + ", ".join(missing)
            + ". Update that plan to the replacement test"
        )
    return True


def reformatted_plans(root: Path, base: str | None, changed: set[str]) -> set[str]:
    """Changed Complete plans that fail today's rules but keep every word (or only repair acceptance test refs) from base and branch point."""
    failing = [
        name
        for name in changed
        if is_plan_path(Path(name))
        and (root / name).is_file()
        and fails_todays_rules(root, root / name)
    ]
    if not failing or default_branch_point(root) is None:
        return set()
    references = {
        reference
        for reference in (base or "HEAD", default_branch_point(root))
        if reference
    }
    return {
        name
        for name in failing
        if all(
            held_words(root, reference, name) == plan_words((root / name).read_text())
            for reference in references
        )
        or verified_test_ref_repair(root, references, name, changed)
    }


def unedited_plans(root: Path, base: str | None, changed: set[str]) -> set[str]:
    """Changed plan paths whose words equal those that the base and the branch point hold, or that only repoint test names: a formatter or a rename wrote them, not a person."""
    names = [
        name for name in changed if is_plan_path(Path(name)) and (root / name).is_file()
    ]
    references = {
        reference
        for reference in (base or "HEAD", default_branch_point(root))
        if reference
    }
    return {
        name
        for name in names
        if all(
            plan_text_unchanged(
                held_text(root, reference, name), (root / name).read_text()
            )
            for reference in references
        )
    }


def plan_not_needed(root: Path) -> bool:
    small, reason = size_verdict(root)
    if reason == NO_CHANGE:
        return True
    if small:
        print(f"{SMALL_SIZE}{reason}); no plan needed.")
    else:
        print(f"Size: big, because {reason}; a plan is needed.")
    return small


def judged_plans(
    root: Path, base: str | None, changed: set[str]
) -> tuple[set[str], list[Path], list[Path]]:
    """The changed files with released plans added and moved plans out, every plan file, and the plans that judge the change."""
    changed = changed | released_plans(root, base)
    changed -= moved_plans(root, base, changed)
    skipped: set[str] = keep("references", ("reformatted", str(root)), set)
    changed -= skipped
    paths = plan_files(root)
    applicable = [path for path in paths if str(path.relative_to(root)) in changed]
    return (
        changed,
        paths,
        applicable
        or [
            path
            for path in paths
            if plan_status(path.read_text()) not in {None, "Complete"}
        ],
    )


def judged_stage(root: Path, base: str | None, stage: str | None) -> str:
    """The stage that validate_plans reaches; a failing run is judged again without its reformatted old plans."""
    from plans import validate_plans

    with keeping("references"):
        try:
            return validate_plans(root, base, stage)
        except ValueError:
            point = base or judged_point(root)
            changed = changed_files(root, point or "HEAD") or set()
            changed |= released_plans(root, base)
            found = reformatted_plans(root, point, changed)
            if not found:
                raise
            KEPT["references"][("reformatted", str(root))] = found
            return validate_plans(root, base, stage)


def plan_tests(root: Path, base: str | None) -> set[str]:
    """Test names that the active plans' acceptance lines depend on."""
    _, _, applicable = judged_plans(
        root, base, changed_files(root, base or "HEAD") or set()
    )
    from requirement_registry import requirement_tests

    names = set()
    for path in applicable:
        content = path.read_text()
        if plan_status(content) in {"Ready", "Complete"}:
            sections = plan_sections(content, allow_placeholders=True)
            references, requirements = acceptance_tests(sections)
            names.update(name for _, name in references)
            tests = requirement_tests(root) if requirements else {}
            for requirement in requirements:
                names.update(name for _, _, name in tests.get(requirement, []))
    return names


def plan_skips(root: Path, base: str | None, groups: list[Group], since: float) -> bool:
    from reports import skipped_tests

    skipped = sorted(plan_tests(root, base) & skipped_tests(root, groups, since))
    if skipped:
        print("FAIL plan acceptance tests were skipped: " + ", ".join(skipped))
    return bool(skipped)


MAX_PR_COMMITS = 100
WARN_PR_COMMITS = 80
JOIN_COMMITS = (
    "Or join neighbour commits on the same base commit: `git diff <old head> <new head>` "
    "must then print nothing; push with `--force-with-lease` and never pull the old "
    "commits back in."
)


def commits_problem(count: int) -> str | None:
    """The refusal when a PR holds more commits than HE-PR-COMMITS allows."""
    if count <= MAX_PR_COMMITS:
        return None
    return (
        f"PR has {count} commits; HE-PR-COMMITS allows at most {MAX_PR_COMMITS}. "
        "Move the oldest finished commits to a PR of their own, merge it, then rebase "
        f"the rest. {JOIN_COMMITS}"
    )


def commit_note(root: Path, base: str | None = None) -> str:
    """Warn, never refuse, when the branch nears or passes the HE-PR-COMMITS cap; empty when it does not. A clone with no local base refs counts from the base that the caller resolved."""
    point = default_branch_point(root) or base
    if point is None:
        return ""
    try:
        count = int(_git_output(root, "rev-list", "--count", f"{point}..HEAD"))
    except (subprocess.CalledProcessError, OSError, ValueError):
        return ""
    if count < WARN_PR_COMMITS:
        return ""
    way = (
        "Move the oldest finished commits to a PR of their own and merge it first. "
        + JOIN_COMMITS
        if count > MAX_PR_COMMITS
        else "Ship this work soon, then continue on a new branch."
    )
    return (
        f"Hard Eng warning: this branch has {count} commits; ship refuses a PR "
        f"with more than {MAX_PR_COMMITS} (HE-PR-COMMITS). {way}"
    )
