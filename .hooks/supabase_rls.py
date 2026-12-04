"""SQL lexer and uncorrelated-InitPlan analyzer for RLS auth.uid()/jwt()/role() policies."""

import re
from pathlib import PurePosixPath

from supabase_sql_ddl import (
    PolicyHit,
    PolicyState,
    SchemaState,
    TableKey,
    apply_ddl_statement,
    paren_pairs,
    record_active_policy,
    rename_active_policy,
    resolve_table_key,
)
from supabase_sql_exec import executed_sql_bodies

DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
SQL_COMMENT_STOP = re.compile(r"--|/\*|['\"$]")
SQL_DIALECT_STOP = re.compile(r"--|/\*|['\"`$]|\[")
SQL_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DO_OR_EXEC = re.compile(r"\b(?:do|execute)\b", re.IGNORECASE)
RLS_AUTH_FUNCTIONS = frozenset({"uid", "jwt", "role"})
RLS_AUTH_HEADER = (
    "HE-HOT-PATH: Wrap auth.uid(), auth.jwt() and auth.role() in (SELECT ...) "
    "inside CREATE/ALTER POLICY so Postgres caches the result once per query instead of per row."
)
ALLOWED_SCHEMAS = frozenset({"auth", "pg_catalog"})
CLAUSE_KEYWORDS = frozenset(
    {
        "from",
        "where",
        "join",
        "inner",
        "left",
        "right",
        "full",
        "outer",
        "cross",
        "natural",
        "on",
        "using",
        "group",
        "order",
        "by",
        "asc",
        "desc",
        "nulls",
        "first",
        "last",
        "having",
        "limit",
        "offset",
        "fetch",
        "next",
        "rows",
        "only",
        "union",
        "intersect",
        "except",
        "all",
        "any",
        "some",
        "exists",
    }
)
ALIAS_STOP_WORDS = CLAUSE_KEYWORDS | frozenset({"set", "for", "window", "lateral"})
PLPGSQL_STMT_STARTS = frozenset({"begin", "then", "else", "loop", "declare"})
PG_E_SIMPLE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
}
TYPE_KEYWORDS = frozenset(
    {
        "text",
        "uuid",
        "int",
        "int2",
        "int4",
        "int8",
        "integer",
        "bigint",
        "smallint",
        "numeric",
        "decimal",
        "real",
        "float",
        "float4",
        "float8",
        "boolean",
        "bool",
        "json",
        "json" + "b",
        "varchar",
        "char",
        "character",
        "varying",
        "timestamptz",
        "timestamp",
        "date",
        "time",
        "interval",
        "regrole",
        "double",
        "precision",
        "with",
        "without",
        "zone",
    }
)
INITPLAN_SAFE_WORDS = frozenset(
    {
        "select",
        "null",
        "true",
        "false",
        "and",
        "or",
        "not",
        "is",
        "in",
        "like",
        "ilike",
        "between",
        "case",
        "when",
        "then",
        "else",
        "end",
        "as",
        "cast",
        "distinct",
        "array",
        "current_user",
        "session_user",
        "current_role",
        "current_date",
        "current_time",
        "current_timestamp",
        "localtime",
        "localtimestamp",
        "user",
    }
)


def _skip_block_comment(text: str, index: int) -> tuple[int, int]:
    depth, newlines, position = 1, 0, index + 2
    while position < len(text) and depth:
        if text.startswith("/*", position):
            depth += 1
            position += 2
        elif text.startswith("*/", position):
            depth -= 1
            position += 2
        else:
            newlines += text[position] == "\n"
            position += 1
    return position, newlines


def _skip_quoted(
    text: str, index: int, quote: str, backslash: bool = False
) -> tuple[int, int]:
    newlines, position = 0, index + 1
    while position < len(text):
        char = text[position]
        if backslash and char == "\\" and position + 1 < len(text):
            newlines += text[position + 1] == "\n"
            position += 2
        elif char == quote:
            if position + 1 < len(text) and text[position + 1] == quote:
                position += 2
            else:
                return position + 1, newlines
        else:
            newlines += char == "\n"
            position += 1
    return position, newlines


def _skip_dollar_quote(text: str, index: int, tag: str) -> tuple[int, int]:
    close = text.find(tag, index + len(tag))
    end = len(text) if close < 0 else close + len(tag)
    return end, text.count("\n", index, end)


def _skip_sql_quote(text: str, at: int, tok: str) -> int:
    bs = tok == "'" and at > 0 and text[at - 1] in "eE"
    return _skip_quoted(text, at, tok, backslash=bs)[0]


def _advance_sql_literal(text: str, at: int, tok: str) -> int:
    if tok in ("'", '"'):
        return _skip_sql_quote(text, at, tok)
    if dtag := DOLLAR_TAG.match(text, at):
        return _skip_dollar_quote(text, at, dtag[0])[0]
    return at + 1


def _strip_bracket_end(text: str, at: int, bounds: list[int]) -> int | None:
    if at < bounds[1]:
        return None
    close = text.find("]", at + 1, bounds[0])
    if close >= 0:
        return close + 1
    bounds[1] = bounds[0]
    return None


def _strip_sql_span_end(
    text: str,
    at: int,
    tok: str,
    strip_strings: bool,
    strip_idents: bool,
    bounds: list[int],
) -> int | None:
    if tok == "--":
        return bounds[0]
    if tok == "/*":
        return _skip_block_comment(text, at)[0]
    if not strip_strings:
        return None
    if tok == "'" or (strip_idents and tok in ('"', "`")):
        return _skip_sql_quote(text, at, tok)
    if strip_idents and tok == "[":
        return _strip_bracket_end(text, at, bounds)
    return None


def sql_without_comments(
    text: str, *, strip_strings: bool = False, strip_idents: bool = True
) -> str:
    """Strip SQL -- and nested /* */ comments (and optionally quoted literals/identifiers) in strict O(N) time."""
    if not strip_strings and "--" not in text and "/*" not in text:
        return text
    stop = SQL_DIALECT_STOP if strip_strings and strip_idents else SQL_COMMENT_STOP
    out: list[str] = []
    pos, last = 0, 0
    bounds = [-1, -1]
    while match := stop.search(text, pos):
        at, tok = match.start(), match[0]
        if at > bounds[0]:
            nl = text.find("\n", at)
            bounds[0] = len(text) if nl < 0 else nl
        if (
            end := _strip_sql_span_end(
                text, at, tok, strip_strings, strip_idents, bounds
            )
        ) is not None:
            out.extend((text[last:at], " "))
            pos = last = end
        else:
            pos = _advance_sql_literal(text, at, tok)
    out.append(text[last:])
    return "".join(out)


def _decode_pg_hex(raw: str, idx: int, max_digits: int) -> tuple[str, int] | None:
    end = idx
    while (
        end < len(raw)
        and end - idx < max_digits
        and raw[end] in "0123456789abcdefABCDEF"
    ):
        end += 1
    if end == idx:
        return None
    code = int(raw[idx:end], 16)
    return (chr(code), end) if 0 <= code <= 0x10FFFF else None


def _decode_pg_escape(raw: str, idx: int) -> tuple[str, int]:
    ch = raw[idx]
    if ch in PG_E_SIMPLE_ESCAPES:
        return PG_E_SIMPLE_ESCAPES[ch], idx + 1
    if ch == "x" and (res := _decode_pg_hex(raw, idx + 1, 2)) is not None:
        return res
    if ch in "uU":
        need = 4 if ch == "u" else 8
        if (
            idx + 1 + need <= len(raw)
            and (res := _decode_pg_hex(raw, idx + 1, need))
            and res[1] == idx + 1 + need
        ):
            return res
    if ch in "01234567":
        end = idx + 1
        while end < len(raw) and end - idx < 3 and raw[end] in "01234567":
            end += 1
        return chr(int(raw[idx:end], 8)), end
    return ch, idx + 1


def _unescape_pg_e_string(raw: str) -> str:
    text = raw.replace("''", "'")
    if "\\" not in text:
        return text
    out: list[str] = []
    idx, length = 0, len(text)
    while idx < length:
        if text[idx] == "\\" and idx + 1 < length:
            decoded, idx = _decode_pg_escape(text, idx + 1)
            out.append(decoded)
        else:
            out.append(text[idx])
            idx += 1
    return "".join(out)


def _next_sql_token(
    text: str, index: int, line: int
) -> tuple[int, int, tuple[str, str, int] | None]:
    char = text[index]
    if char.isspace():
        return index + 1, line + (char == "\n"), None
    if text.startswith("--", index):
        end = text.find("\n", index + 2)
        return (len(text), line, None) if end < 0 else (end + 1, line + 1, None)
    if text.startswith("/*", index):
        end, added = _skip_block_comment(text, index)
        return end, line + added, None
    if char in "eE" and text[index + 1 : index + 2] == "'":
        end, added = _skip_quoted(text, index + 1, "'", backslash=True)
        body = (
            _unescape_pg_e_string(text[index + 2 : end - 1]) if end >= index + 3 else ""
        )
        return end, line + added, ("LIT", body, line)
    if char == "'":
        end, added = _skip_quoted(text, index, "'")
        body = text[index + 1 : end - 1].replace("''", "'") if end >= index + 2 else ""
        return end, line + added, ("LIT", body, line)
    if char == '"':
        end, added = _skip_quoted(text, index, '"')
        ident = text[index + 1 : end - 1].replace('""', '"')
        return end, line + added, ("IDENT", ident, line)
    if char == "$" and (dollar := DOLLAR_TAG.match(text, index)):
        tag = dollar[0]
        end, added = _skip_dollar_quote(text, index, tag)
        body = (
            text[index + len(tag) : end - len(tag)]
            if end >= index + 2 * len(tag)
            else ""
        )
        return end, line + added, ("DOLLAR", body, line)
    if word := SQL_WORD.match(text, index):
        return word.end(), line, ("WORD", word[0].lower(), line)
    return index + 1, line, ("PUNCT", char, line)


def _sql_statements(text: str) -> list[list[tuple[str, str, int]]]:
    statements: list[list[tuple[str, str, int]]] = []
    current: list[tuple[str, str, int]] = []
    index, line = 0, 1
    while index < len(text):
        index, line, token = _next_sql_token(text, index, line)
        if token is None:
            continue
        if token[0] == "PUNCT" and token[1] == ";":
            if current:
                statements.append(current)
                current = []
        else:
            current.append(token)
    if current:
        statements.append(current)
    return statements


def _is_cast_type_position(
    tokens: list[tuple[str, str, int]], idx: int, start: int
) -> bool:
    cursor = idx
    while (
        cursor > start
        and tokens[cursor][0] == "WORD"
        and tokens[cursor][1] in TYPE_KEYWORDS
        and tokens[cursor - 1][0] == "WORD"
        and tokens[cursor - 1][1] in TYPE_KEYWORDS
    ):
        cursor -= 1
    if (
        cursor >= start + 2
        and tokens[cursor - 1][:2] == ("PUNCT", ":")
        and tokens[cursor - 2][:2] == ("PUNCT", ":")
    ):
        return True
    if cursor >= start + 1 and tokens[cursor - 1][:2] == ("WORD", "as"):
        return True
    return (
        cursor >= start + 4
        and tokens[cursor - 1][:2] == ("PUNCT", ".")
        and tokens[cursor - 3][:2] == ("PUNCT", ":")
        and tokens[cursor - 4][:2] == ("PUNCT", ":")
    )


def _is_typed_literal_type(
    tokens: list[tuple[str, str, int]], idx: int, end: int
) -> bool:
    if tokens[idx][0] != "WORD" or tokens[idx][1] not in TYPE_KEYWORDS:
        return False
    cursor = idx + 1
    while (
        cursor < end
        and tokens[cursor][0] == "WORD"
        and tokens[cursor][1] in TYPE_KEYWORDS
    ):
        cursor += 1
    return cursor < end and tokens[cursor][0] == "LIT"


def _parse_from_item(
    tokens: list[tuple[str, str, int]],
    idx: int,
    end: int,
    aliases: set[str],
    tables: set[TableKey],
    refs: set[int],
) -> tuple[int, bool]:
    if idx < end and tokens[idx][:2] == ("WORD", "only"):
        refs.add(idx)
        idx += 1
    if (
        idx >= end
        or tokens[idx][:2] == ("WORD", "lateral")
        or tokens[idx][:2] == ("PUNCT", "(")
    ):
        return idx, False
    if tokens[idx][0] not in {"WORD", "IDENT"}:
        return idx, False
    schema, table = "public", tokens[idx][1]
    refs.add(idx)
    idx += 1
    if (
        idx + 1 < end
        and tokens[idx][:2] == ("PUNCT", ".")
        and tokens[idx + 1][0] in {"WORD", "IDENT"}
    ):
        schema, table = table, tokens[idx + 1][1]
        refs.update({idx, idx + 1})
        idx += 2
    tables.add((schema, table))
    if idx < end and tokens[idx][:2] == ("WORD", "as"):
        refs.add(idx)
        idx += 1
    if (
        idx < end
        and tokens[idx][0] in {"WORD", "IDENT"}
        and not (tokens[idx][0] == "WORD" and tokens[idx][1] in ALIAS_STOP_WORDS)
    ):
        aliases.add(tokens[idx][1])
        refs.add(idx)
        idx += 1
    else:
        aliases.add(table)
    return idx, True


def _collect_subquery_aliases(
    tokens: list[tuple[str, str, int]], start: int, end: int
) -> tuple[set[str], set[TableKey], set[int]] | None:
    aliases: set[str] = set()
    tables: set[TableKey] = set()
    refs: set[int] = set()
    depth, idx = 0, start + 2
    while idx < end:
        kind, value, _ = tokens[idx]
        if kind == "PUNCT" and value == "(":
            depth += 1
            idx += 1
            continue
        if kind == "PUNCT" and value == ")":
            depth = max(0, depth - 1)
            idx += 1
            continue
        if depth == 0 and kind == "WORD" and value in {"from", "join"}:
            idx, ok = _parse_from_item(tokens, idx + 1, end, aliases, tables, refs)
            if not ok:
                return None
            while depth == 0 and idx < end and tokens[idx][:2] == ("PUNCT", ","):
                idx, ok = _parse_from_item(tokens, idx + 1, end, aliases, tables, refs)
                if not ok:
                    return None
            continue
        idx += 1
    return aliases, tables, refs


def _is_allowed_initplan_ident(
    tokens: list[tuple[str, str, int]],
    idx: int,
    start: int,
    end: int,
    *,
    has_from: bool = False,
) -> bool:
    kind, value, _ = tokens[idx]
    if kind == "WORD" and (
        value in INITPLAN_SAFE_WORDS or (has_from and value in CLAUSE_KEYWORDS)
    ):
        return True
    if idx + 1 < end and tokens[idx + 1][:2] == ("PUNCT", "("):
        return True
    return _is_cast_type_position(tokens, idx, start) or _is_typed_literal_type(
        tokens, idx, end
    )


def _unqualified_from_col_allowed(
    col: str,
    local_tables: set[TableKey],
    outer_cols: set[str],
    table_columns: dict[TableKey, set[str]],
) -> bool:
    if not local_tables:
        return False
    if all(tbl in table_columns for tbl in local_tables):
        return any(col in table_columns[tbl] for tbl in local_tables)
    if any(col in table_columns.get(tbl, set()) for tbl in local_tables):
        return True
    return col not in outer_cols


def _check_initplan_ident(
    tokens: list[tuple[str, str, int]],
    idx: int,
    start: int,
    end: int,
    local_aliases: set[str],
    local_tables: set[TableKey],
    outer_cols: set[str],
    table_columns: dict[TableKey, set[str]],
    skip: set[int],
) -> bool:
    kind, value, _ = tokens[idx]
    if kind == "WORD" and value == "lateral":
        return False
    has_dot_rhs = (
        idx + 2 < end
        and tokens[idx + 1][:2] == ("PUNCT", ".")
        and tokens[idx + 2][0] in {"WORD", "IDENT"}
    )
    if _is_cast_type_position(tokens, idx, start):
        if has_dot_rhs:
            skip.add(idx + 2)
        return True
    if has_dot_rhs:
        is_func = idx + 3 < end and tokens[idx + 3][:2] == ("PUNCT", "(")
        if (is_func and value in ALLOWED_SCHEMAS) or (
            not is_func and value in local_aliases
        ):
            skip.add(idx + 2)
            return True
        return False
    if _is_allowed_initplan_ident(
        tokens, idx, start, end, has_from=bool(local_aliases)
    ):
        return True
    return _unqualified_from_col_allowed(
        col=value,
        local_tables=local_tables,
        outer_cols=outer_cols,
        table_columns=table_columns,
    )


def _subquery_is_uncorrelated_initplan(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    outer_cols: set[str],
    table_columns: dict[TableKey, set[str]],
) -> bool:
    collected = _collect_subquery_aliases(tokens, start, end)
    if collected is None:
        return False
    local_aliases, local_tables, ref_positions = collected
    skip = set(ref_positions)
    for idx in range(start + 2, end):
        if idx in skip or tokens[idx][0] not in {"WORD", "IDENT"}:
            continue
        if not _check_initplan_ident(
            tokens,
            idx,
            start,
            end,
            local_aliases,
            local_tables,
            outer_cols,
            table_columns,
            skip,
        ):
            return False
    return True


def _is_cached_scalar_select(
    tokens: list[tuple[str, str, int]],
    pairs: dict[int, int],
    pos: int,
    outer_cols: set[str],
    table_columns: dict[TableKey, set[str]],
) -> bool:
    enclosing = [
        (open_idx, close_idx)
        for open_idx, close_idx in pairs.items()
        if open_idx < pos < close_idx
        and open_idx + 1 < close_idx
        and tokens[open_idx + 1][:2] == ("WORD", "select")
    ]
    if not enclosing:
        return False
    open_idx, close_idx = max(enclosing, key=lambda span: span[0])
    return _subquery_is_uncorrelated_initplan(
        tokens, open_idx, close_idx, outer_cols, table_columns
    )


def _policy_table_name(
    tokens: list[tuple[str, str, int]],
    start: int,
    state: SchemaState | None = None,
    known: dict[TableKey, set[str]] | None = None,
) -> TableKey | None:
    idx = start + 2
    while idx + 1 < len(tokens):
        if tokens[idx][:2] == ("WORD", "on") and tokens[idx + 1][0] in {
            "WORD",
            "IDENT",
        }:
            if (
                idx + 3 < len(tokens)
                and tokens[idx + 2][:2] == ("PUNCT", ".")
                and tokens[idx + 3][0] in {"WORD", "IDENT"}
            ):
                return tokens[idx + 1][1], tokens[idx + 3][1]
            return resolve_table_key(None, tokens[idx + 1][1], state, known)
        idx += 1
    return None


def _scan_outer_expr_cols(
    tokens: list[tuple[str, str, int]],
    start: int,
    end: int,
    pairs: dict[int, int],
    policy_table_short: str | None,
    out: set[str],
) -> None:
    idx = start
    while idx < end:
        if (
            tokens[idx][:2] == ("PUNCT", "(")
            and idx + 1 < end
            and tokens[idx + 1][:2] == ("WORD", "select")
            and (close := pairs.get(idx)) is not None
        ):
            idx = close + 1
            continue
        kind, value, _ = tokens[idx]
        if kind in {"WORD", "IDENT"}:
            prev_dot = idx > start and tokens[idx - 1][:2] == ("PUNCT", ".")
            next_dot = idx + 1 < end and tokens[idx + 1][:2] == ("PUNCT", ".")
            if prev_dot:
                if (
                    policy_table_short
                    and idx >= start + 2
                    and tokens[idx - 2][1] == policy_table_short
                    and not (idx + 1 < end and tokens[idx + 1][:2] == ("PUNCT", "("))
                ):
                    out.add(value)
            elif not next_dot and not _is_allowed_initplan_ident(
                tokens, idx, start, end, has_from=True
            ):
                out.add(value)
        idx += 1


def _policy_outer_columns(
    tokens: list[tuple[str, str, int]],
    start: int,
    pairs: dict[int, int],
    policy_table: TableKey | None,
) -> set[str]:
    found: set[str] = set()
    short = policy_table[1] if policy_table else None
    for span in _policy_clause_spans(tokens, start, pairs):
        if span is not None:
            _scan_outer_expr_cols(tokens, span[0] + 1, span[1], pairs, short, found)
    return found


def _policy_start_index(tokens: list[tuple[str, str, int]]) -> int | None:
    if (
        len(tokens) >= 5
        and tokens[0][0] == "WORD"
        and tokens[0][1] in {"create", "alter"}
        and tokens[1][:2] == ("WORD", "policy")
    ):
        return 0
    for idx in range(1, len(tokens) - 4):
        if (
            tokens[idx - 1][0] == "WORD"
            and tokens[idx - 1][1] in PLPGSQL_STMT_STARTS
            and tokens[idx][0] == "WORD"
            and tokens[idx][1] in {"create", "alter"}
            and tokens[idx + 1][:2] == ("WORD", "policy")
        ):
            return idx
    return None


def _policy_clause_spans(
    tokens: list[tuple[str, str, int]],
    start: int,
    pairs: dict[int, int],
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    using_span: tuple[int, int] | None = None
    check_span: tuple[int, int] | None = None
    idx = start + 2
    while idx < len(tokens):
        if (
            tokens[idx][:2] == ("WORD", "using")
            and idx + 1 < len(tokens)
            and tokens[idx + 1][:2] == ("PUNCT", "(")
            and (close := pairs.get(idx + 1)) is not None
        ):
            using_span = (idx + 1, close)
            idx = close + 1
            continue
        if (
            tokens[idx][:2] == ("WORD", "with")
            and idx + 2 < len(tokens)
            and tokens[idx + 1][:2] == ("WORD", "check")
            and tokens[idx + 2][:2] == ("PUNCT", "(")
            and (close := pairs.get(idx + 2)) is not None
        ):
            check_span = (idx + 2, close)
            idx = close + 1
            continue
        idx += 1
    return using_span, check_span


def _scan_auth_range(
    tokens: list[tuple[str, str, int]],
    pairs: dict[int, int],
    start: int,
    end: int,
    outer_cols: set[str],
    table_columns: dict[TableKey, set[str]],
    file_name: str,
    line_offset: int,
) -> list[PolicyHit]:
    hits: list[PolicyHit] = []
    limit = min(end, len(tokens) - 4)
    for pos in range(start, limit):
        kind, value, line = tokens[pos]
        if (
            kind in {"WORD", "IDENT"}
            and value == "auth"
            and tokens[pos + 1][:2] == ("PUNCT", ".")
            and tokens[pos + 2][0] in {"WORD", "IDENT"}
            and tokens[pos + 2][1] in RLS_AUTH_FUNCTIONS
            and tokens[pos + 3][:2] == ("PUNCT", "(")
            and tokens[pos + 4][:2] == ("PUNCT", ")")
            and not _is_cached_scalar_select(
                tokens, pairs, pos, outer_cols, table_columns
            )
        ):
            hits.append((file_name, line + line_offset, f"auth.{tokens[pos + 2][1]}()"))
    return hits


def _policy_rename_target(tokens: list[tuple[str, str, int]], start: int) -> str | None:
    for idx in range(start + 3, len(tokens) - 2):
        if (
            tokens[idx][:2] == ("WORD", "rename")
            and tokens[idx + 1][:2] == ("WORD", "to")
            and tokens[idx + 2][0] in {"WORD", "IDENT"}
        ):
            return tokens[idx + 2][1]
    return None


def _apply_policy_statement(
    tokens: list[tuple[str, str, int]],
    table_columns: dict[TableKey, set[str]],
    policies: PolicyState,
    untracked: list[PolicyHit],
    file_name: str,
    line_offset: int,
    state: SchemaState | None = None,
) -> None:
    start = _policy_start_index(tokens)
    if start is None:
        return
    verb = tokens[start][1]
    pname = tokens[start + 2][1] if tokens[start + 2][0] in {"WORD", "IDENT"} else None
    policy_table = _policy_table_name(tokens, start, state, table_columns)
    tracked_key = (
        (policy_table, pname)
        if policy_table is not None and pname and pname != "dyn_ident"
        else None
    )
    if (
        verb == "alter"
        and tracked_key is not None
        and policy_table is not None
        and pname is not None
        and (new_name := _policy_rename_target(tokens, start))
    ):
        if old := policies.pop(tracked_key, None):
            policies[(policy_table, new_name)] = old
        if state is not None:
            rename_active_policy(state, policy_table, pname, new_name)
        return
    if (
        verb == "create"
        and tracked_key is not None
        and policy_table is not None
        and pname is not None
        and state is not None
    ):
        record_active_policy(
            state, policy_table, pname, file_name, tokens[start][2] + line_offset
        )
    pairs = paren_pairs(tokens)
    outer_cols = set(table_columns.get(policy_table, set())) if policy_table else set()
    outer_cols |= _policy_outer_columns(tokens, start, pairs, policy_table)
    using_span, check_span = _policy_clause_spans(tokens, start, pairs)
    using_hits = (
        _scan_auth_range(
            tokens,
            pairs,
            using_span[0] + 1,
            using_span[1],
            outer_cols,
            table_columns,
            file_name,
            line_offset,
        )
        if using_span is not None
        else None
    )
    check_hits = (
        _scan_auth_range(
            tokens,
            pairs,
            check_span[0] + 1,
            check_span[1],
            outer_cols,
            table_columns,
            file_name,
            line_offset,
        )
        if check_span is not None
        else None
    )
    if tracked_key is None:
        untracked.extend(using_hits or [])
        untracked.extend(check_hits or [])
        return
    if verb == "create":
        policies[tracked_key] = (using_hits or [], check_hits or [])
        return
    if state is not None and policy_table is not None and pname is not None:
        state.policy_names_by_table.setdefault(policy_table, set()).add(pname)
    prev_using, prev_check = policies.get(tracked_key, ([], []))
    policies[tracked_key] = (
        prev_using if using_hits is None else using_hits,
        prev_check if check_hits is None else check_hits,
    )


def _scan_sql_in_place(
    text: str,
    file_name: str,
    line_offset: int,
    known: dict[TableKey, set[str]],
    policies: PolicyState,
    untracked: list[PolicyHit],
    state: SchemaState | None = None,
) -> None:
    lowered = text.lower()
    has_policy = "policy" in lowered
    has_ddl_verb = "create" in lowered or "alter" in lowered or "drop" in lowered
    has_table = "table" in lowered and has_ddl_verb
    has_view = state is not None and "view" in lowered and has_ddl_verb
    has_schema = state is not None and "schema" in lowered and has_ddl_verb
    has_exec = DO_OR_EXEC.search(text) is not None
    if not (has_table or has_policy or has_view or has_schema or has_exec):
        return
    for stmt in _sql_statements(text):
        apply_ddl_statement(stmt, known, policies, state, file_name, line_offset)
        if has_policy:
            _apply_policy_statement(
                stmt, known, policies, untracked, file_name, line_offset, state
            )
        if has_exec:
            for body, body_line in executed_sql_bodies(stmt):
                _scan_sql_in_place(
                    body,
                    file_name,
                    line_offset + body_line - 1,
                    known,
                    policies,
                    untracked,
                    state,
                )


def _collect_active_hits(
    policies: PolicyState, untracked: list[PolicyHit]
) -> list[PolicyHit]:
    active: list[PolicyHit] = [*untracked]
    for using_hits, check_hits in policies.values():
        active.extend(using_hits)
        active.extend(check_hits)
    active.sort(key=lambda item: (item[0], item[1]))
    return active


def sql_project_scope(name: str) -> str:
    """Group SQL files by migration root (supabase, migrations, migration, drizzle) or parent dir so sibling databases stay isolated."""
    path = PurePosixPath(name)
    parts = path.parts
    for marker in ("supabase", "migrations", "migration", "drizzle"):
        if marker in parts:
            return "/".join(parts[: parts.index(marker) + 1])
    return str(path.parent)


DIGITS = re.compile(r"(\d+)")


def _natural_sql_key(item: tuple[str, str]) -> list[tuple[int, int, str]]:
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part.lower())
        for part in DIGITS.split(item[0])
    ]


def replay_sql_files(
    files: list[tuple[str, str]],
) -> tuple[list[PolicyHit], dict[str, SchemaState]]:
    """Replay SQL files once in natural migration order per DB scope, returning active RLS auth hits and schema states."""
    grouped: dict[str, list[tuple[str, str]]] = {}
    for name, text in files:
        grouped.setdefault(sql_project_scope(name), []).append((name, text))
    active: list[PolicyHit] = []
    states: dict[str, SchemaState] = {}
    for scope, scope_files in grouped.items():
        known: dict[TableKey, set[str]] = {}
        policies: PolicyState = {}
        untracked: list[PolicyHit] = []
        state = SchemaState()
        for name, text in sorted(scope_files, key=_natural_sql_key):
            state.search_path = ("public",)
            _scan_sql_in_place(text, name, 0, known, policies, untracked, state)
        active.extend(_collect_active_hits(policies, untracked))
        states[scope] = state
    active.sort(key=lambda item: (item[0], item[1]))
    return active, states


def rls_hits_for_files(
    files: list[tuple[str, str]], wanted: set[str] | None = None
) -> list[tuple[str, int, str]]:
    """Replay SQL files in natural migration order per database scope, returning active uncached RLS auth calls."""
    active, _ = replay_sql_files(files)
    return [item for item in active if wanted is None or item[0] in wanted]


def uncached_rls_auth_lines(
    text: str,
    line_offset: int = 0,
    table_columns: dict[TableKey, set[str]] | None = None,
) -> list[tuple[int, str]]:
    """Return (1-based line, call) for each unwrapped auth.uid/jwt/role() inside active CREATE/ALTER POLICY (including DO/EXECUTE)."""
    known: dict[TableKey, set[str]] = (
        {key: set(cols) for key, cols in table_columns.items()} if table_columns else {}
    )
    policies: PolicyState = {}
    untracked: list[PolicyHit] = []
    _scan_sql_in_place(text, "", line_offset, known, policies, untracked)
    return [(line, call) for _, line, call in _collect_active_hits(policies, untracked)]


def uncached_rls_auth_hits(name: str, text: str) -> list[str]:
    return [
        f"{name}:{line} calls {call} inside CREATE/ALTER POLICY without (SELECT {call})"
        for line, call in uncached_rls_auth_lines(text)
    ]
