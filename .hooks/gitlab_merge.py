"""PreToolUse and Codex merge guard for GitLab `glab` commands."""

from __future__ import annotations

import json
import re
from itertools import chain
from pathlib import Path
from urllib.parse import unquote

from forge import (
    detect_forge,
    is_github_host,
    parse_gitlab_mr_url,
    parse_remote_url,
    remote_origin_url,
)
from merge_guard import (
    GIT_ALIAS,
    INTERPRETERS,
    JOIN_STEP,
    REBASE_STEP,
    SHELL_MARKS,
    SHELLS,
    UNSAFE,
    command_segments,
    effective_command,
    field_values,
    record_for,
    words_of,
)

UNQUOTE = str.maketrans("", "", "'\"\\")
NONWORD = str.maketrans({c: " " for c in "!\"#$%&'()*+,-.:;<=>?@[\\]^`{|}~"})
SPLIT = str.maketrans({c: " " for c in "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"})
WATCHED_MARKS = ("$", "`", "{", "<(")
GLAB_WATCHED_WORDS = frozenset(
    (
        "merge",
        "accept",
        "auto",
        "automerge",
        "alias",
        "mergerequestaccept",
        "mergerequestsetautomerge",
        "when",
    )
)
GLAB_API_WORDS = frozenset(
    (
        "merge",
        "merges",
        "mergerequestaccept",
        "mergerequestsetautomerge",
        "automerge",
        "auto_merge",
        "merge_trains",
        "merge_train",
        "mergetrains",
        "mergetrain",
        "merge_when_pipeline_succeeds",
        "mergewhenpipelinesucceeds",
    )
)
GLAB_API_WRITES = ("--method", "--input", "--field", "--raw-field", "--form")
MR_NUMBER = re.compile(r"(?:^|/-/merge_requests/)(\d+)/?$")
QUICK_ACTION_MERGE = re.compile(r"(?i)(?:^|[\s\\]|\\n)/merge(?=$|[\s\\]|\\n)")
CI_SKIP_MARKER = re.compile(r"(?i)\[(?:ci[\s-]skip|skip[\s-]ci)\]")
GLAB_LOOKUP = re.compile(
    r"\"?(?:\$\(|`)\s*(?:which|command\s+-v|type\s+-p|whence\s+-p)\s+glab\s*(?:\)|`)\"?",
    re.IGNORECASE,
)
GLAB_PLACEHOLDER = re.compile(
    r":(?:fullpath|id|namespace|repo|branch|group|user|username)"
)
VALUE_FLAGS_MR = frozenset(
    ("--sha", "-m", "--message", "-r", "--repo", "--squash-message", "--auto-merge")
)
PLAIN_VALUE_FLAGS = frozenset(("-m", "--message", "--squash-message"))
PLAIN_BOOL_FLAGS = frozenset(("--yes", "-y", "--remove-source-branch", "-d"))
PLAIN_SHORT_OK = frozenset(("s", "y", "d"))
VALUE_FLAGS_GLAB = frozenset(
    (
        "-r",
        "--repo",
        "-d",
        "--description",
        "--description-file",
        "-t",
        "--title",
        "-f",
        "--field",
        "--raw-field",
        "--form",
        "-x",
        "--method",
        "-h",
        "--header",
        "--hostname",
        "--placeholder",
        "--output",
        "--jq",
        "-s",
        "--source-branch",
        "-b",
        "--target-branch",
        "-l",
        "--label",
        "--search",
        "--state",
    )
)
GLAB_STEP = "Merge with `python3 .hooks/hard-eng.py ship --pr <MR URL> --stage merge`."
GLAB_PLAIN_REASON = (
    "a `glab` command that merges, or that cannot be read, must be exactly one "
    "plain `glab mr merge`."
)
CODEX_MERGE_GLAB = (
    "glab|env glab|command glab|xargs glab|exec glab|"
    "/opt/homebrew/bin/glab|/usr/local/bin/glab|/usr/bin/glab"
)


def codex_merge_rule(root: Path, base_rule: str) -> str:
    """Return Codex merge rules, adding glab mr merge/accept only for GitLab repos."""
    if detect_forge(root) != "gitlab":
        return base_rule
    patterns = [
        [*word.split(), "mr", action]
        for word in CODEX_MERGE_GLAB.split("|")
        for action in ("merge", "accept")
    ]
    extra = "".join(
        f"prefix_rule(\n    pattern = {json.dumps(pattern)},\n"
        '    decision = "forbidden",\n'
        '    justification = "Merge through python3 .hooks/hard-eng.py ship --pr <MR URL> --stage merge",\n)\n'
        for pattern in patterns
    )
    return base_rule + extra


def codex_rule_change(root: Path, rules_file: str, base_rule: str) -> dict[str, str]:
    """Return updated Codex rules file dict when content differs, adding glab rules only on GitLab."""
    rules = root / rules_file
    expected = codex_merge_rule(root, base_rule)
    if (
        not rules.is_symlink()
        and rules.is_file()
        and rules.resolve() == root.resolve() / rules_file
        and rules.read_text() == expected
    ):
        return {}
    return {rules_file: expected}


def _writes_glab_api(words: list[str]) -> bool:
    return "api" in words and any(
        word.startswith(GLAB_API_WRITES)
        or (word.startswith(("-f", "-x")) and not word.startswith("--"))
        for word in words
    )


def _watched_git_push(bare: str) -> bool:
    return (
        "git" in bare
        and "push" in bare
        and "merge_request" in bare
        and any(
            word.rsplit("/", 1)[-1] == "git" for word in bare.translate(NONWORD).split()
        )
    )


def watched_glab(command: str) -> bool:
    """Whether command holds `glab` merge/API/quick-action triggers or a `git push` MR merge option."""
    bare = command.replace("\\\n", "").translate(UNQUOTE).lower()
    if _watched_git_push(bare):
        return True
    return (
        "glab" in bare
        and (
            any(mark in bare for mark in WATCHED_MARKS)
            or not GLAB_WATCHED_WORDS.isdisjoint(bare.translate(SPLIT).split())
            or _writes_glab_api(bare.split())
        )
        and any(
            word.rsplit("/", 1)[-1] == "glab"
            for word in bare.translate(NONWORD).split()
        )
    )


def _message_merge_flag(
    word: str, arguments: list[str], index: int, state: dict[str, object]
) -> int | None:
    lower = word.lower()
    if lower in PLAIN_VALUE_FLAGS and index + 1 < len(arguments):
        if CI_SKIP_MARKER.search(arguments[index + 1]):
            state["skip_ci"] = True
        return index + 1
    if any(lower.startswith(f"{flag}=") for flag in PLAIN_VALUE_FLAGS):
        if CI_SKIP_MARKER.search(word.partition("=")[2]):
            state["skip_ci"] = True
        return index
    if word.startswith("-m") and len(word) > 2:
        if CI_SKIP_MARKER.search(word[2:]):
            state["skip_ci"] = True
        return index
    return None


def _value_merge_flag(
    word: str, arguments: list[str], index: int, state: dict[str, object]
) -> int | None:
    lower = word.lower()
    if lower == "--sha" and index + 1 < len(arguments):
        state["sha"] = arguments[index + 1]
        return index + 1
    if lower.startswith("--sha="):
        state["sha"] = word.partition("=")[2]
        return index
    if word in {"-R", "--repo"} and index + 1 < len(arguments):
        state["repo"] = arguments[index + 1]
        return index + 1
    if lower.startswith("--repo="):
        state["repo"] = word.partition("=")[2]
        return index
    if word.startswith("-R") and len(word) > 2:
        state["repo"] = word[2:]
        return index
    return _message_merge_flag(word, arguments, index, state)


def _method_merge_flag(word: str, state: dict[str, object]) -> bool:
    lower = word.lower()
    methods = state["methods"]
    assert isinstance(methods, set)
    if lower == "--rebase" or lower.startswith("--rebase="):
        if lower != "--rebase=false":
            methods.add("rebase")
        return True
    if lower in {"--squash", "-s"} or lower.startswith("--squash="):
        if lower != "--squash=false":
            methods.add("squash")
        return True
    if word.startswith("-") and not word.startswith("--") and len(word) > 1:
        chars = set(word[1:])
        if "r" in chars:
            methods.add("rebase")
            return True
        if chars <= PLAIN_SHORT_OK:
            if "s" in chars:
                methods.add("squash")
            return True
    return False


def _merge_flag_problem(
    word: str,
    arguments: list[str],
    index: int,
    state: dict[str, object],
) -> tuple[int, str | None]:
    lower = word.lower()
    if (next_idx := _value_merge_flag(word, arguments, index, state)) is not None:
        return next_idx, None
    if lower == "--auto-merge=false":
        state["auto_false"] = True
        return index, None
    if lower in {"--auto-merge", "--when-pipeline-succeeds"} or lower.startswith(
        ("--auto-merge=", "--when-pipeline-succeeds=")
    ):
        state["auto_on"] = True
        return index, None
    if lower == "--skip-ci" or lower.startswith("--skip-ci="):
        state["skip_ci"] = True
        return index, None
    if lower in PLAIN_BOOL_FLAGS or _method_merge_flag(word, state):
        return index, None
    return index, f"unsupported flag {word!r} on plain `glab mr merge`. {GLAB_STEP}"


def _parse_mr_merge_flags(
    arguments: list[str],
) -> tuple[dict[str, object], str | None]:
    state: dict[str, object] = {
        "selector": None,
        "methods": set(),
        "sha": None,
        "repo": None,
        "auto_false": False,
        "auto_on": False,
        "skip_ci": False,
    }
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word.startswith("-"):
            index, err = _merge_flag_problem(word, arguments, index, state)
            if err is not None:
                return state, err
        elif state["selector"] is None:
            state["selector"] = word
        else:
            return (
                state,
                f"unexpected argument {word!r} on `glab mr merge`. {GLAB_STEP}",
            )
        index += 1
    return state, None


def _repo_matches_origin(cwd: str, repo_flag: str | None, selector: str) -> str | None:
    url_parsed = parse_gitlab_mr_url(selector) if "://" in selector else None
    if "://" in selector and url_parsed is None:
        return f"glab mr merge URL is not a valid GitLab MR URL. {GLAB_STEP}"
    if repo_flag is None and url_parsed is None:
        return None
    origin = parse_remote_url(remote_origin_url(Path(cwd)))
    if origin is None or is_github_host(origin[1]):
        return f"cannot match target repository against GitLab origin. {GLAB_STEP}"
    origin_host, origin_proj = origin[1], origin[2].lower()
    if url_parsed is not None and (
        url_parsed[0] != origin_host or url_parsed[1].lower() != origin_proj
    ):
        return f"glab mr merge URL repository does not match origin. {GLAB_STEP}"
    if repo_flag is not None:
        cleaned = repo_flag.strip().rstrip("/").removesuffix(".git").lower()
        allowed = {
            origin_proj,
            f"{origin_host}/{origin_proj}",
            f"https://{origin_host}/{origin_proj}",
        }
        if cleaned not in allowed:
            return f"glab mr merge --repo does not match origin ({origin_proj}). {GLAB_STEP}"
    return None


def _record_merge_problem(
    number: int, state: dict[str, object], methods: set[str], cwd: str
) -> str | None:
    record = record_for(cwd, number)
    if record is None or record.get("result") != "passed":
        return f"no passed `ship` record for MR !{number}. {GLAB_STEP}"
    if str(record.get("delivery_target") or "").strip().upper() == "PR":
        return f"the plan authorizes PR delivery, not merging. {GLAB_STEP}"
    method = record.get("method")
    if method == "rebase":
        return REBASE_STEP
    if method == "join":
        return JOIN_STEP
    if state["sha"] != record.get("head"):
        return (
            f"glab mr merge needs `--sha {record.get('head')}`, the head that `ship` passed. "
            f"{GLAB_STEP}"
        )
    expected = {"squash"} if method == "squash" else set()
    if methods != expected:
        return (
            f"the passed `ship` record names the method {method}; match its flags. "
            f"{GLAB_STEP}"
        )
    return None


def _mr_merge_problem(arguments: list[str], cwd: str) -> str | None:
    state, flag_err = _parse_mr_merge_flags(arguments)
    if flag_err is not None:
        return flag_err
    if state["skip_ci"]:
        return f"`glab mr merge` with --skip-ci skips target-branch CI. {GLAB_STEP}"
    if state["auto_on"] or not state["auto_false"]:
        return (
            "`glab mr merge` enables auto-merge by default; pass `--auto-merge=false` "
            f"or merge through ship. {GLAB_STEP}"
        )
    methods = state["methods"]
    assert isinstance(methods, set)
    if "rebase" in methods:
        return REBASE_STEP
    selector = str(state["selector"] or "")
    if err := _repo_matches_origin(
        cwd, state["repo"] if isinstance(state["repo"], str) else None, selector
    ):
        return err
    found = MR_NUMBER.search(selector)
    if found is None:
        return f"glab mr merge must name the merge request by IID or URL. {GLAB_STEP}"
    return _record_merge_problem(int(found[1]), state, methods, cwd)


def _glab_reads_only(arguments: list[str], positionals: list[str]) -> bool:
    if positionals[:1] != ["api"]:
        return False
    for word in arguments:
        lower = word.lower()
        if (
            lower
            in ("-x", "--method", "--input", "--form", "-f", "--field", "--raw-field")
            or lower.startswith(
                ("--method=", "--field=", "--raw-field=", "--input=", "--form=")
            )
            or (lower.startswith(("-f", "-x")) and not lower.startswith("--"))
        ):
            return False
    return True


def _auto_merge_flag_enabled(arguments: list[str]) -> bool:
    return any(
        word.lower()
        in {"--auto-merge", "--auto-merge=true", "--when-pipeline-succeeds"}
        or (
            word.lower().startswith(("--auto-merge=", "--when-pipeline-succeeds="))
            and not word.lower().endswith("=false")
        )
        for word in arguments
    )


def _has_quick_action_merge(arguments: list[str]) -> bool:
    return any(QUICK_ACTION_MERGE.search(unquote(word)) for word in arguments)


def _decoded_words(arguments: list[str]) -> set[str]:
    decoded = [unquote(word) for word in arguments]
    return words_of(decoded)


def _glab_api_problem(arguments: list[str], positionals: list[str]) -> str | None:
    opaque = any(
        word.lower() in {"--input", "--form"}
        or word.lower().startswith(("--input=", "--form="))
        or "=@" in word
        for word in arguments
    )
    opaque = opaque or (
        positionals[1:2] == ["graphql"]
        and any("$" in value for value in field_values(arguments))
    )
    if opaque or _decoded_words(arguments) & GLAB_API_WORDS:
        return (
            "a `glab api` call that merges, or that reads its query from a file, "
            "must go through ship."
        )
    return None


def _glab_positionals(arguments: list[str]) -> list[str]:
    positionals: list[str] = []
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if not word.startswith("-"):
            positionals.append(word)
        elif word.lower() in VALUE_FLAGS_GLAB:
            index += 1
        index += 1
    return positionals


def _glab_problem(arguments: list[str], later: list[str]) -> str | None:
    positionals = _glab_positionals(arguments)
    read = _glab_reads_only(arguments + later, positionals)
    checked = positionals[:1] if read else positionals[:2]
    if any(UNSAFE.search(GLAB_PLACEHOLDER.sub("", word)) for word in checked):
        return "a `glab` command word that a shell expands cannot be read."
    if positionals[:1] == ["mr"] and (
        "merge" in positionals[1:] or "accept" in positionals[1:]
    ):
        return GLAB_PLAIN_REASON
    if positionals[:1] == ["mr"] and positionals[1:2] in (
        ["create"],
        ["new"],
        ["update"],
        ["note"],
    ):
        if _auto_merge_flag_enabled(arguments):
            return "`glab mr` with --auto-merge skips ship."
        if _has_quick_action_merge(arguments):
            return "a GitLab `/merge` quick action skips ship."
    if positionals[:1] == ["api"] and not read:
        return _glab_api_problem(arguments, positionals)
    if positionals[:1] == ["alias"] and positionals[1:2] not in (["list"], ["delete"]):
        return "a `glab alias` change can hide a merge."
    return None


def _git_push_merge_option(rest: list[str]) -> bool:
    if "push" not in rest:
        return False
    index = 0
    while index < len(rest):
        word = rest[index]
        opt = ""
        if word in {"-o", "--push-option"} and index + 1 < len(rest):
            opt, index = rest[index + 1], index + 1
        elif word.startswith("--push-option="):
            opt = word.partition("=")[2]
        elif word.startswith("-o") and len(word) > 2:
            opt = word[2:]
        lower = opt.lower()
        if lower.startswith("merge_request."):
            suffix = lower.removeprefix("merge_request.")
            if "merge" in suffix or UNSAFE.search(opt):
                return True
        index += 1
    return False


def _holds_glab_code(tokens: list[str]) -> bool:
    words = _decoded_words(tokens)
    return "glab" in words and bool(words & (GLAB_API_WORDS | {"accept", "alias"}))


def _glab_segment_problem(
    segment: list[str], later: list[str]
) -> tuple[str | None, bool]:
    name, rest = effective_command(segment, "glab")
    if name == "glab":
        return _glab_problem(
            rest[1:], later if rest[-1:] and rest[-1].endswith("$") else []
        ), False
    if name.startswith("$") and _holds_glab_code(["glab", *rest]):
        return GLAB_PLAIN_REASON, False
    if name == "alias" and "glab" in words_of(rest[1:]):
        return GLAB_PLAIN_REASON, False
    if name == "git":
        if any(GIT_ALIAS.match(w) and _holds_glab_code([w]) for w in rest):
            return GLAB_PLAIN_REASON, False
        if _git_push_merge_option(rest):
            return "a `git push` merge_request auto-merge option skips ship.", False
    code = [word for word in rest[1:] if not word.startswith("-")]
    if name in SHELLS or name.rstrip("0123456789.") in INTERPRETERS:
        return (
            GLAB_PLAIN_REASON if _holds_glab_code(code) else None
        ), name in SHELLS and not code
    return None, False


def glab_merge_problem(command: str, cwd: str) -> str | None:
    """Reason a command with `glab` or GitLab merge push options is refused, or None when allowed."""
    rewritten = GLAB_LOOKUP.sub("glab", command)
    try:
        segments = command_segments(rewritten)
    except ValueError:
        return f"{GLAB_PLAIN_REASON} {GLAB_STEP}"
    raw_tokens = command.split()
    plain = (
        len(segments) == 1
        and segments[0][:3] in (["glab", "mr", "merge"], ["glab", "mr", "accept"])
        and not SHELL_MARKS.search(command)
    )
    if plain:
        import shlex

        try:
            exact = shlex.split(command)
        except ValueError:
            return f"{GLAB_PLAIN_REASON} {GLAB_STEP}"
        if exact[:3] in (["glab", "mr", "merge"], ["glab", "mr", "accept"]):
            return _mr_merge_problem(exact[3:], cwd)
        return _mr_merge_problem(raw_tokens[3:], cwd)
    reads_stdin = False
    for index, segment in enumerate(segments):
        problem, stdin = _glab_segment_problem(
            segment, list(chain.from_iterable(segments[index + 1 :]))
        )
        if problem:
            return f"{problem} {GLAB_STEP}"
        reads_stdin = reads_stdin or stdin
    if reads_stdin and any(_holds_glab_code(segment) for segment in segments):
        return f"{GLAB_PLAIN_REASON} {GLAB_STEP}"
    return None
