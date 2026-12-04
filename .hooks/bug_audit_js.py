"""JS/TS import scanning, package.json manifest loading, exports/imports resolution, and Bun inference."""

import json
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from source_scan import blank_spans, code_without_comments, scanned_spans

JS_IMPORT_STR_RE = re.compile(r"""(?:from\s+|import\s+)['"]([^.'" ][^'"]*)['"]""")
JS_REQUIRE_STR_RE = re.compile(
    r"""(?:(?<![.\w$])|(?<=\.\.\.))(?:module\s*\.\s*)?require\s*\(\s*['"]([^.'" ][^'"]*)['"]\s*\)"""
)
TS_TYPE_ONLY_STMT_RE = re.compile(
    r"^\s*(?:export\s+type\b|"
    r"""(?:export\s+)?import\s+type(?:\s*[*{]|\s+[\w$]+(?:\s+from\s*['"]|\s*=\s*require\s*\()))"""
)
TS_NAMED_ONLY_RE = re.compile(r"^\s*(?:import|export)\s*\{([^}]*)\}\s*from\b")
JS_IMPORT_BEFORE_STR_RE = re.compile(
    r"(?:(?<![.\w$])(?:from|import)|(?:(?<![.\w$])|(?<=\.\.\.))(?:module\s*\.\s*)?require\s*\()$"
)
JS_LINE_JOIN_PAIRS = (
    (re.compile(r"(?:(?<![.\w$])(?:from|import)|[(])\s*$"), re.compile(r"""^['"]""")),
    (
        re.compile(
            r"(?:^\s*|[=(,;:]\s*|\b(?:return|await|default)\s+|module\s*\.\s*)require\s*$"
        ),
        re.compile(r"^\("),
    ),
    (re.compile(r"(?<![=!<>])=\s*$"), re.compile(r"^(?:module\s*\.\s*)?require\b")),
)
JS_TAIL_BARE_KW_RE = re.compile(
    r"^\s*(?:(?:export\s+)?import(?:\s+type)?|export(?:\s+type)?|type|as)\s*$|(?:\*\s+as|[,*])\s*$"
)
JS_HEAD_CONT_RE = re.compile(
    r"""^(?:from(?:\s*$|\s*['"])|as(?:\s*$|\s+[\w$])|=(?![=>]))"""
)
JS_HEAD_STMT_RE = re.compile(
    r"^(?:const|let|var|function|class|return|if|for|while|switch|try|throw)\b"
)


def _is_ts_type_only_item(item: str) -> bool:
    parts = item.split()
    if not parts or parts[0] != "type":
        return False
    return (len(parts) == 2 and parts[1] != "as") or (
        len(parts) >= 4 and parts[2] == "as"
    )


def is_ts_type_only_import(line: str) -> bool:
    if TS_TYPE_ONLY_STMT_RE.match(line):
        return True
    if match := TS_NAMED_ONLY_RE.match(line):
        items = [part.strip() for part in match[1].split(",") if part.strip()]
        return bool(items) and all(_is_ts_type_only_item(item) for item in items)
    return False


def js_pkg_specifiers(line: str) -> list[tuple[str, str]]:
    out = [(m[1], "import") for m in JS_IMPORT_STR_RE.finditer(line)]
    out.extend((m[1], "require") for m in JS_REQUIRE_STR_RE.finditer(line))
    return out


def clean_js_for_imports(text: str, suffix: str) -> str:
    no_comments = code_without_comments(text, suffix)
    spans: list[tuple[int, int]] = []
    prev_end = 0
    for is_comment, start, close, _ in scanned_spans(no_comments, suffix):
        last_code = prev_end + len(no_comments[prev_end:start].rstrip())
        prev_end = close
        if (
            is_comment
            or no_comments[start : start + 1] in {"`", "}"}
            or not JS_IMPORT_BEFORE_STR_RE.search(
                no_comments, max(0, last_code - 32), last_code
            )
        ):
            spans.append((start, close))
    return blank_spans(no_comments, spans)


def js_tail_continues(tail: str, next_ne: str) -> bool:
    if any(t.search(tail) and h.match(next_ne) for t, h in JS_LINE_JOIN_PAIRS):
        return True
    return bool(
        JS_HEAD_CONT_RE.match(next_ne)
        or (JS_TAIL_BARE_KW_RE.search(tail) and not JS_HEAD_STMT_RE.match(next_ne))
    )


@dataclass
class JsPkgManifest:
    name: str | None = None
    exports: dict[str, object] = field(default_factory=dict)
    imports: dict[str, object] = field(default_factory=dict)


def test_uses_bun(
    test_path: str, js_specs: list[tuple[str, str]], bun_dirs: set[str]
) -> bool:
    specs = {spec.strip().lower() for spec, _ in js_specs}
    if specs & {"bun:test", "bun"}:
        return True
    if not bun_dirs:
        return False
    if "" in bun_dirs:
        return True
    return any(
        anc.as_posix().lower() in bun_dirs
        for anc in PurePosixPath(test_path).parents
        if anc != PurePosixPath(".")
    )


def pkg_json_dirs(root: Path, head_files: set[str]) -> dict[str, str]:
    out = {
        ("" if (par := PurePosixPath(f).parent.as_posix()) == "." else par.lower()): (
            "" if par == "." else par
        )
        for f in head_files
        if PurePosixPath(f).name == "package.json"
    }
    if (root / "package.json").is_file():
        out.setdefault("", "")
    return out


def nearest_pkg_dir(test_path: str, pkg_dirs: dict[str, str]) -> str | None:
    for anc in PurePosixPath(test_path).parents:
        key = "" if (pos := anc.as_posix()) == "." else pos.lower()
        if key in pkg_dirs:
            return pkg_dirs[key]
    return None


def _parse_exports_map(raw_exports: object) -> dict[str, object]:
    if isinstance(raw_exports, (str, list)):
        return {".": raw_exports}
    if not isinstance(raw_exports, dict) or not raw_exports:
        return {}
    if not any(isinstance(k, str) and k.startswith(".") for k in raw_exports):
        return {".": raw_exports}
    return {
        key.lower(): val
        for key, val in raw_exports.items()
        if isinstance(key, str) and (key == "." or key.startswith("./"))
    }


def load_pkg_manifest(root: Path, prod_pkg: str) -> JsPkgManifest:
    pkg_json = root / prod_pkg / "package.json"
    if not pkg_json.is_file() or pkg_json.is_symlink():
        return JsPkgManifest()
    try:
        data = json.loads(pkg_json.read_text(errors="replace"))
    except ValueError:
        return JsPkgManifest()
    if not isinstance(data, dict):
        return JsPkgManifest()
    raw_name = data.get("name")
    name = (
        raw_name.strip().lower()
        if isinstance(raw_name, str) and raw_name.strip()
        else None
    )
    raw_imports = data.get("imports")
    imports = (
        {
            k.lower(): v
            for k, v in raw_imports.items()
            if isinstance(k, str) and k.startswith("#")
        }
        if isinstance(raw_imports, dict)
        else {}
    )
    return JsPkgManifest(
        name=name, exports=_parse_exports_map(data.get("exports")), imports=imports
    )


def get_manifest(
    root: Path, pkg_dir: str, manifest_cache: dict[str, JsPkgManifest]
) -> JsPkgManifest:
    key = pkg_dir.lower()
    if key not in manifest_cache:
        manifest_cache[key] = load_pkg_manifest(root, pkg_dir)
    return manifest_cache[key]


def _resolve_local_leaf(raw: str, prod_pkg: str) -> str | None:
    rel = posixpath.normpath(raw)
    if rel == ".." or rel.startswith("../"):
        return None
    return f"{prod_pkg}/{rel}".lower() if prod_pkg else rel.lower()


def _resolve_export_leaf(
    value: str, prod_pkg: str, stem: str | None, allow_pkg: bool = False
) -> str | None:
    raw = value.replace("*", stem) if stem is not None else value
    if not raw or "*" in raw or raw.endswith(".d.ts"):
        return None
    if value.startswith("./"):
        return _resolve_local_leaf(raw, prod_pkg)
    return f"pkg:{raw}" if allow_pkg and not value.startswith((".", "/", "#")) else None


def _resolve_export_cond(
    value: object,
    cond: str,
    prod_pkg: str,
    uses_bun: bool,
    stem: str | None = None,
    allow_pkg: bool = False,
) -> str | None:
    if isinstance(value, str):
        return _resolve_export_leaf(value, prod_pkg, stem, allow_pkg)
    if isinstance(value, list):
        for sub in value:
            if found := _resolve_export_cond(
                sub, cond, prod_pkg, uses_bun, stem, allow_pkg
            ):
                return found
        return None
    if isinstance(value, dict):
        active = (
            {cond, "bun", "node-addons", "node", "default"}
            if uses_bun
            else {cond, "module-sync", "node-addons", "node", "default"}
        )
        for key, subval in value.items():
            if key in active and (
                found := _resolve_export_cond(
                    subval, cond, prod_pkg, uses_bun, stem, allow_pkg
                )
            ):
                return found
    return None


def _match_wildcard_key(pat: str, export_key: str) -> tuple[int, int, str] | None:
    if pat.count("*") != 1:
        return None
    pre, suf = pat.split("*", 1)
    if (
        len(export_key) < len(pre) + len(suf)
        or not export_key.startswith(pre)
        or not export_key.endswith(suf)
    ):
        return None
    end = len(export_key) - len(suf) if suf else len(export_key)
    return len(pre), len(suf), export_key[len(pre) : end]


def resolve_exports_entry(
    export_key: str,
    cond: str,
    prod_pkg: str,
    exports: dict[str, object],
    uses_bun: bool,
    allow_pkg: bool = False,
) -> tuple[bool, str | None]:
    if export_key in exports:
        return True, _resolve_export_cond(
            exports[export_key], cond, prod_pkg, uses_bun, allow_pkg=allow_pkg
        )
    best: tuple[int, int, str, object] | None = None
    for pat, val in exports.items():
        if matched := _match_wildcard_key(pat, export_key):
            rank = (matched[0], matched[1])
            if best is None or rank > (best[0], best[1]):
                best = (rank[0], rank[1], matched[2], val)
    if best is None:
        return False, None
    return True, _resolve_export_cond(
        best[3], cond, prod_pkg, uses_bun, best[2], allow_pkg=allow_pkg
    )


def split_js_spec(spec: str) -> tuple[str, str]:
    low = spec.strip().lower()
    parts = [p for p in low.split("/") if p]
    if low.startswith("@") and len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}", "/".join(parts[2:])
    return (parts[0], "/".join(parts[1:])) if parts else ("", "")


def is_manifest_local_spec(spec: str, manifest: JsPkgManifest) -> bool:
    if spec.startswith("#"):
        return bool(manifest.imports)
    return bool(
        manifest.name and manifest.exports and split_js_spec(spec)[0] == manifest.name
    )


def resolve_one_local_js_spec(
    spec: str, cond: str, pkg_dir: str, manifest: JsPkgManifest, uses_bun: bool
) -> str | None:
    if spec.startswith("#") and manifest.imports:
        _, resolved = resolve_exports_entry(
            spec.lower(), cond, pkg_dir, manifest.imports, uses_bun, allow_pkg=True
        )
        return resolved
    if manifest.name and manifest.exports:
        spec_pkg, raw_sub = split_js_spec(spec)
        if spec_pkg == manifest.name:
            _, resolved = resolve_exports_entry(
                f"./{raw_sub}" if raw_sub else ".",
                cond,
                pkg_dir,
                manifest.exports,
                uses_bun,
            )
            return resolved
    return None


BUN_IMPORT_EXTS = (
    ".tsx",
    ".jsx",
    ".mts",
    ".ts",
    ".mjs",
    ".js",
    ".cts",
    ".cjs",
    ".json",
)
BUN_REQUIRE_EXTS = (
    ".tsx",
    ".ts",
    ".jsx",
    ".cts",
    ".cjs",
    ".js",
    ".mjs",
    ".mts",
    ".json",
)
BUN_PKG_IMPORT_EXTS = (
    ".mjs",
    ".jsx",
    ".mts",
    ".js",
    ".cjs",
    ".tsx",
    ".ts",
    ".cts",
    ".json",
)
BUN_PKG_REQUIRE_EXTS = (
    ".jsx",
    ".cjs",
    ".js",
    ".mjs",
    ".mts",
    ".tsx",
    ".ts",
    ".cts",
    ".json",
)
NODE_CJS_EXTS = (".js", ".json")
TS_FALLBACK_EXTS = (".ts", ".tsx", ".mts", ".cts", ".jsx", ".mjs", ".cjs")
TS_EXT_REMAP: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx", ".ts"),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}


def index_workspace_pkgs(
    root: Path,
    pkg_dirs: dict[str, str],
    manifest_cache: dict[str, JsPkgManifest],
    monorepo_roots: frozenset[str],
) -> dict[str, list[tuple[str, JsPkgManifest]]]:
    by_name: dict[str, list[tuple[str, JsPkgManifest]]] = {}
    for low_dir, orig_dir in pkg_dirs.items():
        manifest = get_manifest(root, orig_dir, manifest_cache)
        if manifest.name is not None:
            by_name.setdefault(manifest.name, []).append((low_dir, manifest))
        elif low_dir and (
            manifest.exports
            or (
                len(parts := PurePosixPath(low_dir).parts) == 2
                and parts[0] in monorepo_roots
            )
        ):
            by_name.setdefault(PurePosixPath(low_dir).name.lower(), []).append(
                (low_dir, manifest)
            )
    return by_name


def _first_matching_ext(
    norm: str, head_files_low: set[str], exts: tuple[str, ...], dir_only: bool
) -> str | None:
    if not dir_only:
        for ext in exts:
            if (cand := f"{norm}{ext}") in head_files_low:
                return cand
    for ext in exts:
        if (cand := f"{norm}/index{ext}") in head_files_low:
            return cand
    return None


def resolve_extensionless_js(
    norm: str,
    head_files_low: set[str],
    uses_bun: bool = False,
    dir_only: bool = False,
    cond: str = "import",
    is_pkg: bool = False,
) -> str | None:
    if uses_bun:
        if is_pkg:
            exts = BUN_PKG_REQUIRE_EXTS if cond == "require" else BUN_PKG_IMPORT_EXTS
        else:
            exts = BUN_REQUIRE_EXTS if cond == "require" else BUN_IMPORT_EXTS
        return _first_matching_ext(norm, head_files_low, exts, dir_only)
    return _first_matching_ext(
        norm, head_files_low, NODE_CJS_EXTS, dir_only
    ) or _first_matching_ext(norm, head_files_low, TS_FALLBACK_EXTS, dir_only)


def remap_ts_js_ext(norm_low: str, head_files_low: set[str]) -> str | None:
    pure = PurePosixPath(norm_low)
    stem = pure.with_suffix("").as_posix()
    for ext in TS_EXT_REMAP.get(pure.suffix, ()):
        if (cand := f"{stem}{ext}") in head_files_low:
            return cand
    return None
