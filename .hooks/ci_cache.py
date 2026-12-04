"""Report workflow cache settings and delegate CI mise token enforcement."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from workflow_shell import (
    BLOCK_BRANCHES,
    BLOCK_CLOSERS,
    BLOCK_OPENERS,
    MISE_TOKEN_VARS,
    PIPE_OPS,
    ShellSegment,
    effective_env_tokens,
    first_unauthenticated_mise,
    is_non_stdout_fd_prefix,
    logical_shell_lines,
    skip_launcher_prefix,
    skip_time_flags,
    split_shell_segments,
)

VARIABLE_OR_SELF_HOSTED_CONDITION = re.compile(r"vars\.|self-hosted")

TOOL_DIRECTORIES = (
    "MISE_DATA_DIR",
    "MISE_CACHE_DIR",
    "MISE_STATE_DIR",
    "BUN_INSTALL_CACHE_DIR",
)


UNKEPT_DIRECTORY = re.compile(
    rf"\b({'|'.join(TOOL_DIRECTORIES)})(?:=|: *)"
    r"[^\n]*(?:RUNNER_TEMP|runner\.temp)"
)
BROWSER_CACHE = "ms-playwright"

PLAYWRIGHT_INSTALL_WITH_DEPS = re.compile(
    r"\bplaywright\s+install\b[^\n]*--with-deps\b"
    r"|--with-deps\b[^\n]*\bplaywright\s+install\b"
)
PLAYWRIGHT_SHELL_GUARD = re.compile(
    r"\bcache[-_]?hit\b"
    r"|\[\s*!?\s*-[defxs]\b"
    r"|\btest\s+!?\s*-[defxs]\b"
    r"|\bif\b[^\n]*(?:ms-playwright|PLAYWRIGHT_BROWSERS_PATH|chromium|firefox|webkit|cache[-_]?hit|-[defxsz]\b)"
    r"|\|\|\s*[^\n]*\bplaywright\s+install\b",
    re.IGNORECASE,
)
IMMUTABLE_IF_CONTEXTS = ("github.", "matrix.", "runner.", "inputs.")
SIMPLE_IF_CMP = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*(==|!=)\s*('(?:[^']|'')*'|true|false|-?\d+)\s*$",
    re.IGNORECASE,
)


def _parse_simple_comparison(
    cond: str | None,
) -> tuple[str, str, tuple[str, str]] | None:
    text = cond.strip() if cond else ""
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    if not (m := SIMPLE_IF_CMP.match(text)):
        return None
    lhs, op, raw = m[1].lower(), m[2], m[3]
    if not lhs.startswith(IMMUTABLE_IF_CONTEXTS):
        return None
    if raw.startswith("'"):
        lit = ("str", raw[1:-1].replace("''", "'").lower())
    elif raw.lower() in {"true", "false"}:
        lit = ("bool", raw.lower())
    else:
        lit = ("int", str(int(raw)))
    return lhs, op, lit


def _conditions_disjoint(left: str | None, right: str | None) -> bool:
    first, second = _parse_simple_comparison(left), _parse_simple_comparison(right)
    if first is None or second is None or first[0] != second[0]:
        return False
    if first[1] == "==" and second[1] == "==":
        return first[2] != second[2]
    return first[1] != second[1] and first[2] == second[2]


def inherited_github_env(
    events_by_var: dict[str, list[tuple[str | None, bool]]], cond: str | None
) -> dict[str, str]:
    """Compute token variables inherited from prior steps' $GITHUB_ENV writes."""
    env: dict[str, str] = {}
    for var, events in events_by_var.items():
        for event_cond, is_add in events:
            if is_add:
                if event_cond is None or (cond is not None and event_cond == cond):
                    env[var] = "<github_env>"
            elif not _conditions_disjoint(event_cond, cond):
                env[var] = ""
    return env


def tool_directory_messages(relative: str, text: str) -> list[str]:
    """One message for the lines that set a tool directory from the runner temp folder, ignoring the runner's own value."""
    found = [
        (str(number), match[1])
        for number, line in enumerate(text.splitlines(), 1)
        if (match := UNKEPT_DIRECTORY.search(line)) and f"${{{match[1]}:-" not in line
    ]
    if not found:
        return []
    names = list(dict.fromkeys(name for _, name in found))
    step = "; ".join(
        f'echo "{name}=${{{name}:-$RUNNER_TEMP/hard-eng-tools/...}}"' for name in names
    )
    # shellcheck, which actionlint runs, refuses one redirect for each line (SC2129).
    step = step if len(names) == 1 else f"{{ {step}; }}"
    sets, lines = ("sets", "that line") if len(found) == 1 else ("set", "those lines")
    message = (
        f"CI tool directories: {relative}:{','.join(number for number, _ in found)} "
        f"{sets} {', '.join(names)} from the runner temp folder, so a runner that "
        "exports its own value is ignored and every run downloads the tools again. "
        f'Replace {lines} with a step whose `run: |` block holds {step} >> "$GITHUB_ENV"; '
        "then remove an `env:` key that has no lines left; "
        "a job env mapping cannot read the runner's value."
    )
    return [message]


def _is_playwright_cache_step(step: dict[str, object]) -> bool:
    uses = str(step.get("uses", ""))
    if not uses.startswith(("actions/cache@", "actions/cache/restore@")):
        return False
    raw_with = step.get("with")
    path = str(raw_with.get("path", "")) if isinstance(raw_with, dict) else ""
    return BROWSER_CACHE in path or "PLAYWRIGHT_BROWSERS_PATH" in path


def browser_cache_messages(relative: str, text: str) -> list[str]:
    """Playwright cache steps whose default folder is missing when the runner sets its own browser path."""
    import yaml

    if "PLAYWRIGHT_BROWSERS_PATH" in text:
        return []
    try:
        jobs = yaml.safe_load(text).get("jobs")
    except (yaml.YAMLError, AttributeError):
        return []
    messages = []
    for job_name, job in (jobs if isinstance(jobs, dict) else {}).items():
        if not isinstance(job, dict) or not VARIABLE_OR_SELF_HOSTED_CONDITION.search(
            json.dumps(job.get("runs-on"))
        ):
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            path = str((step.get("with") or {}).get("path", ""))
            if (
                str(step.get("uses", "")).startswith("actions/cache@")
                and BROWSER_CACHE in path
            ):
                messages.append(
                    f"CI browser cache: {relative} job {job_name} caches {path.strip()}, "
                    "which does not exist when the runner sets PLAYWRIGHT_BROWSERS_PATH, so "
                    "the cache is never saved. Add a step before it with echo "
                    '"PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/'
                    'ms-playwright}" >> "$GITHUB_ENV" and cache ${{ env.PLAYWRIGHT_BROWSERS_PATH }}.'
                )
    return messages


def _non_comment_lines(script: str) -> list[str]:
    return [
        stripped
        for raw in script.splitlines()
        if (stripped := raw.strip()) and not stripped.startswith("#")
    ]


def _playwright_step_guarded(
    step: dict[str, object], cache_ids: set[str], active_text: str
) -> bool:
    condition = str(step.get("if", ""))
    if "cache-hit" in condition.lower():
        return True
    if any(f"steps.{cache_id}.outputs" in condition for cache_id in cache_ids):
        return True
    return bool(PLAYWRIGHT_SHELL_GUARD.search(active_text))


def _job_playwright_install_messages(
    relative: str, job_name: object, job: dict[str, object]
) -> list[str]:
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    cache_steps = [
        step
        for step in steps
        if isinstance(step, dict) and _is_playwright_cache_step(step)
    ]
    if not cache_steps:
        return []
    cache_ids = {str(step["id"]) for step in cache_steps if step.get("id")}
    messages: list[str] = []
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("run"), str):
            continue
        active = "\n".join(_non_comment_lines(step["run"]))
        if not PLAYWRIGHT_INSTALL_WITH_DEPS.search(active):
            continue
        if _playwright_step_guarded(step, cache_ids, active):
            continue
        messages.append(
            f"CI Playwright install: {relative} job {job_name} runs `playwright install --with-deps` "
            "unconditionally alongside a Playwright browser cache step, so every run repeats OS "
            "package installation even on a cache hit. Cache the browser directory keyed by "
            "Playwright version and browser set, guard only browser downloads (`playwright install`) "
            "on a cache miss (`steps.<cache-id>.outputs.cache-hit != 'true'`), and install OS "
            "libraries separately with `playwright install-deps` (or omit `--with-deps` when "
            "system libraries are already baked into the runner image)."
        )
    return messages


def playwright_install_messages(relative: str, text: str) -> list[str]:
    """Warn when a job caches Playwright browsers yet runs `playwright install --with-deps` unconditionally."""
    import yaml

    lowered = text.lower()
    if "playwright" not in lowered or "cache" not in lowered:
        return []
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        return []
    jobs = loaded.get("jobs") if isinstance(loaded, dict) else None
    if not isinstance(jobs, dict):
        return []
    return [
        message
        for job_name, job in jobs.items()
        if isinstance(job, dict)
        for message in _job_playwright_install_messages(relative, job_name, job)
    ]


MISE_TOKEN_HEADER = (
    "CI mise token: Each workflow `run:` step that invokes `mise` must set "
    "GITHUB_TOKEN, MISE_GITHUB_TOKEN or MISE_GITHUB_CREDENTIAL_COMMAND "
    "(in workflow, job or step `env:`, or inline) so runners do not hit "
    "GitHub's anonymous API rate limit."
)
GITHUB_ENV_TARGETS = frozenset({"$GITHUB_ENV", "${GITHUB_ENV}"})
GITHUB_ENV_APPEND_SUFFIXES = (">>$GITHUB_ENV", ">>${GITHUB_ENV}")
GITHUB_ENV_TRUNC_SUFFIXES = (
    ">$GITHUB_ENV",
    ">|$GITHUB_ENV",
    ">${GITHUB_ENV}",
    ">|${GITHUB_ENV}",
)
GITHUB_ENV_LINE_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
GITHUB_ENV_HEREDOC_START = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)<<(\S+)$")
PRINTF_SPEC = re.compile(r"%(?:%|[-+#0 ]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[a-zA-Z])")
PRINTF_ESCAPE = re.compile(r"\\(\\|r\\n|n)")


REDIR_WORD_OPS = frozenset(
    {">", ">|", ">>", "1>", "1>|", "1>>", "2>", "2>|", "2>>", "&>", "&>>"}
)


def _command_non_redir_args(
    segment: list[str], redir_tokens: set[int]
) -> tuple[str, list[str]]:
    args = skip_launcher_prefix(segment)
    if not args:
        return "", []
    head = PurePosixPath(args[0]).name
    offset = len(segment) - len(args)
    kept: list[str] = []
    index = 1
    while index < len(args):
        tok = args[index]
        if (offset + index) in redir_tokens:
            prefix, rest = tok.split(">", 1)
            if tok in REDIR_WORD_OPS or (
                is_non_stdout_fd_prefix(prefix) and rest in {"", "|", ">"}
            ):
                index += 2
                continue
            if tok.startswith((">", "1>", "2>", "&>")) or is_non_stdout_fd_prefix(
                prefix
            ):
                index += 1
                continue
            kept.append(prefix)
        else:
            kept.append(tok)
        index += 1
    return head, kept


def _tee_writes_github_env(args: list[str]) -> tuple[bool, bool]:
    if not any(t in GITHUB_ENV_TARGETS for t in args):
        return False, False
    appends = False
    for tok in args:
        if tok == "--":
            break
        if tok == "--append" or (
            tok.startswith("-") and not tok.startswith("--") and "a" in tok[1:]
        ):
            appends = True
    return True, not appends


@dataclass(slots=True)
class _GhEnvRedir:
    writes: bool = False
    truncated: bool = False
    safe_clear: bool = False
    other_file: bool = False


RUNNER_WRITABLE_TARGETS = frozenset(
    {
        "/dev/null",
        "$GITHUB_STEP_SUMMARY",
        "${GITHUB_STEP_SUMMARY}",
        "$GITHUB_OUTPUT",
        "${GITHUB_OUTPUT}",
    }
)


def _other_redir_is_file(segment: list[str], index: int, rest: str) -> bool:
    if rest in {"", "|", ">"}:
        target = segment[index + 1] if index + 1 < len(segment) else ""
    else:
        target = rest.lstrip(">|")
    return (
        bool(target)
        and not target.startswith("&")
        and target not in RUNNER_WRITABLE_TARGETS
    )


def _github_env_redirect_state(
    segment: list[str], redir_tokens: set[int]
) -> _GhEnvRedir:
    state = _GhEnvRedir()
    saw_other = False
    for i, tok in enumerate(segment):
        if i not in redir_tokens:
            continue
        prefix, rest = tok.split(">", 1)
        non_stdout = is_non_stdout_fd_prefix(prefix)
        is_append = tok.endswith(GITHUB_ENV_APPEND_SUFFIXES) or (
            rest == ">"
            and i + 1 < len(segment)
            and segment[i + 1] in GITHUB_ENV_TARGETS
        )
        is_trunc = not is_append and (
            tok.endswith(GITHUB_ENV_TRUNC_SUFFIXES)
            or (
                rest in {"", "|"}
                and i + 1 < len(segment)
                and segment[i + 1] in GITHUB_ENV_TARGETS
            )
        )
        if is_trunc:
            state.truncated = True
            state.safe_clear = state.safe_clear or not saw_other
        elif not is_append:
            saw_other = True
            if _other_redir_is_file(segment, i, rest):
                state.other_file = True
        if non_stdout:
            continue
        state.writes = is_append or is_trunc
    head, kept = _command_non_redir_args(segment, redir_tokens)
    if head == "tee":
        tee_writes, tee_trunc = _tee_writes_github_env(kept)
        state.writes = state.writes or tee_writes
        if tee_trunc:
            state.truncated = True
            state.safe_clear = state.safe_clear or not saw_other
    return state


def _raw_herestring_payloads(seg: list[str], hs_tokens: set[int]) -> list[str]:
    out: list[str] = []
    for i in sorted(hs_tokens):
        tok = seg[i]
        if tok in {"<<<", "0<<<"} and i + 1 < len(seg):
            out.append(seg[i + 1])
        elif "<<<" in tok:
            out.append(tok.split("<<<", 1)[1])
    return out


def _herestring_payloads(seg: list[str], hs_tokens: set[int]) -> list[str]:
    args = skip_launcher_prefix(seg)
    if not args or PurePosixPath(args[0]).name not in {"cat", "tee"}:
        return []
    return _raw_herestring_payloads(seg, hs_tokens)


def _unescape_printf_text(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        return "\\" if match[1] == "\\" else "\n"

    return PRINTF_ESCAPE.sub(replace, text)


def _render_printf_pass(fmt: str, values: list[str], pos: int) -> tuple[str, int, bool]:
    parts: list[str] = []
    cursor, consumed = 0, False
    for match in PRINTF_SPEC.finditer(fmt):
        parts.append(_unescape_printf_text(fmt[cursor : match.start()]))
        spec = match[0]
        if spec == "%%":
            parts.append("%")
        else:
            consumed = True
            val = values[pos] if pos < len(values) else ""
            pos += 1
            parts.append(_unescape_printf_text(val) if spec.endswith("b") else val)
        cursor = match.end()
    parts.append(_unescape_printf_text(fmt[cursor:]))
    return "".join(parts), pos, consumed


def _render_printf_payload(tokens: list[str]) -> list[str]:
    if tokens[:1] == ["-v"]:
        return []
    tokens = tokens[1:] if tokens[:1] == ["--"] else tokens
    if not tokens:
        return []
    fmt, values, pos = tokens[0], tokens[1:], 0
    rendered: list[str] = []
    while True:
        chunk, pos, consumed = _render_printf_pass(fmt, values, pos)
        rendered.append(chunk)
        if not consumed or pos >= len(values):
            return rendered


def _render_echo_payload(payloads: list[str]) -> list[str]:
    escapes = False
    while payloads and len(p := payloads[0]) >= 2 and p[0] == "-":
        if not (set(p[1:]) <= {"n", "e", "E"}):
            break
        for ch in payloads.pop(0)[1:]:
            if ch in {"e", "E"}:
                escapes = ch == "e"
    if not payloads:
        return []
    joined = " ".join(payloads)
    return [_unescape_printf_text(joined) if escapes else joined]


def _segment_stdout_payloads(segment: list[str], redir_tokens: set[int]) -> list[str]:
    head, payloads = _command_non_redir_args(segment, redir_tokens)
    if head not in {"echo", "printf"}:
        return []
    fn = _render_printf_payload if head == "printf" else _render_echo_payload
    return fn(payloads)


def _pipe_preserves_stdout(segs: list[ShellSegment], idx: int) -> bool:
    if idx + 1 >= len(segs) or segs[idx + 1].op not in PIPE_OPS:
        return True
    if idx + 2 < len(segs) and segs[idx + 2].op in PIPE_OPS:
        return False
    nxt = segs[idx + 1]
    if nxt.redirs_out or nxt.redirs_in:
        return False
    args = skip_launcher_prefix(nxt.tokens)
    return bool(args) and PurePosixPath(args[0]).name == "tee"


def _piped_tee_payloads(segs: list[ShellSegment], idx: int) -> list[str]:
    cur = segs[idx]
    args = skip_launcher_prefix(cur.tokens)
    if (
        not args
        or PurePosixPath(args[0]).name != "tee"
        or cur.op not in PIPE_OPS
        or cur.redirs_in
        or idx == 0
        or segs[idx - 1].redirs_out
    ):
        return []
    prev = segs[idx - 1]
    return _segment_stdout_payloads(prev.tokens, prev.redir_tokens)


def _has_opaque_hs(texts: list[str]) -> bool:
    return any(
        "$" in line and not GITHUB_ENV_LINE_ASSIGN.match(line)
        for text in texts
        for line in text.splitlines()
    )


@dataclass(slots=True)
class _BraceEntry:
    texts: list[str]
    uncond: bool
    is_direct: bool
    truncate: bool = False
    clear_clears: bool = False


@dataclass
class _GithubEnvCollector:
    added: set[str] = field(default_factory=set)
    cleared: set[str] = field(default_factory=set)
    heredoc: tuple[str, str, bool, bool, bool] | None = None
    braces: list[tuple[bool, list[_BraceEntry]]] = field(default_factory=list)

    def apply(
        self,
        texts: list[str],
        *,
        uncond: bool,
        truncate: bool = False,
        clear_clears: bool = False,
    ) -> None:
        if truncate:
            self.added.clear()
            if clear_clears:
                self.cleared.clear()
            self.heredoc = None
        for text in texts:
            for line in text.splitlines() or ([""] if text == "" else []):
                self._apply_line(line, uncond=uncond)

    def _record_value(self, var: str, *, nonempty: bool, uncond: bool) -> None:
        if var not in MISE_TOKEN_VARS:
            return
        if not nonempty:
            self.added.discard(var)
            self.cleared.add(var)
        elif uncond:
            self.cleared.discard(var)
            self.added.add(var)

    def _apply_line(self, line: str, *, uncond: bool) -> None:
        if self.heredoc is not None:
            var, delim, uncond_ne, any_ne, open_uncond = self.heredoc
            if line == delim:
                self.heredoc = None
                if open_uncond and uncond and uncond_ne:
                    self._record_value(var, nonempty=True, uncond=True)
                elif not any_ne or (open_uncond and not uncond_ne):
                    self._record_value(var, nonempty=False, uncond=uncond)
                return
            if line.strip():
                self.heredoc = (var, delim, uncond_ne or uncond, True, open_uncond)
            return
        if hmatch := GITHUB_ENV_HEREDOC_START.match(line):
            self.heredoc = (hmatch[1], hmatch[2], False, False, uncond)
        elif amatch := GITHUB_ENV_LINE_ASSIGN.match(line):
            self._record_value(
                amatch[1], nonempty=bool(amatch[2].strip()), uncond=uncond
            )

    def _close_brace(
        self,
        seg: list[str],
        redir_tokens: set[int],
        hs_tokens: set[int],
        *,
        stdout_ok: bool,
        can_clear: bool,
        or_fallback: bool,
    ) -> None:
        if not self.braces:
            return
        brace_uncond, entries = self.braces.pop()
        redir = _github_env_redirect_state(seg, redir_tokens)
        group_uncond = brace_uncond and not (
            or_fallback and (redir.other_file or not can_clear)
        )
        hs_texts = _raw_herestring_payloads(seg, hs_tokens) if hs_tokens else []
        scaled = [
            _BraceEntry(
                e.texts,
                group_uncond and e.uncond,
                e.is_direct,
                e.truncate,
                e.clear_clears and group_uncond,
            )
            for e in entries
        ]
        if redir.writes and hs_texts:
            scaled.append(_BraceEntry(hs_texts, False, True))
        if redir.truncated:
            trunc_clear = (
                brace_uncond
                and can_clear
                and redir.safe_clear
                and not _has_opaque_hs(hs_texts)
            )
            scaled = [_BraceEntry([], group_uncond, True, True, trunc_clear), *scaled]
        for entry in scaled:
            if self.braces:
                if entry.is_direct or redir.writes:
                    self.braces[-1][1].append(
                        _BraceEntry(
                            entry.texts,
                            entry.uncond,
                            True,
                            entry.truncate,
                            entry.clear_clears,
                        )
                    )
                elif stdout_ok:
                    self.braces[-1][1].append(
                        _BraceEntry(entry.texts, entry.uncond, False)
                    )
            elif entry.is_direct or redir.writes:
                self.apply(
                    entry.texts,
                    uncond=entry.uncond,
                    truncate=entry.truncate,
                    clear_clears=entry.clear_clears,
                )

    def flush_unclosed_direct(self) -> None:
        for brace_uncond, entries in self.braces:
            for entry in entries:
                if entry.is_direct:
                    self.apply(
                        entry.texts,
                        uncond=brace_uncond and entry.uncond,
                        truncate=entry.truncate,
                        clear_clears=entry.clear_clears and brace_uncond,
                    )
        self.braces.clear()

    def collect_segment(
        self,
        seg: list[str],
        redir_tokens: set[int],
        hs_tokens: set[int],
        heredoc: list[str],
        *,
        piped_payloads: list[str],
        uncond: bool,
        stdout_ok: bool,
        can_clear: bool,
        or_fallback: bool,
    ) -> None:
        if seg[0] == "}":
            self._close_brace(
                seg,
                redir_tokens,
                hs_tokens,
                stdout_ok=stdout_ok,
                can_clear=can_clear,
                or_fallback=or_fallback,
            )
            return
        payloads = _segment_stdout_payloads(seg, redir_tokens)
        redir = _github_env_redirect_state(seg, redir_tokens)
        if redir.writes or redir.truncated:
            extra_hd = (
                heredoc if redir.writes and any("<<" in token for token in seg) else []
            )
            extra_hs = _herestring_payloads(seg, hs_tokens) if redir.writes else []
            texts = (
                [*(payloads or piped_payloads), *extra_hd, *extra_hs]
                if redir.writes
                else []
            )
            write_uncond = uncond and not (
                or_fallback and (redir.other_file or not can_clear)
            )
            clear_ok = (
                uncond
                and can_clear
                and redir.safe_clear
                and not _has_opaque_hs(extra_hs)
            )
            if self.braces:
                self.braces[-1][1].append(
                    _BraceEntry(
                        texts,
                        write_uncond,
                        True,
                        redir.truncated,
                        clear_ok,
                    )
                )
            else:
                self.apply(
                    texts,
                    uncond=write_uncond,
                    truncate=redir.truncated,
                    clear_clears=clear_ok,
                )
        elif self.braces and stdout_ok and payloads:
            self.braces[-1][1].append(_BraceEntry(payloads, uncond, False))


def _update_control_depth(
    segment: list[str], depth: int, cases: list[str]
) -> tuple[list[str], int]:
    while segment:
        head = segment[0]
        if head == "time":
            after = skip_time_flags(segment, 1)
            if after < len(segment) and segment[after] in (BLOCK_OPENERS | {"{", "!"}):
                segment = segment[after:]
                continue
            break
        if head in BLOCK_OPENERS:
            depth += 1
            if head == "case":
                cases.append("word")
        elif head in BLOCK_CLOSERS:
            depth = max(0, depth - 1)
            if head == "esac" and cases:
                cases.pop()
        elif head not in BLOCK_BRANCHES and head not in {"then", "do", "!"}:
            break
        segment = segment[1:]
    if cases and cases[-1] == "word" and "in" in segment:
        cases[-1] = "pattern"
    return segment, depth


def _step_github_env_boundary(
    op: str,
    depth: int,
    pipe_cond: bool,
    cases: list[str],
    subshell_conds: list[bool],
) -> tuple[int, bool]:
    if op in {";", "&"}:
        return depth, False
    if op in {";;", ";&", ";;&"}:
        if cases:
            cases[-1] = "pattern"
        return depth, False
    if cases and cases[-1] == "pattern":
        if op == ")":
            cases[-1] = "body"
        return depth, False
    if op == "(":
        subshell_conds.append(pipe_cond)
        return depth + int(pipe_cond), False
    if op == ")" and subshell_conds:
        return max(0, depth - int(subshell_conds.pop())), False
    return depth, pipe_cond


def _script_github_env_tokens(script: str) -> tuple[set[str], set[str]]:
    if "GITHUB_ENV" not in script:
        return set(), set()
    collector = _GithubEnvCollector()
    depth = 0
    cases: list[str] = []
    subshell_conds: list[bool] = []
    for _, logical, heredoc_body in logical_shell_lines(script):
        segments = split_shell_segments(logical)
        pipe_cond = False
        for idx, cur in enumerate(segments):
            if not cur.tokens:
                if cur.op in {"&&", "||"}:
                    pipe_cond = True
                else:
                    depth, pipe_cond = _step_github_env_boundary(
                        cur.op, depth, pipe_cond, cases, subshell_conds
                    )
                continue
            if cur.op not in PIPE_OPS:
                pipe_cond = cur.op in {"&&", "||"}
            segment, depth = _update_control_depth(cur.tokens, depth, cases)
            while segment and segment[0] == "{":
                collector.braces.append((depth == 0 and not pipe_cond, []))
                segment, depth = _update_control_depth(segment[1:], depth, cases)
            if segment:
                drop = len(cur.tokens) - len(segment)
                seg_redirs = {i - drop for i in cur.redir_tokens if i >= drop}
                seg_hs = {i - drop for i in cur.herestring_tokens if i >= drop}
                uncond = depth == 0 and not pipe_cond
                stdout_ok = not cur.redirs_out and _pipe_preserves_stdout(segments, idx)
                or_fallback = idx + 1 < len(segments) and segments[idx + 1].op == "||"
                collector.collect_segment(
                    segment,
                    seg_redirs,
                    seg_hs,
                    heredoc_body,
                    piped_payloads=_piped_tee_payloads(segments, idx),
                    uncond=uncond,
                    stdout_ok=stdout_ok,
                    can_clear=not cur.redirs_file_in,
                    or_fallback=or_fallback,
                )
    collector.flush_unclosed_direct()
    return collector.added, collector.cleared


def _job_mise_token_hits(
    name: str, text: str, job_name: object, job: dict[str, object], wf_env: object
) -> list[str]:
    if not isinstance(steps := job.get("steps"), list):
        return []
    hits: list[str] = []
    events_by_var: dict[str, list[tuple[str | None, bool]]] = {}
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or not isinstance(
            run_text := step.get("run"), str
        ):
            continue
        cond = (str(v).strip() or None) if (v := step.get("if")) is not None else None
        env = inherited_github_env(events_by_var, cond)
        tokens = effective_env_tokens(wf_env, job.get("env"), env, step.get("env"))
        if found := first_unauthenticated_mise(run_text, tokens):
            offset, hit_line = found
            raw_lines = run_text.splitlines()
            raw_hit = raw_lines[offset].strip() if offset < len(raw_lines) else hit_line
            first = next((s for r in raw_lines if (s := r.strip()) and s[0] != "#"), "")
            targets = (raw_hit, first)
            pos = next((p for t in targets if t and (p := text.find(t)) >= 0), -1)
            line_no = text.count("\n", 0, pos) + 1 if pos >= 0 else 1
            label = step.get("name") or f"#{index}"
            hits.append(
                f"{name}:{line_no} job {job_name} step {label!r} invokes mise "
                "without GITHUB_TOKEN, MISE_GITHUB_TOKEN or MISE_GITHUB_CREDENTIAL_COMMAND"
            )
        step_added, step_cleared = _script_github_env_tokens(run_text)
        for is_add, names in ((False, step_cleared), (True, step_added)):
            for var in names:
                events_by_var.setdefault(var, []).append((cond, is_add))
    return hits


def workflow_parts(text: str) -> tuple[dict[object, object], dict[object, object]]:
    """The workflow mapping and its jobs mapping; both empty when the text is not a workflow."""
    try:
        import yaml
    except ImportError:
        return {}, {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return {}, {}
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return (data, jobs) if isinstance(jobs, dict) else ({}, {})


def mise_token_hits(name: str, text: str) -> list[str]:
    """Refuse workflow `run:` steps invoking `mise` without a GitHub token mise reads."""
    if "mise" not in text:
        return []
    data, jobs = workflow_parts(text)
    return [
        hit
        for job_name, job in jobs.items()
        if isinstance(job, dict)
        for hit in _job_mise_token_hits(name, text, job_name, job, data.get("env"))
    ]


def report_cache_problems(root: Path, changes: dict[str, str]) -> None:
    for path in sorted((root / ".github/workflows").glob("*")):
        if path.is_file() and path.suffix in {".yml", ".yaml"}:
            relative = path.relative_to(root).as_posix()
            text = changes.get(relative, path.read_text())
            for message in (
                *tool_directory_messages(relative, text),
                *browser_cache_messages(relative, text),
                *playwright_install_messages(relative, text),
            ):
                print(message, file=sys.stderr)
