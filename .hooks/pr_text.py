"""The rules for the text of a pull request body."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from gate_config import JsonObject, JsonValue
from project_files import GIT_LISTING

if TYPE_CHECKING:
    from shipping import _PullRequest

UNDO_LINE = re.compile(r"^[ \t]*Undo:[ \t]*\S", re.MULTILINE)
MERMAID_FENCE = re.compile(
    r"^[ \t]*(`{3,}|~{3,})[ \t]*(\w*)[^\n]*\n?(.*?)(?:^[ \t]*\1[`~]*[ \t]*$|\Z)",
    re.MULTILINE | re.DOTALL,
)
MAX_LABEL_CHARACTERS = 13
FLOW_HEAD = re.compile(r"(?:flowchart|graph)\b(?:[ \t]+(?:TD|TB|BT|RL|LR)\b)?[ \t]*;?")
NON_LABEL_STATEMENT = re.compile(
    r"(?:%%|subgraph\b|end\b|style\b|classDef\b|class\b|linkStyle\b|direction\b"
    r"|click\b|acc(?:Title|Descr)\b|title\b(?![ \t]*[\[({>]))"
)
ENTITY_CODE = re.compile(r"#\w+;")
DASH_LABEL = re.compile(r"(?:--|==|-\.)[ \t]+(.+?)[ \t]+(?:-->|==>|\.->|---|===|-\.-)")
QUOTED_PIPE_LABEL = re.compile(r'\|("[^"\n]*")\|')
PIPE_LABEL = re.compile(r"\|([^|\n]*)\|")
ATTRIBUTE_LABEL = re.compile(
    r"""(\w[\w-]*)@\{[^}\n]*?label:[ \t]*["']([^"'\n]*)["'][^}\n]*\}"""
)
SHAPE_LABEL = re.compile(
    r"(\w[\w-]*)(\(\(\(|\(\[|\[\(|\(\(|\[\[|\{\{|\[[/\\]?|[({>])[ \t]*"
    r'("[^"\n]*"|.*?)[ \t]*(\)\)\)|\]\)|\)\]|\)\)|\]\]|\}\}|[/\\]?\]|[)}])'
)
ACC_BLOCK = re.compile(r"accDescr[ \t]*\{")
CLASS_SUFFIX = re.compile(r":::[\w-]+")
ARROW = re.compile(r"[<>ox]?(?:--+|==+|-\.+)[>ox]?|~~~+|&")
BARE_ID = re.compile(r"\w[\w-]*")
LINE_BREAK = re.compile(r"<br[ \t]*/?>", re.IGNORECASE)
NOT_CHECKED_LINE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?Not checked:(.*)$", re.MULTILINE)
EMPTY_ANSWER = re.compile(r"(?:none|nothing|n/a)?[ \t]*[-—–]*", re.IGNORECASE)
DEPENDENCY_BOTS = frozenset({"dependabot[bot]", "renovate[bot]"})
MAX_VISIBLE_CHARACTERS = 6000
MAX_LINE_CHARACTERS = 600
CODE_FENCE = re.compile(
    r"^[ \t]*(`{3,}|~{3,}).*?(?:^[ \t]*\1|\Z)", re.MULTILINE | re.DOTALL
)
HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
DETAILS_TAG = re.compile(r"<(/?)details\b[^>]*>", re.IGNORECASE)
LINK_TARGET = re.compile(r"\]\([^)\n]*\)")


def _blank(match: re.Match[str]) -> str:
    return "\n" * match.group().count("\n")


def _hide_details(text: str) -> str:
    """Blank every details block, nested ones too; an unclosed one hides the rest."""
    depth = 0
    start = 0
    parts: list[str] = []
    for tag in DETAILS_TAG.finditer(text):
        if tag.group(1):
            depth = max(depth - 1, 0)
            if depth == 0:
                parts.append("\n" * text[start : tag.end()].count("\n"))
                start = tag.end()
            continue
        if depth == 0:
            parts.append(text[start : tag.start()])
            start = tag.start()
        depth += 1
    if depth:
        return "".join(parts) + "\n" * text[start:].count("\n")
    return "".join(parts) + text[start:]


def _visible(body: str) -> str:
    """The body without code blocks, folded blocks, comments and link targets."""
    text = body.replace("\r\n", "\n")
    text = CODE_FENCE.sub(_blank, text)
    text = HTML_COMMENT.sub(_blank, text)
    return LINK_TARGET.sub("]()", _hide_details(text))


def _size_problems(body: str) -> list[str]:
    """Name a wall of visible text and every very long visible line; empty when short."""
    problems: list[str] = []
    visible = _visible(body)
    size = len(visible.replace("\n", ""))
    if size > MAX_VISIBLE_CHARACTERS:
        problems.append(
            f"PR body shows {size:,} characters outside folded blocks and code blocks; "
            f"the limit is {MAX_VISIBLE_CHARACTERS:,}. Put a short summary first, "
            "and move each long list into a <details> block or link the plan"
        )
    for number, line in enumerate(visible.split("\n"), 1):
        if len(line) > MAX_LINE_CHARACTERS:
            problems.append(
                f"PR body line {number} has {len(line):,} characters "
                f'(it starts "{line.strip()[:40]}"); the limit is {MAX_LINE_CHARACTERS}. '
                "Split it into a list or short paragraphs, or move it into a <details> block"
            )
    return problems


def _diagrams(body: str) -> list[str]:
    """The text of each Mermaid block that GitHub draws; examples in other fences and comments do not count."""
    text = HTML_COMMENT.sub(_blank, body.replace("\r\n", "\n"))
    return [
        fence.group(3)
        for fence in MERMAID_FENCE.finditer(text)
        if fence.group(2).lower() == "mermaid"
    ]


def _split_statements(line: str) -> list[str]:
    """Split a line at semicolons that are outside quotes and brackets."""
    parts: list[str] = []
    depth = 0
    quoted = False
    start = 0
    for index, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif not quoted and char in "([{":
            depth += 1
        elif not quoted and char in ")]}":
            depth = max(depth - 1, 0)
        elif char == ";" and not quoted and depth == 0:
            parts.append(line[start:index])
            start = index + 1
    return [*parts, line[start:]]


def _flow_statements(block: str) -> list[str]:
    lines = [line.strip() for line in block.split("\n")]
    if lines and lines[0] == "---" and "---" in lines[1:]:
        lines = lines[lines.index("---", 1) + 1 :]
    statements: list[str] = []
    header = False
    closing = ""
    for line in lines:
        if closing:
            closing = "" if closing in line else closing
            continue
        if line.startswith("%%{") and "}%%" not in line:
            closing = "}%%"
        if ACC_BLOCK.match(line) and "}" not in line:
            closing = "}"
        if not line or line.startswith("%%"):
            continue
        if not header:
            head = FLOW_HEAD.match(line)
            if not head:
                return []
            header = True
            line = line[head.end() :]
        statements.extend(_split_statements(ENTITY_CODE.sub("\x00", line)))
    return [
        statement.strip()
        for statement in statements
        if statement.strip() and not NON_LABEL_STATEMENT.match(statement.strip())
    ]


def _statement_labels(statement: str, defined: set[str]) -> tuple[list[str], list[str]]:
    """The label texts a statement defines, and the node IDs it only mentions."""
    labels: list[str] = []

    def attribute(match: re.Match[str]) -> str:
        defined.add(match.group(1))
        labels.append(match.group(2).strip())
        return " "

    def node(match: re.Match[str]) -> str:
        defined.add(match.group(1))
        label = match.group(3).strip().strip('"')
        closer = match.group(4)
        if closer in ("/]", "\\]") and match.group(2) not in ("[/", "[\\"):
            label += closer[0]
        labels.append(label)
        return " "

    def edge(match: re.Match[str]) -> str:
        labels.append(match.group(1).strip().strip('"'))
        return " "

    statement = QUOTED_PIPE_LABEL.sub(edge, statement)
    statement = SHAPE_LABEL.sub(node, ATTRIBUTE_LABEL.sub(attribute, statement))
    statement = DASH_LABEL.sub(edge, PIPE_LABEL.sub(edge, statement))
    rest = ARROW.sub(" ", CLASS_SUFFIX.sub(" ", statement))
    return labels, BARE_ID.findall(rest)


def _label_problems(body: str) -> list[str]:
    """Name every flowchart label line over the limit; empty when all fit."""
    found_problems: list[str] = []
    for block in _diagrams(body):
        defined: set[str] = set()
        labels: list[str] = []
        mentioned: list[str] = []
        for statement in _flow_statements(block):
            found, bare = _statement_labels(statement, defined)
            labels += found
            mentioned += bare
        labels += [name for name in mentioned if name not in defined]
        for label in labels:
            for part in LINE_BREAK.split(label):
                shown = part.strip()
                if len(shown) > MAX_LABEL_CHARACTERS:
                    note = (
                        "; each entity code such as #quot; counts as one character"
                        if "\x00" in shown
                        else ""
                    )
                    found_problems.append(
                        f'Mermaid label line "{shown.replace(chr(0), "#;")}" has '
                        f"{len(shown)} characters; the limit is {MAX_LABEL_CHARACTERS}, "
                        "because GitHub cuts longer lines at zoom levels other than 100%. "
                        'Split the label with <br> into shorter lines, such as A["Pull request<br>opened"]'
                        f"{note}"
                    )
    return list(dict.fromkeys(found_problems))


def body_problems(body: str) -> list[str]:
    """List every failing PR body rule in one pass; empty when it passes."""
    problems: list[str] = []
    if not UNDO_LINE.search(body):
        problems.append(
            "PR body needs a line that starts `Undo:` and lists the undo steps"
        )
    if len(_diagrams(body)) < 2:
        problems.append(
            "PR body needs a `Before and after` part with two or more Mermaid diagrams: "
            "one of the old flow and one of the new flow for each main change, "
            "or two or more of the new flows when no old flow exists"
        )
    problems.extend(_label_problems(body))
    has_not_checked = any(
        not EMPTY_ANSWER.fullmatch(found.strip().rstrip("."))
        for found in NOT_CHECKED_LINE.findall(body)
    )
    if not has_not_checked:
        problems.append(
            "PR body needs a line that starts `Not checked:`, with the answer on that line: "
            "`Not checked: <what no check covered>`, "
            "or `Not checked: None — <reason>`"
        )
    problems.extend(_size_problems(body))
    return problems


def body_problem(body: str) -> str | None:
    """Name what a PR body lacks or has too much of; None when it passes."""
    problems = body_problems(body)
    return "\n".join(problems) if problems else None


def _at(value: JsonValue, *keys: str) -> JsonValue:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def pull_problem(pull: JsonObject, root: Path, number: int) -> str | None:
    """Name what the text of a pull request lacks, as GitHub gives it; None when it passes. CI, `pr-text` and `ship` all call this."""
    from shipping import ShippingError, load_policy
    from update_runner import UPDATE_BRANCH

    head_repo = _at(pull, "head", "repo", "full_name")
    if (
        _at(pull, "head", "ref") == UPDATE_BRANCH
        and head_repo
        and head_repo == _at(pull, "base", "repo", "full_name")
    ):
        return None
    if str(_at(pull, "user", "login") or "") in DEPENDENCY_BOTS:
        return None
    try:
        policy = load_policy(root, required=False)
    except ShippingError:
        policy = None
    if policy is not None and _at(pull, "base", "ref") != policy["base"]:
        return None
    body = str(pull.get("body") or "")
    problems = body_problems(body)
    if (
        policy is not None
        and policy["ui_paths"]
        and (
            ui := ui_problem(
                root,
                str(_at(pull, "base", "repo", "full_name") or ""),
                (number, str(_at(pull, "head", "sha") or "")),
                body,
                policy["ui_paths"],
                str(_at(pull, "base", "sha") or ""),
            )
        )
    ):
        problems.append(ui)
    if problems:
        joined = "\n".join(problems)
        return f"{joined}. Edit the PR text; this check runs again on each edit."
    return None


def ready_problem(pull: _PullRequest, root: Path, number: int) -> str | None:
    """The CI text check on a pull request that `ship` has already read."""
    return pull_problem(
        {
            "head": {
                "ref": pull.head_ref,
                "sha": pull.head_sha,
                "repo": {"full_name": pull.head_repository},
            },
            "base": {
                "ref": pull.base_ref,
                "sha": pull.base_sha,
                "repo": {"full_name": pull.base_repository},
            },
            "body": pull.body,
        },
        root,
        number,
    )


def event_problem(event_path: str, root: Path = Path()) -> str | None:
    """Name what the text of the PR in a GitHub event file lacks; None when it passes."""
    pull = json.loads(Path(event_path).read_text())["pull_request"]
    return pull_problem(pull, root, pull["number"])


def fetch_pull(root: Path, repository: str, number: int) -> JsonObject:
    from shipping import ShippingError, gh

    pull = json.loads(gh(root, "api", f"repos/{repository}/pulls/{number}"))
    if not isinstance(pull, dict):
        raise ShippingError("the pull request answer is not an object")
    return pull


def _local_changed_files(root: Path, base: str) -> list[dict[str, JsonValue]]:
    """Changed and untracked files against base, shaped like GitHub PR file records."""
    diff_out = subprocess.run(
        ["git", "diff", "--name-status", "-M", "-z", base, "--"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_out.returncode != 0:
        detail = diff_out.stderr.strip() or "git diff failed"
        raise ValueError(
            f"Cannot compare local changes against --base {base!r}: {detail}"
        )
    items: list[dict[str, JsonValue]] = []
    seen: set[str] = set()
    if diff_out.stdout:
        tokens = diff_out.stdout.split("\0")
        idx = 0
        while idx < len(tokens) and tokens[idx]:
            status = tokens[idx]
            idx += 1
            if status.startswith(("R", "C")) and idx + 1 < len(tokens):
                prev, curr = tokens[idx], tokens[idx + 1]
                idx += 2
                items.append(
                    {
                        "filename": curr,
                        "previous_filename": prev,
                        "status": "copied" if status.startswith("C") else "renamed",
                    }
                )
                seen.add(curr)
            elif idx < len(tokens):
                curr = tokens[idx]
                idx += 1
                kind = (
                    "added"
                    if status == "A"
                    else ("removed" if status == "D" else "modified")
                )
                items.append({"filename": curr, "status": kind})
                seen.add(curr)
    untracked = subprocess.run(
        [*GIT_LISTING, "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if untracked.returncode == 0:
        for name in untracked.stdout.split("\0"):
            if name and name not in seen and (root / name).is_file():
                items.append({"filename": name, "status": "added"})
                seen.add(name)
    return items


def _binary_tracked_paths(root: Path, base: str, names: list[str]) -> set[str]:
    if not names:
        return set()
    done = subprocess.run(
        ["git", "diff", "--numstat", "--no-renames", "-z", base, "--", *names],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        return set()
    binary: set[str] = set()
    for entry in done.stdout.split("\0"):
        if not entry:
            continue
        added, removed, path = entry.split("\t", 2)
        if added == "-" and removed == "-":
            binary.add(path)
    return binary


def _attach_local_patches(
    root: Path, base: str, items: list[dict[str, JsonValue]], patterns: list[str]
) -> None:
    from ui_proof import matches

    tracked = [
        str(item["filename"])
        for item in items
        if item.get("status") not in {"removed", "added"}
        and matches(str(item["filename"]), patterns)
    ]
    binary = _binary_tracked_paths(root, base, tracked)
    for item in items:
        name = str(item["filename"])
        if item.get("status") == "removed" or not matches(name, patterns):
            continue
        if item.get("status") == "added":
            path = root / name
            if path.is_file():
                raw = path.read_bytes()
                if b"\x00" not in raw[:8192]:
                    text = raw.decode(errors="replace")
                    item["patch"] = "\n".join(f"+{line}" for line in text.splitlines())
            continue
        if name in binary:
            continue
        done = subprocess.run(
            ["git", "diff", base, "--", name],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode == 0 and done.stdout:
            item["patch"] = done.stdout


def _local_gitlab_context(root: Path) -> tuple[str, str | None] | None:
    from forge import detect_forge, gitlab_origin
    from shipping import ShippingError, git

    if detect_forge(root) != "gitlab":
        return None
    try:
        origin_url = git(root, "remote", "get-url", "origin").strip()
        return gitlab_origin(origin_url)
    except (ShippingError, ValueError):
        return None


def _verify_local_base(root: Path, base: str) -> str | None:
    commit_ref = base + "^{commit}"
    done = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", commit_ref],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        detail = done.stderr.strip() or "unknown revision"
        return f"Cannot compare local changes against --base {base!r}: {detail}"
    return None


def _local_pr_text(root: Path, body_file: str, base: str | None) -> int:
    from plans import default_branch_point
    from shipping import ShippingError, load_policy

    body = sys.stdin.read() if body_file == "-" else Path(body_file).read_text()
    problems = body_problems(body)
    base_error = _verify_local_base(root, base) if base is not None else None
    if base_error is not None:
        problems.append(base_error)
    try:
        policy = load_policy(root, required=False)
    except ShippingError:
        policy = None
    if policy is not None and policy["ui_paths"] and base_error is None:
        ref = base or default_branch_point(root) or "HEAD"
        try:
            files = _local_changed_files(root, ref)
        except ValueError as error:
            problems.append(str(error))
        else:
            from change_size import held_text

            before_refs = tuple(
                dict.fromkeys(r for r in (ref, default_branch_point(root)) if r)
            )
            _attach_local_patches(root, ref, files, policy["ui_paths"])
            problems.extend(
                _ui_form_problems(
                    files,
                    body,
                    policy["ui_paths"],
                    lambda plan: (root / plan).read_text(),
                    gitlab=_local_gitlab_context(root),
                    read_before=lambda old_name: [
                        held_text(root, reference, old_name)
                        for reference in before_refs
                    ],
                )
            )
    if problems:
        joined = "\n".join(problems)
        print(f"Hard Eng: {joined}", file=sys.stderr)
        return 1
    print(f"PASS pr-text: {body_file}")
    return 0


def pr_text_command(
    root: Path,
    pr: str | None = None,
    body_file: str | None = None,
    base: str | None = None,
) -> int:
    """Run the CI text check on a pull request or local body file; 1 with the reason on a fault."""
    if body_file:
        if pr:
            print(
                "Hard Eng: pass either --pr or --body-file, not both", file=sys.stderr
            )
            return 1
        return _local_pr_text(root, body_file, base)
    if not pr:
        print(
            "Hard Eng: pass --pr <URL or number> or --body-file <path>", file=sys.stderr
        )
        return 1
    from forge import detect_forge, is_gitlab_mr_url

    if is_gitlab_mr_url(pr) or (pr.isdecimal() and detect_forge(root) == "gitlab"):
        from gitlab_ship import gitlab_pr_text_command

        return gitlab_pr_text_command(root, pr)
    from shipping import _pr_url, git, origin_repository

    repository = origin_repository(git(root, "remote", "get-url", "origin").strip())
    if pr.isdecimal():
        number = int(pr)
    else:
        owner, name, number = _pr_url(pr)
        if f"{owner}/{name}".lower() != repository.lower():
            print(
                f"Hard Eng: the PR URL repository does not match origin ({repository}); "
                "its policy is the one that this checkout holds",
                file=sys.stderr,
            )
            return 1
    problem = pull_problem(fetch_pull(root, repository, number), root, number)
    if problem:
        print(f"Hard Eng: {problem}", file=sys.stderr)
        return 1
    print(f"PASS pr-text: {repository}#{number}")
    return 0


def _source_texts(
    items: list[tuple[str, str | None]],
    read_file: Callable[[str], str],
) -> dict[str, str | None]:
    from pathlib import PurePosixPath

    from plans import _is_test as is_test_path
    from project_files import parallel_map

    need = [
        name
        for name, patch in items
        if patch is not None
        and not is_test_path(PurePosixPath(name))
        and (
            PurePosixPath(name).suffix.lower() in {".dart", ".swift"}
            or "/*" in patch
            or "*/" in patch
        )
    ]
    unique = list(dict.fromkeys(need))
    if not unique:
        return {}

    def load(name: str) -> str | None:
        try:
            return read_file(name)
        except (OSError, ValueError):
            return None

    return dict(zip(unique, parallel_map(load, unique), strict=True))


def _plan_reference_problems(
    files: list[dict[str, JsonValue]],
    visible: list[str],
    body: str,
    note: bool,
    read_plan: Callable[[str], str],
    read_before: Callable[[str], Sequence[str | None] | str | None] | None,
) -> list[str]:
    from plan_parent import named_parents
    from plan_tests import plan_item_unchanged
    from plans import is_plan_path
    from project_files import parallel_map
    from ui_plan_owner import plans_reference_problem
    from ui_proof import reference_problem

    plan_items = [
        item
        for item in files
        if is_plan_path(Path(str(item["filename"]))) and item.get("status") != "removed"
    ]
    if not plan_items:
        problem = reference_problem("", visible, body, note)
        return [problem] if problem else []

    def load_one(
        item: dict[str, JsonValue],
    ) -> tuple[str, str | None, str | None]:
        plan = str(item["filename"])
        try:
            after = read_plan(plan)
        except (OSError, ValueError) as error:
            return (
                plan,
                None,
                f"The plan {plan} cannot be read at the PR head ({error})",
            )
        if plan_item_unchanged(item, after, read_before, complete_only=True):
            return plan, None, None
        return plan, after, None

    loaded = parallel_map(load_one, plan_items)
    problems = [err for _, _, err in loaded if err is not None]
    texts = {plan: text for plan, text, _ in loaded if text is not None}
    if texts:
        parents = named_parents(texts)
        active = {plan: text for plan, text in texts.items() if plan not in parents}
        problem = (
            plans_reference_problem(active, visible, body, note)
            if active
            else reference_problem("", visible, body, note)
        )
        if problem:
            problems.append(problem)
    elif not problems and (problem := reference_problem("", visible, body, note)):
        problems.append(problem)
    return problems


def _ui_form_problems(
    files: list[dict[str, JsonValue]],
    body: str,
    patterns: list[str],
    read_plan: Callable[[str], str],
    *,
    gitlab: tuple[str, str | None] | None = None,
    read_before: Callable[[str], Sequence[str | None] | str | None] | None = None,
) -> list[str]:
    from look import block_problem
    from ship_evidence import (
        UI_APPEARANCE_UNCHANGED,
        after_attachment_count,
        attachment_urls,
    )
    from ui_proof import (
        Change,
        file_names,
        ui_names,
        visible_files,
    )

    problems: list[str] = []
    urls: list[str] = []
    ui_paths = file_names(files, patterns)
    try:
        urls = attachment_urls(body, ui_paths, patterns, gitlab=gitlab)
    except ValueError as error:
        problems.append(str(error))
    after_count = (
        len(urls) // 2
        if urls
        else (after_attachment_count(body, gitlab) if ui_paths else 0)
    )
    if after_count and (problem := block_problem(body, after_count)):
        problems.append(problem)
    raw_changes = [
        (
            name,
            item["patch"]
            if is_new
            and item.get("status") != "removed"
            and isinstance(item.get("patch"), str)
            else None,
        )
        for item in files
        for name, is_new in ui_names(item, patterns)
    ]
    source_texts = _source_texts(raw_changes, read_plan)
    changes = [
        Change(name, patch, source_texts.get(name)) for name, patch in raw_changes
    ]
    visible = visible_files(changes)
    if not visible:
        return problems
    note = bool(UI_APPEARANCE_UNCHANGED.search(body))
    problems.extend(
        _plan_reference_problems(files, visible, body, note, read_plan, read_before)
    )
    return problems


def _read_remote(root: Path, owner: str, name: str, plan: str, ref: str) -> str:
    from shipping import gh

    endpoint = (
        f"repos/{owner}/{name}/contents/{quote(plan, safe='/')}"
        f"?ref={quote(ref, safe='')}"
    )
    return gh(root, "api", "-H", "Accept: application/vnd.github.raw", endpoint)


def _merge_base_ref(
    root: Path, owner: str, name: str, base_sha: str, head_sha: str
) -> str | None:
    from shipping import gh

    if not head_sha:
        return None
    if head_sha == base_sha:
        return base_sha
    endpoint = (
        f"repos/{owner}/{name}/compare/"
        f"{quote(base_sha, safe='')}...{quote(head_sha, safe='')}"
    )
    try:
        data = json.loads(gh(root, "api", endpoint))
    except (OSError, ValueError):
        return None
    merge_base = _at(data, "merge_base_commit", "sha") if isinstance(data, dict) else ""
    return merge_base if isinstance(merge_base, str) and merge_base else None


def _remote_base_reader(
    root: Path, owner: str, name: str, head_sha: str, base_sha: str
) -> Callable[[str], str | None] | None:
    if not base_sha:
        return None
    lock = threading.Lock()
    resolved: list[str | None] = []

    def _read(plan: str) -> str | None:
        with lock:
            if not resolved:
                resolved.append(_merge_base_ref(root, owner, name, base_sha, head_sha))
            ref = resolved[0]
        if ref is None:
            return None
        try:
            return _read_remote(root, owner, name, plan, ref)
        except (OSError, ValueError):
            return None

    return _read


def ui_problems(
    root: Path,
    repository: str,
    pull: tuple[int, str],
    body: str,
    patterns: list[str],
    base_sha: str = "",
) -> list[str]:
    """List all screen-evidence form faults of a PR that changes a UI file."""
    from shipping import ShippingError
    from ui_proof import changed_files

    owner, _, name = repository.partition("/")
    number, head_sha = pull
    try:
        files = changed_files(root, owner, name, number)
    except ShippingError as error:
        return [f"The list of files that the PR changes is unavailable ({error})"]

    return _ui_form_problems(
        files,
        body,
        patterns,
        lambda plan: _read_remote(root, owner, name, plan, head_sha),
        read_before=_remote_base_reader(root, owner, name, head_sha, base_sha),
    )


def ui_problem(
    root: Path,
    repository: str,
    pull: tuple[int, str],
    body: str,
    patterns: list[str],
    base_sha: str = "",
) -> str | None:
    """The screen-evidence form of a PR that changes a UI file; CI has no captures, so it checks forms only."""
    problems = ui_problems(root, repository, pull, body, patterns, base_sha)
    return "\n".join(problems) if problems else None
