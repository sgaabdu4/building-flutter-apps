"""The passed ship record that the merge hook reads, and the merge method that the record names."""

import json
import subprocess
import time
from pathlib import Path
from typing import Protocol

METHODS = (("squashMergeAllowed", "squash"), ("mergeCommitAllowed", "merge"))
SETTING_NAMES = ("rebaseMergeAllowed", *(name for name, _ in METHODS))


class Pull(Protocol):
    @property
    def head_sha(self) -> str: ...
    @property
    def head_ref(self) -> str: ...
    @property
    def base_ref(self) -> str: ...
    @property
    def rebaseable(self) -> bool | None: ...
    @property
    def default_branch(self) -> str | None: ...


def is_release(pull: Pull, base: str) -> bool:
    """A release pull request merges the base branch itself into another branch."""
    return pull.head_ref == base and pull.base_ref != base


def _contains(root: Path, ancestor: str, commit: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", ancestor, commit],
            cwd=root,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _remote_tip(root: Path, branch: str) -> str | None:
    ref = "refs/remotes/origin/" + branch + "^{commit}"
    done = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", ref],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else None


def _carries_own_work(root: Path, pull: Pull, tip: str, base_tip: str) -> bool:
    """Whether a non-merge commit between the base and the head is not on the default branch."""
    span = base_tip + ".." + pull.head_sha
    done = subprocess.run(
        ["git", "rev-list", "--no-merges", span, "--not", tip],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode != 0 or bool(done.stdout.strip())


def base_before_merge(root: Path, head_sha: str, merge_sha: str | None) -> str | None:
    """The base tip that a merged pull request joined: the first parent of its merge commit, when the head is the second parent."""
    if not merge_sha:
        return None
    done = subprocess.run(
        ["git", "rev-list", "--parents", "-n", "1", merge_sha],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    parents = done.stdout.split()[1:]
    return parents[0] if len(parents) == 2 and parents[1] == head_sha else None


def is_join(root: Path, pull: Pull, default: str, before: str | None = None) -> bool:
    """The head holds the default branch's tip, which the base lacks, and adds no work of its own; `before` is the base tip before a merge; local refs, so fetch first."""
    tip = _remote_tip(root, default)
    base_tip = before or _remote_tip(root, pull.base_ref)
    return (
        tip is not None
        and base_tip is not None
        and _contains(root, tip, pull.head_sha)
        and not _contains(root, tip, base_tip)
        and not _carries_own_work(root, pull, tip, base_tip)
    )


def route(root: Path, pull: Pull, base: str, before: str | None = None) -> str | None:
    """release, hotfix or join when the pull request moves work between the base and the default branch; else None. After a merge, `before` is the base tip that it joined."""
    default = pull.default_branch
    if is_release(pull, base) and default in (None, pull.base_ref):
        return "release"
    if default is None or default == base:
        return None
    if pull.base_ref == default and pull.head_ref.startswith("hotfix/"):
        return "hotfix"
    if pull.base_ref == base and is_join(root, pull, default, before):
        return "join"
    return None


def base_matches(root: Path, pull: Pull, base: str) -> bool:
    return pull.base_ref == base or route(root, pull, base) is not None


def merge_method(root: Path, repository: str, pull: Pull, base: str) -> str:
    """rebase; a merge commit for a release or hotfix; join for a join, which needs its protection step; or the method a rebase-forbidding repository allows."""
    from shipping import ShippingError, merge_settings

    found = route(root, pull, base)
    if found is not None:
        return "join" if found == "join" else "merge"
    if pull.rebaseable is not False:
        return "rebase"
    try:
        allowed = merge_settings(root, repository, SETTING_NAMES)
    except ShippingError:
        return "rebase"
    if allowed.get("rebaseMergeAllowed") is False:
        for key, method in METHODS:
            if allowed.get(key) is True:
                return method
    return "rebase"


def record_ship(
    root: Path,
    number: int,
    head: str,
    method: str,
    delivery_target: str | None = None,
) -> None:
    """Write the record `ship ready` leaves for the merge hook: head, time, result and method."""
    path = subprocess.run(
        ["git", "rev-parse", "--git-path", "hard-eng/ship"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    folder = root / path
    folder.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "head": head,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "result": "passed",
        "method": method,
    }
    if delivery_target is not None:
        payload["delivery_target"] = delivery_target
    (folder / f"{number}.json").write_text(json.dumps(payload))


def forget_ship(root: Path, number: int) -> None:
    """Remove the record of an earlier `ship ready` before the review check can refuse this head."""
    path = subprocess.run(
        ["git", "rev-parse", "--git-path", "hard-eng/ship"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    (root / path / f"{number}.json").unlink(missing_ok=True)
