"""PostgreSQL DDL schema replay for RLS and invariant checks."""

from dataclasses import dataclass, field

TableKey = tuple[str, str]
PolicyKey = tuple[TableKey, str]
PolicyHit = tuple[str, int, str]
PolicyState = dict[PolicyKey, tuple[list[PolicyHit], list[PolicyHit]]]
SqlToken = tuple[str, str, int]

TABLE_CONSTRAINT_STARTS = frozenset(
    {"constraint", "primary", "unique", "foreign", "check", "exclude", "like"}
)
TRUE_OPTIONS = frozenset({"true", "on", "1", "yes"})
FALSE_OPTIONS = frozenset({"false", "off", "0", "no"})
NON_DEFAULT_SCHEMAS = frozenset({"pg_catalog", "pg_temp", "$user"})


@dataclass
class TableInfo:
    file: str
    line: int
    temporary: bool = False
    unlogged: bool = False
    has_pk: bool = False
    exempt_pk: bool = False
    rls_enabled: bool = False
    pk_constraints: set[str] = field(default_factory=set)
    rls_touched_files: set[str] = field(default_factory=set)
    schema_touched_files: set[str] = field(default_factory=set)
    rls_disabled_loc: tuple[str, int] | None = None
    schema_moved_loc: tuple[str, int] | None = None


@dataclass
class ViewInfo:
    file: str
    line: int
    security_invoker: bool = False
    touched_files: set[str] = field(default_factory=set)
    schema_renamed_files: set[str] = field(default_factory=set)


@dataclass
class SchemaState:
    tables: dict[TableKey, TableInfo] = field(default_factory=dict)
    views: dict[TableKey, ViewInfo] = field(default_factory=dict)
    rls_enabled_tables: set[TableKey] = field(default_factory=set)
    disabled_rls: set[TableKey] = field(default_factory=set)
    disabled_rls_locs: dict[TableKey, tuple[str, int]] = field(default_factory=dict)
    active_policies: dict[PolicyKey, tuple[str, int]] = field(default_factory=dict)
    policy_names_by_table: dict[TableKey, set[str]] = field(default_factory=dict)
    created_schemas: set[str] = field(default_factory=lambda: {"public"})
    search_path: tuple[str, ...] = ("public",)


def paren_pairs(tokens: list[SqlToken]) -> dict[int, int]:
    stack: list[int] = []
    pairs: dict[int, int] = {}
    for index, (kind, value, _) in enumerate(tokens):
        if kind == "PUNCT" and value == "(":
            stack.append(index)
        elif kind == "PUNCT" and value == ")" and stack:
            pairs[stack.pop()] = index
    return pairs


def step_depth(tok: SqlToken, depth: int) -> int:
    if tok[:2] == ("PUNCT", "("):
        return depth + 1
    if tok[:2] == ("PUNCT", ")"):
        return max(0, depth - 1)
    return depth


def split_top_level(
    tokens: list[SqlToken],
    delim: tuple[tuple[str, str], ...],
    *,
    drop_empty: bool = False,
) -> list[list[SqlToken]]:
    parts: list[list[SqlToken]] = []
    current: list[SqlToken] = []
    depth, idx, step = 0, 0, len(delim)
    while idx < len(tokens):
        if depth == 0 and tuple(t[:2] for t in tokens[idx : idx + step]) == delim:
            if current or not drop_empty:
                parts.append(current)
            current = []
            idx += step
            continue
        depth = step_depth(tokens[idx], depth)
        current.append(tokens[idx])
        idx += 1
    if current or not drop_empty:
        parts.append(current)
    return parts


def _parse_table_ref(
    stmt: list[SqlToken], idx: int
) -> tuple[str | None, str, int] | None:
    if idx >= len(stmt) or stmt[idx][0] not in {"WORD", "IDENT"}:
        return None
    first = stmt[idx][1]
    if (
        idx + 2 < len(stmt)
        and stmt[idx + 1][:2] == ("PUNCT", ".")
        and stmt[idx + 2][0] in {"WORD", "IDENT"}
    ):
        return first, stmt[idx + 2][1], idx + 3
    return None, first, idx + 1


def record_active_policy(
    state: SchemaState, key: TableKey, pname: str, file_name: str, line: int
) -> None:
    state.active_policies[(key, pname)] = (file_name, line)
    state.policy_names_by_table.setdefault(key, set()).add(pname)


def rename_active_policy(
    state: SchemaState, key: TableKey, old_name: str, new_name: str
) -> None:
    if old_pos := state.active_policies.pop((key, old_name), None):
        state.active_policies[(key, new_name)] = old_pos
    if (
        names := state.policy_names_by_table.get(key)
    ) is not None and old_name in names:
        names.discard(old_name)
        names.add(new_name)


def _remove_active_policy(state: SchemaState, key: TableKey, pname: str) -> None:
    state.active_policies.pop((key, pname), None)
    if (names := state.policy_names_by_table.get(key)) is not None:
        names.discard(pname)
        if not names:
            state.policy_names_by_table.pop(key, None)


def _create_schema(state: SchemaState | None) -> str:
    if state is None:
        return "public"
    for sch in state.search_path:
        if sch in state.created_schemas:
            return sch
    return "public"


def _table_exists_in_state(
    cand: TableKey, state: SchemaState | None, known: dict[TableKey, set[str]] | None
) -> bool:
    if known is not None and cand in known:
        return True
    if state is None:
        return False
    return (
        cand in state.tables
        or cand in state.rls_enabled_tables
        or cand in state.disabled_rls
        or cand in state.policy_names_by_table
    )


def resolve_table_key(
    schema: str | None,
    table: str,
    state: SchemaState | None,
    known: dict[TableKey, set[str]] | None = None,
    *,
    create: bool = False,
) -> TableKey:
    """Resolve an explicit or unqualified table reference using PostgreSQL search_path lookup order in O(1)."""
    if schema is not None:
        return schema, table
    if create:
        return _create_schema(state), table
    path = state.search_path if state is not None else ("public",)
    if len(path) > 1:
        for sch in path:
            cand = (sch, table)
            if _table_exists_in_state(cand, state, known):
                return cand
    return path[0], table


def _resolve_view_key(
    schema: str | None, view: str, state: SchemaState, *, create: bool = False
) -> TableKey:
    if schema is not None:
        return schema, view
    if create:
        return _create_schema(state), view
    if len(state.search_path) > 1:
        for sch in state.search_path:
            if (sch, view) in state.views:
                return sch, view
    return state.search_path[0], view


def _normalize_search_path(candidates: list[str]) -> tuple[str, ...]:
    ordered: list[str] = []
    for raw in candidates:
        cleaned = raw.strip().strip('"').strip()
        if (
            cleaned
            and cleaned.lower() not in NON_DEFAULT_SCHEMAS
            and cleaned not in ordered
        ):
            ordered.append(cleaned)
    return tuple(ordered) if ordered else ("public",)


def _apply_select_search_path(stmt: list[SqlToken], state: SchemaState) -> None:
    idx = 1
    if (
        len(stmt) >= 4
        and stmt[1][:2] == ("WORD", "pg_catalog")
        and stmt[2][:2] == ("PUNCT", ".")
    ):
        idx = 3
    if (
        len(stmt) >= idx + 5
        and stmt[idx][:2] == ("WORD", "set_config")
        and stmt[idx + 1][:2] == ("PUNCT", "(")
        and stmt[idx + 2][0] == "LIT"
        and stmt[idx + 2][1].lower() == "search_path"
        and stmt[idx + 3][:2] == ("PUNCT", ",")
        and stmt[idx + 4][0] == "LIT"
    ):
        state.search_path = _normalize_search_path(stmt[idx + 4][1].split(","))


def _apply_search_path(stmt: list[SqlToken], state: SchemaState) -> None:
    head = stmt[0][1]
    if head == "reset":
        if len(stmt) >= 2 and stmt[1][:2] in {("WORD", "search_path"), ("WORD", "all")}:
            state.search_path = ("public",)
        return
    if head == "select":
        _apply_select_search_path(stmt, state)
        return
    if head != "set":
        return
    idx = (
        2
        if len(stmt) >= 2 and stmt[1][:2] in {("WORD", "local"), ("WORD", "session")}
        else 1
    )
    if (
        idx + 2 >= len(stmt)
        or stmt[idx][:2] != ("WORD", "search_path")
        or stmt[idx + 1][:2] not in {("WORD", "to"), ("PUNCT", "=")}
    ):
        return
    rest = stmt[idx + 2 :]
    if rest and rest[0][:2] == ("WORD", "default"):
        state.search_path = ("public",)
        return
    candidates: list[str] = []
    for kind, value, _ in rest:
        if kind == "LIT":
            candidates.extend(value.split(","))
        elif kind in {"WORD", "IDENT"}:
            candidates.append(value)
    state.search_path = _normalize_search_path(candidates)


def _pk_constraint_name(tokens: list[SqlToken], table_name: str) -> str | None:
    depth = 0
    for idx, tok in enumerate(tokens):
        if (
            depth == 0
            and idx + 1 < len(tokens)
            and tok[:2] == ("WORD", "primary")
            and tokens[idx + 1][:2] == ("WORD", "key")
        ):
            if (
                idx >= 2
                and tokens[idx - 2][:2] == ("WORD", "constraint")
                and tokens[idx - 1][0] in {"WORD", "IDENT"}
            ):
                return tokens[idx - 1][1]
            if (
                idx + 4 < len(tokens)
                and tokens[idx + 2][:2] == ("WORD", "using")
                and tokens[idx + 3][:2] == ("WORD", "index")
                and tokens[idx + 4][0] in {"WORD", "IDENT"}
            ):
                return tokens[idx + 4][1]
            return f"{table_name}_pkey"
        depth = step_depth(tok, depth)
    return None


CREATE_TABLE_MODS = frozenset({"temp", "temporary", "unlogged", "global", "local"})
CREATE_VIEW_MODS = frozenset({"temp", "temporary", "recursive"})


def _match_words(tokens: list[SqlToken], idx: int, words: tuple[str, ...]) -> bool:
    return len(tokens) >= idx + len(words) and all(
        tokens[idx + offset][:2] == ("WORD", word) for offset, word in enumerate(words)
    )


def _has_top_level_words(tokens: list[SqlToken], words: tuple[str, ...]) -> bool:
    depth = 0
    for idx, tok in enumerate(tokens):
        if depth == 0 and _match_words(tokens, idx, words):
            return True
        depth = step_depth(tok, depth)
    return False


def _record_table(
    state: SchemaState | None,
    key: TableKey,
    info: TableInfo,
    *,
    if_not_exists: bool,
) -> None:
    if state is None or (if_not_exists and key in state.tables):
        return
    state.tables[key] = info
    state.rls_enabled_tables.discard(key)
    state.disabled_rls.discard(key)
    state.disabled_rls_locs.pop(key, None)


def _apply_create_table(
    stmt: list[SqlToken],
    out: dict[TableKey, set[str]],
    state: SchemaState | None = None,
    file_name: str = "",
    line_offset: int = 0,
) -> None:
    idx, temporary, unlogged = 1, False, False
    while (
        idx < len(stmt) and stmt[idx][0] == "WORD" and stmt[idx][1] in CREATE_TABLE_MODS
    ):
        word = stmt[idx][1]
        temporary = temporary or word in {"temp", "temporary"}
        unlogged = unlogged or word == "unlogged"
        idx += 1
    if not _match_words(stmt, idx, ("table",)):
        return
    idx += 1
    if_not_exists = _match_words(stmt, idx, ("if", "not", "exists"))
    idx += 3 if if_not_exists else 0
    ref = _parse_table_ref(stmt, idx)
    if ref is None:
        return
    key, idx = resolve_table_key(ref[0], ref[1], state, create=True), ref[2]
    line = stmt[0][2] + line_offset
    is_part = _match_words(stmt, idx, ("partition", "of"))
    if is_part or _match_words(stmt, idx, ("as",)):
        _record_table(
            state,
            key,
            TableInfo(file_name, line, temporary, unlogged, exempt_pk=is_part),
            if_not_exists=if_not_exists,
        )
        return
    if idx >= len(stmt) or stmt[idx][:2] != ("PUNCT", "("):
        return
    close = paren_pairs(stmt).get(idx)
    if close is None:
        return
    items = split_top_level(stmt[idx + 1 : close], (("PUNCT", ","),), drop_empty=True)
    pk_names = {cname for item in items if (cname := _pk_constraint_name(item, key[1]))}
    like_all = any(
        item[0][:2] == ("WORD", "like")
        and _has_top_level_words(item, ("including", "all"))
        for item in items
    )
    inherits = _has_top_level_words(stmt[close + 1 :], ("inherits",))
    _record_table(
        state,
        key,
        TableInfo(
            file_name,
            line,
            temporary,
            unlogged,
            has_pk=bool(pk_names),
            exempt_pk=like_all or inherits,
            pk_constraints=pk_names,
        ),
        if_not_exists=if_not_exists,
    )
    if if_not_exists and key in out:
        return
    out[key] = {
        item[0][1]
        for item in items
        if item[0][0] in {"WORD", "IDENT"}
        and not (item[0][0] == "WORD" and item[0][1] in TABLE_CONSTRAINT_STARTS)
    }


def _move_table_policies(
    policies: PolicyState | None,
    state: SchemaState,
    old_key: TableKey,
    new_key: TableKey,
) -> None:
    if not (old_names := state.policy_names_by_table.pop(old_key, None)):
        return
    dest = state.policy_names_by_table.setdefault(new_key, set())
    for pname in old_names:
        if old_pos := state.active_policies.pop((old_key, pname), None):
            state.active_policies[(new_key, pname)] = old_pos
        if (
            policies is not None
            and (old_val := policies.pop((old_key, pname), None)) is not None
        ):
            policies[(new_key, pname)] = old_val
        dest.add(pname)


def _move_untracked_policies(
    policies: PolicyState | None, old_key: TableKey, new_key: TableKey
) -> None:
    if policies is None:
        return
    for pkey in [k for k in policies if k[0] == old_key]:
        policies[(new_key, pkey[1])] = policies.pop(pkey)


def _rename_state_table(
    policies: PolicyState | None,
    state: SchemaState | None,
    old_key: TableKey,
    new_key: TableKey,
) -> None:
    if old_key == new_key:
        return
    if state is None:
        _move_untracked_policies(policies, old_key, new_key)
        return
    if old_key in state.tables:
        state.tables[new_key] = state.tables.pop(old_key)
    for bucket in (state.rls_enabled_tables, state.disabled_rls):
        if old_key in bucket:
            bucket.discard(old_key)
            bucket.add(new_key)
    if old_key in state.disabled_rls_locs:
        state.disabled_rls_locs[new_key] = state.disabled_rls_locs.pop(old_key)
    _move_table_policies(policies, state, old_key, new_key)


def _drop_policy_table(
    policies: PolicyState | None, state: SchemaState | None, key: TableKey
) -> None:
    if state is None:
        if policies is not None:
            for pkey in [k for k in policies if k[0] == key]:
                policies.pop(pkey, None)
        return
    state.tables.pop(key, None)
    state.rls_enabled_tables.discard(key)
    state.disabled_rls.discard(key)
    state.disabled_rls_locs.pop(key, None)
    for pname in state.policy_names_by_table.pop(key, set()):
        state.active_policies.pop((key, pname), None)
        if policies is not None:
            policies.pop((key, pname), None)


def _set_table_rls(
    state: SchemaState, key: TableKey, enabled: bool, file_name: str, line: int
) -> None:
    if enabled:
        state.rls_enabled_tables.add(key)
        state.disabled_rls.discard(key)
        state.disabled_rls_locs.pop(key, None)
    else:
        state.rls_enabled_tables.discard(key)
        state.disabled_rls.add(key)
        state.disabled_rls_locs[key] = (file_name, line)
    if key in state.tables:
        info = state.tables[key]
        info.rls_enabled = enabled
        info.rls_touched_files.add(file_name)
        info.rls_disabled_loc = None if enabled else (file_name, line)


def _apply_alter_rls_or_set(
    key: TableKey,
    action: str,
    part: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None,
    state: SchemaState | None,
    file_name: str,
    line: int,
) -> TableKey:
    rls_tail = _match_words(part, 1, ("row", "level", "security"))
    if action in {"enable", "disable"} and rls_tail and state is not None:
        _set_table_rls(state, key, action == "enable", file_name, line)
        return key
    if action != "set":
        return key
    if (
        len(part) >= 3
        and part[1][:2] == ("WORD", "schema")
        and part[2][0] in {"WORD", "IDENT"}
    ):
        new_key = (part[2][1], key[1])
        if key in out:
            out[new_key] = out.pop(key)
        _rename_state_table(policies, state, key, new_key)
        if state is not None and new_key in state.tables:
            state.tables[new_key].schema_touched_files.add(file_name)
            state.tables[new_key].schema_moved_loc = (file_name, line)
        return new_key
    if (
        state is not None
        and key in state.tables
        and len(part) >= 2
        and part[1][:2] in {("WORD", "unlogged"), ("WORD", "logged")}
    ):
        state.tables[key].unlogged = part[1][1] == "unlogged"
    return key


def _apply_alter_add(
    key: TableKey,
    part: list[SqlToken],
    out: dict[TableKey, set[str]],
    state: SchemaState | None,
) -> None:
    if (
        state is not None
        and key in state.tables
        and (pk_name := _pk_constraint_name(part, key[1]))
    ):
        state.tables[key].has_pk = True
        state.tables[key].pk_constraints.add(pk_name)
    pos = 1 + (1 if _match_words(part, 1, ("column",)) else 0)
    if _match_words(part, pos, ("if", "not", "exists")):
        pos += 3
    if (
        pos < len(part)
        and part[pos][0] in {"WORD", "IDENT"}
        and not (part[pos][0] == "WORD" and part[pos][1] in TABLE_CONSTRAINT_STARTS)
    ):
        out.setdefault(key, set()).add(part[pos][1])


def _apply_alter_drop(
    key: TableKey,
    part: list[SqlToken],
    out: dict[TableKey, set[str]],
    state: SchemaState | None,
) -> None:
    if _match_words(part, 1, ("constraint",)):
        pos = 2 + (2 if _match_words(part, 2, ("if", "exists")) else 0)
        if (
            pos < len(part)
            and part[pos][0] in {"WORD", "IDENT"}
            and state is not None
            and key in state.tables
        ):
            info = state.tables[key]
            info.pk_constraints.discard(part[pos][1])
            if not info.pk_constraints:
                info.has_pk = False
        return
    pos = 1 + (1 if _match_words(part, 1, ("column",)) else 0)
    pos += 2 if _match_words(part, pos, ("if", "exists")) else 0
    if pos < len(part) and part[pos][0] in {"WORD", "IDENT"} and key in out:
        out[key].discard(part[pos][1])


def _apply_alter_action(
    key: TableKey,
    part: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None = None,
    state: SchemaState | None = None,
    file_name: str = "",
    line: int = 1,
) -> TableKey:
    action = part[0][1] if part and part[0][0] == "WORD" else ""
    if action == "add":
        _apply_alter_add(key, part, out, state)
    elif action == "drop":
        _apply_alter_drop(key, part, out, state)
    elif action == "rename":
        return _apply_alter_rename(key, part, out, policies, state)
    else:
        return _apply_alter_rls_or_set(
            key, action, part, out, policies, state, file_name, line
        )
    return key


def _apply_alter_rename(
    key: TableKey,
    part: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None = None,
    state: SchemaState | None = None,
) -> TableKey:
    if (
        len(part) >= 3
        and part[1][:2] == ("WORD", "to")
        and part[2][0] in {"WORD", "IDENT"}
    ):
        new_key = (key[0], part[2][1])
        if key in out:
            out[new_key] = out.pop(key)
        _rename_state_table(policies, state, key, new_key)
        return new_key
    if (
        len(part) >= 5
        and part[1][:2] == ("WORD", "constraint")
        and part[2][0] in {"WORD", "IDENT"}
        and part[3][:2] == ("WORD", "to")
        and part[4][0] in {"WORD", "IDENT"}
    ):
        if (
            state is not None
            and key in state.tables
            and part[2][1] in state.tables[key].pk_constraints
        ):
            state.tables[key].pk_constraints.discard(part[2][1])
            state.tables[key].pk_constraints.add(part[4][1])
        return key
    pos = 1 + (1 if part[1:2] and part[1][:2] == ("WORD", "column") else 0)
    if (
        pos + 2 < len(part)
        and part[pos][0] in {"WORD", "IDENT"}
        and part[pos + 1][:2] == ("WORD", "to")
        and part[pos + 2][0] in {"WORD", "IDENT"}
        and key in out
    ):
        out[key].discard(part[pos][1])
        out[key].add(part[pos + 2][1])
    return key


def _table_stmt_start(stmt: list[SqlToken], min_len: int) -> int | None:
    if len(stmt) < min_len or not _match_words(stmt, 1, ("table",)):
        return None
    return 4 if _match_words(stmt, 2, ("if", "exists")) else 2


def _apply_alter_table(
    stmt: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None,
    state: SchemaState | None,
    file_name: str,
    line_offset: int,
) -> None:
    idx = _table_stmt_start(stmt, 5)
    if idx is None:
        return
    if idx < len(stmt) and stmt[idx][:2] == ("WORD", "only"):
        idx += 1
    ref = _parse_table_ref(stmt, idx)
    if ref is None:
        return
    key = resolve_table_key(ref[0], ref[1], state, out)
    idx = ref[2]
    line = stmt[0][2] + line_offset
    for part in split_top_level(stmt[idx:], (("PUNCT", ","),), drop_empty=True):
        key = _apply_alter_action(key, part, out, policies, state, file_name, line)


def _apply_drop_table(
    stmt: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None = None,
    state: SchemaState | None = None,
) -> None:
    idx = _table_stmt_start(stmt, 3)
    if idx is None:
        return
    for part in split_top_level(stmt[idx:], (("PUNCT", ","),), drop_empty=True):
        if ref := _parse_table_ref(part, 0):
            key = resolve_table_key(ref[0], ref[1], state, out)
            out.pop(key, None)
            _drop_policy_table(policies, state, key)


def _apply_drop_policy(
    stmt: list[SqlToken],
    policies: PolicyState | None,
    state: SchemaState | None = None,
) -> None:
    if (
        (policies is None and state is None)
        or len(stmt) < 5
        or stmt[1][:2] != ("WORD", "policy")
    ):
        return
    idx = 4 if _match_words(stmt, 2, ("if", "exists")) else 2
    if idx + 2 >= len(stmt) or stmt[idx][0] not in {"WORD", "IDENT"}:
        return
    pname = stmt[idx][1]
    if stmt[idx + 1][:2] != ("WORD", "on"):
        return
    if ref := _parse_table_ref(stmt, idx + 2):
        key = resolve_table_key(ref[0], ref[1], state)
        if policies is not None:
            policies.pop((key, pname), None)
        if state is not None:
            _remove_active_policy(state, key, pname)


def _parse_security_invoker_options(tokens: list[SqlToken]) -> bool | None:
    result: bool | None = None
    for opt in split_top_level(tokens, (("PUNCT", ","),), drop_empty=True):
        if (
            opt[0][0] not in {"WORD", "IDENT"}
            or opt[0][1].lower() != "security_invoker"
        ):
            continue
        if len(opt) == 1:
            result = True
        elif len(opt) >= 3 and opt[1][:2] == ("PUNCT", "="):
            raw = opt[2][1].lower()
            if raw in TRUE_OPTIONS:
                result = True
            elif raw in FALSE_OPTIONS:
                result = False
    return result


def _apply_create_view(
    stmt: list[SqlToken], state: SchemaState, file_name: str, line_offset: int
) -> None:
    idx, temporary = 1 + (2 if _match_words(stmt, 1, ("or", "replace")) else 0), False
    while (
        idx < len(stmt) and stmt[idx][0] == "WORD" and stmt[idx][1] in CREATE_VIEW_MODS
    ):
        temporary = temporary or stmt[idx][1] in {"temp", "temporary"}
        idx += 1
    if not _match_words(stmt, idx, ("view",)) or temporary:
        return
    ref = _parse_table_ref(stmt, idx + 1)
    if ref is None:
        return
    key, pos = _resolve_view_key(ref[0], ref[1], state, create=True), ref[2]
    pairs = paren_pairs(stmt)
    invoker = False
    depth = 0
    while pos < len(stmt):
        if depth == 0 and stmt[pos][:2] == ("WORD", "as"):
            break
        if (
            depth == 0
            and stmt[pos][:2] == ("WORD", "with")
            and pos + 1 < len(stmt)
            and stmt[pos + 1][:2] == ("PUNCT", "(")
            and (close := pairs.get(pos + 1)) is not None
        ):
            invoker = _parse_security_invoker_options(stmt[pos + 2 : close]) is True
            pos = close + 1
            continue
        depth = step_depth(stmt[pos], depth)
        pos += 1
    state.views[key] = ViewInfo(
        file_name,
        stmt[0][2] + line_offset,
        security_invoker=invoker,
        touched_files={file_name},
    )


def _set_view_invoker(
    state: SchemaState,
    key: TableKey,
    invoker: bool,
    file_name: str,
    line: int,
) -> None:
    if key not in state.views:
        state.views[key] = ViewInfo(file_name, line, invoker, {file_name})
        return
    info = state.views[key]
    info.security_invoker = invoker
    info.touched_files.add(file_name)
    if not invoker:
        info.file, info.line = file_name, line


def _apply_alter_view_options(
    action: str,
    inner: list[SqlToken],
    state: SchemaState,
    key: TableKey,
    file_name: str,
    line: int,
) -> None:
    if action == "set":
        if (opt := _parse_security_invoker_options(inner)) is not None:
            _set_view_invoker(state, key, opt, file_name, line)
    elif key in state.views and any(
        tok[0] in {"WORD", "IDENT"} and tok[1].lower() == "security_invoker"
        for tok in inner
    ):
        _set_view_invoker(state, key, False, file_name, line)


def _apply_alter_view(
    stmt: list[SqlToken], state: SchemaState, file_name: str, line_offset: int
) -> None:
    if len(stmt) < 5 or stmt[1][:2] != ("WORD", "view"):
        return
    idx = 4 if _match_words(stmt, 2, ("if", "exists")) else 2
    ref = _parse_table_ref(stmt, idx)
    if ref is None:
        return
    key, idx = _resolve_view_key(ref[0], ref[1], state), ref[2]
    if idx >= len(stmt) or stmt[idx][0] != "WORD":
        return
    action = stmt[idx][1]
    if (
        action in {"set", "reset"}
        and idx + 1 < len(stmt)
        and stmt[idx + 1][:2] == ("PUNCT", "(")
    ):
        if (close := paren_pairs(stmt).get(idx + 1)) is not None:
            _apply_alter_view_options(
                action,
                stmt[idx + 2 : close],
                state,
                key,
                file_name,
                stmt[0][2] + line_offset,
            )
        return
    if (
        idx + 2 >= len(stmt)
        or stmt[idx + 2][0] not in {"WORD", "IDENT"}
        or key not in state.views
    ):
        return
    if action == "rename" and stmt[idx + 1][:2] == ("WORD", "to"):
        state.views[(key[0], stmt[idx + 2][1])] = state.views.pop(key)
    elif action == "set" and stmt[idx + 1][:2] == ("WORD", "schema"):
        state.views[(stmt[idx + 2][1], key[1])] = state.views.pop(key)


def _apply_drop_view(stmt: list[SqlToken], state: SchemaState) -> None:
    if len(stmt) < 3 or stmt[1][:2] != ("WORD", "view"):
        return
    idx = 4 if _match_words(stmt, 2, ("if", "exists")) else 2
    for part in split_top_level(stmt[idx:], (("PUNCT", ","),), drop_empty=True):
        if ref := _parse_table_ref(part, 0):
            state.views.pop(_resolve_view_key(ref[0], ref[1], state), None)


def _schema_table_keys(
    schema: str, out: dict[TableKey, set[str]], state: SchemaState
) -> set[TableKey]:
    return {
        k
        for k in (
            out.keys()
            | state.tables.keys()
            | state.rls_enabled_tables
            | state.disabled_rls
            | state.policy_names_by_table.keys()
        )
        if k[0] == schema
    }


def _rename_schema_state(
    old: str,
    new: str,
    out: dict[TableKey, set[str]],
    policies: PolicyState | None,
    state: SchemaState,
    file_name: str,
    line: int,
) -> None:
    if old == new:
        return
    state.created_schemas.discard(old)
    state.created_schemas.add(new)
    for key in sorted(_schema_table_keys(old, out, state)):
        new_key = (new, key[1])
        if key in out:
            out[new_key] = out.pop(key)
        _rename_state_table(policies, state, key, new_key)
        if (info := state.tables.get(new_key)) is not None:
            info.schema_touched_files.add(file_name)
            info.schema_moved_loc = (file_name, line)
    for vkey in [k for k in state.views if k[0] == old]:
        vinfo = state.views[(new, vkey[1])] = state.views.pop(vkey)
        vinfo.schema_renamed_files.add(file_name)


def _drop_schema_state(
    schema: str,
    out: dict[TableKey, set[str]],
    policies: PolicyState | None,
    state: SchemaState,
) -> None:
    state.created_schemas.discard(schema)
    for key in sorted(_schema_table_keys(schema, out, state)):
        out.pop(key, None)
        _drop_policy_table(policies, state, key)
    for vkey in [k for k in state.views if k[0] == schema]:
        state.views.pop(vkey, None)


def _apply_schema_ddl(
    head: str,
    stmt: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None,
    state: SchemaState,
    file_name: str,
    line_offset: int,
) -> None:
    if len(stmt) < 3 or not _match_words(stmt, 1, ("schema",)):
        return
    idx = 2
    if head == "create":
        idx += 3 if _match_words(stmt, idx, ("if", "not", "exists")) else 0
        idx += 1 if _match_words(stmt, idx, ("authorization",)) else 0
        if idx < len(stmt) and stmt[idx][0] in {"WORD", "IDENT"}:
            state.created_schemas.add(stmt[idx][1])
        return
    if head == "alter":
        if (
            len(stmt) >= 6
            and stmt[2][0] in {"WORD", "IDENT"}
            and _match_words(stmt, 3, ("rename", "to"))
            and stmt[5][0] in {"WORD", "IDENT"}
        ):
            line = stmt[0][2] + line_offset
            _rename_schema_state(
                stmt[2][1], stmt[5][1], out, policies, state, file_name, line
            )
        return
    idx += 2 if _match_words(stmt, idx, ("if", "exists")) else 0
    for part in split_top_level(stmt[idx:], (("PUNCT", ","),), drop_empty=True):
        if part and part[0][0] in {"WORD", "IDENT"}:
            _drop_schema_state(part[0][1], out, policies, state)


def _apply_view_ddl(
    head: str,
    stmt: list[SqlToken],
    state: SchemaState,
    file_name: str,
    line_offset: int,
) -> None:
    if head == "create":
        _apply_create_view(stmt, state, file_name, line_offset)
    elif head == "alter":
        _apply_alter_view(stmt, state, file_name, line_offset)
    elif head == "drop":
        _apply_drop_view(stmt, state)


def apply_ddl_statement(
    stmt: list[SqlToken],
    out: dict[TableKey, set[str]],
    policies: PolicyState | None = None,
    state: SchemaState | None = None,
    file_name: str = "",
    line_offset: int = 0,
) -> None:
    """Update known table columns, schema invariants and active policy state chronologically for CREATE/ALTER/DROP DDL."""
    if not stmt or stmt[0][0] != "WORD":
        return
    head = stmt[0][1]
    if head in {"set", "reset", "select"}:
        if state is not None:
            _apply_search_path(stmt, state)
        return
    if state is not None and head in {"create", "alter", "drop"}:
        _apply_schema_ddl(head, stmt, out, policies, state, file_name, line_offset)
        _apply_view_ddl(head, stmt, state, file_name, line_offset)
    if head == "create":
        _apply_create_table(stmt, out, state, file_name, line_offset)
    elif head == "alter":
        _apply_alter_table(stmt, out, policies, state, file_name, line_offset)
    elif head == "drop":
        _apply_drop_table(stmt, out, policies, state)
        _apply_drop_policy(stmt, policies, state)
