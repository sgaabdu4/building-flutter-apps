"""The shipped files that an update deletes when a release stops shipping them. Nothing is deleted through a link."""

from pathlib import Path


def reach(root: Path, name: str, retiring: set[str]) -> str:
    """How an update reaches a shipped path: `plain`, `retiring` when it sits behind an old link that this update removes, or `linked` behind any other link, whether or not that link leads anywhere."""
    from update import contained, retired_parent

    parent = retired_parent(root, name)
    if parent is not None:
        return (
            "retiring" if parent.relative_to(root).as_posix() in retiring else "linked"
        )
    return "plain" if contained(root, root / name) else "linked"


def dropped(
    root: Path, previous: Path, names: set[str], replace: bool, retiring: set[str]
) -> dict[str, None]:
    """The files to delete among the names that the installed release shipped and the new one does not. A file behind a link that this update already retires is left alone, since the link goes first. A file behind any other linked folder, or one that the project edited, stops the update."""
    files: dict[str, None] = {}
    for name in sorted(names):
        how = reach(root, name, retiring)
        if how == "retiring":
            continue
        if how == "linked":
            raise ValueError(
                f"{name} is reached through a linked folder; preserve it and ask before updating"
            )
        target = root / name
        if not target.exists():
            continue
        if not replace and (
            target.is_symlink() or target.read_bytes() != (previous / name).read_bytes()
        ):
            raise ValueError(
                f"Local scaffold edit in {name}; preserve it and ask before updating"
            )
        files[name] = None
    return files
