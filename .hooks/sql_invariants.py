"""Deterministic PostgreSQL and Supabase DDL invariant checks over replayed migrations."""

import posixpath
import re
import tomllib
from pathlib import Path, PurePosixPath

from generated_marks import generated_sources
from plans import _is_test as is_test_path
from source_scan import code_without_comments
from supabase_rls import replay_sql_files, sql_project_scope, sql_without_comments
from supabase_setup import is_supabase_config
from supabase_sql_ddl import SchemaState, TableInfo, TableKey

UNOWNED = (".hooks/", ".agents/", ".claude/")
DEFAULT_EXPOSED_SCHEMAS = frozenset({"public"})
SQL_INVARIANT_HEADER = (
    "SQL schema invariant violation: fix each missing PRIMARY KEY, missing "
    "ENABLE ROW LEVEL SECURITY, or view without security_invoker = true in migrations."
)
POSTGRES_ONLY_RE = re.compile(
    r"(?i)\b(?:CREATE\s+POLICY|ENABLE\s+ROW\s+LEVEL\s+SECURITY|CREATE\s+SCHEMA"
    r"|BIGSERIAL|SMALLSERIAL|SERIAL|TIMESTAMPTZ|JSON[B])\b"
)
PG_CATALOG_QUAL_RE = re.compile(r'(?i)(?:"pg_catalog"|\bpg_catalog)\s*\.')
SQLITE_DDL_RE = re.compile(
    r"(?i)\b(?:PRAGMA\s+[A-Za-z_]\w*|AUTOINCREMENT|WITHOUT\s+ROWID)\b"
)
PRISMA_SQLITE_RE = re.compile(r"""provider\s*=\s*["']sqlite["']""")
PRISMA_PROVIDER_RE = re.compile(r"""provider\s*=\s*["'][^"']+["']""")
DRIZZLE_SQLITE_RE = re.compile(
    r"""(?:dialect\s*:\s*["'](?:sqlite|turso)["']|driver\s*:\s*["'](?:better-sqlite|libsql|d1-http|expo)["'])"""
)
DRIZZLE_DIALECT_RE = re.compile(r"""\b(?:dialect|driver)\s*:\s*["'][^"']+["']""")


def _rls_is_enabled(state: SchemaState, key: TableKey) -> bool:
    if key in state.rls_enabled_tables:
        return True
    info = state.tables.get(key)
    return bool(info and info.rls_enabled)


def _changed_exposed_rls_hit(
    schema: str, table: str, info: TableInfo, changed_sql: set[str]
) -> tuple[str, int, str] | None:
    if info.rls_disabled_loc and info.rls_disabled_loc[0] in changed_sql:
        loc_file, loc_line = info.rls_disabled_loc
        return (
            loc_file,
            loc_line,
            f"{loc_file}:{loc_line} disables RLS on {schema}.{table} without ENABLE ROW LEVEL SECURITY",
        )
    if info.schema_moved_loc and info.schema_moved_loc[0] in changed_sql:
        loc_file, loc_line = info.schema_moved_loc
        return (
            loc_file,
            loc_line,
            f"{loc_file}:{loc_line} moves {schema}.{table} into {schema} without ENABLE ROW LEVEL SECURITY",
        )
    if info.file in changed_sql or (
        (info.rls_touched_files | info.schema_touched_files) & changed_sql
    ):
        return (
            info.file,
            info.line,
            f"{info.file}:{info.line} creates {schema}.{table} without ENABLE ROW LEVEL SECURITY",
        )
    return None


def _supabase_changed_hits(
    state: SchemaState, changed_sql: set[str], exposed_schemas: frozenset[str]
) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for (schema, table), info in state.tables.items():
        if (
            schema not in exposed_schemas
            or info.temporary
            or _rls_is_enabled(state, (schema, table))
        ):
            continue
        if hit := _changed_exposed_rls_hit(schema, table, info, changed_sql):
            hits.append(hit)
    for (schema, table), (loc_file, loc_line) in state.disabled_rls_locs.items():
        if (
            (schema, table) not in state.tables
            and schema in exposed_schemas
            and loc_file in changed_sql
            and not _rls_is_enabled(state, (schema, table))
        ):
            hits.append(
                (
                    loc_file,
                    loc_line,
                    f"{loc_file}:{loc_line} disables RLS on {schema}.{table} without ENABLE ROW LEVEL SECURITY",
                )
            )
    for (schema, view), vinfo in state.views.items():
        touched = (
            vinfo.touched_files | vinfo.schema_renamed_files
            if schema in exposed_schemas
            else vinfo.touched_files
        )
        if not vinfo.security_invoker and (touched & changed_sql):
            hits.append(
                (
                    vinfo.file,
                    vinfo.line,
                    f"{vinfo.file}:{vinfo.line} defines view {schema}.{view} without security_invoker = true",
                )
            )
    return hits


def _scope_invariant_hits(
    state: SchemaState,
    *,
    is_supabase: bool,
    is_sqlite: bool,
    changed_sql: set[str],
    exposed_schemas: frozenset[str] = DEFAULT_EXPOSED_SCHEMAS,
) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for (table_key, pname), (file_name, line) in state.active_policies.items():
        if not _rls_is_enabled(state, table_key) and (
            table_key in state.tables or table_key in state.disabled_rls
        ):
            schema, table = table_key
            hits.append(
                (
                    file_name,
                    line,
                    f"{file_name}:{line} defines policy {pname!r} on {schema}.{table} without ENABLE ROW LEVEL SECURITY",
                )
            )
    if not is_sqlite:
        for (schema, table), info in state.tables.items():
            if not (info.temporary or info.unlogged or info.has_pk or info.exempt_pk):
                hits.append(
                    (
                        info.file,
                        info.line,
                        f"{info.file}:{info.line} creates persistent table {schema}.{table} without a PRIMARY KEY",
                    )
                )
    if is_supabase and changed_sql:
        hits.extend(_supabase_changed_hits(state, changed_sql, exposed_schemas))
    return hits


def _supabase_exposed_schemas(name: str, text: str) -> frozenset[str]:
    """The schemas the config exposes; raises ValueError or TypeError when the config cannot be read."""
    from untrusted_input import jsonc_config

    schemas = {"public"}
    data = tomllib.loads(text) if name.endswith(".toml") else jsonc_config(name, text)
    api = data.get("api")
    raw = api.get("schemas") if isinstance(api, dict) else None
    if raw is None:
        raw = data.get("schemas")
    if isinstance(raw, list):
        schemas.update(s.strip() for s in raw if isinstance(s, str) and s.strip())
    return frozenset(schemas)


def _exposed_schemas_for_scope(
    scope: str, supabase_exposed: dict[str, frozenset[str]]
) -> frozenset[str] | None:
    if scope in supabase_exposed:
        return supabase_exposed[scope]
    for sb, schemas in supabase_exposed.items():
        if scope.startswith(f"{sb}/"):
            return schemas
    return None


DRIZZLE_CONFIG_NAMES = (
    "drizzle.config.ts",
    "drizzle.config.js",
    "drizzle.config.mjs",
    "drizzle.config.cjs",
    "drizzle.config.mts",
    "drizzle.config.cts",
)
DRIZZLE_OUT_KEY_RE = re.compile(r"\bout\s*:\s*")
DRIZZLE_IDENT_RE = re.compile(r"^[A-Za-z_$]\w*$")
DRIZZLE_VAR_ASSIGN_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$]\w*)(?:\s*:[^=\n]+?)?\s*=\s*"
)
DRIZZLE_CWD_RE = re.compile(r"\bprocess\s*\.\s*cwd\s*\(\s*\)")
QUOTED_SEG_RE = re.compile(r"""["']([^"']+)["']""")


def _skip_js_quote(text: str, pos: int, quote: str) -> int:
    pos += 1
    while pos < len(text):
        if text[pos] == "\\" and pos + 1 < len(text):
            pos += 2
            continue
        if text[pos] == quote:
            return pos + 1
        pos += 1
    return pos


def _read_js_expr(content: str, start: int) -> str:
    depth = 0
    pos = start
    while pos < len(content):
        ch = content[pos]
        if ch in ("'", '"', "`"):
            pos = _skip_js_quote(content, pos, ch)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif ch in ",;\n" and depth == 0:
            break
        pos += 1
    return content[start:pos].strip()


def _drizzle_out_expr(content: str) -> str | None:
    match = DRIZZLE_OUT_KEY_RE.search(content)
    if match is None:
        return None
    expr = _read_js_expr(content, match.end())
    if DRIZZLE_IDENT_RE.match(expr):
        for assign in DRIZZLE_VAR_ASSIGN_RE.finditer(content):
            if assign[1] == expr:
                return _read_js_expr(content, assign.end())
    return expr


def _scope_matches_dir(scope: str, out_dir: str) -> bool:
    return (
        scope == out_dir
        or scope.startswith(f"{out_dir}/")
        or out_dir.startswith(f"{scope}/")
    )


def _drizzle_matches_scope(anc: PurePosixPath, content: str, scope: str) -> bool:
    is_root = anc == PurePosixPath(".")
    expr = _drizzle_out_expr(content)
    if expr is not None and (segs := QUOTED_SEG_RE.findall(expr)):
        rel_out = "/".join(segs)
        if DRIZZLE_CWD_RE.search(expr) and _scope_matches_dir(
            scope, posixpath.normpath(rel_out)
        ):
            return True
        joined = rel_out if is_root else f"{anc.as_posix()}/{rel_out}"
        return _scope_matches_dir(scope, posixpath.normpath(joined))
    default_dir = "drizzle" if is_root else f"{anc.as_posix()}/drizzle"
    return scope == default_dir or scope.startswith(f"{default_dir}/")


def _drizzle_sqlite_decision(anc: PurePosixPath, raw: str, scope: str) -> bool | None:
    content = code_without_comments(raw, ".ts")
    if not _drizzle_matches_scope(anc, content, scope):
        return None
    if DRIZZLE_SQLITE_RE.search(content):
        return True
    return False if DRIZZLE_DIALECT_RE.search(content) else None


def _ancestor_sqlite_decision(
    anc: PurePosixPath, scope: str, texts: dict[str, str], total_scopes: int
) -> bool | None:
    is_root = anc == PurePosixPath(".")
    prefix = "" if is_root else f"{anc.as_posix()}/"
    for rel in (f"{prefix}schema.prisma", f"{prefix}prisma/schema.prisma"):
        if (content := texts.get(rel)) is not None and (
            not is_root or total_scopes == 1 or scope.startswith("prisma")
        ):
            if PRISMA_SQLITE_RE.search(content):
                return True
            if PRISMA_PROVIDER_RE.search(content):
                return False
    for cfg in DRIZZLE_CONFIG_NAMES:
        if (raw := texts.get(f"{prefix}{cfg}")) is not None and (
            decision := _drizzle_sqlite_decision(anc, raw, scope)
        ) is not None:
            return decision
    return None


def _sqlite_config_for_scope(
    scope: str, texts: dict[str, str], total_scopes: int
) -> bool | None:
    scope_path = PurePosixPath(scope)
    for anc in (scope_path, *scope_path.parents):
        decision = _ancestor_sqlite_decision(anc, scope, texts, total_scopes)
        if decision is not None:
            return decision
    return None


def _scope_is_sqlite(
    scope: str,
    scope_files: list[tuple[str, str]],
    texts: dict[str, str],
    *,
    is_supabase: bool,
    total_scopes: int,
) -> bool:
    if is_supabase:
        return False
    if any(
        "pg_catalog" in text.lower()
        and PG_CATALOG_QUAL_RE.search(
            sql_without_comments(text, strip_strings=True, strip_idents=False)
        )
        for _, text in scope_files
    ):
        return False
    cleaned = [
        sql_without_comments(text, strip_strings=True, strip_idents=True)
        for _, text in scope_files
    ]
    if any(POSTGRES_ONLY_RE.search(sql) for sql in cleaned):
        return False
    config_decision = _sqlite_config_for_scope(scope, texts, total_scopes)
    if config_decision is not None:
        return config_decision
    if "sqlite" in scope.lower() or any(
        "sqlite" in name.lower() for name, _ in scope_files
    ):
        return True
    return any(SQLITE_DDL_RE.search(sql) for sql in cleaned)


def sql_invariant_findings(
    states: dict[str, SchemaState],
    *,
    supabase_scopes: set[str] | None = None,
    supabase_exposed: dict[str, frozenset[str]] | None = None,
    sqlite_scopes: set[str] | None = None,
    changed_sql: set[str] | None = None,
) -> list[str]:
    """Evaluate always-on SQL invariants and Supabase changed-migration invariants from replayed DDL states."""
    exposed_map = dict(supabase_exposed or {})
    for sb in supabase_scopes or set():
        exposed_map.setdefault(sb, DEFAULT_EXPOSED_SCHEMAS)
    sq_scopes = sqlite_scopes or set()
    changed = changed_sql or set()
    hits: list[tuple[str, int, str]] = []
    for scope, state in states.items():
        exposed = _exposed_schemas_for_scope(scope, exposed_map)
        hits.extend(
            _scope_invariant_hits(
                state,
                is_supabase=exposed is not None,
                is_sqlite=scope in sq_scopes,
                changed_sql=changed,
                exposed_schemas=exposed or DEFAULT_EXPOSED_SCHEMAS,
            )
        )
    hits.sort(key=lambda item: (item[0], item[1], item[2]))
    return [message for _, _, message in hits]


def _supabase_exposed_by_folder(
    texts: dict[str, str],
) -> tuple[dict[str, frozenset[str]], list[str]]:
    """Each Supabase folder with the schemas that any of its config files exposes, plus one finding for each config that cannot be read."""
    exposed: dict[str, frozenset[str]] = {}
    unreadable: list[str] = []
    for name in sorted(texts):
        if not is_supabase_config(PurePosixPath(name)):
            continue
        try:
            schemas = _supabase_exposed_schemas(name, texts[name])
        except (ValueError, TypeError) as error:
            unreadable.append(
                f"{name}:1 cannot be read, so the schemas that its API exposes are unknown: {error}"
            )
            schemas = DEFAULT_EXPOSED_SCHEMAS
        folder = PurePosixPath(name).parent.as_posix()
        exposed[folder] = exposed.get(folder, frozenset()) | schemas
    return exposed, unreadable


def sql_project_checks(
    root: Path, texts: dict[str, str], changed: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """Run one chronological replay over all owned non-generated SQL files, returning (rls_auth_hits, invariant_hits)."""
    sql_files = [
        name
        for name in texts
        if name.endswith(".sql")
        and not name.startswith(UNOWNED)
        and not is_test_path(PurePosixPath(name))
    ]
    supabase_exposed, unreadable = _supabase_exposed_by_folder(texts)
    if not sql_files:
        return [], unreadable
    skipped = generated_sources(root, sql_files)
    ordered = [(name, texts[name]) for name in sorted(sql_files) if name not in skipped]
    if not ordered:
        return [], unreadable
    active_rls, states = replay_sql_files(ordered)
    rls_hits = [
        f"{name}:{line} calls {call} inside CREATE/ALTER POLICY without (SELECT {call})"
        for name, line, call in active_rls
    ]
    grouped_files: dict[str, list[tuple[str, str]]] = {}
    for name, text in ordered:
        grouped_files.setdefault(sql_project_scope(name), []).append((name, text))
    total_scopes = len(states)
    sqlite_scopes = {
        scope
        for scope in states
        if _scope_is_sqlite(
            scope,
            grouped_files.get(scope, []),
            texts,
            is_supabase=_exposed_schemas_for_scope(scope, supabase_exposed) is not None,
            total_scopes=total_scopes,
        )
    }
    changed_sql = {
        name
        for name in (changed or set())
        if name.endswith(".sql") and name not in skipped
    }
    invariants = sql_invariant_findings(
        states,
        supabase_exposed=supabase_exposed,
        sqlite_scopes=sqlite_scopes,
        changed_sql=changed_sql,
    )
    return rls_hits, [*unreadable, *invariants]
