"""Shell-aware workflow runner inspection for CI mise token enforcement."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

MISE_TOKEN_VARS = frozenset(
    {"GITHUB_TOKEN", "MISE_GITHUB_TOKEN", "MISE_GITHUB_CREDENTIAL_COMMAND"}
)
MISE_SUBCOMMANDS = (
    frozenset({"install", "i", "exec", "x", "use", "u", "upgrade", "up", "env", "run"})
    | frozenset({"r", "ls-remote", "latest", "outdated", "plugins", "plugin"})
    | frozenset({"registry", "self-update", "sync", "tool", "trust", "reshim"})
)
MISE_FLAGS_WITH_VALUE = frozenset(
    {"-C", "--cd", "-E", "--env", "--profile", "-j", "--jobs"}
)
SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")"})
PIPE_OPS = frozenset({"|", "|&"})
CONT_OPS = frozenset({"|", "|&", "&&", "||"})
BLOCK_OPENERS = frozenset({"if", "case", "for", "while", "until"})
BLOCK_BRANCHES = frozenset({"elif", "else"})
BLOCK_CLOSERS = frozenset({"fi", "esac", "done"})
SHELL_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "while", "until", "do", "fi", "!", "{"}
)
LAUNCHER_VALUE_FLAGS = frozenset({"-p", "--package", "-u", "--unset", "-C", "--cwd"})
TIME_NO_ARG_SHORT = frozenset({"a", "h", "l", "p", "q", "v"})
TIME_VALUE_LONG = frozenset({"--format", "--output"})
TWO_WORD_LAUNCHERS = frozenset({("bun", "x"), ("pnpm", "dlx")})
HEREDOC_DELIM_STOPS = frozenset({" ", "\t", ";", "&", "|", "(", ")", "<", ">", "#"})
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
MISE_ARRAY_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=\([^)]*\bmise\b[^)]*\)$")


def _has_line_continuation(line: str) -> bool:
    s = line.lstrip()
    return (
        bool(s)
        and not s.startswith("#")
        and (len(line) - len(line.rstrip("\\"))) % 2 == 1
    )


def _consume_quoted(
    line: str, index: int, quote: str, word: list[str], substs: list[str] | None = None
) -> int:
    index += 1
    while index < len(line):
        char = line[index]
        if quote == '"' and char == "$" and line[index : index + 2] == "$(":
            index = _consume_cmd_subst(line, index, word, substs)
            continue
        if char == "\\" and quote == '"' and index + 1 < len(line):
            word.append(line[index + 1])
            index += 2
            continue
        if char == quote:
            return index + 1
        word.append(char)
        index += 1
    return index


def _finish_case_word(token: list[str], cases: list[str], cmd_start: bool) -> bool:
    if not token:
        return cmd_start
    word = "".join(token)
    token.clear()
    if word == "case" and cmd_start and (not cases or cases[-1] != "pattern"):
        cases.append("word")
        return False
    if word == "in" and cases and cases[-1] == "word":
        cases[-1] = "pattern"
        return False
    if word == "esac" and cases:
        cases.pop()
        return True
    return cmd_start and (word in SHELL_KEYWORDS or word in {"time", "-p", "--"})


def _scan_subst_operator(
    line: str, index: int, depth: int, cases: list[str], cmd_start: bool
) -> tuple[int, int, bool]:
    op = _read_shell_op(line, index)
    if op in {";;&", ";;", ";&"}:
        if cases:
            cases[-1] = "pattern"
        return index + len(op), depth, True
    if op == "(":
        if not (cases and cases[-1] == "pattern"):
            depth += 1
        return index + 1, depth, True
    if op == ")":
        if cases and cases[-1] == "pattern":
            cases[-1] = "body"
            return index + 1, depth, True
        return index + 1, depth - 1, False
    if op in {";", "&", "|", "|&", "&&", "||", "\n"}:
        return index + len(op), depth, True
    return index + 1, depth, cmd_start


def _scan_cmd_subst_end(line: str, index: int) -> tuple[int, bool]:
    depth, cmd_start = 1, True
    cases: list[str] = []
    token: list[str] = []
    while index < len(line) and depth > 0:
        char = line[index]
        if char in {"'", '"'}:
            _finish_case_word(token, cases, cmd_start)
            index, cmd_start = _consume_quoted(line, index, char, []), False
            continue
        if char == "\\" and index + 1 < len(line):
            token.append(line[index + 1])
            index += 2
            continue
        if char == "#" and not token:
            nl = line.find("\n", index)
            index, cmd_start = len(line) if nl < 0 else nl + 1, True
            continue
        if char == "$" and line[index : index + 2] == "$(":
            _finish_case_word(token, cases, cmd_start)
            index, closed = _scan_cmd_subst_end(line, index + 2)
            cmd_start = False
            if not closed:
                return index, False
            continue
        if char.isspace() or char in SHELL_OPERATORS:
            cmd_start = _finish_case_word(token, cases, cmd_start)
            index, depth, cmd_start = _scan_subst_operator(
                line, index, depth, cases, cmd_start
            )
            continue
        token.append(char)
        index += 1
    return index, depth == 0


def _consume_cmd_subst(
    line: str, index: int, word: list[str], substs: list[str] | None = None
) -> int:
    end, closed = _scan_cmd_subst_end(line, index + 2)
    word.append(line[index:end])
    if substs is not None and closed:
        substs.append(line[index + 2 : end - 1])
    return end


def _read_heredoc_delimiter(line: str, index: int) -> tuple[str, int]:
    delim: list[str] = []
    while index < len(line) and line[index] not in HEREDOC_DELIM_STOPS:
        char = line[index]
        if char in {"'", '"'}:
            index = _consume_quoted(line, index, char, delim)
            continue
        if char == "\\" and index + 1 < len(line):
            delim.append(line[index + 1])
            index += 2
            continue
        delim.append(char)
        index += 1
    return "".join(delim), index


def _find_heredocs(line: str) -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    index, word_open = 0, False
    while index < len(line):
        char = line[index]
        if char in {"'", '"'}:
            index, word_open = _consume_quoted(line, index, char, []), True
            continue
        if char == "\\" and index + 1 < len(line):
            index, word_open = index + 2, True
            continue
        if char == "#" and not word_open:
            break
        if line[index : index + 3] == "<<<":
            index, word_open = index + 3, False
            continue
        if line[index : index + 2] == "<<":
            pos = index + 2
            strip_tabs = pos < len(line) and line[pos] == "-"
            pos += int(strip_tabs)
            while pos < len(line) and line[pos] in {" ", "\t"}:
                pos += 1
            delim, index = _read_heredoc_delimiter(line, pos)
            if delim:
                found.append((delim, strip_tabs))
            word_open = False
            continue
        word_open = not char.isspace()
        index += 1
    return found


def _unclosed_cmd_subst_depth(line: str) -> int:
    in_double = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == "'" and not in_double:
            index = _consume_quoted(line, index, "'", [])
            continue
        if char == "\\" and index + 1 < len(line):
            index += 2
            continue
        if char == '"':
            in_double = not in_double
        elif (
            char == "#" and not in_double and (index == 0 or line[index - 1].isspace())
        ):
            nl = line.find("\n", index)
            index = len(line) if nl < 0 else nl + 1
            continue
        elif char == "$" and line[index : index + 2] == "$(":
            index, closed = _scan_cmd_subst_end(line, index + 2)
            if not closed:
                return 1
            continue
        index += 1
    return 0


def _op_continuation_cut(line: str) -> tuple[int, str] | None:
    index, last_op, cut = 0, "", len(line)
    while index < len(line):
        char = line[index]
        if char in {"'", '"'}:
            index, last_op = _consume_quoted(line, index, char, []), ""
        elif char == "\\" and index + 1 < len(line):
            index, last_op = index + 2, ""
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            cut = index
            break
        elif char.isspace():
            index += 1
        elif char == "$" and line[index : index + 2] == "$(":
            index, _ = _scan_cmd_subst_end(line, index + 2)
            last_op = ""
        elif char in {"|", "&"} and (index == 0 or line[index - 1] != ">"):
            op = _read_shell_op(line, index)
            last_op = op if op in CONT_OPS else ""
            index += len(op)
        else:
            last_op = ""
            index += 1
    return (cut, last_op) if last_op in CONT_OPS else None


def _join_logical_line(raw: list[str], index: int) -> tuple[int, str]:
    parts = [raw[index]]
    while index + 1 < len(raw):
        if _has_line_continuation(parts[-1]):
            parts[-1] = parts[-1][:-1]
            index += 1
            parts.append(raw[index])
        elif _unclosed_cmd_subst_depth("".join(parts)) > 0:
            index += 1
            parts.append("\n" + raw[index])
        elif (
            not _find_heredocs("".join(parts))
            and (cont := _op_continuation_cut(parts[-1])) is not None
        ):
            parts[-1] = parts[-1][: cont[0]]
            index += 1
            if (nxt := raw[index].strip()) and not nxt.startswith("#"):
                parts.append(" " + raw[index])
        else:
            break
    return index, "".join(parts)


def logical_shell_lines(script: str) -> list[tuple[int, str, list[str]]]:
    """Join backslash, operator, and multiline $(...) continuations, separating heredocs."""
    raw = script.splitlines()
    out: list[tuple[int, str, list[str]]] = []
    pending: deque[tuple[str, bool, list[str]]] = deque()
    carry_op, index = "", 0
    while index < len(raw):
        if pending:
            delim, strip_tabs, body = pending[0]
            cand = raw[index].lstrip("\t") if strip_tabs else raw[index]
            if cand == delim:
                pending.popleft()
            else:
                body.append(cand)
            index += 1
            continue
        start = index
        index, joined = _join_logical_line(raw, index)
        if (stripped := joined.strip()) and not stripped.startswith("#"):
            line_text = f"{carry_op} {stripped}" if carry_op else stripped
            carry_op = ""
            heredocs = _find_heredocs(joined)
            heredoc_body: list[str] = []
            if heredocs:
                pending.extend((d, st, heredoc_body) for d, st in heredocs)
                if (cont := _op_continuation_cut(joined)) is not None:
                    carry_op = cont[1]
            out.append((start, line_text, heredoc_body))
        index += 1
    return out


def _read_shell_op(line: str, index: int) -> str:
    if line[index : index + 3] == ";;&":
        return ";;&"
    if line[index : index + 2] in {"&&", "||", ";;", ";&", "|&"}:
        return line[index : index + 2]
    return line[index]


@dataclass(slots=True)
class ShellSegment:
    op: str
    tokens: list[str]
    substs: list[str] = field(default_factory=list)
    redirs_out: bool = False
    redirs_in: bool = False
    redirs_file_in: bool = False
    redir_tokens: set[int] = field(default_factory=set)
    herestring_tokens: set[int] = field(default_factory=set)


def is_non_stdout_fd_prefix(prefix: str) -> bool:
    return (prefix.isdigit() and prefix != "1") or (
        prefix.startswith("{") and prefix.endswith("}") and prefix[1:-1].isidentifier()
    )


def _push_shell_op(
    op: str,
    cur: ShellSegment,
    out: list[ShellSegment],
) -> ShellSegment:
    if cur.tokens or cur.substs or (op == "(" and cur.op):
        out.append(cur)
    if op in {"(", ")", ";;", ";&", ";;&"}:
        out.append(ShellSegment(op, []))
        return ShellSegment("", [])
    return ShellSegment(op, [])


def _is_shell_op_at(line: str, i: int) -> bool:
    c = line[i]
    if c not in SHELL_OPERATORS:
        return False
    if c == "|":
        return i == 0 or line[i - 1] != ">"
    if c == "&":
        return line[i : i + 2] != "&>" and (i == 0 or line[i - 1] not in {">", "<"})
    return True


def _track_unquoted_redir(
    line: str,
    index: int,
    word: list[str],
    saw_gt: bool,
    saw_lt: bool,
    saw_hs: bool,
    cur: ShellSegment,
) -> tuple[bool, bool, bool]:
    char = line[index]
    if char == ">" and not saw_gt and not (word and word[-1] == "<"):
        prefix = "".join(word)
        if not is_non_stdout_fd_prefix(prefix):
            cur.redirs_out = True
        return True, saw_lt, saw_hs
    if char == "<" and not saw_lt:
        prefix = "".join(word)
        if prefix in {"", "0"} or not prefix.isdigit():
            cur.redirs_in = True
        if line[index : index + 2] not in {"<<", "<&"}:
            cur.redirs_file_in = True
        return saw_gt, True, saw_hs or line[index : index + 3] == "<<<"
    return saw_gt, saw_lt, saw_hs


def _consume_shell_atom(
    line: str, index: int, word: list[str], substs: list[str]
) -> int | None:
    char = line[index]
    if char in {"'", '"'}:
        return _consume_quoted(line, index, char, word, substs)
    if char == "$" and line[index : index + 2] == "$(":
        return _consume_cmd_subst(line, index, word, substs)
    if char == "\\" and index + 1 < len(line):
        word.append(line[index + 1])
        return index + 2
    return None


def _finish_word(
    cur: ShellSegment, word: list[str], *, saw_gt: bool, saw_hs: bool
) -> None:
    cur.tokens.append("".join(word))
    if saw_gt:
        cur.redir_tokens.add(len(cur.tokens) - 1)
    if saw_hs:
        cur.herestring_tokens.add(len(cur.tokens) - 1)


def split_shell_segments(line: str) -> list[ShellSegment]:
    out: list[ShellSegment] = []
    cur = ShellSegment("", [])
    word: list[str] | None = None
    index, saw_gt, saw_lt, saw_hs = 0, False, False, False
    while index < len(line):
        char = line[index]
        if char == "#" and word is None:
            break
        if char.isspace() or _is_shell_op_at(line, index):
            if word is not None:
                _finish_word(cur, word, saw_gt=saw_gt, saw_hs=saw_hs)
                word, saw_gt, saw_lt, saw_hs = None, False, False, False
            if _is_shell_op_at(line, index):
                op = _read_shell_op(line, index)
                cur = _push_shell_op(op, cur, out)
                index += len(op)
            else:
                index += 1
            continue
        word = [] if word is None else word
        if (nxt := _consume_shell_atom(line, index, word, cur.substs)) is not None:
            index = nxt
            continue
        if (
            not cur.tokens
            and word == ["}"]
            and (char in {">", "<"} or line[index : index + 2] == "&>")
        ):
            cur.tokens.append("}")
            word.clear()
            saw_gt, saw_lt, saw_hs = False, False, False
        saw_gt, saw_lt, saw_hs = _track_unquoted_redir(
            line, index, word, saw_gt, saw_lt, saw_hs, cur
        )
        word.append(char)
        index += 1
    if word is not None:
        _finish_word(cur, word, saw_gt=saw_gt, saw_hs=saw_hs)
    if cur.tokens or cur.substs or cur.op == "||":
        out.append(cur)
    return out


def _skip_flags(tokens: list[str], index: int) -> int:
    while index < len(tokens) and tokens[index].startswith("-"):
        flag = tokens[index]
        if flag == "--":
            return index + 1
        index += 2 if flag in LAUNCHER_VALUE_FLAGS else 1
    return index


def skip_time_flags(tokens: list[str], index: int) -> int:
    while index < len(tokens) and tokens[index].startswith("-"):
        flag = tokens[index]
        if flag == "--":
            return index + 1
        takes_value = flag in TIME_VALUE_LONG or (
            len(flag) >= 2
            and flag[1] != "-"
            and flag[-1] in {"f", "o"}
            and all(ch in TIME_NO_ARG_SHORT for ch in flag[1:-1])
        )
        index += 2 if takes_value else 1
    return index


def skip_launcher_prefix(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens):
        word = tokens[index]
        if word in SHELL_KEYWORDS or ENV_ASSIGN.match(word):
            index += 1
        elif (base := PurePosixPath(word).name) == "time":
            index = skip_time_flags(tokens, index + 1)
        elif base in {"env", "command", "exec", "sudo", "nohup", "bunx", "npx"}:
            index = _skip_flags(tokens, index + 1)
        elif (
            index + 1 < len(tokens) and (base, tokens[index + 1]) in TWO_WORD_LAUNCHERS
        ):
            index = _skip_flags(tokens, index + 2)
        else:
            break
    return tokens[index:]


def _is_mise_head(word: str, mise_vars: set[str]) -> bool:
    return PurePosixPath(word).name == "mise" or any(
        word in {f"${var}", f"${{{var}}}", f"${{{var}[@]}}"} for var in mise_vars
    )


def _apply_env_flags(segment: list[str], index: int, active: set[str]) -> int:
    while index < len(segment) and segment[index].startswith("-"):
        flag = segment[index]
        if flag == "--":
            return index + 1
        if flag in {"-i", "--ignore-environment", "-"}:
            active.clear()
        elif flag in {"-u", "--unset"} and index + 1 < len(segment):
            active.discard(segment[index + 1])
            index += 1
        elif flag.startswith("--unset="):
            active.discard(flag.split("=", 1)[1])
        index += 1
    return index


def _effective_segment_tokens(segment: list[str], exported_vars: set[str]) -> set[str]:
    active, index = set(exported_vars), 0
    while index < len(segment):
        word = segment[index]
        if word in SHELL_KEYWORDS:
            index += 1
        elif ENV_ASSIGN.match(word):
            var, val = word.split("=", 1)
            if var in MISE_TOKEN_VARS:
                if val.strip() != "":
                    active.add(var)
                else:
                    active.discard(var)
            index += 1
        elif (base := PurePosixPath(word).name) == "time":
            index = skip_time_flags(segment, index + 1)
        elif base == "env":
            index = _apply_env_flags(segment, index + 1, active)
        else:
            break
    return active


def _segment_unauthenticated_mise(
    segment: list[str], mise_vars: set[str], effective_tokens: set[str]
) -> bool:
    args = skip_launcher_prefix(segment)
    if not args:
        return False
    if PurePosixPath(args[0]).name in {"sh", "bash"} and "-c" in args[1:]:
        pos = args.index("-c")
        if pos + 1 < len(args):
            return bool(first_unauthenticated_mise(args[pos + 1], effective_tokens))
    if effective_tokens or not _is_mise_head(args[0], mise_vars):
        return False
    index = 1
    while index < len(args) and args[index].startswith("-"):
        flag = args[index]
        index += 2 if flag in MISE_FLAGS_WITH_VALUE else 1
    return index < len(args) and args[index] in MISE_SUBCOMMANDS


@dataclass
class _ShellState:
    assigned: set[str]
    exported: set[str]
    scopes: list[set[str]] = field(default_factory=list)
    cases: list[str] = field(default_factory=list)
    allexport: bool = False

    def copy(self) -> _ShellState:
        return _ShellState(
            set(self.assigned),
            set(self.exported),
            [set(scope) for scope in self.scopes],
            list(self.cases),
            self.allexport,
        )

    def clear_top_scope(self, *, pop: bool = False) -> None:
        if not self.scopes:
            return
        cleared = self.scopes.pop() if pop else self.scopes[-1]
        self.exported.difference_update(cleared)
        self.assigned.difference_update(cleared)
        if not pop:
            cleared.clear()

    def discard(self, names: set[str]) -> None:
        self.assigned.difference_update(names)
        self.exported.difference_update(names)
        for scope in self.scopes:
            scope.difference_update(names)

    def step_block(self, head: str) -> bool:
        if head in BLOCK_OPENERS:
            self.scopes.append(set())
            if head == "case":
                self.cases.append("word")
        elif head in BLOCK_BRANCHES:
            self.clear_top_scope()
        elif head in BLOCK_CLOSERS:
            self.clear_top_scope(pop=True)
            if head == "esac" and self.cases:
                self.cases.pop()
        else:
            return head in SHELL_KEYWORDS
        return True


def _record_token_assignment(
    var: str, val: str, state: _ShellState, *, export: bool, cond: bool
) -> None:
    if var not in MISE_TOKEN_VARS:
        return
    if val.strip() == "":
        state.discard({var})
        return
    if cond:
        return
    is_new = var not in (state.exported if export else state.assigned)
    state.assigned.add(var)
    if export:
        state.exported.add(var)
    if state.scopes and is_new:
        state.scopes[-1].add(var)


def _apply_export_segment(args: list[str], state: _ShellState, *, cond: bool) -> None:
    for arg in args:
        if arg.startswith("-"):
            continue
        if "=" in arg:
            var, val = arg.split("=", 1)
            _record_token_assignment(var, val, state, export=True, cond=cond)
        elif not cond and arg in state.assigned:
            if state.scopes and arg not in state.exported:
                state.scopes[-1].add(arg)
            state.exported.add(arg)


def _consume_control_keywords(
    segment: list[str],
    state: _ShellState,
    op: str,
    braces: list[tuple[_ShellState, bool, bool]],
) -> tuple[list[str], bool]:
    opened_brace = False
    while segment:
        if state.cases and state.cases[-1] != "body":
            if state.cases[-1] == "pattern" and segment[0] == "esac":
                state.step_block("esac")
                segment = segment[1:]
                continue
            break
        if segment[0] == "time":
            segment = segment[skip_time_flags(segment, 1) :]
        elif segment[0] == "{":
            is_cond = op in {"&&", "||"}
            braces.append((state.copy(), op in PIPE_OPS, is_cond))
            if is_cond:
                state.scopes.append(set())
            opened_brace, segment = True, segment[1:]
        elif state.step_block(segment[0]):
            segment = segment[1:]
        else:
            break
    if state.cases and state.cases[-1] == "word" and "in" in segment:
        state.cases[-1] = "pattern"
    return ([] if state.cases and state.cases[-1] != "body" else segment), opened_brace


def _update_shell_token_state(
    segment: list[str], state: _ShellState, *, cond: bool
) -> bool:
    """Track export/unset/set -a state; returns True when segment is state-only."""
    if segment[0] == "set":
        if not cond and not state.scopes:
            if "-a" in segment[1:] or segment[1:3] == ["-o", "allexport"]:
                state.allexport = True
            elif "+a" in segment[1:] or segment[1:3] == ["+o", "allexport"]:
                state.allexport = False
        return True
    if segment[0] == "unset":
        state.discard(set(segment[1:]))
        return True
    if segment[0] == "export":
        _apply_export_segment(segment[1:], state, cond=cond)
        return True
    if all(ENV_ASSIGN.match(word) for word in segment):
        for word in segment:
            var, val = word.split("=", 1)
            _record_token_assignment(var, val, state, export=state.allexport, cond=cond)
        return True
    return False


def _apply_shell_boundary(
    op: str, state: _ShellState, subshell_stack: list[_ShellState]
) -> _ShellState:
    if op in {";;", ";&", ";;&"}:
        state.clear_top_scope()
        if state.cases:
            state.cases[-1] = "pattern"
    elif state.cases and state.cases[-1] == "pattern":
        if op == ")":
            state.cases[-1] = "body"
    elif op == "(":
        subshell_stack.append(state.copy())
    elif op == ")" and subshell_stack:
        return subshell_stack.pop()
    return state


def _close_brace_scope(
    state: _ShellState, braces: list[tuple[_ShellState, bool, bool]], *, piped: bool
) -> _ShellState:
    if not braces:
        return state
    saved, pipe_brace, cond_brace = braces.pop()
    if pipe_brace or piped:
        return saved
    if cond_brace:
        state.clear_top_scope(pop=True)
    return state


def first_unauthenticated_mise(
    script: str, base_tokens: set[str]
) -> tuple[int, str] | None:
    if "mise" not in script:
        return None
    mise_vars: set[str] = set()
    state = _ShellState(set(base_tokens), set(base_tokens))
    subshell_stack: list[_ShellState] = []
    braces: list[tuple[_ShellState, bool, bool]] = []
    for offset, logical, _ in logical_shell_lines(script):
        if match := MISE_ARRAY_ASSIGN.match(logical):
            mise_vars.add(match[1])
            continue
        segments = split_shell_segments(logical)
        for idx, cur in enumerate(segments):
            if any(
                first_unauthenticated_mise(s, set(state.exported)) for s in cur.substs
            ):
                return offset, logical
            if not cur.tokens:
                state = _apply_shell_boundary(cur.op, state, subshell_stack)
                continue
            piped = idx + 1 < len(segments) and segments[idx + 1].op in PIPE_OPS
            segment, opened = _consume_control_keywords(
                cur.tokens, state, cur.op, braces
            )
            if segment and segment[0] == "}":
                state = _close_brace_scope(state, braces, piped=piped)
                continue
            cond = (not opened and cur.op in {"&&", "||", "|", "|&"}) or piped
            if not segment or _update_shell_token_state(segment, state, cond=cond):
                continue
            effective = _effective_segment_tokens(segment, state.exported)
            if _segment_unauthenticated_mise(segment, mise_vars, effective):
                return offset, logical
    return None


def effective_env_tokens(*mappings: object) -> set[str]:
    merged: dict[str, object] = {}
    for mapping in mappings:
        if isinstance(mapping, Mapping):
            merged.update({k: v for k, v in mapping.items() if isinstance(k, str)})
    return {
        n
        for n in MISE_TOKEN_VARS
        if (v := merged.get(n)) is not None and str(v).strip()
    }
