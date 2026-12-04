"""Publish the prepared Hard Eng update as its own pull request, merged once its checks pass."""

import fcntl
import json
import shlex
import subprocess
from pathlib import Path

from gate_config import SOURCE_FILE, JsonValue
from review_bypass import author_only_review_block
from shipping import ShippingError, _pr_url, gh, load_policy, merge_settings
from update_runner import (
    REPAIR_SUBJECT,
    UPDATE_BRANCH,
    UPDATE_COMMAND,
    branch_current,
    candidate_worktree,
    fetch_base,
    installed_revision,
    landed,
    last_result,
    lock_file,
    locked_update,
    revision_at,
    update_base,
    update_running,
)

FAILED = {
    "FAILURE",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "ERROR",
}
SKIPPED = {"SKIPPED", "NEUTRAL", "STALE"}
BODY = (
    "Prepared by Hard Eng. It merges once its checks pass, when update-pr is run "
    "again; a failing check is fixed on this branch before other shipping."
)
MERGE_METHODS = (
    ("rebaseMergeAllowed", "--rebase"),
    ("squashMergeAllowed", "--squash"),
    ("mergeCommitAllowed", "--merge"),
)
REPAIR_TITLE = "Repair the Hard Eng installation"


def merge_method(root: Path, url: str) -> str:
    owner, repository, _ = _pr_url(url)
    allowed = merge_settings(
        root, f"{owner}/{repository}", tuple(name for name, _ in MERGE_METHODS)
    )
    for name, flag in MERGE_METHODS:
        if allowed.get(name) is True:
            return flag
    raise ShippingError("the repository allows no merge method")


def open_pull(root: Path) -> dict[str, JsonValue] | None:
    rows = json.loads(
        gh(
            root,
            "pr",
            "list",
            "--head",
            UPDATE_BRANCH,
            "--state",
            "open",
            "--json",
            "url,title,statusCheckRollup,headRefOid,isCrossRepository,mergeStateStatus",
        )
    )
    if not isinstance(rows, list):
        raise ShippingError("update PR query must return a list")
    if not all(isinstance(row, dict) for row in rows):
        raise ShippingError("update PR must be an object")
    return next((row for row in rows if row.get("isCrossRepository") is False), None)


def run_key(entry: dict[str, JsonValue]) -> tuple[JsonValue, JsonValue]:
    return entry.get("workflowName"), entry.get("name")


def judged_runs(entries: list[dict[str, JsonValue]]) -> list[dict[str, JsonValue]]:
    """A cancelled run of a workflow check gives no verdict; another run of that check on this head commit gives it."""
    judged = {
        run_key(entry)
        for entry in entries
        if entry.get("workflowName")
        and entry.get("conclusion") not in {"CANCELLED", *SKIPPED}
    }
    return [
        entry
        for entry in entries
        if entry.get("conclusion") != "CANCELLED" or run_key(entry) not in judged
    ]


def check_state(pull: dict[str, JsonValue], required: list[str] | None = None) -> str:
    rollup = pull.get("statusCheckRollup")
    entries: list[dict[str, JsonValue]] = []
    for item in rollup if isinstance(rollup, list) else []:
        if isinstance(item, dict):
            entries.append(item)
    entries = judged_runs(entries)
    if any((e.get("conclusion") or e.get("state")) in FAILED for e in entries):
        return "failing"
    named = entries
    pending = not entries
    if required:
        named = [e for e in entries if (e.get("name") or e.get("context")) in required]
        pending = len({e.get("name") or e.get("context") for e in named}) < len(
            set(required)
        )
        if any((e.get("conclusion") or e.get("state")) in SKIPPED for e in named):
            return "failing"
    for entry in entries:
        outcome = entry.get("conclusion") or entry.get("state")
        if entry.get("status", "COMPLETED") != "COMPLETED" or outcome in {
            None,
            "",
            "PENDING",
            "EXPECTED",
        }:
            pending = True
    if not pending and not any(
        (e.get("conclusion") or e.get("state")) == "SUCCESS" for e in named
    ):
        return "pending"
    return "pending" if pending else "passing"


def branch_worktree(root: Path) -> Path | None:
    from ship_actions import worktrees

    for fields in worktrees(root):
        if fields.get("branch") == f"refs/heads/{UPDATE_BRANCH}":
            return Path(fields["worktree"])
    return None


def unfinished_update(root: Path, tip: str) -> bool:
    """Uncommitted edits in the update branch's worktree, or fixes beyond the update commit, are someone's work."""
    worktree = branch_worktree(root)
    if (
        worktree is not None
        and worktree.is_dir()
        and subprocess.check_output(
            ["git", "status", "--porcelain"], cwd=worktree, text=True
        )
    ):
        return True
    span = f"{tip}...refs/heads/{UPDATE_BRANCH}"
    ahead = subprocess.run(
        ["git", "rev-list", "--count", "--right-only", "--cherry-pick", span],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if ahead.returncode != 0 or int(ahead.stdout) <= 1:
        return False
    return not landed(root, tip, f"refs/heads/{UPDATE_BRANCH}")


def merged_update(root: Path, tip: str) -> bool:
    """The update branch holds nothing the base lacks, so it is left over from a merged update."""
    branch = f"refs/heads/{UPDATE_BRANCH}"
    ahead = git_lines(
        root,
        "rev-list",
        "--count",
        "--right-only",
        "--cherry-pick",
        f"{tip}...{branch}",
    )
    return ahead == ["0"] or landed(root, tip, branch)


LOAD_CHECK = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import debt
from gate_config import load_groups
try:
    load_groups(Path(sys.argv[2]))
    debt.load(Path(sys.argv[2]))
except (OSError, ValueError, TypeError, KeyError) as error:
    sys.exit(str(error))
"""


def load_refusal(tree: Path) -> str | None:
    from tool_setup import yaml_python

    result = subprocess.run(
        yaml_python("-I", "-c", LOAD_CHECK, str(tree / ".hooks"), str(tree)),
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode:
        shown = result.stderr.strip()
        if shown.startswith("Traceback"):
            shown = shown.splitlines()[-1]
        return shown or f"exit {result.returncode}"
    return None


def tip_refusal(root: Path) -> str | None:
    with candidate_worktree(root, f"refs/heads/{UPDATE_BRANCH}") as tip:
        return load_refusal(tip)


def fix_steps(root: Path) -> str:
    existing = branch_worktree(root)
    if existing is not None:
        where = f"in {existing}"
    else:
        path = root.parent / f"{root.name}-hard-eng-update"
        where = f"in its own worktree (`git worktree add {path} {UPDATE_BRANCH}`)"
    return (
        f"Fix its checks on branch {UPDATE_BRANCH} {where}, commit there, then run "
        f"`{UPDATE_COMMAND}` from that worktree to push the fix. Once it merges, the next update "
        "detaches that worktree when it is clean, so the branch can move."
    )


def next_step(root: Path) -> str:
    """What to do about a stale install before shipping, from the remote base and the update PR."""
    from forge import detect_forge

    is_gitlab = detect_forge(root) == "gitlab"
    try:
        base = update_base(root)
        landed = revision_at(root, fetch_base(root, base))
        if landed is not None and landed != installed_revision(root):
            return (
                f"The update is already on {base}: run `git fetch origin {base}` and rebase this "
                f"branch on origin/{base}, then continue."
            )
        if is_gitlab:
            from gitlab_tools import gitlab_mr_check_state, gitlab_open_mr

            mr = gitlab_open_mr(root, UPDATE_BRANCH)
            pull = {"url": mr.get("web_url"), "_mr": mr} if mr is not None else None
        else:
            pull = open_pull(root)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"The update PR could not be read ({error}); run `{UPDATE_COMMAND}`."
    if pull is None:
        return (
            f"No Hard Eng update PR is open: run `{UPDATE_COMMAND}`. It pushes {UPDATE_BRANCH}, "
            "opens the PR and merges it once its checks pass; no approval is needed. If the "
            f"merge request is denied, run `{UPDATE_COMMAND} --no-merge` and give the user "
            "the merge command it prints once the checks pass."
        )
    if is_gitlab:
        from gitlab_tools import gitlab_mr_check_state

        mr_obj = pull["_mr"]
        failing = (
            isinstance(mr_obj, dict)
            and gitlab_mr_check_state(root, mr_obj) == "failing"
        )
    else:
        failing = check_state(pull) == "failing"
    if failing:
        return f"The Hard Eng update PR {pull.get('url')} is failing: fix it first. {fix_steps(root)}"
    return (
        f"The Hard Eng update PR {pull.get('url')} merges once its checks pass: wait for them, run "
        f"`{UPDATE_COMMAND}` to merge it, then rebase this branch on origin/{base}."
    )


def git_lines(root: Path, *args: str) -> list[str] | None:
    done = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    )
    return done.stdout.splitlines() if done.returncode == 0 else None


def pushes_to_fetch_url(root: Path) -> bool:
    """Whether every push of origin goes to the one URL that a fetch of origin reads."""
    destinations = git_lines(root, "remote", "get-url", "--all", "--push", "origin")
    return bool(destinations) and destinations == git_lines(
        root, "remote", "get-url", "origin"
    )


def generated_commits(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Each commit's subject and changed files from one `git log --name-only` listing."""
    commits = []
    for chunk in "\n".join(lines).split("\x01")[1:]:
        header, _, names = chunk.partition("\n")
        commits.append((header.partition("\x1f")[2], names.splitlines()))
    return commits


def replaceable_remote(root: Path, base: str) -> tuple[str | None, bool]:
    """The remote update tip to lease against (None after refusing to overwrite someone's fix), and whether a fetch just read it."""
    tracking = f"+refs/heads/{UPDATE_BRANCH}:refs/remotes/origin/{UPDATE_BRANCH}"
    fetched = subprocess.run(
        ["git", "fetch", "--quiet", "origin", tracking], cwd=root, check=False
    )
    remote = f"refs/remotes/origin/{UPDATE_BRANCH}"
    if (
        fetched.returncode
        and git_lines(root, "ls-remote", "--heads", "origin", UPDATE_BRANCH) == []
    ):
        git_lines(root, "update-ref", "-d", remote)
        return "", False
    lease = update_lease(root, base, remote)
    return lease, fetched.returncode == 0


def update_lease(root: Path, base: str, remote: str) -> str | None:
    tip = git_lines(root, "rev-parse", "--verify", "--quiet", remote)
    if not tip:
        return ""
    if (
        git_lines(root, "merge-base", "--is-ancestor", tip[0], UPDATE_BRANCH)
        is not None
    ):
        return tip[0]
    commits = git_lines(
        root,
        "log",
        "--format=%x01%H%x1f%s",
        "--name-only",
        "--cherry-pick",
        "--right-only",
        "--no-merges",
        f"origin/{base}...{remote}",
    )
    if commits is not None and all(
        SOURCE_FILE in files or subject == REPAIR_SUBJECT
        for subject, files in generated_commits(commits)
    ):
        from update import revision_follows

        theirs = revision_at(root, remote)
        ours = revision_at(root, f"refs/heads/{UPDATE_BRANCH}")
        if theirs and ours and revision_follows(theirs, ours):
            print(
                f"origin/{UPDATE_BRANCH} holds a newer Hard Eng update than this branch, so it was "
                f"not replaced. Run `{UPDATE_COMMAND}` after `git fetch origin {UPDATE_BRANCH}` "
                "to rebuild this branch from the newer release."
            )
            return None
        return tip[0]
    if landed(root, f"origin/{base}", remote):
        return tip[0]
    print(
        f"origin/{UPDATE_BRANCH} holds commits that are not generated update commits, so it was "
        f"not replaced. Update the branch from the remote first: `git fetch origin {UPDATE_BRANCH}`, "
        f"put those commits on {UPDATE_BRANCH}, then run `{UPDATE_COMMAND}` again."
    )
    return None


def push_lease(root: Path, base: str, check_tip: bool) -> tuple[str | None, bool]:
    if check_tip and (refusal := tip_refusal(root)) is not None:
        print(
            f"The new release cannot load the checks of this project on {UPDATE_BRANCH}: "
            f"{refusal}. {fix_steps(root)}"
        )
        return None, False
    return replaceable_remote(root, base)


def settle(
    root: Path,
    url: str,
    head: str,
    state: str,
    merge: bool,
    pull: dict[str, JsonValue] | None,
) -> int:
    print(f"Hard Eng update PR {url}: checks {state}.")
    if state == "failing":
        print(fix_steps(root))
        return 1
    if state != "passing":
        option = "" if merge else " --no-merge"
        print(
            f"Not merged yet. Run `{UPDATE_COMMAND}{option}` again once the checks pass."
        )
        return 0
    waiting = "--auto"
    if (pull or {}).get("mergeStateStatus") == "BLOCKED":
        problem = author_only_review_block(root, url, head)
        if problem is None:
            waiting = "--admin"
        else:
            print(f"Auto-merge waits for the PR's merge rules: {problem}.")
    merging = ["pr", "merge", url, waiting, merge_method(root, url)]
    merging += ["--match-head-commit", head]
    if not merge:
        print(
            f"Not merged (--no-merge); ask the user to merge it with "
            f"`{shlex.join(['gh', *merging])}`."
        )
        return 0
    gh(root, *merging)
    print(f"Merge requested for {head[:12]}.")
    return 0


def wait_for_running_update(root: Path) -> None:
    if not update_running(root):
        return
    print("Waiting for the running Hard Eng update to finish.", flush=True)
    with lock_file(root).open() as handle:
        fcntl.flock(handle, fcntl.LOCK_SH)


def push_lines(root: Path, expected: str) -> tuple[bool, bool]:
    """Push the update branch, showing each line as it comes; say whether it passed and whether the pre-push check named a signal stop."""
    from ship_actions import STOP_MARK

    push = subprocess.Popen(
        ["git", "push", expected, "origin", UPDATE_BRANCH],
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    stopped = False
    for line in push.stdout or ():
        print(line, end="", flush=True)
        stopped = stopped or STOP_MARK in line
    return push.wait() == 0, stopped


def failed_push(stopped: bool) -> int:
    """Say what a failed push of the update branch means; a stop by a signal is no fault."""
    if stopped:
        print(
            f"The push of {UPDATE_BRANCH} was stopped by a signal. The stop is not a "
            "fault in the project. Fix any other failure printed above, then run "
            f"`{UPDATE_COMMAND}` again."
        )
        return 1
    print(
        f"The push of {UPDATE_BRANCH} failed; the lines above give the reason. "
        "If the output says the check was stopped before it finished, the stop is "
        "not a fault, and neither is a gate that the stop ended: fix any other "
        f"failure printed above, then run `{UPDATE_COMMAND}` again. If a failing "
        "check is printed above with no stop line, the new release found a fault "
        f"in this project: fix it on the branch {UPDATE_BRANCH} in its own "
        f"worktree, as its own commit, then run `{UPDATE_COMMAND}` again. If no "
        "failing check is printed, the project is not at fault: run "
        f"`{UPDATE_COMMAND}` again."
    )
    return 1


def publish(root: Path, merge: bool = True) -> int:
    wait_for_running_update(root)
    base = update_base(root)
    tip = fetch_base(root, base)
    current = revision_at(root, tip)
    revision = revision_at(root, f"refs/heads/{UPDATE_BRANCH}")
    if (
        revision is None
        or (revision == current and merged_update(root, tip))
        or (
            revision != current
            and not unfinished_update(root, tip)
            and not branch_current(root, tip)
        )
    ):
        outcome = locked_update(root)
        print(outcome)
        if outcome.startswith("Hard Eng update failed"):
            return 1
        revision = revision_at(root, f"refs/heads/{UPDATE_BRANCH}")
        if revision is not None and not (
            unfinished_update(root, tip) or branch_current(root, tip)
        ):
            revision = None
    branch = f"refs/heads/{UPDATE_BRANCH}"
    subjects = git_lines(
        root, "log", "--format=%s", "--right-only", "--cherry-pick", f"{tip}...{branch}"
    )
    # A merged repair is neither built on the current base nor still open.
    repair = (
        revision == current
        and REPAIR_SUBJECT in (subjects or [])
        and not landed(root, tip, branch)
        and (
            git_lines(root, "merge-base", "--is-ancestor", tip, branch) is not None
            or _has_open_update(root, base)
        )
    )
    if revision is None or (revision == current and not repair):
        print(
            f"Nothing to publish: Hard Eng is current on {base}. Last update result: {last_result(root)}"
        )
        return 0
    lease, fetched = push_lease(root, base, revision != current)
    if lease is None:
        return 1
    if not (
        fetched
        and [lease] == git_lines(root, "rev-parse", branch)
        and pushes_to_fetch_url(root)
    ):
        expected = f"--force-with-lease=refs/heads/{UPDATE_BRANCH}:{lease}"
        pushed_ok, stopped = push_lines(root, expected)
        if not pushed_ok:
            return failed_push(stopped)
    title = REPAIR_TITLE if repair else f"Update Hard Eng to {revision[:12]}"
    return _publish_pull_request(root, base, title, merge)


def _has_open_update(root: Path, base: str) -> bool:
    from forge import detect_forge

    if detect_forge(root) == "gitlab":
        from gitlab_tools import gitlab_open_mr

        return gitlab_open_mr(root, UPDATE_BRANCH, base) is not None
    return open_pull(root) is not None


def _publish_pull_request(root: Path, base: str, title: str, merge: bool) -> int:
    from forge import detect_forge

    if detect_forge(root) == "gitlab":
        from gitlab_tools import gitlab_publish_mr

        return gitlab_publish_mr(
            root,
            base,
            UPDATE_BRANCH,
            title,
            BODY,
            merge,
            fix_steps(root),
            UPDATE_COMMAND,
        )
    pull = open_pull(root)
    if pull is None:
        created = gh(
            root,
            "pr",
            "create",
            "--base",
            base,
            "--head",
            UPDATE_BRANCH,
            "--title",
            title,
            "--body",
            BODY,
        )
        url = created.strip().splitlines()[-1]
    else:
        url = str(pull["url"])
        if pull.get("title") != title:
            gh(root, "pr", "edit", url, "--title", title)
    head = (git_lines(root, "rev-parse", f"refs/heads/{UPDATE_BRANCH}") or [""])[0]
    pull = open_pull(root)
    policy = load_policy(root, required=False)
    state = (
        check_state(pull, policy["checks"] if policy else None) if pull else "pending"
    )
    if pull is not None and pull.get("headRefOid") != head:
        state = "pending"
    return settle(root, url, head, state, merge, pull)
