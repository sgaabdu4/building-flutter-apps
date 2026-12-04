"""Dynamic SQL (DO / EXECUTE / format() / ||) body evaluator for PostgreSQL migration replay."""

import re

from supabase_sql_ddl import SqlToken, paren_pairs, split_top_level, step_depth

PG_FORMAT_SPEC = re.compile(
    r"%(?:%|(?:(?P<pos>[1-9]\d*)\$)?-?(?:(?P<wstar>\*(?:(?P<wpos>[1-9]\d*)\$)?)|\d+)?(?P<conv>[sIL]))"
)


def _eval_pg_format(fmt: str, args: list[str | None]) -> str:
    next_idx = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal next_idx
        if match.group(0) == "%%":
            return "%"
        if match.group("wstar"):
            if wpos := match.group("wpos"):
                next_idx = int(wpos)
            else:
                next_idx += 1
        if pos := match.group("pos"):
            arg_idx = int(pos) - 1
            next_idx = arg_idx + 1
        else:
            arg_idx = next_idx
            next_idx += 1
        val = args[arg_idx] if 0 <= arg_idx < len(args) else None
        conv = match.group("conv")
        if conv == "I":
            return '"' + (val or "dyn_ident").replace('"', '""') + '"'
        if conv == "L":
            return "'" + (val or "dyn_lit").replace("'", "''") + "'"
        return val if val is not None else "dyn_expr"

    return PG_FORMAT_SPEC.sub(repl, fmt)


def _format_call_open_paren(tokens: list[SqlToken]) -> int | None:
    if (
        len(tokens) >= 3
        and tokens[0][1] == "format"
        and tokens[1][:2] == ("PUNCT", "(")
    ):
        return 1 if tokens[0][0] in {"WORD", "IDENT"} else None
    if (
        len(tokens) >= 5
        and tokens[0][0] in {"WORD", "IDENT"}
        and tokens[0][1] == "pg_catalog"
        and tokens[1][:2] == ("PUNCT", ".")
        and tokens[2][0] in {"WORD", "IDENT"}
        and tokens[2][1] == "format"
        and tokens[3][:2] == ("PUNCT", "(")
    ):
        return 3
    return None


def _eval_sql_atom(tokens: list[SqlToken]) -> str | None:
    if not tokens:
        return None
    if (
        tokens[0][:2] == ("PUNCT", "(")
        and paren_pairs(tokens).get(0) == len(tokens) - 1
    ):
        return _eval_sql_expr(tokens[1:-1])[0]
    if len(tokens) == 1 and tokens[0][0] in {"LIT", "DOLLAR"}:
        return tokens[0][1]
    open_idx = _format_call_open_paren(tokens)
    if open_idx is not None and paren_pairs(tokens).get(open_idx) == len(tokens) - 1:
        arg_lists = split_top_level(
            tokens[open_idx + 1 : -1], (("PUNCT", ","),), drop_empty=True
        )
        evaluated = [_eval_sql_expr(arg)[0] for arg in arg_lists]
        if evaluated and isinstance(evaluated[0], str):
            return _eval_pg_format(evaluated[0], evaluated[1:])
    return None


def _eval_sql_expr(tokens: list[SqlToken]) -> tuple[str | None, int]:
    if not tokens:
        return None, 1
    line = tokens[0][2]
    parts = split_top_level(tokens, (("PUNCT", "|"), ("PUNCT", "|")))
    evaluated = [_eval_sql_atom(part) for part in parts]
    if not any(isinstance(val, str) for val in evaluated):
        return None, line
    return "".join(val if val is not None else "dyn_expr" for val in evaluated), line


def _execute_clause_bodies(tokens: list[SqlToken]) -> list[tuple[str, int]]:
    expr: list[SqlToken] = []
    depth = 0
    for tok in tokens:
        if depth == 0 and tok[0] == "WORD" and tok[1] in {"into", "using"}:
            break
        depth = step_depth(tok, depth)
        expr.append(tok)
    body, line = _eval_sql_expr(expr)
    return [(body, line)] if body else []


def executed_sql_bodies(stmt: list[SqlToken]) -> list[tuple[str, int]]:
    """Extract literal/formatted SQL bodies from DO blocks and EXECUTE statements."""
    if stmt and stmt[0][:2] == ("WORD", "do"):
        return [
            (body, body_line)
            for kind, body, body_line in stmt[1:]
            if kind in {"DOLLAR", "LIT"} and body
        ]
    bodies: list[tuple[str, int]] = []
    for idx, token in enumerate(stmt):
        if token[:2] == ("WORD", "execute"):
            bodies.extend(_execute_clause_bodies(stmt[idx + 1 :]))
    return bodies
