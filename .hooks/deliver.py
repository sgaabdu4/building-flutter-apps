"""The commands that run no gates: adopt, bloat-audit, bug-audit, ci-usage, hot-paths, ui-library, text-walls, pr-text, gap-issue, challenge and ship."""

from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from pathlib import Path


def add_deliver_commands(add_parser: Callable[..., ArgumentParser]) -> None:
    add_parser("pre-push", help="Verify the actual commits being pushed")
    add_parser("adopt", help="Record old findings once as shrink-only debt")
    usage = add_parser(
        "ci-usage", help="Report billed GitHub Actions minutes by workflow and job"
    )
    usage.add_argument("--repo", help="owner/name; defaults to origin")
    usage.add_argument("--days", type=int, default=14)
    usage.add_argument(
        "--runs", type=int, help="Use the newest N runs instead of --days"
    )
    add_parser(
        "hot-paths",
        help="List known slow patterns in the named files, else the whole repository",
    ).add_argument("paths", nargs="*")
    mutating = add_parser(
        "mutation",
        help="Report changed lines whose tests miss small deliberate bugs",
    )
    mutating.add_argument("--base", required=True)
    mutating.add_argument("--seconds", type=float, help="Stop after this many seconds")
    mutating.add_argument(
        "--in-place",
        action="store_true",
        help="Mutate this checkout, which must be disposable, instead of a snapshot",
    )
    updating = add_parser(
        "update",
        help="Install the newest CI-verified Hard Eng revision and record the result",
    )
    updating.add_argument(
        "--apply", action="store_true", help="Run inside the supervising update process"
    )
    add_parser(
        "update-pr",
        help="Push the prepared Hard Eng update branch, open its PR and merge it once its checks pass; --no-merge prints the merge command instead",
    ).add_argument("--no-merge", dest="merge", action="store_false")
    challenging = add_parser(
        "challenge",
        help="Have another agent review this branch and record the result: a separate session of the harness when it can start one, else the local agent programs with --local",
    )
    challenging.add_argument(
        "--base", help="Git comparison base; defaults to the merge base"
    )
    challenging.add_argument(
        "--host",
        choices=("claude", "codex", "agy"),
        help="The running agent, only when it cannot be detected",
    )
    by_host = challenging.add_mutually_exclusive_group()
    by_host.add_argument(
        "--local",
        action="store_true",
        help="Use the local agent programs, when the harness cannot start a separate session for the review",
    )
    by_host.add_argument(
        "--task",
        metavar="TOKEN",
        help="In the reviewing session: print the review task",
    )
    by_host.add_argument(
        "--answer",
        metavar="TOKEN",
        help="In the reviewing session: hand in the review on standard input",
    )
    add_parser(
        "gap-issue", help="File a Hard Eng issue for a check it lacks"
    ).add_argument("text", help="the missing check, described generically")
    shipping = add_parser(
        "ship", help="Verify PR delivery or perform guarded shipping actions"
    )
    shipping.add_argument(
        "--plan", help="Task plan; optional only when `check` reports Size: small"
    )
    shipping.add_argument("--pr", required=True)
    shipping.add_argument(
        "--stage", choices=("ready", "merge", "delivered", "cleanup"), default="ready"
    )
    shipping.add_argument("--worktree", help="Task worktree in the same repository")
    shipping.add_argument("--merge-method", choices=("rebase",), default="rebase")


def _deliver_audit(root: Path, args: Namespace) -> int | None:
    if args.command == "bloat-audit":
        from bloat_audit import bloat_audit_command

        return bloat_audit_command(root, args.paths, args.limit, args.as_json)
    if args.command == "bug-audit":
        from bug_audit import bug_audit_command

        return bug_audit_command(root, args.since, args.limit, args.as_json)
    if args.command == "ci-usage":
        from ci_usage import ci_usage

        return ci_usage(root, args.repo, args.days, args.runs)
    if args.command == "hot-paths":
        from hot_paths import scan_all

        return scan_all(root, paths=args.paths)
    if args.command == "ui-library":
        from ui_library import write_index

        return write_index(root)
    if args.command == "env-config":
        from env_config import env_config_command

        return env_config_command(root)
    if args.command == "text-walls":
        from text_walls import walls_command

        return walls_command(root, args.paths, args.stdin)
    return None


def deliver(root: Path, args: Namespace, adopt: Callable[[], int]) -> int:
    if args.command == "adopt":
        return adopt()
    if (code := _deliver_audit(root, args)) is not None:
        return code
    if args.command == "pr-text":
        from pr_text import pr_text_command

        return pr_text_command(root, args.pr, args.body_file, args.base)
    if args.command == "gap-issue":
        from gap_issue import file_gap

        return file_gap(root, args.text)
    if args.command == "challenge":
        from challenge_host import host_review

        step = (args.local, args.task or "", args.answer or "")
        return host_review(root, args.base, args.host, step)
    from ship_actions import run
    from tool_setup import ensure_python_runtime

    ensure_python_runtime()
    return run(root, args.plan, args.pr, args.stage, args.worktree, args.merge_method)
