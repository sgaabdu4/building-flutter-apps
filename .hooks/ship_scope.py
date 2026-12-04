"""The plan and the delivery target that a shipment is judged against."""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

from gate_config import JsonValue
from ship_record import SETTING_NAMES
from shipping import (
    _THREADS_QUERY,
    Delivery,
    ShippingError,
    ShippingPolicy,
    _compare,
    _complete_nodes,
    _graphql_pull,
    _pull,
    _PullRequest,
    _stage_checks,
    load_policy,
    merge_settings,
)


def rebase_step(base: str) -> str:
    return (
        f"GitHub cannot rebase this PR onto {base}, so nothing was merged. "
        f"Rebase the branch on origin/{base} and push it with --force-with-lease. "
        "If GitHub still cannot rebase it, cut its commits (HE-PR-COMMITS). "
        "Then wait for the checks and run ship again."
    )


def _stale_rebase_report(root: Path, repository: str, base: str, head: str) -> bool:
    """True when the branch is current with base and has no merge commit."""
    try:
        comparison = _compare(root, repository, base, head)
    except ShippingError:
        return False
    commits = comparison.get("commits")
    return (
        type(comparison.get("behind_by")) is int
        and comparison["behind_by"] == 0
        and isinstance(commits, list)
        and comparison.get("total_commits") == len(commits)
        and all(
            isinstance(commit, dict)
            and isinstance(commit.get("parents"), list)
            and len(commit["parents"]) <= 1
            for commit in commits
        )
    )


def rebase_problem(root: Path, repository: str, base: str, head: str) -> str | None:
    """Why a PR GitHub cannot rebase is refused; None when the repository allows another method."""
    try:
        allowed = merge_settings(root, repository, SETTING_NAMES)
    except ShippingError:
        return rebase_step(base)
    if allowed.get("rebaseMergeAllowed") is not False:
        if _stale_rebase_report(root, repository, base, head):
            return (
                f"GitHub reports that it cannot rebase this PR onto {base}, but the "
                f"branch is current with {base} and has no merge commit, so that "
                "report can be stale. Close the pull request and open it again, wait "
                "for the checks, then run ship again. If GitHub still cannot rebase "
                "it, cut its commits (HE-PR-COMMITS)."
            )
        return rebase_step(base)
    if any(allowed.get(name) is True for name in SETTING_NAMES[1:]):
        return None
    return (
        "This repository does not allow rebase merges, and Hard Eng merges by "
        "rebase only, so nothing was merged. Allow rebase merges in the "
        "repository settings, then run ship again."
    )


DELIVERY_TARGET_LINE = re.compile(
    r"(?im)^\s*(?:[-*+]\s+)?Delivery target:\s*(PR|Merge|Deploy)\s*$"
)
ONE_TARGET = (
    "Verification needs one Delivery target: PR, Merge or Deploy, alone on its line"
)


def plan_target(root: Path, plan: Path) -> tuple[Path, str]:
    resolved_root = root.resolve()
    resolved_plan = plan.resolve()
    if not resolved_plan.is_relative_to(resolved_root):
        raise ShippingError("shipping plan must be inside the repository")
    if not resolved_plan.is_file():
        raise ShippingError(
            "shipping plan not found in this checkout; check out the PR's head branch"
        )
    try:
        from plans import plan_sections, validate_plan

        if validate_plan(resolved_plan) != "Complete":
            raise ShippingError("shipping requires a Complete plan")
        from plan_controls import plan_root, tracked_problem

        if problem := tracked_problem(
            resolved_plan.read_text(), plan_root(resolved_plan)
        ):
            raise ShippingError(problem)
        sections = plan_sections(resolved_plan.read_text())
    except ShippingError:
        raise
    except (OSError, UnicodeError, ValueError) as error:
        raise ShippingError(
            "shipping plan failed native Complete validation"
        ) from error
    targets = DELIVERY_TARGET_LINE.findall(sections["Verification"])
    if len(targets) != 1:
        raise ShippingError(ONE_TARGET)
    return resolved_plan, targets[0]


def target_problem(target: str, delivery: list[Delivery]) -> str | None:
    if target.lower() == "deploy" and not delivery:
        return "Deploy target requires configured delivery checks"
    if target.lower() == "merge" and delivery:
        return "configured delivery checks need Delivery target: Deploy"
    return None


def plan_target_problem(root: Path, verification: str) -> str | None:
    """Why the delivery target in a plan's Verification does not fit the shipping policy."""
    targets = DELIVERY_TARGET_LINE.findall(verification)
    if len(targets) != 1:
        return ONE_TARGET
    policy = load_policy(root)
    return None if policy is None else target_problem(targets[0], policy["delivery"])


def delivery_scope(
    root: Path, plan: Path | None, delivery: list[Delivery]
) -> tuple[Path | None, str]:
    if plan is not None:
        return plan_target(root, plan)
    from change_size import size_verdict

    small, reason = size_verdict(root)
    if not small:
        raise ShippingError(f"a big change needs a plan: {reason}")
    return None, "Deploy" if delivery else "Merge"


def plan_scope(
    root: Path,
    plan: Path | None,
    policy: ShippingPolicy,
    identity: tuple[str, str, int],
) -> tuple[Path | None, str]:
    """The plan and delivery target; a release, hotfix or join needs no plan even when the branch is big."""
    from ship_record import route

    try:
        return delivery_scope(root, plan, policy["delivery"])
    except ShippingError:
        found = route(root, _pull(root, *identity), policy["base"])
        if plan is not None or found not in ("release", "join"):
            raise
        return None, "Deploy" if policy["delivery"] else "Merge"


def plan_in(
    root: Path, base_sha: str | None, head_sha: str, files: list[dict[str, JsonValue]]
) -> str | None:
    """The first plan that the PR adds or edits; a change that needed a plan changes one. A plan that only repoints test names or changes its layout is no such plan."""
    from change_size import held_text
    from plan_tests import plan_item_unchanged
    from plans import is_plan_path

    def _read_before(old_name: str) -> str | None:
        return held_text(root, base_sha, old_name) if base_sha else None

    read_before = _read_before if base_sha else None
    for item in files:
        name = cast(str, item["filename"])
        if item.get("status") == "removed" or not is_plan_path(Path(name)):
            continue
        after = held_text(root, head_sha, name)
        if after is None or not plan_item_unchanged(item, after, read_before):
            return name
    return None


def delivered_files(
    root: Path,
    pull: _PullRequest,
    identity: tuple[str, str, int],
    policy: ShippingPolicy,
    plan: Path | None,
    stage: str,
) -> list[dict[str, JsonValue]]:
    """The files of the PR when screens need them or the delivered stage has no plan; a delivered stage with no `--plan` for an ordinary PR that changed a plan is refused."""
    from ship_record import base_before_merge, route
    from ui_proof import changed_files

    before = base_before_merge(root, pull.head_sha, pull.merge_commit_sha)
    unplanned = (
        stage == "delivered"
        and plan is None
        and route(root, pull, policy["base"], before) is None
    )
    if not (policy["ui_paths"] or unplanned):
        return []
    files = changed_files(root, *identity)
    if unplanned and (named := plan_in(root, pull.base_sha, pull.head_sha, files)):
        raise ShippingError(
            f"--plan is missing: this PR changed {named}; pass --plan {named}"
        )
    return files


def ready_threads_and_text(
    root: Path,
    pull: _PullRequest,
    identity: tuple[str, str, int],
    found: str | None,
    needs_rebase_check: bool,
) -> None:
    from change_size import commits_problem
    from pr_text import body_problem, ready_problem

    threads = _complete_nodes(
        _graphql_pull(root, *identity, _THREADS_QUERY)[1].get("reviewThreads")
    )
    if threads is None or any(node.get("isResolved") is not True for node in threads):
        raise ShippingError("a review conversation is unresolved or uncounted")
    if problem := (
        ready_problem(pull, root, identity[2])
        or body_problem(pull.body)
        or (None if found in ("release", "join") else commits_problem(pull.commits))
        or (
            rebase_problem(root, "/".join(identity[:2]), pull.base_ref, pull.head_sha)
            if needs_rebase_check
            else None
        )
    ):
        raise ShippingError(problem)


def run_parallel_when(
    parallel: bool, background: Callable[[], None], foreground: Callable[[], None]
) -> None:
    """Run `background` alongside `foreground` when `parallel`, else after it."""
    if not parallel:
        foreground()
        background()
        return
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(background)
        foreground()
        job.result()


def _ui_evidence(
    root: Path,
    pull: _PullRequest,
    files: list[dict[str, JsonValue]],
    policy: ShippingPolicy,
    plan: Path | None,
    merged: str | None,
) -> None:
    from ui_proof import check_attachment, ui_evidence

    try:
        ui_evidence(
            root, pull, files, policy["ui_paths"], plan, check_attachment, merged
        )
    except ValueError as error:
        raise ShippingError(str(error)) from error


def verify_stage_files_and_checks(
    root: Path,
    pull: _PullRequest,
    identity: tuple[str, str, int],
    policy: ShippingPolicy,
    plan: Path | None,
    stage: str,
    repository: str,
    revision: str,
    merged_sha: str | None,
) -> None:
    """Verify delivered files and UI evidence before reading required CI checks."""
    files = delivered_files(root, pull, identity, policy, plan, stage)
    if policy["ui_paths"]:
        _ui_evidence(root, pull, files, policy, plan, merged_sha)
    _stage_checks(root, repository, revision, policy, stage, pull.base_ref)
