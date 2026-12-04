"""Whether a capture record still counts at the head: one owner for every reader of a capture's commit."""

import fnmatch
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

from plans import CAPTURES, is_plan_capture, is_plan_path, is_test_name

TAKING_FILES = frozenset(
    (
        ".hooks/browser.py",
        ".hooks/ui_measure.py",
        ".hooks/ui_flash.py",
        ".hooks/tool_setup.py",
    )
)
TOOL_FILES = frozenset(
    (
        "hard-eng.gates.json",
        ".gitignore",
        ".mcp.json",
        ".codex/config.toml",
        "biome.json",
        "biome.jsonc",
    )
)
TOOL_FILE_NAMES = frozenset((".semgrepignore", "analysis_options.yaml"))
CHANGES: dict[tuple[str, str, str], tuple[str, ...]] = {}
PLAN_FOLDERS: dict[tuple[str, str], set[Path]] = {}


def ui_patterns(root: Path) -> list[str]:
    try:
        shipping = json.loads((root / "hard-eng.gates.json").read_text())["shipping"]
        patterns = shipping["ui_paths"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [item for item in patterns if isinstance(item, str)]


def screen_neutral(name: str, patterns: Sequence[str], folders: set[Path]) -> bool:
    """Whether a changed file cannot change what a capture shows: a test-named file, a plan file or capture, a file that a Hard Eng update writes and the tools' own settings; a file under `ui_paths` or that takes the capture never is, except a test-named one."""
    from update import maybe_installed

    if is_test_name(PurePosixPath(name)):
        return True
    if name in TAKING_FILES or any(
        fnmatch.fnmatchcase(name, item) for item in patterns
    ):
        return False
    return (
        is_plan_path(Path(name))
        or is_plan_capture(name, folders)
        or maybe_installed(name)
        or name in TOOL_FILES
        or PurePosixPath(name).name in TOOL_FILE_NAMES
        or name.startswith((".github/workflows/", ".gitlab/"))
        or name == ".gitlab-ci.yml"
    )


def tree_changes(root: Path, commit: str, head: str) -> tuple[str, ...] | None:
    """The files that differ between two commits, or None when git does not know one of them; the pair is asked once."""
    key = (str(root), commit, head)
    if key not in CHANGES:
        done = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "--ignore-submodules=none"]
            + ["-z", commit, head, "--"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode:
            return None
        CHANGES[key] = tuple(sorted(name for name in done.stdout.split("\0") if name))
    return CHANGES[key]


def committed_plan_folders(root: Path, head: str) -> set[Path]:
    """The folders of the regular plan files that the head commit holds (no symlink), so a local check and a pre-push snapshot of the same head agree; asked once for each head."""
    key = (str(root), head)
    if key not in PLAN_FOLDERS:
        done = subprocess.run(
            ["git", "ls-tree", "-r", "-z", head],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        entries = done.stdout.split("\0") if done.returncode == 0 else []
        PLAN_FOLDERS[key] = {
            Path(name).parent
            for mode_and_sha, _, name in (entry.partition("\t") for entry in entries)
            if mode_and_sha and not mode_and_sha.startswith("120000")
            if is_plan_path(Path(name))
        } - {Path(".")}
    return PLAN_FOLDERS[key]


def carry_changes(
    root: Path, record: Mapping[str, object], head: str
) -> list[str] | None:
    """The files that can change the screen and changed between the record's commit and the head; None when the record cannot carry: a dirty tree, a commit that is not a full id or that git does not know."""
    from update import COMMIT_ID

    taken = record.get("commit")
    if (
        record.get("dirty")
        or not isinstance(taken, str)
        or not COMMIT_ID.fullmatch(taken)
        or not COMMIT_ID.fullmatch(head)
    ):
        return None
    names = tree_changes(root, taken, head)
    if names is None:
        return None
    folders = (
        committed_plan_folders(root, head)
        if any(Path(name).suffix.lower() in CAPTURES for name in names)
        else set()
    )
    patterns = ui_patterns(root)
    return [name for name in names if not screen_neutral(name, patterns, folders)]


def capture_current(
    root: Path, record: Mapping[str, object], head: str, *, allow_dirty: bool = False
) -> bool:
    """Whether a capture record counts at the head: it was taken at the head (from a clean tree, or from any tree when allow_dirty), or at an earlier clean commit from which only files that cannot change the screen changed since. Every reader of a capture's commit asks this."""
    if record.get("commit") == head:
        return allow_dirty or not record.get("dirty")
    return carry_changes(root, record, head) == []


def not_current_reason(root: Path, record: Mapping[str, object], head: str) -> str:
    """The files behind a refusal of a capture of an earlier commit, or an empty text when the capture was not of a commit that could carry."""
    changed = carry_changes(root, record, head)
    if not changed:
        return ""
    named = ", ".join(changed[:3]) + (
        f" and {len(changed) - 3} more" if len(changed) > 3 else ""
    )
    return (
        f"; it was taken at an earlier commit ({str(record['commit'])[:12]}), and files that can change the screen changed since ({named}). "
        "A capture carries across commits that change only test files, plans and Hard Eng files"
    )
