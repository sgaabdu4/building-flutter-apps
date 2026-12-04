"""The CLAUDE files of a repository that setup must look at before it writes AGENTS.md."""

import subprocess
from pathlib import Path

NAMES = (":(glob)**/CLAUDE.md", ":(glob)**/CLAUDE.local.md")
NOT_THE_PROJECT = (
    ":(glob,exclude)**/node_modules/**",
    ":(glob,exclude)**/vendor/**",
    ":(glob,exclude)**/.venv/**",
    ":(glob,exclude)**/.dart_tool/**",
    ":(glob,exclude)**/build/**",
    ":(glob,exclude).agents/**",
    ":(glob,exclude).hard-eng/**",
)


def listed(root: Path, *kinds: str) -> list[str]:
    found = subprocess.check_output(
        ["git", "ls-files", "-z", *kinds, "--", *NAMES, *NOT_THE_PROJECT],
        cwd=root,
        text=True,
    )
    return [name for name in found.split("\0") if name]


def folder_of(name: str) -> str:
    return str(Path(name).parent)


def ignored_folders(root: Path, folders: set[str]) -> set[str]:
    """The folders of this list that Git ignores, each as it was given."""
    if not folders:
        return set()
    found = subprocess.run(
        ["git", "check-ignore", "-z", "--stdin"],
        cwd=root,
        input="\0".join(sorted(folders)),
        text=True,
        capture_output=True,
        check=False,
    )
    if found.returncode > 1:
        raise ValueError(
            f"Git cannot say which folders it ignores: {found.stderr.strip()}"
        )
    return set(found.stdout.split("\0")) & folders


def claude_files(root: Path) -> list[str]:
    """Every CLAUDE file that Git tracks or does not ignore, and each ignored one whose folder Git does not ignore. A package in an ignored cache folder ships its own CLAUDE.md, which is no rule of the project. A file that Git ignores by its own name still counts: Claude loads it with the project."""
    ignored = listed(root, "--others", "--ignored", "--exclude-standard")
    gone = ignored_folders(root, {folder_of(name) for name in ignored} - {"."})
    return listed(root, "--cached", "--others", "--exclude-standard") + [
        name for name in ignored if folder_of(name) not in gone
    ]
