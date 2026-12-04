"""A `challenge` review that a session of the host harness runs: Hard Eng asks the working session first, a separate session takes the task from here and hands its answer in here, so the working session writes neither the task nor the result."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import posixpath
import secrets
import shlex
import subprocess
from typing import TYPE_CHECKING
from urllib.parse import unquote

from challenge import (
    RESETS,
    VERDICTS,
    announce,
    challenge,
    covered_point,
    git_text,
    host_for,
    prompt_for,
    save,
    say_fix,
    store,
)
from plans import default_branch_point

if TYPE_CHECKING:
    from pathlib import Path

SESSION_MARKS = {
    "CLAUDE_CODE_SESSION_ID": "claude",
    "CODEX_THREAD_ID": "codex",
    "ANTIGRAVITY_CONVERSATION_ID": "agy",
}
VIA = "host session"
SAME_AGENT = "the harness started a session of the same agent"
COMMAND = "python3 .hooks/hard-eng.py challenge"
ASK = (
    "Independent review at {revision}: open, no review yet. {state}\n"
    "Can your harness start a new session on another agent or model, with no part of "
    "this conversation? A subagent inside this session does not count: it has this "
    "session's id and gets no task.\n"
    "Yes: start one, and give it this one line and nothing more:\n"
    "\n"
    "    {line}\n"
    "\n"
    "For you, not for that session:\n"
    "- Give it the model and effort of the `reasoning` role in `.agents/models.json`, "
    "when your harness lets you choose.\n"
    "- It writes the review record, so it needs write access to {folder}.\n"
    "- Until it has ended, leave this checkout as it is: its files, its commit, and "
    "the branch it is on. Other checkouts and branches are free.\n"
    "- Then run `{command}` again for the result. Each later round takes a new line "
    "and a new session.\n"
    "No, or that session cannot run: run `{command} --local`. It uses the local agent "
    "programs.\n"
    "This command ends with code 1 while the review is open. That is no fault of the "
    "command."
)
WAIT = (
    "Independent review at {revision}: open. A {agent} session took the task and has "
    "not handed in.\n"
    "Wait until that session has ended, and leave this checkout as it is. Then run "
    "`{command}` again for the result. Start no second session while that one runs.\n"
    "It ended and handed in nothing: give a new session the same line and nothing more:\n"
    "\n"
    "    {line}\n"
    "\n"
    "To drop this request and use the local agent programs: `{command} --local`.\n"
    "This command ends with code 1 while the review is open. That is no fault of the "
    "command."
)
LINE = "In {root}, run `{command} --task {token}` and do what it prints."
NOT_TAKEN = "No session has taken the task yet."
NOT_ACCEPTED = "The last review by a host session was not accepted: {closed}. "
HAND_IN = (
    "\n\nHand in your review yourself; the session that asked must not pass it on. The "
    "rule above against `.hooks/hard-eng.py` commands has this one exception. Put your "
    "whole review on standard input, with the VERDICT line last:\n"
    "(cd {root} && {command} --answer {token}) <<'HARD_ENG_REVIEW'\n"
    "<your review>\n"
    "HARD_ENG_REVIEW\n"
    "Leave this checkout as it is while you review: change no file, add no file, make "
    "no commit and stay on this branch. Run nothing that writes into it. The answer is "
    "not accepted when the checkout is not as it was when you took this task. The "
    "review record that the two commands of this task write lies under `.git` and is "
    "no change to the checkout.\n"
    "A refused command says what to do next: hand in again, or give its message as "
    "your result and stop."
)
STOP = "Give this message to the session that asked, and stop; start no review yourself"
CHANGED = (
    "this checkout changed during the review (a file, a new file, a commit or the "
    "branch it is on); it must stay as it is while a host session reviews"
)


def refusal(text: str) -> ValueError:
    """What a reviewing session is told when a step is refused: the reason, and that it stops."""
    return ValueError(f"challenge: {text}. {STOP}")


def session_marks() -> dict[str, str]:
    """The session ids that the agent programs give their commands; a subagent inside one session has the ids of that session."""
    return {name: os.environ[name] for name in SESSION_MARKS if os.environ.get(name)}


def snapshot(root: Path) -> str:
    """One digest of this checkout: its commit, its branch, and its changed and new files. Other branches are left out, because other sessions work on them in their own checkouts."""
    parts = [
        git_text(root, "rev-parse", "HEAD"),
        git_text(root, "rev-parse", "--abbrev-ref", "HEAD"),
        git_text(root, "status", "--porcelain", "--untracked-files=all"),
    ]
    return hashlib.sha256("\n\0".join(parts).encode()).hexdigest()


def request_file(root: Path, revision: str) -> Path:
    return store(root, revision).with_suffix(".ask.json")


def requests(root: Path) -> list[tuple[Path, dict[str, object]]]:
    folder = store(root, "x").parent
    found = []
    for path in sorted(folder.glob("*.ask.json")) if folder.is_dir() else []:
        asked = json.loads(path.read_text())
        if isinstance(asked, dict):
            found.append((path, asked))
    return found


def open_request(root: Path, token: str) -> tuple[Path, dict[str, object]]:
    for path, asked in requests(root):
        if asked.get("token") == token:
            if closed := asked.get("closed"):
                raise refusal(f"this request is closed: {closed}")
            return path, asked
    raise refusal("no open request has this token")


def not_ready(
    root: Path, base: str | None, point: tuple[str | None, str | None]
) -> str:
    start, covers = point
    if base is not None and covers is None:
        return (
            f"--base {base} has no completed independent review; run it without --base"
        )
    if (start or default_branch_point(root)) is None:
        return "the branch point with the default branch cannot be found; pass --base"
    if git_text(root, "status", "--porcelain", "--untracked-files=all"):
        return (
            "this checkout has changed or new files, and a host session reviews a "
            "checkout that stays as it is; commit them, remove them or have Git ignore "
            f"them first, or run `{COMMAND} --local`"
        )
    return ""


def own_requests(root: Path) -> list[tuple[Path, dict[str, object]]]:
    """The requests that this session made in this checkout, for any revision."""
    mine = (str(root), session_marks())
    return [
        (path, asked)
        for path, asked in requests(root)
        if (asked.get("root"), asked.get("asker")) == mine
    ]


def not_accepted(root: Path) -> str:
    """What to tell the working session about a review of its own that was handed in and refused."""
    return "".join(
        NOT_ACCEPTED.format(closed=asked["closed"])
        for _, asked in own_requests(root)
        if asked.get("closed")
    )


def request_for(
    root: Path,
    revision: str,
    point: tuple[str | None, str | None],
    host: str,
    based: bool,
) -> tuple[str, str, str]:
    """The token of this session's open request for this revision, a new one when there is none; the agent of the session that took it; and a note about a review that was refused. Asking again never ends a review that is running; only another `--base` starts a new request."""
    path = request_file(root, revision)
    for other, asked in own_requests(root):
        same_start = not based or asked.get("start") == point[0]
        if other == path and same_start and not asked.get("closed"):
            taker = asked.get("reviewer")
            agent = (
                reviewer_of(taker, session_marks()) if isinstance(taker, dict) else ""
            )
            return str(asked["token"]), agent, ""
    note = not_accepted(root)
    for other, _ in own_requests(root):
        other.unlink()
    token = secrets.token_hex(8)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "token": token,
                "revision": revision,
                "root": str(root),
                "start": point[0],
                "covers": point[1],
                "host": host,
                "asker": session_marks(),
            }
        )
    )
    return token, "", note


def finished(root: Path, revision: str) -> dict[str, str]:
    """The completed review of this revision that covers the whole branch, or nothing."""
    done = store(root, revision).with_suffix(".json")
    record = json.loads(done.read_text()) if done.is_file() else {}
    point = default_branch_point(root)
    whole = point is None or record.get("covers") == point
    complete = record and not record["outcome"].startswith("not done")
    return record if complete and whole else {}


REVIEW_INPUTS = frozenset(
    {
        "docs/requirements.md",
        ".agents/models.json",
        ".hooks/challenge.py",
        ".hooks/challenge_host.py",
        ".hooks/models.py",
        ".gitlab-ci.yml",
        ".husky/pre-push",
    }
)
REVIEW_FOLDERS = (
    ".agents/skills/code-review/",
    ".claude/skills/code-review/",
    ".claude/rules/",
    ".github/workflows/",
)
REVIEW_REFERENCES = ".agents/skills/code-review/references/*.md"
HARD_ENG_ENTRY = ".hooks/hard-eng.py"
MESSAGES = "--format=%B%x00"
SUBMODULES = "--ignore-submodules=none"
RAW_DIFF = ("diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", SUBMODULES)


def linked_files(root: Path, point: str) -> set[str]:
    """The files that the rule files and the code-review references link to, read at the branch point."""
    import rule_files
    import update

    try:
        listing = git_text(
            root,
            "grep",
            "-I",
            "--no-color",
            "-n",
            "-e",
            "",
            point,
            "--",
            *sorted(update.RULE_FILES),
            REVIEW_REFERENCES,
        )
    except subprocess.CalledProcessError:
        return set()
    texts: dict[str, list[str]] = {}
    for row in listing.splitlines():
        name, _, text = row[len(point) + 1 :].split(":", 2)
        texts.setdefault(name, []).append(text)
    linked: set[str] = set()
    for name, lines in texts.items():
        for _, line in rule_files.prose_lines("\n".join(lines)):
            for target in rule_files.link_targets(line):
                if not rule_files.ELSEWHERE.match(target):
                    path = unquote(target).partition("#")[0]
                    linked.add(
                        posixpath.normpath(
                            posixpath.join(posixpath.dirname(name), path)
                        )
                    )
    return linked


def reads_review(name: str, linked: set[str]) -> bool:
    import agent_hooks
    import update

    kept = {*agent_hooks.HOOK_FILES.values(), agent_hooks.CODEX_RULES_FILE}
    return (
        name in REVIEW_INPUTS | update.RULE_FILES | kept | {HARD_ENG_ENTRY}
        or name.startswith(REVIEW_FOLDERS)
        or any(
            name == target or name.startswith(target.rstrip("/") + "/")
            for target in linked
        )
    )


def carry_source(root: Path, revision: str) -> tuple[str, dict[str, str]]:
    """The newest completed review of this branch since it was made, as its commit and record, when it is clean and of an earlier head; else nothing."""
    try:
        branch = git_text(root, "symbolic-ref", "--short", "-q", "HEAD")
        entries = git_text(
            root, "reflog", "--format=%H%x00%gs", f"refs/heads/{branch}"
        ).splitlines()
    except subprocess.CalledProcessError:
        return "", {}
    for entry in entries:
        commit, _, subject = entry.partition("\0")
        if subject.startswith(RESETS):
            break
        done = store(root, commit).with_suffix(".json")
        record = json.loads(done.read_text()) if done.is_file() else {}
        if record and not record["outcome"].startswith("not done"):
            clean = commit != revision and record["outcome"] == "clean"
            return (commit, record) if clean else ("", {})
    return "", {}


def same_change(root: Path, old: tuple[str, str], new: tuple[str, str]) -> bool:
    """Whether the change from one point to one head is, file for file and blob for blob, the change from the other, with the same commit messages."""
    (before, first), (after, second) = old, new
    return git_text(root, *RAW_DIFF, before, first) == git_text(
        root, *RAW_DIFF, after, second
    ) and git_text(root, "log", MESSAGES, f"{before}..{first}") == git_text(
        root, "log", MESSAGES, f"{after}..{second}"
    )


def only_hard_eng_files(root: Path, old: str, point: str) -> bool:
    """Whether a verified Hard Eng update, and nothing else, brought in what the base gained since `old`, with no file among it that the review read, and no CI or hook file."""
    import update

    listing = git_text(
        root, "diff", "--name-only", "--no-renames", SUBMODULES, "-z", old, point
    )
    names = {name for name in listing.split("\0") if name}
    found = update.recorded_revisions(root, old)
    if not names or found is None or found[0] == found[1]:
        return False
    linked = linked_files(root, point)
    if any(reads_review(name, linked) for name in names):
        return False
    return update.proven_installed(root, old, names, *found) == names


def carried(root: Path, revision: str) -> dict[str, str]:
    """A clean review of an earlier head of this branch, set to this head, when a verified Hard Eng update, and nothing else, came in with the new base; written as this head's record, so each reader finds it."""
    head, record = carry_source(root, revision)
    point = default_branch_point(root)
    old = record.get("covers")
    if not (head and point and isinstance(old, str) and old != point):
        return {}
    if git_text(root, "status", "--porcelain", "--untracked-files=all"):
        return {}
    try:
        git_text(root, "merge-base", "--is-ancestor", old, point)
        if not (
            same_change(root, (old, head), (point, revision))
            and only_hard_eng_files(root, old, point)
        ):
            return {}
    except subprocess.CalledProcessError:
        return {}
    found = {**record, "revision": revision, "covers": point, "carried_from": head}
    store(root, revision).with_suffix(".json").write_text(json.dumps(found))
    return found


def reviews_here(root: Path, revision: str) -> bool:
    """Whether this session took the open request for this revision, so it asks for no review of it."""
    path = request_file(root, revision)
    asked = json.loads(path.read_text()) if path.is_file() else {}
    return bool(session_marks()) and asked.get("reviewer") == session_marks()


def own_request(root: Path, revision: str, base: str | None) -> dict[str, object]:
    """This session's request for this revision, open or refused, when it asks with no `--base`; it answers before an older review of the revision does."""
    path = request_file(root, revision)
    mine = [asked for other, asked in own_requests(root) if other == path]
    return mine[0] if mine and base is None else {}


def asked_point(asked: dict[str, object]) -> tuple[str | None, str | None]:
    start, covers = asked.get("start"), asked.get("covers")
    return (
        start if isinstance(start, str) else None,
        covers if isinstance(covers, str) else None,
    )


def shown(root: Path, revision: str) -> bool:
    """Print the completed review of the whole branch at this revision, when there is one."""
    if record := finished(root, revision) or carried(root, revision):
        announce(
            record["reviewer"],
            revision,
            (record["outcome"], record["output"]),
            record.get("fresh", ""),
            record.get("via", ""),
        )
        if source := record.get("carried_from"):
            print(
                f"Carried from the clean review at {source}: the base gained only Hard Eng files."
            )
        say_fix(root, revision, record["outcome"])
    return bool(record)


def at_branch_point(root: Path, base: str | None) -> bool:
    """Whether no `--base` is given, or it names the branch point itself, which asks for the review of the whole branch."""
    point = default_branch_point(root)
    return base is None or (point is not None and covered_point(root, base)[0] == point)


def ask(root: Path, base: str | None, host: str | None) -> int:
    current = host_for(host)
    if at_branch_point(root, base):
        base = None
    revision = git_text(root, "rev-parse", "HEAD")
    if reviews_here(root, revision):
        raise refusal("this session reviews this revision, so it asks for no review")
    mine = own_request(root, revision, base)
    if base is None and not mine and shown(root, revision):
        return 0
    point = asked_point(mine) if mine else covered_point(root, base)
    if problem := not_ready(root, base, point):
        print(
            f"{not_accepted(root)}Independent review at {revision}: not started: {problem}"
        )
        return 1
    token, agent, note = request_for(root, revision, point, current, base is not None)
    said = {
        "revision": revision,
        "command": COMMAND,
        "line": LINE.format(root=root, command=COMMAND, token=token),
    }
    if agent:
        print(WAIT.format(agent=agent, **said))
    else:
        folder = store(root, revision).parent
        print(ASK.format(state=note + NOT_TAKEN, folder=folder, **said))
    return 1


def elsewhere(root: Path, asked: dict[str, object]) -> str:
    """Why a step run in another checkout of the repository is refused: the request and its check belong to the checkout that asked."""
    if asked.get("root") == str(root):
        return ""
    return f"this is another checkout than the one that asked; run the command in {asked.get('root')}"


def task_problem(root: Path, asked: dict[str, object], mine: dict[str, str]) -> str:
    theirs = asked["asker"]
    if wrong := elsewhere(root, asked):
        return wrong
    if not isinstance(theirs, dict) or not any(
        theirs.get(n) != v for n, v in mine.items()
    ):
        return (
            "this session cannot be told from the session that asked; that session "
            f"starts a separate session of its harness, or runs `{COMMAND} --local`"
        )
    if git_text(root, "rev-parse", "HEAD") != asked["revision"]:
        return f"this checkout is no longer at {asked['revision']}; the session that asked runs `{COMMAND}` again"
    if git_text(root, "status", "--porcelain", "--untracked-files=all"):
        return f"this checkout has changed or new files; the session that asked runs `{COMMAND}` again when it has none"
    return ""


def task(root: Path, token: str) -> int:
    path, asked = open_request(root, token)
    mine = session_marks()
    if problem := task_problem(root, asked, mine):
        raise refusal(problem)
    revision, start = str(asked["revision"]), asked["start"]
    point = (start if isinstance(start, str) else None) or default_branch_point(root)
    if point is None:
        raise refusal("the branch point cannot be found")
    taken = json.dumps({**asked, "reviewer": mine, "snapshot": snapshot(root)})
    try:
        path.write_text(taken)
    except OSError as error:
        raise refusal(
            f"this session cannot write the review record ({error.strerror}); it "
            f"needs write access to {path.parent}, and it must still change nothing "
            "in the checkout"
        ) from error
    with contextlib.redirect_stdout(io.StringIO()):
        prompt = prompt_for(root, point, revision)
    here = shlex.quote(str(root))
    print(prompt + HAND_IN.format(root=here, command=COMMAND, token=token))
    return 0


def reviewer_of(mine: dict[str, str], theirs: dict[str, str]) -> str:
    """The agent whose session id the asking session did not have."""
    new = [name for name, value in mine.items() if theirs.get(name) != value]
    return SESSION_MARKS[new[0]]


def answer(root: Path, token: str, text: str) -> int:
    path, asked = open_request(root, token)
    mine = session_marks()
    if not mine or asked.get("reviewer") != mine:
        raise refusal(
            "only the session that took the task hands in its answer, after "
            f"`{COMMAND} --task {token}`"
        )
    if wrong := elsewhere(root, asked):
        raise refusal(wrong)
    if asked.get("snapshot") != snapshot(root):
        path.write_text(json.dumps({**asked, "closed": CHANGED}))
        raise refusal(CHANGED)
    lines = text.strip().splitlines() or [""]
    if lines[-1].strip() not in VERDICTS:
        raise ValueError(
            "challenge: the last line of the review is no exact VERDICT line; hand "
            "the whole review in again with that line last"
        )
    path.unlink()
    theirs = asked["asker"] if isinstance(asked["asker"], dict) else {}
    reviewer = reviewer_of(mine, theirs)
    covers = asked["covers"] if isinstance(asked["covers"], str) else None
    return save(
        root,
        (str(asked["revision"]), covers),
        reviewer,
        (VERDICTS[lines[-1].strip()], text),
        SAME_AGENT if reviewer == asked["host"] else "",
        VIA,
    )


def host_review(
    root: Path, base: str | None, host: str | None, step: tuple[bool, str, str]
) -> int:
    """`challenge`: the task and the answer for a reviewing session, the local agent programs on `--local` and outside an agent session, and else the question to the working session."""
    local, taken, handed = step
    if taken:
        return task(root, taken)
    if handed:
        import sys

        return answer(root, handed, sys.stdin.read())
    if local or not session_marks():
        revision = git_text(root, "rev-parse", "HEAD")
        if reviews_here(root, revision):
            raise refusal("this session reviews this revision, so it starts no review")
        for path, _ in own_requests(root):
            path.unlink()
        if at_branch_point(root, base) and shown(root, revision):
            return 0
        return challenge(root, base, host)
    return ask(root, base, host)
