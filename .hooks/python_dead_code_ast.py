"""Module-qualified O(N) Python AST dead-code attribution with O(1) branch delta tracking."""

import ast
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from comments import UNOWNED
from generated_marks import generated_sources
from plans import _is_test as is_test_path
from python_package_layout import (
    PyLayout,
    build_py_layout,
    declared_entry_points,
    resolve_py_targets,
    resolve_python_relative,
)

DEAD_CODE_HEADER = "Dead Python code: delete private helpers used only by tests and empty Python source files."
DYNAMIC_ATTR_CALLS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


class _MissingType:
    pass


_MISSING = _MissingType()


def _is_dunder(name: str) -> bool:
    return len(name) > 4 and name.startswith("__") and name.endswith("__")


def without_module_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def dotted_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = dotted_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else None
    return None


@dataclass(frozen=True)
class _FileContext:
    caller_rel: str
    is_test: bool
    own_defs: dict[int, str]
    own_names: set[str]
    layout: PyLayout
    bucket: set[tuple[str, str]]


@dataclass
class _UndoChannel[T]:
    replaced: dict[str, set[T] | None | _MissingType] = field(default_factory=dict)
    added: dict[str, set[T]] = field(default_factory=dict)


@dataclass(frozen=True)
class _BranchDelta[T]:
    replaced: dict[str, set[T] | None] = field(default_factory=dict)
    added: dict[str, set[T]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.replaced or self.added)


@dataclass
class _UndoFrame:
    mods: _UndoChannel[str] = field(default_factory=_UndoChannel)
    syms: _UndoChannel[tuple[str, str]] = field(default_factory=_UndoChannel)


def _undo_record_replace[T](
    table: dict[str, set[T] | None],
    log: _UndoChannel[T],
    key: str,
) -> None:
    if key in log.replaced:
        return
    if (diff := log.added.pop(key, None)) is not None and (
        cur := table.get(key)
    ) is not None:
        cur.difference_update(diff)
    log.replaced[key] = table.get(key, _MISSING)


def _undo_restore[T](
    table: dict[str, set[T] | None],
    replaced: dict[str, set[T] | None | _MissingType],
) -> None:
    for key, prev in replaced.items():
        if isinstance(prev, _MissingType):
            table.pop(key, None)
        else:
            table[key] = prev


def _extend_table[T](
    table: dict[str, set[T] | None],
    undo_log: _UndoChannel[T] | None,
    key: str,
    added: set[T],
    getter: Callable[[str], set[T] | None],
) -> None:
    if not added:
        return
    if (cur := table.get(key)) is not None:
        if undo_log is None or key in undo_log.replaced:
            cur.update(added)
            return
        if diff := {item for item in added if item not in cur}:
            cur.update(diff)
            undo_log.added.setdefault(key, set()).update(diff)
        return
    if undo_log is not None and key not in undo_log.replaced:
        undo_log.replaced[key] = table.get(key, _MISSING)
    pre = getter(key)
    table[key] = (pre | added) if pre else set(added)


def _push_try_base[T](
    table: dict[str, set[T] | None],
    try_delta: _BranchDelta[T],
    getter: Callable[[str], set[T] | None],
) -> tuple[dict[str, set[T]], dict[str, set[T] | None | _MissingType]]:
    added_inplace: dict[str, set[T]] = {}
    replaced: dict[str, set[T] | None | _MissingType] = {}
    for source in (try_delta.replaced, try_delta.added):
        for key, val in source.items():
            if not val:
                continue
            if (cur := table.get(key)) is not None:
                if diff := {item for item in val if item not in cur}:
                    cur.update(diff)
                    added_inplace.setdefault(key, set()).update(diff)
                continue
            if key not in replaced:
                replaced[key] = table.get(key, _MISSING)
            pre = getter(key)
            table[key] = (pre | val) if pre else set(val)
    return added_inplace, replaced


def _pop_try_base[T](
    table: dict[str, set[T] | None],
    added_inplace: dict[str, set[T]],
    replaced: dict[str, set[T] | None | _MissingType],
) -> None:
    for key, diff in added_inplace.items():
        if (cur := table.get(key)) is not None:
            cur.difference_update(diff)
    _undo_restore(table, replaced)


def _snapshot_and_restore[T](
    table: dict[str, set[T] | None],
    undo_log: _UndoChannel[T],
    getter: Callable[[str], set[T] | None],
) -> _BranchDelta[T]:
    if not undo_log.replaced and not undo_log.added:
        return _BranchDelta()
    post_replaced: dict[str, set[T] | None] = {
        key: (set(val) if (val := getter(key)) is not None else None)
        for key in undo_log.replaced
    }
    post_added = undo_log.added
    for key, diff in post_added.items():
        if (cur := table.get(key)) is not None:
            cur.difference_update(diff)
    _undo_restore(table, undo_log.replaced)
    return _BranchDelta(replaced=post_replaced, added=post_added)


def _compose_deltas[T](
    first: _BranchDelta[T], second: _BranchDelta[T]
) -> _BranchDelta[T]:
    if not second:
        return first
    replaced = dict(first.replaced)
    added: dict[str, set[T]] = {key: set(val) for key, val in first.added.items()}
    for key, val in second.replaced.items():
        added.pop(key, None)
        replaced[key] = val
    for key, extra in second.added.items():
        if key in replaced:
            prev = replaced[key]
            replaced[key] = (prev | extra) if prev else set(extra)
        else:
            added.setdefault(key, set()).update(extra)
    return _BranchDelta(replaced=replaced, added=added)


def _accumulate_deltas[T](
    deltas: list[_BranchDelta[T]],
) -> tuple[dict[str, set[T]], dict[str, int]]:
    unioned: dict[str, set[T]] = {}
    replaced_count: dict[str, int] = {}
    for delta in deltas:
        for key, val in delta.replaced.items():
            replaced_count[key] = replaced_count.get(key, 0) + 1
            bucket = unioned.setdefault(key, set())
            if val:
                bucket.update(val)
        for key, val in delta.added.items():
            unioned.setdefault(key, set()).update(val)
    return unioned, replaced_count


def _delta_values[T](delta: _BranchDelta[T], key: str, out: set[T]) -> None:
    if val := delta.replaced.get(key):
        out.update(val)
    if val := delta.added.get(key):
        out.update(val)


def _merge_channel[T](
    deltas: list[_BranchDelta[T]],
    total_paths: int,
    extender: Callable[[str, set[T]], None],
    setter: Callable[[str, set[T] | None], None],
) -> None:
    unioned, replaced_count = _accumulate_deltas(deltas)
    for key, merged in unioned.items():
        if replaced_count.get(key, 0) == total_paths:
            setter(key, merged if merged else None)
        else:
            extender(key, merged)


def _merge_try_channel[T](
    try_delta: _BranchDelta[T],
    try_else: _BranchDelta[T],
    h_deltas: list[_BranchDelta[T]],
    num_handlers: int,
    extender: Callable[[str, set[T]], None],
    setter: Callable[[str, set[T] | None], None],
) -> None:
    h_union, h_replaced = _accumulate_deltas(h_deltas)
    for key in {*try_else.replaced, *try_else.added, *h_union}:
        merged: set[T] = set()
        _delta_values(try_else, key, merged)
        if val := h_union.get(key):
            merged.update(val)
        if key in try_else.replaced and h_replaced.get(key, 0) == num_handlers:
            setter(key, merged if merged else None)
            continue
        _delta_values(try_delta, key, merged)
        extender(key, merged)


@dataclass
class _ScopeEnv:
    mods: dict[str, set[str] | None] = field(default_factory=dict)
    syms: dict[str, set[tuple[str, str]] | None] = field(default_factory=dict)
    parent: "_ScopeEnv | None" = None
    current_def: str | None = None
    undo: list[_UndoFrame] = field(default_factory=list)

    def get_mod(self, key: str) -> set[str] | None:
        cur: _ScopeEnv | None = self
        while cur is not None:
            if key in cur.mods:
                return cur.mods[key]
            cur = cur.parent
        return None

    def get_sym(self, key: str) -> set[tuple[str, str]] | None:
        cur: _ScopeEnv | None = self
        while cur is not None:
            if key in cur.syms:
                return cur.syms[key]
            cur = cur.parent
        return None

    def set_mod(self, key: str, val: Iterable[str] | None) -> None:
        if self.undo:
            _undo_record_replace(self.mods, self.undo[-1].mods, key)
        if val is None and self.parent is None:
            self.mods.pop(key, None)
        else:
            self.mods[key] = set(val) if val is not None else None

    def set_sym(self, key: str, val: Iterable[tuple[str, str]] | None) -> None:
        if self.undo:
            _undo_record_replace(self.syms, self.undo[-1].syms, key)
        if val is None and self.parent is None:
            self.syms.pop(key, None)
        else:
            self.syms[key] = set(val) if val is not None else None

    def extend_mod(self, key: str, added: set[str]) -> None:
        _extend_table(
            self.mods,
            self.undo[-1].mods if self.undo else None,
            key,
            added,
            self.get_mod,
        )

    def extend_sym(self, key: str, added: set[tuple[str, str]]) -> None:
        _extend_table(
            self.syms,
            self.undo[-1].syms if self.undo else None,
            key,
            added,
            self.get_sym,
        )

    def add_mod(self, key: str, values: tuple[str, ...]) -> None:
        bucket = self.mods.get(key)
        if bucket is None:
            self.mods[key] = set(values)
        else:
            bucket.update(values)

    def add_sym(self, key: str, values: tuple[tuple[str, str], ...]) -> None:
        bucket = self.syms.get(key)
        if bucket is None:
            self.syms[key] = set(values)
        else:
            bucket.update(values)


def _bind_import_from(
    fctx: _FileContext, node: ast.ImportFrom, env: _ScopeEnv, merge: bool
) -> None:
    base_targets = (
        resolve_python_relative(fctx.caller_rel, node.level, node.module, fctx.layout)
        if node.level > 0
        else resolve_py_targets(fctx.caller_rel, node.module, fctx.layout)
        if node.module
        else ()
    )
    for alias in node.names:
        if alias.name == "*":
            continue
        local = alias.asname or alias.name
        sub_name = f"{node.module}.{alias.name}" if node.module else alias.name
        sub_targets = (
            resolve_python_relative(fctx.caller_rel, node.level, sub_name, fctx.layout)
            if node.level > 0
            else resolve_py_targets(fctx.caller_rel, sub_name, fctx.layout)
        )
        if sub_targets:
            if merge:
                env.add_mod(local, sub_targets)
            else:
                env.set_mod(local, sub_targets)
        elif not merge:
            env.set_mod(local, None)
        if base_targets:
            pairs = tuple((target, alias.name) for target in base_targets)
            if merge:
                env.add_sym(local, pairs)
            else:
                env.set_sym(local, pairs)
            fctx.bucket.update(pairs)
        elif not merge:
            env.set_sym(local, None)


def _bind_import_node(
    node: ast.Import | ast.ImportFrom,
    fctx: _FileContext,
    env: _ScopeEnv,
    merge: bool,
) -> None:
    if isinstance(node, ast.Import):
        for alias in node.names:
            local = alias.asname or alias.name
            if targets := resolve_py_targets(fctx.caller_rel, alias.name, fctx.layout):
                if merge:
                    env.add_mod(local, targets)
                else:
                    env.set_mod(local, targets)
                    env.set_sym(local, None)
            elif not merge:
                env.set_mod(local, None)
                env.set_sym(local, None)
        return
    _bind_import_from(fctx, node, env, merge)


def _collect_scope_imports(stmts: list[ast.stmt], fctx: _FileContext) -> _ScopeEnv:
    local_env = _ScopeEnv()
    stack: list[ast.AST] = list(reversed(stmts))
    while stack:
        node = stack.pop()
        if isinstance(node, (*SCOPE_NODES, ast.Lambda)):
            continue
        if isinstance(node, ast.Import | ast.ImportFrom):
            _bind_import_node(node, fctx, local_env, merge=True)
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return local_env


def _dynamic_attr_ref(node: ast.Call, env: _ScopeEnv) -> list[tuple[str, str]]:
    if (
        isinstance(node.func, ast.Name)
        and node.func.id in DYNAMIC_ATTR_CALLS
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
        and (dotted := dotted_name(node.args[0]))
        and (targets := env.get_mod(dotted))
    ):
        return [(target, node.args[1].value) for target in targets]
    return []


def _record_node_ref(node: ast.AST, fctx: _FileContext, env: _ScopeEnv) -> None:
    if isinstance(node, ast.Name):
        if pairs := env.get_sym(node.id):
            fctx.bucket.update(pairs)
        elif (
            not fctx.is_test
            and node.id in fctx.own_names
            and node.id != env.current_def
        ):
            fctx.bucket.add((fctx.caller_rel, node.id))
    elif isinstance(node, ast.Attribute):
        if (dotted := dotted_name(node.value)) and (targets := env.get_mod(dotted)):
            fctx.bucket.update((target, node.attr) for target in targets)
    elif (
        not fctx.is_test
        and isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in fctx.own_names
        and node.value != env.current_def
    ):
        fctx.bucket.add((fctx.caller_rel, node.value))
    elif isinstance(node, ast.Call) and (dyn := _dynamic_attr_ref(node, env)):
        fctx.bucket.update(dyn)


def _walk_stmts(
    stmts: list[ast.stmt],
    fctx: _FileContext,
    live_env: _ScopeEnv,
    closure_env: _ScopeEnv,
) -> None:
    for stmt in stmts:
        _walk_node(stmt, fctx, live_env, closure_env)


def _capture_branch(
    live_env: _ScopeEnv, runner: Callable[[], None]
) -> tuple[_BranchDelta[str], _BranchDelta[tuple[str, str]]]:
    frame = _UndoFrame()
    live_env.undo.append(frame)
    runner()
    live_env.undo.pop()
    return (
        _snapshot_and_restore(live_env.mods, frame.mods, live_env.get_mod),
        _snapshot_and_restore(live_env.syms, frame.syms, live_env.get_sym),
    )


def _run_branches(
    live_env: _ScopeEnv,
    runners: list[Callable[[], None]],
    include_fallthrough: bool = False,
) -> None:
    mod_deltas: list[_BranchDelta[str]] = []
    sym_deltas: list[_BranchDelta[tuple[str, str]]] = []
    for runner in runners:
        p_mods, p_syms = _capture_branch(live_env, runner)
        if p_mods:
            mod_deltas.append(p_mods)
        if p_syms:
            sym_deltas.append(p_syms)
    total_paths = len(runners) + (1 if include_fallthrough else 0)
    if mod_deltas:
        _merge_channel(mod_deltas, total_paths, live_env.extend_mod, live_env.set_mod)
    if sym_deltas:
        _merge_channel(sym_deltas, total_paths, live_env.extend_sym, live_env.set_sym)


def _walk_scope_body(
    stmts: list[ast.stmt],
    fctx: _FileContext,
    outer_env: _ScopeEnv | None,
    current_def: str | None = None,
) -> None:
    live_env = _ScopeEnv(parent=outer_env, current_def=current_def)
    closure_env = _ScopeEnv(parent=outer_env, current_def=current_def)
    scoped = _collect_scope_imports(stmts, fctx)
    for name, targets in scoped.mods.items():
        closure_env.mods[name] = targets
        if name not in scoped.syms:
            closure_env.syms[name] = None
    for name, pairs in scoped.syms.items():
        closure_env.syms[name] = pairs
        if name not in scoped.mods:
            closure_env.mods[name] = None
    _walk_stmts(stmts, fctx, live_env, closure_env)


def _walk_if(
    node: ast.If, fctx: _FileContext, live_env: _ScopeEnv, closure_env: _ScopeEnv
) -> None:
    runners: list[Callable[[], None]] = []
    cur: ast.If | None = node
    tail: list[ast.stmt] = []
    while cur is not None:
        _walk_node(cur.test, fctx, live_env, closure_env)
        runners.append(
            lambda body=cur.body: _walk_stmts(body, fctx, live_env, closure_env)
        )
        if len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
            cur = cur.orelse[0]
        else:
            tail = cur.orelse
            cur = None
    if tail:
        runners.append(lambda: _walk_stmts(tail, fctx, live_env, closure_env))
    _run_branches(live_env, runners, include_fallthrough=not tail)


def _walk_try(
    node: ast.Try | ast.TryStar,
    fctx: _FileContext,
    live_env: _ScopeEnv,
    closure_env: _ScopeEnv,
) -> None:
    try_frame = _UndoFrame()
    live_env.undo.append(try_frame)
    _walk_stmts(node.body, fctx, live_env, closure_env)
    else_mods, else_syms = (
        _capture_branch(
            live_env, lambda: _walk_stmts(node.orelse, fctx, live_env, closure_env)
        )
        if node.orelse
        else (_BranchDelta[str](), _BranchDelta[tuple[str, str]]())
    )
    live_env.undo.pop()
    try_mods = _snapshot_and_restore(live_env.mods, try_frame.mods, live_env.get_mod)
    try_syms = _snapshot_and_restore(live_env.syms, try_frame.syms, live_env.get_sym)
    try_else_mods = _compose_deltas(try_mods, else_mods)
    try_else_syms = _compose_deltas(try_syms, else_syms)
    h_mod_deltas: list[_BranchDelta[str]] = []
    h_sym_deltas: list[_BranchDelta[tuple[str, str]]] = []
    if node.handlers:
        h_mod_deltas, h_sym_deltas = _walk_try_handlers(
            node.handlers,
            fctx,
            live_env,
            closure_env,
            try_mods,
            try_syms,
        )
    if try_else_mods or h_mod_deltas:
        _merge_try_channel(
            try_mods,
            try_else_mods,
            h_mod_deltas,
            len(node.handlers),
            live_env.extend_mod,
            live_env.set_mod,
        )
    if try_else_syms or h_sym_deltas:
        _merge_try_channel(
            try_syms,
            try_else_syms,
            h_sym_deltas,
            len(node.handlers),
            live_env.extend_sym,
            live_env.set_sym,
        )
    _walk_stmts(node.finalbody, fctx, live_env, closure_env)


def _walk_try_handlers(
    handlers: list[ast.ExceptHandler],
    fctx: _FileContext,
    live_env: _ScopeEnv,
    closure_env: _ScopeEnv,
    try_mods: _BranchDelta[str],
    try_syms: _BranchDelta[tuple[str, str]],
) -> tuple[list[_BranchDelta[str]], list[_BranchDelta[tuple[str, str]]]]:
    mod_added, mod_replaced = _push_try_base(
        live_env.mods,
        try_mods,
        live_env.get_mod,
    )
    sym_added, sym_replaced = _push_try_base(
        live_env.syms,
        try_syms,
        live_env.get_sym,
    )
    h_mod_deltas: list[_BranchDelta[str]] = []
    h_sym_deltas: list[_BranchDelta[tuple[str, str]]] = []
    for handler in handlers:
        if handler.type is not None:
            _walk_node(handler.type, fctx, live_env, closure_env)
        h_mods, h_syms = _capture_branch(
            live_env,
            lambda body=handler.body: _walk_stmts(body, fctx, live_env, closure_env),
        )
        if h_mods:
            h_mod_deltas.append(h_mods)
        if h_syms:
            h_sym_deltas.append(h_syms)
    _pop_try_base(live_env.mods, mod_added, mod_replaced)
    _pop_try_base(live_env.syms, sym_added, sym_replaced)
    return h_mod_deltas, h_sym_deltas


def _walk_match(
    node: ast.Match, fctx: _FileContext, live_env: _ScopeEnv, closure_env: _ScopeEnv
) -> None:
    _walk_node(node.subject, fctx, live_env, closure_env)
    runners: list[Callable[[], None]] = []
    exhaustive = False
    for case in node.cases:
        _walk_node(case.pattern, fctx, live_env, closure_env)
        if case.guard is not None:
            _walk_node(case.guard, fctx, live_env, closure_env)
        elif isinstance(case.pattern, ast.MatchAs) and case.pattern.pattern is None:
            exhaustive = True
        runners.append(
            lambda body=case.body: _walk_stmts(body, fctx, live_env, closure_env)
        )
    _run_branches(live_env, runners, include_fallthrough=not exhaustive)


def _walk_loop(
    node: ast.For | ast.AsyncFor | ast.While,
    fctx: _FileContext,
    live_env: _ScopeEnv,
    closure_env: _ScopeEnv,
) -> None:
    if isinstance(node, ast.While):
        _walk_node(node.test, fctx, live_env, closure_env)
    else:
        _walk_node(node.iter, fctx, live_env, closure_env)
        _walk_node(node.target, fctx, live_env, closure_env)
    _run_branches(
        live_env,
        [lambda: _walk_stmts(node.body, fctx, live_env, closure_env)],
        include_fallthrough=True,
    )
    if node.orelse:
        _run_branches(
            live_env,
            [lambda: _walk_stmts(node.orelse, fctx, live_env, closure_env)],
            include_fallthrough=True,
        )


def _walk_non_body_fields(
    node: ast.AST, fctx: _FileContext, live_env: _ScopeEnv, closure_env: _ScopeEnv
) -> None:
    for field_name, value in ast.iter_fields(node):
        if field_name == "body":
            continue
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, ast.AST):
                _walk_node(item, fctx, live_env, closure_env)


def _walk_node(
    node: ast.AST,
    fctx: _FileContext,
    live_env: _ScopeEnv,
    closure_env: _ScopeEnv,
) -> None:
    if isinstance(node, ast.Import | ast.ImportFrom):
        _bind_import_node(node, fctx, live_env, merge=False)
        return
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        _walk_non_body_fields(node, fctx, live_env, closure_env)
        nested_def = fctx.own_defs.get(id(node), live_env.current_def)
        _walk_scope_body(node.body, fctx, closure_env, current_def=nested_def)
        return
    if isinstance(node, ast.Lambda):
        _walk_non_body_fields(node, fctx, live_env, closure_env)
        _walk_node(
            node.body,
            fctx,
            _ScopeEnv(parent=closure_env, current_def=live_env.current_def),
            closure_env,
        )
        return
    if isinstance(node, ast.ClassDef):
        _walk_non_body_fields(node, fctx, live_env, closure_env)
        nested_def = fctx.own_defs.get(id(node), live_env.current_def)
        class_live = _ScopeEnv(parent=live_env, current_def=nested_def)
        class_closure = _ScopeEnv(parent=closure_env, current_def=nested_def)
        _walk_stmts(node.body, fctx, class_live, class_closure)
        return
    if isinstance(node, ast.If):
        _walk_if(node, fctx, live_env, closure_env)
        return
    if isinstance(node, ast.Try | ast.TryStar):
        _walk_try(node, fctx, live_env, closure_env)
        return
    if isinstance(node, ast.Match):
        _walk_match(node, fctx, live_env, closure_env)
        return
    if isinstance(node, ast.For | ast.AsyncFor | ast.While):
        _walk_loop(node, fctx, live_env, closure_env)
        return
    _record_node_ref(node, fctx, live_env)
    for child in ast.iter_child_nodes(node):
        _walk_node(child, fctx, live_env, closure_env)


def _collect_candidates(
    parsed: dict[str, ast.Module],
    entry_points: set[tuple[str, str]],
) -> tuple[
    list[tuple[str, int, str]],
    dict[str, dict[int, str]],
    dict[str, set[str]],
    list[str],
]:
    candidates: list[tuple[str, int, str]] = []
    own_defs_by_file: dict[str, dict[int, str]] = {}
    own_names_by_file: dict[str, set[str]] = {}
    empty_hits: list[str] = []
    for name, tree in parsed.items():
        path = PurePosixPath(name)
        is_test = is_test_path(path)
        if (
            path.name != "__init__.py"
            and not (is_test and "fixtures" in path.parts)
            and not without_module_docstring(tree.body)
        ):
            empty_hits.append(
                f"{name}:1 is an empty Python source file with no statements"
            )
        if is_test:
            continue
        own_defs: dict[int, str] = {}
        own_names: set[str] = set()
        for stmt in tree.body:
            if (
                isinstance(stmt, SCOPE_NODES)
                and stmt.name.startswith("_")
                and not _is_dunder(stmt.name)
                and not stmt.decorator_list
                and (name, stmt.name) not in entry_points
            ):
                own_defs[id(stmt)] = stmt.name
                own_names.add(stmt.name)
                candidates.append((name, stmt.lineno, stmt.name))
        own_defs_by_file[name] = own_defs
        own_names_by_file[name] = own_names
    return candidates, own_defs_by_file, own_names_by_file, empty_hits


def dead_code_hits(root: Path, texts: dict[str, str]) -> list[str]:
    """Single-pass O(N) module-qualified AST scan for test-only private helpers and empty Python files."""
    py_files = sorted(
        name for name in texts if name.endswith(".py") and not name.startswith(UNOWNED)
    )
    if not py_files:
        return []
    skipped = generated_sources(root, py_files)
    active = [name for name in py_files if name not in skipped]
    parsed: dict[str, ast.Module] = {}
    for name in active:
        try:
            parsed[name] = ast.parse(texts[name])
        except SyntaxError:
            continue
    layout = build_py_layout(root, active, texts=texts)
    entry_points, _ = declared_entry_points(root, layout, texts=texts)
    candidates, own_defs_by_file, own_names_by_file, empty_hits = _collect_candidates(
        parsed, entry_points
    )
    prod_called: set[tuple[str, str]] = set()
    test_called: set[tuple[str, str]] = set()
    for name, tree in parsed.items():
        is_test = is_test_path(PurePosixPath(name))
        fctx = _FileContext(
            caller_rel=name,
            is_test=is_test,
            own_defs=own_defs_by_file.get(name, {}),
            own_names=own_names_by_file.get(name, set()),
            layout=layout,
            bucket=test_called if is_test else prod_called,
        )
        _walk_scope_body(tree.body, fctx, outer_env=None)
    helper_hits = [
        f"{name}:{line} defines private {symbol} used only in tests; delete it or move it to tests"
        for name, line, symbol in candidates
        if (name, symbol) not in prod_called and (name, symbol) in test_called
    ]
    return [*helper_hits, *empty_hits]
