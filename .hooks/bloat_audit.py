"""Read-only O(N) audit listing deterministic deletion and simplification candidates."""

import ast
import json
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TypedDict

from dart_pubspec import DartIndex, safe_temp_base
from dart_pubspec import load_dart_index as _dart_packages
from dart_pubspec import resolve_dart_package as _resolve_dart_package
from generated_marks import generated_sources
from plans import _is_test as is_test_path
from project_files import GIT_LISTING
from python_dead_code_ast import dotted_name, without_module_docstring
from python_package_layout import (
    PyLayout,
    build_py_layout,
    declared_entry_points,
    python_module_names,
    resolve_py_targets,
    resolve_python_relative,
)
from scope_check import SOURCE_FOLDERS, installed_files

SOURCE_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".dart", ".rs", ".swift"}
)
JS_EXTS = (".ts", ".tsx", ".js", ".jsx")
JS_SUFFIXES = frozenset(JS_EXTS)
JS_RESOLVE_EXTS = (*JS_EXTS, *(f"/index{ext}" for ext in JS_EXTS))
SKIP_TOP_FOLDERS = frozenset({".agents", ".claude"})
ENTRY_STEMS = frozenset(
    {
        "main",
        "cli",
        "index",
        "app",
        "server",
        "page",
        "layout",
        "route",
        "setup",
        "conftest",
        "manage",
        "wsgi",
        "asgi",
        "middleware",
        "instrumentation",
        "loading",
        "error",
        "not-found",
        "global-error",
        "template",
        "default",
        "next.config",
        "vite.config",
        "open-next.config",
    }
)
ENTRY_FOLDERS = frozenset({"bin", "scripts"})
PACKAGE_BARRELS = frozenset({"__init__.py", "mod.rs", "lib.rs"})
THIN_LINE_LIMIT = 40
TRIVIAL_BUILTINS = frozenset(
    {
        "bool",
        "bytes",
        "dict",
        "float",
        "frozenset",
        "int",
        "len",
        "list",
        "max",
        "min",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
        "type",
        "any",
        "all",
        "isinstance",
    }
)
SKIP_DECORATORS = frozenset({"abstractmethod", "overload", "property"})
COMPLEX_ARG_NODES = (
    ast.IfExp,
    ast.ListComp,
    ast.SetComp,
    ast.DictComp,
    ast.GeneratorExp,
    ast.Lambda,
    ast.BoolOp,
    ast.Compare,
    ast.BinOp,
    ast.NamedExpr,
)

PY_IMPORT_RE = re.compile(
    r"^[ \t]*(?:import[ \t]+([A-Za-z_][\w., \t]*)|from[ \t]+(\.+[A-Za-z_.\w]*|[A-Za-z_][\w.]*)[ \t]+import[ \t]+(\([^)]*\)|[^\n#]+))",
    re.MULTILINE,
)
JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]"""
    r"""|(?:require|import)\s*\(\s*['"]([^'"]+)['"]\s*\)"""
)
JS_REEXPORT_LINE = re.compile(
    r"""^(?:export\s+(?:\*|\{[^}]*\})\s+from\s+['"][^'"]+['"]|import\s+.*|export\s+\{[^}]*\})\s*;?$"""
)
JS_PASSTHROUGH_FN = re.compile(
    r"(?m)^(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)(?:\s*:\s*[^{]+)?\s*\{\s*return\s+(?:await\s+)?([A-Za-z_$][\w$.]*)\s*\(([^;{}]*)\)\s*;?\s*\}$"
)
JS_PASSTHROUGH_ARROW = re.compile(
    r"(?m)^(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)(?:\s*:\s*[^=]+)?=>\s*(?:await\s+)?([A-Za-z_$][\w$.]*)\s*\(([^;\n{}]*)\)\s*;?$"
)
DART_IMPORT_RE = re.compile(
    r"""^\s*(?:import|export|part)\s+['"]([^'"]+)['"]""", re.MULTILINE
)
RUST_MOD_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;", re.MULTILINE
)
RUST_USE_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+(crate|super)::([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)",
    re.MULTILINE,
)
SWIFT_PASSTHROUGH = re.compile(
    r"(?m)^[ \t]*(?:public\s+|internal\s+|private\s+|fileprivate\s+)?func\s+([A-Za-z_]\w*)\s*\([^)]*\)(?:\s*async)?(?:\s*throws)?(?:\s*->\s*[^{]+)?\s*\{\s*(?:return\s+)?(?:try\s+)?(?:await\s+)?([A-Za-z_][\w.]*)\s*\(([^;{}]*)\)\s*\}$"
)


@dataclass(frozen=True)
class ModuleInfo:
    path: str
    is_test: bool
    is_entry: bool
    is_barrel: bool
    code_lines: int
    reexport_only: bool
    has_import_graph: bool


@dataclass(frozen=True)
class PassThrough:
    path: str
    line: int
    name: str
    callee: str


AuditCounts = TypedDict(
    "AuditCounts",
    {
        "test_only_modules": int,
        "thin_wrapper_modules": int,
        "pass_through_functions": int,
    },
)
TestOnlyEntry = TypedDict(
    "TestOnlyEntry",
    {"path": str, "code_lines": int, "test_importers": list[str]},
)
ThinWrapperEntry = TypedDict(
    "ThinWrapperEntry",
    {
        "path": str,
        "code_lines": int,
        "reexport_only": bool,
        "importers": list[str],
    },
)
PassThroughEntry = TypedDict(
    "PassThroughEntry",
    {
        "path": str,
        "line": int,
        "name": str,
        "callee": str,
        "review_candidate": bool,
    },
)
AuditReport = TypedDict(
    "AuditReport",
    {
        "files_scanned": int,
        "limit": int,
        "counts": AuditCounts,
        "test_only_modules": list[TestOnlyEntry],
        "thin_wrapper_modules": list[ThinWrapperEntry],
        "pass_through_functions": list[PassThroughEntry],
    },
)


def _filter_repo_paths(raw: list[str], own: set[str]) -> list[str]:
    return [
        name
        for name in sorted(set(raw))
        if name not in own
        and not (SOURCE_FOLDERS & set(PurePosixPath(name).parts))
        and PurePosixPath(name).parts[0] not in SKIP_TOP_FOLDERS
    ]


def _git_ls_files(root: Path, *flags: str) -> list[str] | None:
    result = subprocess.run(
        [*GIT_LISTING, "ls-files", "-z", *flags],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return [
        name
        for name in result.stdout.split("\0")
        if name and (root / name).is_file() and not (root / name).is_symlink()
    ]


def _tracked_repo_files(root: Path) -> tuple[list[str], list[str] | None]:
    own = installed_files(root)
    all_raw = _git_ls_files(root, "--cached", "--others", "--exclude-standard")
    if all_raw is not None:
        cached_raw = _git_ls_files(root, "--cached") or []
        return _filter_repo_paths(all_raw, own), _filter_repo_paths(cached_raw, own)
    raw = [
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    ]
    return _filter_repo_paths(raw, own), None


def _source_files_from(root: Path, tracked: list[str], in_git: bool) -> list[str]:
    candidates = [
        name
        for name in tracked
        if PurePosixPath(name).suffix in SOURCE_SUFFIXES
        and not name.endswith((".d.ts", ".d.mts", ".d.cts"))
    ]
    if not candidates:
        return []
    generated = (
        generated_sources(root, candidates, temp_dir=safe_temp_base(root))
        if in_git
        else set()
    )
    return [name for name in candidates if name not in generated]


def _package_json_entry_modules(root: Path, package_jsons: list[str]) -> set[str]:
    entries: set[str] = set()
    for rel in package_jsons:
        path = root / rel
        try:
            pkg = json.loads(path.read_text(errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(pkg, dict):
            continue
        parent = PurePosixPath(rel).parent
        for key in ("main", "module", "bin"):
            val = pkg.get(key)
            values = (
                [val]
                if isinstance(val, str)
                else list(val.values())
                if isinstance(val, dict)
                else []
            )
            for item in values:
                if isinstance(item, str):
                    joined = (parent / item.lstrip("./")).as_posix().removeprefix("./")
                    entries.add(joined)
    return entries


def _code_line_count(text: str, suffix: str) -> int:
    comment = "#" if suffix == ".py" else "//"
    count = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(comment):
            continue
        count += 1
    return count


def _is_main_guard(stmt: ast.stmt) -> bool:
    if not isinstance(stmt, ast.If) or not isinstance(stmt.test, ast.Compare):
        return False
    left = stmt.test.left
    comparators = stmt.test.comparators
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and len(comparators) == 1
        and isinstance(comparators[0], ast.Constant)
        and comparators[0].value == "__main__"
    )


def _is_reexport_python(tree: ast.Module) -> bool:
    body = without_module_docstring(tree.body)
    if not body:
        return False
    has_import = False
    for stmt in body:
        if isinstance(stmt, ast.Import | ast.ImportFrom):
            has_import = True
            continue
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "__all__"
        ):
            continue
        return False
    return has_import


def _has_complex_arg(call: ast.Call) -> bool:
    for arg in [*call.args, *(kw.value for kw in call.keywords)]:
        for sub in ast.walk(arg):
            if isinstance(sub, COMPLEX_ARG_NODES):
                return True
    return False


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _python_passthroughs(
    rel: str, tree: ast.Module, entry_points: set[tuple[str, str]]
) -> list[PassThrough]:
    found: list[PassThrough] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if (
            (node.name.startswith("__") and node.name.endswith("__"))
            or (rel, node.name) in entry_points
            or (SKIP_DECORATORS & _decorator_names(node))
        ):
            continue
        body = without_module_docstring(node.body)
        if (
            len(body) != 1
            or not isinstance(body[0], ast.Return)
            or body[0].value is None
        ):
            continue
        expr = body[0].value
        call = expr.value if isinstance(expr, ast.Await) else expr
        if not isinstance(call, ast.Call):
            continue
        callee = dotted_name(call.func)
        if not callee or callee in TRIVIAL_BUILTINS or callee == node.name:
            continue
        if _has_complex_arg(call):
            continue
        found.append(PassThrough(rel, node.lineno, node.name, callee))
    return found


def _add_from_targets(
    rel: str,
    level: int,
    module: str | None,
    names: list[str],
    py_layout: PyLayout,
    targets: set[str],
) -> None:
    if level > 0:
        targets.update(resolve_python_relative(rel, level, module, py_layout))
        for name in names:
            sub = f"{module}.{name}" if module else name
            targets.update(resolve_python_relative(rel, level, sub, py_layout))
    elif module:
        _add_py_target(rel, module, py_layout, targets)
        for name in names:
            _add_py_target(rel, f"{module}.{name}", py_layout, targets)


def _python_imports(rel: str, tree: ast.Module, py_layout: PyLayout) -> set[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_py_target(rel, alias.name, py_layout, targets)
        elif isinstance(node, ast.ImportFrom):
            _add_from_targets(
                rel,
                node.level,
                node.module,
                [alias.name for alias in node.names],
                py_layout,
                targets,
            )
    targets.discard(rel)
    return targets


def _add_py_target(
    rel: str, module: str, py_layout: PyLayout, targets: set[str]
) -> None:
    if hits := resolve_py_targets(rel, module, py_layout):
        targets.update(hits)
        return
    head = module.rsplit(".", 1)[0]
    if head != module:
        targets.update(resolve_py_targets(rel, head, py_layout))


def _resolve_js_spec(rel: str, spec: str, all_files: set[str]) -> str | None:
    if spec.startswith((".", "/")):
        parent = PurePosixPath(rel).parent
        joined = PurePosixPath(os.path.normpath((parent / spec).as_posix())).as_posix()
    elif spec.startswith(("@/", "~/")):
        bare = spec[2:]
        for prefix in ("src/", ""):
            if hit := _match_js_candidate(f"{prefix}{bare}", all_files):
                return hit
        return None
    else:
        return None
    return _match_js_candidate(joined, all_files)


def _match_js_candidate(candidate: str, all_files: set[str]) -> str | None:
    if candidate in all_files:
        return candidate
    stem = candidate.removesuffix(".js").removesuffix(".jsx")
    for ext in JS_RESOLVE_EXTS:
        if (hit := stem + ext) in all_files:
            return hit
    return None


def _js_imports(rel: str, text: str, all_files: set[str]) -> set[str]:
    targets: set[str] = set()
    for match in JS_IMPORT_RE.finditer(text):
        spec = match[1] or match[2]
        if spec and (hit := _resolve_js_spec(rel, spec, all_files)):
            targets.add(hit)
    targets.discard(rel)
    return targets


def _is_reexport_js(text: str) -> bool:
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith(("//", "/*", "*"))
    ]
    return bool(lines) and all(JS_REEXPORT_LINE.match(line) for line in lines)


def _iter_matches_with_lines(
    text: str, pattern: re.Pattern[str]
) -> Iterator[tuple[re.Match[str], int]]:
    """Yield `(match, 1-based declaration line)` in O(N) time with a single monotonic cursor."""
    line, pos = 1, 0
    for match in pattern.finditer(text):
        raw = match.group(0)
        start = match.start() + len(raw) - len(raw.lstrip())
        line += text.count("\n", pos, start)
        pos = start
        yield match, line


def _js_passthroughs(rel: str, text: str) -> list[PassThrough]:
    found: list[PassThrough] = []
    for pattern in (JS_PASSTHROUGH_FN, JS_PASSTHROUGH_ARROW):
        for match, line in _iter_matches_with_lines(text, pattern):
            name, callee, args = match[1], match[2], match[3]
            if callee == name or any(op in args for op in ("?", "=>", "&&", "||")):
                continue
            found.append(PassThrough(rel, line, name, callee))
    return found


def _dart_imports(
    rel: str, text: str, all_files: set[str], dart_index: DartIndex
) -> set[str]:
    targets: set[str] = set()
    parent = PurePosixPath(rel).parent
    for match in DART_IMPORT_RE.finditer(text):
        spec = match[1]
        if spec.startswith("dart:"):
            continue
        if spec.startswith("package:"):
            pkg, _, rest = spec.removeprefix("package:").partition("/")
            prefix = _resolve_dart_package(rel, pkg, dart_index)
            candidate = f"{prefix}lib/{rest}" if prefix is not None and rest else ""
        else:
            candidate = PurePosixPath(
                os.path.normpath((parent / spec).as_posix())
            ).as_posix()
        if candidate in all_files:
            targets.add(candidate)
    targets.discard(rel)
    return targets


def _rust_imports(rel: str, text: str, all_files: set[str]) -> set[str]:
    targets: set[str] = set()
    parent = PurePosixPath(rel).parent
    for match in RUST_MOD_RE.finditer(text):
        mod = match[1]
        for candidate in (f"{parent}/{mod}.rs", f"{parent}/{mod}/mod.rs"):
            clean = candidate.removeprefix("./")
            if clean in all_files:
                targets.add(clean)
    for match in RUST_USE_RE.finditer(text):
        anchor, chain = match[1], match[2].split("::")
        base = PurePosixPath("src") if anchor == "crate" else parent.parent
        for size in range(len(chain), 0, -1):
            sub = "/".join(chain[:size])
            for candidate in (f"{base}/{sub}.rs", f"{base}/{sub}/mod.rs"):
                clean = candidate.removeprefix("./")
                if clean in all_files:
                    targets.add(clean)
                    break
    targets.discard(rel)
    return targets


def _swift_passthroughs(rel: str, text: str) -> list[PassThrough]:
    found: list[PassThrough] = []
    for match, line in _iter_matches_with_lines(text, SWIFT_PASSTHROUGH):
        name, callee = match[1], match[2]
        if callee != name:
            found.append(PassThrough(rel, line, name, callee))
    return found


def _is_entry_path(rel: str, manifest_entries: set[str], has_main: bool) -> bool:
    posix = PurePosixPath(rel)
    if has_main or posix.stem in ENTRY_STEMS or bool(ENTRY_FOLDERS & set(posix.parts)):
        return True
    if rel in manifest_entries:
        return True
    return posix.suffix == ".py" and any(
        name in manifest_entries for name in python_module_names(rel)
    )


def _scope_filter(root: Path, paths: list[str] | None) -> tuple[str, ...]:
    if not paths:
        return ()
    base = root.resolve()
    prefixes: list[str] = []
    for raw in paths:
        target = (base / raw).resolve()
        if not target.is_relative_to(base):
            continue
        rel = target.relative_to(base).as_posix()
        prefixes.append("" if rel == "." else rel)
    return tuple(prefixes)


def _in_scope(rel: str, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return True
    return any(
        prefix == "" or rel == prefix or rel.startswith(prefix.rstrip("/") + "/")
        for prefix in prefixes
    )


def _python_test_imports(rel: str, text: str, py_layout: PyLayout) -> set[str]:
    """Fast regex import extraction for test files (avoids full AST parse on large suites)."""
    targets: set[str] = set()
    for match in PY_IMPORT_RE.finditer(text):
        if direct := match[1]:
            for item in direct.split(","):
                if name := item.strip().split(" as ", 1)[0].strip():
                    _add_py_target(rel, name, py_layout, targets)
            continue
        raw_mod, raw_names = match[2] or "", match[3] or ""
        level = len(raw_mod) - len(raw_mod.lstrip("."))
        module = raw_mod.lstrip(".") or None
        names = [
            part.strip().split(" as ", 1)[0].strip()
            for part in raw_names.strip("() \t").replace("\n", ",").split(",")
            if part.strip()
        ]
        _add_from_targets(rel, level, module, names, py_layout, targets)
    targets.discard(rel)
    return targets


@dataclass(frozen=True)
class _RepoIndex:
    py_layout: PyLayout
    all_files: set[str]
    manifest_entries: set[str]
    entry_points: set[tuple[str, str]]
    dart_index: DartIndex


def _analyze_python_file(
    rel: str, text: str, is_test: bool, index: _RepoIndex
) -> tuple[bool, bool, set[str], list[PassThrough]]:
    if is_test:
        return False, False, _python_test_imports(rel, text, index.py_layout), []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return False, False, set(), []
    return (
        any(_is_main_guard(stmt) for stmt in tree.body),
        _is_reexport_python(tree),
        _python_imports(rel, tree, index.py_layout),
        _python_passthroughs(rel, tree, index.entry_points),
    )


def _analyze_file(
    root: Path, rel: str, index: _RepoIndex
) -> tuple[ModuleInfo, set[str], list[PassThrough]]:
    text = (root / rel).read_text(errors="replace")
    posix = PurePosixPath(rel)
    suffix = posix.suffix
    is_test = is_test_path(posix)
    code_lines = _code_line_count(text, suffix)
    has_main = False
    reexport_only = False
    imports: set[str] = set()
    passthroughs: list[PassThrough] = []
    has_graph = suffix != ".swift"
    if suffix == ".py":
        has_main, reexport_only, imports, passthroughs = _analyze_python_file(
            rel, text, is_test, index
        )
    elif suffix in JS_SUFFIXES:
        imports = _js_imports(rel, text, index.all_files)
        reexport_only = _is_reexport_js(text)
        if not is_test:
            passthroughs = _js_passthroughs(rel, text)
    elif suffix == ".dart":
        imports = _dart_imports(rel, text, index.all_files, index.dart_index)
    elif suffix == ".rs":
        imports = _rust_imports(rel, text, index.all_files)
    elif suffix == ".swift" and not is_test:
        passthroughs = _swift_passthroughs(rel, text)
    is_entry = _is_entry_path(rel, index.manifest_entries, has_main)
    if is_entry:
        passthroughs = []
    info = ModuleInfo(
        path=rel,
        is_test=is_test,
        is_entry=is_entry,
        is_barrel=posix.name in PACKAGE_BARRELS or posix.stem == "index",
        code_lines=code_lines,
        reexport_only=reexport_only,
        has_import_graph=has_graph,
    )
    return info, imports, passthroughs


def audit_repository(
    root: Path, paths: list[str] | None = None, limit: int = 25
) -> AuditReport:
    """Scan tracked source files in O(N) time and rank deletion/simplification candidates."""
    all_repo, cached_repo = _tracked_repo_files(root)
    in_git = cached_repo is not None
    files = _source_files_from(root, all_repo, in_git)
    non_hook = [name for name in all_repo if PurePosixPath(name).parts[0] != ".hooks"]
    py_layout = build_py_layout(root, files, repo_paths=non_hook)
    pyprojects = [n for n in non_hook if PurePosixPath(n).name == "pyproject.toml"]
    pkg_jsons = [n for n in non_hook if PurePosixPath(n).name == "package.json"]
    pubspec_pool = (
        [n for n in cached_repo if PurePosixPath(n).parts[0] != ".hooks"]
        if cached_repo is not None
        else non_hook
    )
    pubspecs = [n for n in pubspec_pool if PurePosixPath(n).name == "pubspec.yaml"]
    entry_points, entry_modules = declared_entry_points(
        root, py_layout, manifest_paths=pyprojects
    )
    manifest_entries = _package_json_entry_modules(root, pkg_jsons) | entry_modules
    repo_index = _RepoIndex(
        py_layout=py_layout,
        all_files=set(files),
        manifest_entries=manifest_entries,
        entry_points=entry_points,
        dart_index=_dart_packages(root, pubspecs),
    )
    prefixes = _scope_filter(root, paths)
    infos: dict[str, ModuleInfo] = {}
    prod_importers: dict[str, list[str]] = {}
    test_importers: dict[str, list[str]] = {}
    passthroughs: list[PassThrough] = []
    for rel in files:
        info, imports, found = _analyze_file(root, rel, repo_index)
        infos[rel] = info
        if _in_scope(rel, prefixes):
            passthroughs.extend(found)
        bucket = test_importers if info.is_test else prod_importers
        for target in imports:
            bucket.setdefault(target, []).append(rel)
    graph = _ImportGraph(infos, prod_importers, test_importers, prefixes)
    test_only = _rank_test_only(graph)
    thin = _rank_thin_wrappers(graph)
    passthroughs.sort(key=lambda item: (item.path, item.line, item.name))
    cap = limit if limit > 0 else len(files) + len(passthroughs)
    return {
        "files_scanned": sum(1 for rel in files if _in_scope(rel, prefixes)),
        "limit": limit,
        "counts": {
            "test_only_modules": len(test_only),
            "thin_wrapper_modules": len(thin),
            "pass_through_functions": len(passthroughs),
        },
        "test_only_modules": test_only[:cap],
        "thin_wrapper_modules": thin[:cap],
        "pass_through_functions": [
            {
                "path": item.path,
                "line": item.line,
                "name": item.name,
                "callee": item.callee,
                "review_candidate": True,
            }
            for item in passthroughs[:cap]
        ],
    }


@dataclass(frozen=True)
class _ImportGraph:
    infos: dict[str, ModuleInfo]
    prod_importers: dict[str, list[str]]
    test_importers: dict[str, list[str]]
    prefixes: tuple[str, ...]


def _is_auditable_module(rel: str, info: ModuleInfo, prefixes: tuple[str, ...]) -> bool:
    return (
        _in_scope(rel, prefixes)
        and not info.is_test
        and not info.is_entry
        and not info.is_barrel
        and info.has_import_graph
    )


def _rank_test_only(graph: _ImportGraph) -> list[TestOnlyEntry]:
    found: list[TestOnlyEntry] = [
        {"path": rel, "code_lines": info.code_lines, "test_importers": tests}
        for rel, info in graph.infos.items()
        if _is_auditable_module(rel, info, graph.prefixes)
        and (tests := sorted(graph.test_importers.get(rel, [])))
        and not graph.prod_importers.get(rel)
    ]
    found.sort(key=lambda x: (-len(x["test_importers"]), -x["code_lines"], x["path"]))
    return found


def _rank_thin_wrappers(graph: _ImportGraph) -> list[ThinWrapperEntry]:
    found: list[ThinWrapperEntry] = []
    for rel, info in graph.infos.items():
        if not _is_auditable_module(rel, info, graph.prefixes):
            continue
        importers = sorted(
            {*graph.prod_importers.get(rel, []), *graph.test_importers.get(rel, [])}
        )
        if (len(importers) == 1 and info.code_lines <= THIN_LINE_LIMIT) or (
            info.reexport_only and len(importers) <= 1
        ):
            found.append(
                {
                    "path": rel,
                    "code_lines": info.code_lines,
                    "reexport_only": info.reexport_only,
                    "importers": importers,
                }
            )
    found.sort(
        key=lambda x: (0 if x["reexport_only"] else 1, x["code_lines"], x["path"])
    )
    return found


def _format_report(report: AuditReport) -> str:
    counts = report["counts"]
    summary = (
        f"Bloat audit ({report['files_scanned']} files scanned: "
        f"{counts['test_only_modules']} test-only modules, "
        f"{counts['thin_wrapper_modules']} thin wrappers, "
        f"{counts['pass_through_functions']} pass-through review candidates)"
    )
    lines = [summary]
    if test_only := report["test_only_modules"]:
        lines.append(f"\nTest-only production modules ({counts['test_only_modules']}):")
        lines.extend(
            f"  {it['path']} ({it['code_lines']} lines, imported only by "
            f"{len(it['test_importers'])} test file(s): {', '.join(it['test_importers'][:3])})"
            for it in test_only
        )
    if thin := report["thin_wrapper_modules"]:
        lines.append(
            f"\nSingle-importer / thin wrapper modules ({counts['thin_wrapper_modules']}):"
        )
        lines.extend(
            f"  {it['path']} ({'re-export only' if it['reexport_only'] else str(it['code_lines']) + ' lines'}, "
            f"importers: {', '.join(it['importers']) or 'none'})"
            for it in thin
        )
    if passthroughs := report["pass_through_functions"]:
        lines.append(
            f"\nShallow pass-through functions — review candidates ({counts['pass_through_functions']}):"
        )
        lines.extend(
            f"  {it['path']}:{it['line']} {it['name']} -> {it['callee']}"
            for it in passthroughs
        )
    if not (test_only or thin or passthroughs):
        lines.append("No deletion or simplification candidates found.")
    return "\n".join(lines)


def bloat_audit_command(
    root: Path, paths: list[str] | None = None, limit: int = 25, as_json: bool = False
) -> int:
    """Run the read-only bloat audit and print text or JSON; always exits 0."""
    report = audit_repository(root, paths=paths, limit=limit)
    print(json.dumps(report, indent=2) if as_json else _format_report(report))
    return 0
