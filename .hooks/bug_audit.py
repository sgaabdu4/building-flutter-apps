"""Rank surviving bug-fix production files that lack property-based tests."""

import json
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from bug_audit_js import (
    JsPkgManifest,
    clean_js_for_imports,
    get_manifest,
    index_workspace_pkgs,
    is_manifest_local_spec,
    is_ts_type_only_import,
    js_pkg_specifiers,
    js_tail_continues,
    nearest_pkg_dir,
    pkg_json_dirs,
    remap_ts_js_ext,
    resolve_exports_entry,
    resolve_extensionless_js,
    resolve_one_local_js_spec,
    split_js_spec,
    test_uses_bun,
)
from gate_config import SOURCE_FILE
from plans import _is_test as is_test_path
from project_files import GIT_LISTING
from source_scan import (
    JAVASCRIPT,
    code_without_comments,
    without_literals,
)

BUG_COMMIT_RE = re.compile(
    r"\b(?:fix(?:e[ds]|ing)?|bug(?:fix)?|regress(?:ion|ed|es)?|revert(?:ed|s)?|hotfix)\b"
    r"|fixes\s*#",
    re.IGNORECASE,
)
UPDATE_COMMIT_RE = re.compile(
    r"\b(?:update\s+hard[\s-]eng|hard-eng/update)\b", re.IGNORECASE
)
PBT_PY_RE = re.compile(r"@(?:hypothesis\.)?given\b|\bRuleBasedStateMachine\b")
PBT_JS_RE = re.compile(
    r"\bfc\s*\.\s*(?:property|commands)\b|\b(?:test|it)(?:\.\w+)*\.prop\b"
)
PBT_RS_RE = re.compile(
    r"\bproptest!\s*[({[]|\bquickcheck\b|#\s*\[\s*(?:quickcheck|proptest)\b"
)
PBT_DART_RE = re.compile(r"\bGlados\d*\b|\bKiriCheck\b")
PBT_ANY_RE = re.compile(
    r"@given\b|\bRuleBasedStateMachine\b|\bfc\.property\b|\bfc\.commands\b"
    r"|\b(?:test|it)(?:\.\w+)*\.prop\b|\bproptest!\s*[({[]|\bquickcheck\b|\bGlados\d*\b"
)
HASH_COMMENT_RE = re.compile(r"(?m)#[^\n]*")
IMPORT_LINE_RE = re.compile(
    r"^\s*(?:import|from|export|(?:pub(?:\([^)]*\))?\s+)?use)\b|\brequire\s*\("
)
REL_IMPORT_RE = re.compile(
    r"""(?:from\s+|require\s*\(\s*|import\s+)['"](\.[^'"]*)['"]"""
)
PY_FROM_IMPORT_RE = re.compile(r"^\s*from\s+([A-Za-z_][\w.]*)\s+import\s+\(?([^)]+)\)?")
PY_MOD_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)")
RS_USE_STMT_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+)")
MONOREPO_ROOT_DIRS = frozenset(
    ("apps", "packages", "services", "libs", "crates", "modules", "workspaces")
    + ("plugins",)
)
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LOGIC_KEYWORD_RE = re.compile(
    r"(?:logic|pars|lex|token|valid|state|machine|math|calc|pric|bill|date|time|money|"
    r"currenc|serial|codec|encod|decod|format|canon|normaliz|domain|model|rule|guard|"
    r"check|invariant|policy|auth|perm|rbac|crypto|hash|diff|merge|graph|tree|sort|"
    r"search|query|filter|schedul|queue|sync|lock|eval|expr|ast|plan|score|rank|rate|"
    r"limit|quota|budget|tax|discount|ledger|balance|round|convert|transform|reconcil|"
    r"rls|ddl|sql|scan|audit)",
    re.IGNORECASE,
)

DOCS_CI_PREFIXES = (
    ".agents/",
    ".claude/",
    ".codex/",
    ".github/",
    ".gitlab/",
    "docs/",
    "features/",
)
DOCS_CI_NAMES = frozenset(
    ("README.md", "CHANGELOG.md", "PLAN.md", "DECISION.md", "PRODUCT.md", "DESIGN.md")
    + ("AGENTS.md", "AGENTS.override.md", "CLAUDE.md", ".gitlab-ci.yml")
)
DOCS_SUFFIXES = frozenset({".md", ".txt", ".rst", ".adoc"})
CODE_SUFFIXES = frozenset(
    (".py", ".pyi", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx")
    + (".rs", ".dart", ".swift", ".go", ".kt", ".java", ".rb", ".ex", ".exs", ".c")
    + (".cc", ".cpp", ".h", ".hpp", ".cs", ".sql", ".vue", ".svelte", ".astro")
    + (".css", ".scss", ".less", ".html", ".json", ".jsonc", ".toml", ".yaml")
    + (".yml", ".ini", ".cfg")
)
LOW_SUFFIXES = frozenset(
    (".css", ".scss", ".less", ".html", ".jsx", ".tsx", ".vue", ".svelte", ".astro")
    + (".json", ".jsonc", ".toml", ".yaml", ".yml", ".ini", ".cfg")
)
LOW_PATH_PARTS = frozenset(
    ("ui", "views", "view", "screens", "screen", "components", "component", "pages")
    + ("page", "styles", "style", "themes", "theme", "widgets", "widget", "layout")
    + ("layouts", "config", "configs", "settings", "migrations", "seeds", "assets")
)
LOW_STEM_SUFFIXES = (
    "_ui",
    "_view",
    "_screen",
    "_widget",
    "_style",
    "_styles",
    "_theme",
) + ("_config", "_settings")


@dataclass
class FileBugStats:
    bug_commits: int = 0
    commits_with_tests: int = 0
    commits_without_tests: int = 0
    latest_commit: str = ""
    latest_subject: str = ""
    co_tests: set[str] = field(default_factory=set)


def _is_docs_or_ci(path: str) -> bool:
    pure = PurePosixPath(path)
    return (
        path.startswith(DOCS_CI_PREFIXES)
        or pure.name in DOCS_CI_NAMES
        or pure.suffix.lower() in DOCS_SUFFIXES
    )


def _is_production_file(path: str, installed: bool) -> bool:
    if _is_docs_or_ci(path):
        return False
    if installed and path.startswith(".hooks/"):
        return False
    pure = PurePosixPath(path)
    if is_test_path(pure):
        return False
    return pure.suffix.lower() in CODE_SUFFIXES or pure.name.startswith(".env")


def _priority_and_score(path: str, subject: str) -> tuple[str, int]:
    pure = PurePosixPath(path)
    suffix = pure.suffix.lower()
    stem_lower = pure.stem.lower()
    parts_lower = {part.lower() for part in pure.parts[:-1]}
    if (
        suffix in LOW_SUFFIXES
        or pure.name.startswith(".env")
        or bool(parts_lower & LOW_PATH_PARTS)
        or stem_lower.endswith(LOW_STEM_SUFFIXES)
        or stem_lower in LOW_PATH_PARTS
    ):
        return "LOW", 0
    score = (
        1 if LOGIC_KEYWORD_RE.search(path) or LOGIC_KEYWORD_RE.search(subject) else 0
    )
    return "HIGH", score


def _head_files(root: Path) -> set[str]:
    listed = subprocess.check_output(
        [*GIT_LISTING, "ls-files", "-z"],
        cwd=root,
        text=True,
        errors="replace",
    )
    return {name for name in listed.split("\0") if name}


def _git_bug_commits(
    root: Path, since: str | None, limit: int
) -> list[tuple[str, str, list[str]]]:
    cmd = [
        "git",
        "-c",
        "core.quotepath=off",
        "log",
        "--no-merges",
        "--format=%x1e%H%x1f%s",
        "--name-only",
    ]
    if since:
        if since.startswith("-"):
            raise ValueError(f"Invalid --since ref: {since}")
        cmd.append(f"{since}..HEAD")
    raw = subprocess.check_output(cmd, cwd=root, text=True, errors="replace")
    selected: list[tuple[str, str, list[str]]] = []
    for chunk in raw.split("\x1e"):
        if not chunk.strip():
            continue
        lines = chunk.splitlines()
        header = lines[0]
        if "\x1f" not in header:
            continue
        sha, subject = header.split("\x1f", 1)
        if not BUG_COMMIT_RE.search(subject) or UPDATE_COMMIT_RE.search(subject):
            continue
        files = [line.strip() for line in lines[1:] if line.strip()]
        if not files or all(_is_docs_or_ci(name) for name in files):
            continue
        selected.append((sha, subject, files))
        if len(selected) >= limit:
            break
    return selected


GENERIC_STEMS = frozenset({"index", "__init__", "mod", "main", "lib", "app", "init"})
IMPORT_STOPWORDS = frozenset(
    ("import", "from", "export", "require", "use", "pub", "crate", "super", "self")
    + ("package", "dart", "src", "lib", "app", "tests", "test", "const", "let", "var")
    + ("default", "type", "types", "hypothesis", "strategies", "given", "settings")
    + ("fast", "check", "proptest", "quickcheck", "glados", "pytest", "vitest", "jest")
)
TEST_STEM_SUFFIXES = (
    ".test",
    ".spec",
    "_test",
    "_spec",
    ".prop",
    ".props",
    ".pbt",
    ".properties",
) + ("_prop", "_props", "_pbt", "_properties")


def _normalized_test_stem(path: str) -> str:
    stem = PurePosixPath(path).stem.lower()
    for suffix in TEST_STEM_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem.removesuffix(suffix)
    if stem.startswith("test_"):
        stem = stem.removeprefix("test_")
    return stem


def _has_pbt_construct(name: str, text: str) -> bool:
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in {".py", ".pyi"}:
        if "given" not in text and "RuleBasedStateMachine" not in text:
            return False
        code = HASH_COMMENT_RE.sub("", without_literals(name, text))
        return PBT_PY_RE.search(code) is not None
    if suffix in JAVASCRIPT:
        if "fc." not in text and ".prop" not in text:
            return False
        code = without_literals(name, code_without_comments(text, suffix))
        return PBT_JS_RE.search(code) is not None
    if suffix == ".rs":
        if "proptest" not in text and "quickcheck" not in text:
            return False
        code = without_literals(name, code_without_comments(text, ".rs"))
        return PBT_RS_RE.search(code) is not None
    if suffix == ".dart":
        if "Glados" not in text and "KiriCheck" not in text:
            return False
        code = without_literals(name, code_without_comments(text, ".dart"))
        return PBT_DART_RE.search(code) is not None
    return PBT_ANY_RE.search(text) is not None


@dataclass
class PbtTestMeta:
    stem: str
    lang: str
    pkg_root: str | None
    imported_words: set[str]
    pkg_mod_paths: list[tuple[str, ...]]
    js_pkg_imports: list[tuple[str, str]]
    raw_rel_specs: list[tuple[str, str]] = field(default_factory=list)
    resolved_rel_paths: set[str] = field(default_factory=set)
    resolved_exact_paths: set[str] = field(default_factory=set)
    resolved_js_mods: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)
    uses_bun: bool = False


def _lang_family(path: str) -> str:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in JAVASCRIPT:
        return "js"
    if suffix in {".py", ".pyi"}:
        return "py"
    return suffix


def _package_root(path: str) -> str | None:
    parts = PurePosixPath(path).parts
    if len(parts) >= 3 and parts[0].lower() in MONOREPO_ROOT_DIRS:
        return f"{parts[0]}/{parts[1]}".lower()
    return None


def _resolve_rel_import(
    test_path: str,
    spec: str,
    cond: str,
    head_files_low: set[str],
    uses_bun: bool,
    is_js: bool,
) -> tuple[bool, str] | None:
    dir_only = spec.endswith("/")
    parent = PurePosixPath(test_path).parent.as_posix()
    joined = spec if parent in {"", "."} else f"{parent}/{spec}"
    norm = posixpath.normpath(joined)
    if norm.startswith(".."):
        return None
    norm_low = norm.lower()
    pure = PurePosixPath(norm_low)
    if not dir_only and pure.suffix in CODE_SUFFIXES:
        if norm_low in head_files_low:
            return True, norm_low
        if is_js and (mapped := remap_ts_js_ext(norm_low, head_files_low)):
            return True, mapped
        return False, pure.with_suffix("").as_posix()
    if is_js and (
        hit := resolve_extensionless_js(
            norm_low, head_files_low, uses_bun, dir_only, cond
        )
    ):
        return True, hit
    return False, f"{norm_low}/index" if dir_only else norm_low


def _split_top_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth, start = 0, 0
    for idx, ch in enumerate(text):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append(text[start:idx])
            start = idx + 1
    parts.append(text[start:])
    return parts


def _expand_rs_use_tree(base: tuple[str, ...], expr: str) -> list[tuple[str, ...]]:
    text = expr.strip()
    if not text:
        return []
    if "{" not in text:
        words = [s.lower() for s in IDENT_RE.findall(text.split(" as ", 1)[0])]
        if not words:
            return []
        return [base] if words == ["self"] and base else [(*base, *words)]
    open_idx, close_idx = text.find("{"), text.rfind("}")
    if close_idx <= open_idx:
        return []
    prefix = (*base, *(s.lower() for s in IDENT_RE.findall(text[:open_idx])))
    out: list[tuple[str, ...]] = []
    for item in _split_top_commas(text[open_idx + 1 : close_idx]):
        out.extend(_expand_rs_use_tree(prefix, item))
    return out


def _py_rust_module_segments(line: str) -> list[tuple[str, ...]]:
    if match := PY_FROM_IMPORT_RE.match(line):
        base = tuple(s.lower() for s in IDENT_RE.findall(match[1]))
        out = [base] if base else []
        for item in match[2].split(","):
            if words := IDENT_RE.findall(item.split(" as ", 1)[0]):
                out.append((*base, words[0].lower()))
        return out
    if match := RS_USE_STMT_RE.match(line):
        return _expand_rs_use_tree((), match[1])
    if match := PY_MOD_IMPORT_RE.match(line):
        segs = tuple(s.lower() for s in IDENT_RE.findall(match[1]))
        return [segs] if segs else []
    return []


def _clean_imports_text(name: str, text: str) -> tuple[str, bool]:
    suffix = PurePosixPath(name).suffix.lower()
    if suffix in {".py", ".pyi"}:
        return HASH_COMMENT_RE.sub("", text), False
    if suffix in JAVASCRIPT:
        return clean_js_for_imports(text, suffix), True
    if suffix == ".rs":
        return code_without_comments(text, suffix), False
    return text, False


def _next_non_empty_lines(lines: list[str]) -> list[str]:
    nxt = [""] * len(lines)
    seen = ""
    for i in range(len(lines) - 1, -1, -1):
        nxt[i] = seen
        if stripped := lines[i].strip():
            seen = stripped
    return nxt


def _line_continues(last_ne: str, next_ne: str, is_js: bool) -> bool:
    if last_ne.endswith("\\"):
        return True
    if not is_js or not next_ne:
        return False
    tail = last_ne.rsplit(";", 1)[-1]
    if not tail.strip() or '"' in tail or "'" in tail:
        return False
    return js_tail_continues(tail, next_ne)


def _import_statements(name: str, text: str) -> list[str]:
    cleaned, is_js = _clean_imports_text(name, text)
    lines = cleaned.splitlines()
    next_ne = _next_non_empty_lines(lines) if is_js else []
    stmts: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        idx += 1
        if not IMPORT_LINE_RE.search(line):
            continue
        buf = [line.rstrip("\\")]
        depth = line.count("(") - line.count(")") + line.count("{") - line.count("}")
        last_ne = line.rstrip()
        while (
            (
                depth > 0
                or _line_continues(last_ne, next_ne[idx - 1] if is_js else "", is_js)
            )
            and idx < len(lines)
            and len(buf) < 50
        ):
            nxt = lines[idx]
            idx += 1
            buf.append(nxt.rstrip("\\"))
            depth += nxt.count("(") - nxt.count(")") + nxt.count("{") - nxt.count("}")
            if stripped := nxt.rstrip():
                last_ne = stripped
        stmts.append(" ".join(buf))
    return stmts


def _iter_import_units(name: str, text: str, lang: str) -> list[str]:
    stmts = _import_statements(name, text)
    if lang != "js":
        return stmts
    return [
        part
        for raw in stmts
        for chunk in raw.split(";")
        if (part := chunk.strip()) and not is_ts_type_only_import(part)
    ]


def _add_import_words(line: str, imported_words: set[str]) -> None:
    imported_words.update(
        word.lower()
        for word in IDENT_RE.findall(line)
        if len(word) >= 3 and word.lower() not in IMPORT_STOPWORDS
    )


def _parse_pbt_test_meta(name: str, text: str, manifest: JsPkgManifest) -> PbtTestMeta:
    lang = _lang_family(name)
    imported_words: set[str] = set()
    pkg_mod_paths: list[tuple[str, ...]] = []
    js_pkg_imports: list[tuple[str, str]] = []
    raw_rel_specs: list[tuple[str, str]] = []
    for line in _iter_import_units(name, text, lang):
        has_rel = False
        for rel_match in REL_IMPORT_RE.finditer(line):
            has_rel = True
            cond = (
                "require" if rel_match[0].lstrip().startswith("require") else "import"
            )
            raw_rel_specs.append((rel_match[1], cond))
        if lang == "js":
            specs = js_pkg_specifiers(line)
            js_pkg_imports.extend(specs)
            for spec, _ in specs:
                if not is_manifest_local_spec(spec, manifest) and not spec.startswith(
                    ("node:", "bun:")
                ):
                    _add_import_words(spec, imported_words)
            continue
        _add_import_words(line, imported_words)
        if not has_rel:
            pkg_mod_paths.extend(_py_rust_module_segments(line))
    return PbtTestMeta(
        stem=_normalized_test_stem(name),
        lang=lang,
        pkg_root=_package_root(name),
        imported_words=imported_words,
        pkg_mod_paths=pkg_mod_paths,
        js_pkg_imports=js_pkg_imports,
        raw_rel_specs=raw_rel_specs,
    )


def _record_resolved_path(resolved: str, meta: PbtTestMeta) -> None:
    if PurePosixPath(resolved).suffix in CODE_SUFFIXES:
        meta.resolved_exact_paths.add(resolved)
    else:
        meta.resolved_rel_paths.add(resolved.removesuffix("/index"))


def _resolve_unexported_workspace_subpath(
    raw_sub: str,
    cond: str,
    target_pkg: str,
    dir_only: bool,
    meta: PbtTestMeta,
    head_files_low: set[str],
) -> None:
    rel = posixpath.normpath(raw_sub)
    if rel == ".." or rel.startswith("../"):
        return
    norm = f"{target_pkg}/{rel}".lower() if target_pkg else rel.lower()
    if not dir_only and PurePosixPath(norm).suffix in CODE_SUFFIXES:
        meta.resolved_exact_paths.add(norm)
        return
    if hit := resolve_extensionless_js(
        norm, head_files_low, meta.uses_bun, dir_only, cond, is_pkg=True
    ):
        meta.resolved_exact_paths.add(hit)
        return
    if not dir_only:
        sub_parts = _strip_src_prefix(
            tuple(p for p in rel.removesuffix("/index").split("/") if p), "js"
        )
        meta.resolved_js_mods.add((target_pkg, sub_parts))


def _resolve_exports_into(
    raw_sub: str,
    cond: str,
    target_pkg: str,
    exports: dict[str, object],
    meta: PbtTestMeta,
) -> None:
    matched, resolved = resolve_exports_entry(
        f"./{raw_sub}" if raw_sub else ".", cond, target_pkg, exports, meta.uses_bun
    )
    if matched and resolved:
        _record_resolved_path(resolved, meta)


def _expand_hash_js_specs(
    meta: PbtTestMeta, pkg_dir: str | None, manifest: JsPkgManifest
) -> list[tuple[str, str]]:
    pkg_specs: list[tuple[str, str]] = []
    for spec, cond in meta.js_pkg_imports:
        if not spec.startswith("#"):
            pkg_specs.append((spec, cond))
            continue
        if pkg_dir is None:
            continue
        resolved = resolve_one_local_js_spec(
            spec, cond, pkg_dir, manifest, meta.uses_bun
        )
        if not resolved:
            continue
        if resolved.startswith("pkg:"):
            pkg_specs.append((resolved.removeprefix("pkg:"), cond))
        else:
            _record_resolved_path(resolved, meta)
    return pkg_specs


def _resolve_workspace_js_specs(
    meta: PbtTestMeta,
    pkg_dir: str | None,
    manifest: JsPkgManifest,
    pkgs_by_name: dict[str, list[tuple[str, JsPkgManifest]]],
    head_files_low: set[str],
) -> None:
    self_low = pkg_dir.lower() if pkg_dir is not None else None
    for spec, cond in _expand_hash_js_specs(meta, pkg_dir, manifest):
        dir_only = spec.rstrip().endswith("/")
        spec_pkg, raw_sub = split_js_spec(spec)
        if self_low is not None and manifest.name == spec_pkg and manifest.exports:
            _resolve_exports_into(raw_sub, cond, self_low, manifest.exports, meta)
            continue
        for target_pkg, target_manifest in pkgs_by_name.get(spec_pkg, ()):
            if target_manifest.exports:
                _resolve_exports_into(
                    raw_sub, cond, target_pkg, target_manifest.exports, meta
                )
            elif raw_sub and target_pkg != self_low:
                _resolve_unexported_workspace_subpath(
                    raw_sub, cond, target_pkg, dir_only, meta, head_files_low
                )


@dataclass
class _ScanContext:
    root: Path
    bun_dirs: set[str]
    pkg_dirs: dict[str, str]
    pkgs_by_name: dict[str, list[tuple[str, JsPkgManifest]]]
    manifest_cache: dict[str, JsPkgManifest]
    head_files_low: set[str]


def _build_pbt_test_meta(name: str, text: str, ctx: _ScanContext) -> PbtTestMeta:
    is_js = _lang_family(name) == "js"
    pkg_dir = nearest_pkg_dir(name, ctx.pkg_dirs) if is_js else None
    manifest = (
        get_manifest(ctx.root, pkg_dir, ctx.manifest_cache)
        if pkg_dir is not None
        else JsPkgManifest()
    )
    meta = _parse_pbt_test_meta(name, text, manifest)
    if pkg_dir:
        meta.pkg_root = pkg_dir.lower()
    meta.uses_bun = test_uses_bun(name, meta.js_pkg_imports, ctx.bun_dirs)
    for rel_spec, cond in meta.raw_rel_specs:
        if res := _resolve_rel_import(
            name, rel_spec, cond, ctx.head_files_low, meta.uses_bun, is_js
        ):
            (meta.resolved_exact_paths if res[0] else meta.resolved_rel_paths).add(
                res[1]
            )
    if is_js and meta.js_pkg_imports:
        _resolve_workspace_js_specs(
            meta, pkg_dir, manifest, ctx.pkgs_by_name, ctx.head_files_low
        )
    return meta


def _scan_pbt_tests(head_files: set[str], ctx: _ScanContext) -> dict[str, PbtTestMeta]:
    pbt_links: dict[str, PbtTestMeta] = {}
    for name in sorted(head_files):
        pure = PurePosixPath(name)
        if (
            not is_test_path(pure)
            or pure.suffix.lower() not in CODE_SUFFIXES
            or name.startswith(DOCS_CI_PREFIXES)
        ):
            continue
        path = ctx.root / name
        if not path.is_file() or path.is_symlink():
            continue
        text = path.read_text(errors="replace")
        if _has_pbt_construct(name, text):
            pbt_links[name] = _build_pbt_test_meta(name, text, ctx)
    return pbt_links


def _target_keys(path: str) -> tuple[str, set[str], set[str]]:
    pure = PurePosixPath(path)
    stem = pure.stem.lower()
    no_ext = pure.with_suffix("").as_posix().lower()
    if stem in GENERIC_STEMS and len(pure.parts) >= 2:
        parent = pure.parts[-2].lower()
        target_paths = {no_ext, pure.parent.as_posix().lower()}
        return parent, ({parent} if len(parent) >= 3 else set()), target_paths
    return stem, ({stem} if len(stem) >= 3 else set()), {no_ext}


def _strip_src_prefix(parts: tuple[str, ...], lang: str = "") -> tuple[str, ...]:
    roots = {"src"} if lang in {"py", "js"} else {"src", "lib"}
    return parts[1:] if len(parts) >= 2 and parts[0] in roots else parts


def _target_module_parts(
    path: str, prod_pkg: str, lang: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    pkg_segs = tuple(
        s.lower() for s in IDENT_RE.findall(PurePosixPath(prod_pkg).name.lower())
    )
    pkg_depth = len(PurePosixPath(prod_pkg).parts)
    rel = [p.lower() for p in PurePosixPath(path).parts[pkg_depth:]]
    if not rel:
        return pkg_segs, ()
    rel[-1] = PurePosixPath(rel[-1]).stem
    if rel[-1] in GENERIC_STEMS and len(rel) >= 2:
        rel.pop()
    mod = _strip_src_prefix(tuple(rel), lang)
    if pkg_segs and len(mod) > len(pkg_segs) and mod[: len(pkg_segs)] == pkg_segs:
        mod = mod[len(pkg_segs) :]
    return pkg_segs, mod


@dataclass
class PbtIndex:
    by_exact: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    by_rel: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    by_js_mod: dict[tuple[str, tuple[str, ...]], set[str]] = field(default_factory=dict)
    by_pkg_stem: dict[tuple[str, str | None, str], set[str]] = field(
        default_factory=dict
    )
    by_pkg_word: dict[tuple[str, str | None, str], set[str]] = field(
        default_factory=dict
    )
    by_other_lang: dict[str, set[str]] = field(default_factory=dict)


def _build_pbt_index(pbt_links: dict[str, PbtTestMeta]) -> PbtIndex:
    index = PbtIndex()
    for name, meta in pbt_links.items():
        for path in meta.resolved_exact_paths:
            index.by_exact.setdefault((meta.lang, path), set()).add(name)
        for rel in meta.resolved_rel_paths:
            index.by_rel.setdefault((meta.lang, rel), set()).add(name)
        for mod in meta.resolved_js_mods:
            index.by_js_mod.setdefault(mod, set()).add(name)
        index.by_pkg_stem.setdefault((meta.lang, meta.pkg_root, meta.stem), set()).add(
            name
        )
        for word in meta.imported_words:
            index.by_pkg_word.setdefault((meta.lang, meta.pkg_root, word), set()).add(
                name
            )
        if meta.lang != "js" and meta.pkg_mod_paths:
            index.by_other_lang.setdefault(meta.lang, set()).add(name)
    return index


def _py_rs_module_matches(
    segs: tuple[str, ...],
    pkg_segs: tuple[str, ...],
    mod_parts: tuple[str, ...],
    lang: str,
) -> bool:
    plen = len(pkg_segs)
    if not (plen and mod_parts):
        return False
    for idx in range(len(segs) - plen + 1):
        if segs[idx : idx + plen] != pkg_segs:
            continue
        tail = _strip_src_prefix(segs[idx + plen :], lang)
        if tail == mod_parts or tail[:-1] == mod_parts:
            return True
    return False


def _linked_tests_for_file(
    path: str,
    prod_lang: str,
    prod_pkg: str | None,
    pbt_links: dict[str, PbtTestMeta],
    pbt_index: PbtIndex,
) -> set[str]:
    exact_stem, import_keys, target_paths = _target_keys(path)
    linked: set[str] = set()
    linked.update(pbt_index.by_exact.get((prod_lang, path.lower()), ()))
    for rel in target_paths:
        linked.update(pbt_index.by_rel.get((prod_lang, rel), ()))
    linked.update(pbt_index.by_pkg_stem.get((prod_lang, prod_pkg, exact_stem), ()))
    for key in import_keys:
        linked.update(pbt_index.by_pkg_word.get((prod_lang, prod_pkg, key), ()))
    if prod_pkg is None:
        return linked
    pkg_segs, mod_parts = _target_module_parts(path, prod_pkg, prod_lang)
    if prod_lang == "js":
        linked.update(pbt_index.by_js_mod.get((prod_pkg, mod_parts), ()))
        return linked
    for name in pbt_index.by_other_lang.get(prod_lang, ()):
        meta = pbt_links[name]
        if meta.pkg_root != prod_pkg and any(
            _py_rs_module_matches(segs, pkg_segs, mod_parts, prod_lang)
            for segs in meta.pkg_mod_paths
        ):
            linked.add(name)
    return linked


def _file_pbt_coverage(
    root: Path,
    path: str,
    stats: FileBugStats,
    pbt_links: dict[str, PbtTestMeta],
    pbt_index: PbtIndex,
    pkg_dirs: dict[str, str],
) -> tuple[bool, list[str]]:
    prod_lang = _lang_family(path)
    pkg_dir = nearest_pkg_dir(path, pkg_dirs) if prod_lang == "js" else None
    prod_pkg = (pkg_dir.lower() if pkg_dir else None) or _package_root(path)
    linked = _linked_tests_for_file(path, prod_lang, prod_pkg, pbt_links, pbt_index)
    has_pbt = bool(linked)
    if not has_pbt and path.endswith(".rs"):
        disk = root / path
        if disk.is_file() and not disk.is_symlink():
            has_pbt = _has_pbt_construct(path, disk.read_text(errors="replace"))
    cochanged_hints = sorted(
        name for name in (stats.co_tests & pbt_links.keys()) if name not in linked
    )
    return has_pbt, cochanged_hints


def audit_bugs(
    root: Path, since: str | None = None, limit: int = 50
) -> dict[str, object]:
    """Audit recent bug-fix commits and rank surviving production files lacking property tests."""
    if limit < 1:
        raise ValueError("--limit must be at least 1")
    head_files = _head_files(root)
    installed = (root / SOURCE_FILE).is_file() or not (root / "setup.py").is_file()
    commits = _git_bug_commits(root, since, limit)
    by_file: dict[str, FileBugStats] = {}
    for sha, subject, files in commits:
        commit_tests = {f for f in files if is_test_path(PurePosixPath(f))}
        has_test = bool(commit_tests)
        for name in files:
            if name not in head_files or not _is_production_file(name, installed):
                continue
            stats = by_file.setdefault(name, FileBugStats())
            stats.bug_commits += 1
            stats.commits_with_tests += int(has_test)
            stats.commits_without_tests += int(not has_test)
            if not stats.latest_commit:
                stats.latest_commit = sha[:12]
                stats.latest_subject = subject
            stats.co_tests.update(commit_tests)
    bun_dirs = {
        "" if (par := PurePosixPath(f).parent.as_posix()) == "." else par.lower()
        for f in head_files
        if PurePosixPath(f).name in {"bun.lock", "bun.lockb"}
    }
    if (root / "bun.lock").is_file() or (root / "bun.lockb").is_file():
        bun_dirs.add("")
    head_files_low = {f.lower() for f in head_files}
    pkg_dirs = pkg_json_dirs(root, head_files)
    manifest_cache: dict[str, JsPkgManifest] = {}
    pkgs_by_name = index_workspace_pkgs(
        root, pkg_dirs, manifest_cache, MONOREPO_ROOT_DIRS
    )
    scan_ctx = _ScanContext(
        root=root,
        bun_dirs=bun_dirs,
        pkg_dirs=pkg_dirs,
        pkgs_by_name=pkgs_by_name,
        manifest_cache=manifest_cache,
        head_files_low=head_files_low,
    )
    pbt_links = _scan_pbt_tests(head_files, scan_ctx)
    pbt_index = _build_pbt_index(pbt_links)
    rows: list[tuple[tuple[object, ...], dict[str, object]]] = []
    for path, stats in by_file.items():
        priority, logic_score = _priority_and_score(path, stats.latest_subject)
        has_pbt, cochanged_hints = _file_pbt_coverage(
            root, path, stats, pbt_links, pbt_index, pkg_dirs
        )
        row: dict[str, object] = {
            "path": path,
            "priority": priority,
            "bug_commits": stats.bug_commits,
            "commits_with_tests": stats.commits_with_tests,
            "commits_without_tests": stats.commits_without_tests,
            "has_pbt": has_pbt,
            "cochanged_pbt_hints": cochanged_hints,
            "latest_commit": stats.latest_commit,
            "latest_subject": stats.latest_subject,
        }
        sort_key = (
            has_pbt,
            priority != "HIGH",
            -logic_score,
            -stats.bug_commits,
            -stats.commits_without_tests,
            path,
        )
        rows.append((sort_key, row))
    rows.sort(key=lambda item: item[0])
    candidates = [row for _, row in rows]
    summary = {
        "high_without_pbt": sum(
            1 for r in candidates if r["priority"] == "HIGH" and not r["has_pbt"]
        ),
        "low_without_pbt": sum(
            1 for r in candidates if r["priority"] == "LOW" and not r["has_pbt"]
        ),
        "covered_with_pbt": sum(1 for r in candidates if r["has_pbt"]),
    }
    return {
        "commits_scanned": len(commits),
        "summary": summary,
        "candidates": candidates,
    }


def format_report(report: dict[str, object]) -> str:
    summary = report["summary"]
    candidates = report["candidates"]
    assert isinstance(summary, dict) and isinstance(candidates, list)
    lines = [
        (
            f"bug-audit: scanned {report['commits_scanned']} bug-fix commits; "
            f"{summary['high_without_pbt']} HIGH without PBT, "
            f"{summary['low_without_pbt']} LOW without PBT, "
            f"{summary['covered_with_pbt']} covered with PBT"
        )
    ]
    for item in candidates:
        assert isinstance(item, dict)
        pbt_tag = "pbt=yes" if item["has_pbt"] else "pbt=no"
        hints = item.get("cochanged_pbt_hints")
        hint_suffix = (
            f" [co-changed PBT hint: {', '.join(hints)}]"
            if isinstance(hints, list) and hints
            else ""
        )
        lines.append(
            f"  [{item['priority']}] {pbt_tag} fixes={item['bug_commits']} "
            f"tested={item['commits_with_tests']}/{item['bug_commits']} "
            f"{item['path']} ({item['latest_commit']}: {item['latest_subject']}){hint_suffix}"
        )
    return "\n".join(lines)


def bug_audit_command(root: Path, since: str | None, limit: int, as_json: bool) -> int:
    report = audit_bugs(root, since=since, limit=limit)
    print(json.dumps(report, indent=2) if as_json else format_report(report))
    return 0
