"""Deterministic property-test anti-weakening and formal-prover gate checks."""

import io
import json
import os
import posixpath
import re
import subprocess
import tokenize
import tomllib
from bisect import bisect_left
from collections import Counter
from pathlib import Path, PurePosixPath

from command_words import assigns_variables
from generated_marks import GENERATED_KEYS, generated_sources, hidden_by_exact_marks
from project_files import GIT_LISTING
from source_scan import (
    JAVASCRIPT,
    NOT_LINE_BREAK,
    blank_spans,
    code_without_comments,
    newline_offsets,
    without_literals,
)

UNOWNED = (".hooks/", ".agents/", ".claude/")

PBT_FAST_WORDS = (
    ("max_examples", "stateful_step_count", "phases", "suppress_health_check")
    + ("HealthCheck", "HYPOTHESIS_MAX_EXAMPLES", "crosshair", "max_iterations")
    + ("per_condition_timeout", "per_path_timeout", "per-condition-timeout")
    + ("per-path-timeout", "max-iterations", "fast-check", "fc.assert")
    + ("fc.configureGlobal", "fc.commands", "numRuns", "endOnFailure")
    + ("interruptAfterTimeLimit", "skipAllAfterTimeLimit", "maxCommands")
    + ("ProptestConfig", "proptest", "test_runner", "with_cases", "QuickCheck")
    + ("max_shrink_iters", "max_shrink_time", "PROPTEST_CASES", "kani")
    + ("no-unwinding-assertions", "no-assertion-reach-checks", "ExploreConfig")
    + ("no-overflow-checks", "no-memory-safety-checks", "maxExamples")
    + ("maxShrinks", "KiriCheck", "kiri_check", "Glados", "max-samples", "max-steps")
)

HASH_COMMENT_LINE = re.compile(r"(?m)^[ \t]*#[^\n]*")

PY_SETTINGS_CALL = re.compile(r"\bsettings(?:\s*\.\s*register_profile)?\s*\(")
PY_MAX_EXAMPLES = re.compile(r"\bmax_examples\s*=\s*0*[0-4](?![\d.])")
PY_STATEFUL_STEPS = re.compile(r"\bstateful_step_count\s*=\s*0*[01](?![\d.])")
PY_PHASES_ARG = re.compile(r"\bphases\s*=\s*")
PY_PHASE_GENERATE = re.compile(r"\bPhase\s*\.\s*generate\b")
PY_PHASE_SHRINK = re.compile(r"\bPhase\s*\.\s*shrink\b")
PY_PHASE_EXCLUDE = re.compile(
    r"(?:!=|\bnot\s+in\b|-)\s*\{?\s*Phase\s*\.\s*(?:generate|shrink)\b"
)
PY_EMPTY_PHASES = re.compile(r"^(?:\(\s*\)|\[\s*\]|\{\s*\}|(?:frozen)?set\s*\(\s*\))$")
PY_SUPPRESS_ALL_HC = re.compile(
    r"\bsuppress_health_check\s*=\s*(?:"
    r"(?:list|tuple|set|frozenset)\s*\(\s*HealthCheck\s*\)"
    r"|HealthCheck\s*\.\s*all\s*\(\s*\)"
    r"|[\[\(\{]\s*\*\s*HealthCheck\s*,?\s*[\]\)\}])"
)
PY_CROSSHAIR_OFF = re.compile(r"#\s*crosshair\s*:\s*off\b", re.IGNORECASE)

JS_FC_NS_IMPORT = re.compile(
    r"""\bimport\s+(?:\*\s+as\s+)?([A-Za-z_$]\w*)\s+from\s+['"]@?fast-check(?:/[^'"]*)?['"]"""
)
JS_FC_NAMED_IMPORT = re.compile(
    r"""\bimport(?:\s+([A-Za-z_$]\w*)\s*,)?\s*\{([^}]+)\}\s+from\s+['"]@?fast-check(?:/[^'"]*)?['"]"""
)
JS_FC_REQ_IMPORT = re.compile(
    r"""\b(?:const|let|var)\s+(?:\{([^}]+)\}|([A-Za-z_$]\w*))\s*=\s*require\s*\(\s*['"]@?fast-check(?:/[^'"]*)?['"]\s*\)"""
)
JS_MEMBER_CALL = re.compile(
    r"\b([A-Za-z_$]\w*)\s*\.\s*(assert|configureGlobal|commands)\s*\("
)
JS_PROP_CALL = re.compile(r"\b(?:test|it)(?:\.\w+)*\.prop\s*\(")
JS_BARE_CALL = re.compile(r"(?<![.\w$])([A-Za-z_$]\w*)\s*\(")
JS_FC_DIRECT_NAMES = frozenset({"assert", "configureGlobal", "commands"})
WALK_SKIP_DIRS = frozenset(
    (".git", "node_modules", ".hooks", ".agents", ".claude", ".venv", "venv")
    + ("dist", "build", "coverage", "__pycache__")
)
JS_FC_WEAK = re.compile(
    r"\bnumRuns\s*:\s*0*[0-4](?![\d.])"
    r"|\bendOnFailure\s*:\s*true\b"
    r"|\binterruptAfterTimeLimit\s*:\s*0+(?![\d.])"
    r"|\bskipAllAfterTimeLimit\s*:\s*0+(?![\d.])"
    r"|\bmaxCommands\s*:\s*0*[01](?![\d.])"
)
JS_REF_EXPR = re.compile(
    r"^\s*([A-Za-z_$]\w*)(?:\s*\.\s*([A-Za-z_$]\w*))?(?:\s+(?:as|satisfies)\b.*)?\s*$",
    re.DOTALL,
)
JS_SPREAD_REF = re.compile(r"\.\.\.\s*([A-Za-z_$]\w*)(?:\s*\.\s*([A-Za-z_$]\w*))?")
JS_BINDING_OBJ = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$]\w*)(?:\s*:[^=]+?)?\s*=\s*\{"
)
JS_PROP_OBJ = re.compile(r"\b([A-Za-z_$]\w*)\s*:\s*\{")
JS_DEFAULT_OBJ = re.compile(r"(?:\bexport\s+default|\bmodule\s*\.\s*exports\s*=)\s*\{")
JS_DEFAULT_REF = re.compile(
    r"(?:\bexport\s+default|\bmodule\s*\.\s*exports\s*=)\s*([A-Za-z_$]\w*)\b"
)
JS_EXPORTS_PROP = re.compile(r"\bexports\s*\.\s*([A-Za-z_$]\w*)\s*=\s*\{")
JS_NAMED_IMPORT = re.compile(
    r"""\bimport(?:\s+([A-Za-z_$]\w*)\s*,)?\s*\{([^}]+)\}\s*from\s*['"](\.[^'"]*)['"]"""
)
JS_DEF_NS_IMPORT = re.compile(
    r"""\bimport\s+(?:(\*\s+as\s+)?([A-Za-z_$]\w*))\s+from\s*['"](\.[^'"]*)['"]"""
)
JS_REQ_IMPORT = re.compile(
    r"""\b(?:const|let|var)\s+(?:\{([^}]+)\}|([A-Za-z_$]\w*))\s*=\s*require\s*\(\s*['"](\.[^'"]*)['"]\s*\)"""
)
JS_IMPORT_ALIAS = re.compile(r"([A-Za-z_$]\w*)(?:\s*(?:as|:)\s*([A-Za-z_$]\w*))?")
JS_RESOLVE_EXTS = ("", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs") + (
    "/index.ts",
    "/index.tsx",
    "/index.js",
    "/index.jsx",
    "/index.mjs",
    "/index.cjs",
)
INDEX_IMPORT_TOKENS = ('"./"', "'./'", '"."', "'.'", '".."') + (
    "'..'",
    '../"',
    "../'",
    '/.."',
    "/..'",
)

RS_WITH_CASES = re.compile(
    r"\b(?:ProptestConfig|(?:proptest\s*::\s*)?test_runner\s*::\s*Config)\s*::\s*with_cases\s*\(\s*0*[0-4](?:_?u(?:32|size))?\s*\)"
)
RS_BARE_WITH_CASES = re.compile(
    r"\bConfig\s*::\s*with_cases\s*\(\s*0*[0-4](?:_?u(?:32|size))?\s*\)"
)
RS_PROPTEST_STRUCT = re.compile(
    r"\b(?:ProptestConfig|(?:proptest\s*::\s*)?test_runner\s*::\s*Config)\s*\{"
)
RS_BARE_CONFIG_STRUCT = re.compile(r"\bConfig\s*\{")
RS_STRUCT_WEAK = re.compile(
    r"\bcases\s*:\s*0*[0-4](?:_?u(?:32|size))?(?![\d.])"
    r"|\bmax_shrink_iters\s*:\s*0+(?:_?u(?:32|size))?(?![\d.])"
    r"|\bmax_shrink_time\s*:\s*0+(?:_?u(?:32|size))?(?![\d.])"
)
RS_CASES_ASSIGN = re.compile(r"\.\s*cases\s*=\s*0*[0-4](?:_?u(?:32|size))?(?![\d.])")
RS_SHRINK_ASSIGN = re.compile(
    r"\.\s*max_shrink_(?:iters|time)\s*=\s*0+(?:_?u(?:32|size))?(?![\d.])"
)
RS_QUICKCHECK_CHAIN = re.compile(
    r"\bQuickCheck\s*::\s*new\s*\(\s*\)[^;{}]*?\.\s*tests\s*\(\s*0*[0-4](?:_?u(?:64|size))?\s*\)"
)
RS_QC_TESTS = re.compile(r"\.\s*tests\s*\(\s*0*[0-4](?:_?u(?:64|size))?\s*\)")
RS_KANI_UNWIND = re.compile(r"#\s*\[\s*kani\s*::\s*unwind\s*\(\s*0*[01]\s*\)\s*\]")
RS_KANI_ASSUME_FALSE = re.compile(r"\bkani\s*::\s*assume\s*\(\s*false\s*\)")
RS_CFG_NOT_KANI = re.compile(r"#\s*\[\s*cfg\s*\(\s*not\s*\(\s*kani\s*\)\s*\)\s*\]")
RS_TEST_ATTR = re.compile(
    r"#\s*\[\s*(?:[\w:]+\s*::\s*)?(?:test|rstest|test_case|test_matrix|wasm_bindgen_test|quickcheck|proptest|gtest)\b"
    r"|#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]"
)
RS_MOD_START = re.compile(r"(?:pub(?:\([^)]*\))?\s+)?mod\b")
RS_CTRL_START = re.compile(r"(?:if|else|while|for|loop|match|unsafe)\b")
RS_ASSERT_START = re.compile(r"(?:debug_)?assert(?:_eq|_ne)?\s*!")
RS_ASSERT_ANY = re.compile(r"\b(?:debug_)?assert(?:_eq|_ne)?\s*!")
RS_KANI_PROOF = re.compile(r"#\s*\[\s*kani\s*::\s*proof\s*\]")

DART_EXPLORE_CALL = re.compile(r"\bExploreConfig\s*\(")
DART_KIRI_CALL = re.compile(r"\b(?:forAll|property)\s*\(")
DART_WEAK = re.compile(
    r"\bnumRuns\s*:\s*0*[0-4](?![\d.])"
    r"|\bmaxExamples\s*:\s*0*[0-4](?![\d.])"
    r"|\bshrink\s*:\s*false\b"
    r"|\bmaxShrinks\s*:\s*0+(?![\d.])"
)
DART_KIRI_SETTER = re.compile(
    r"\bKiriCheck\s*\.\s*(?:maxExamples\s*=\s*0*[0-4]|maxShrinks\s*=\s*0+)(?![\d.])"
)

CONFIG_WEAK = re.compile(
    r"\bHYPOTHESIS_MAX_EXAMPLES\s*(?:=|:)\s*[\"']?0*[0-4][\"']?(?![\d.])"
    r"|\bPROPTEST_CASES\s*(?:=|:)\s*[\"']?0*[0-4][\"']?(?![\d.])"
    r"|--no-(?:unwinding-assertions|assertion-reach-checks|overflow-checks|memory-safety-checks)\b"
    r"|--per[_-](?:condition|path)[_-]timeout(?:\s*=\s*|\s+|[\"']\s*,\s*[\"'])0+(?:\.0+)?(?![\d.])"
    r"|--max[_-]iterations(?:\s*=\s*|\s+|[\"']\s*,\s*[\"'])0*[01](?![\d.])"
)
SHELL_SEG_SPLIT = re.compile(r"(?:&&|\|\||(?<![<>])&(?![>&])|[;|\n])")
QUINT_CLI_OFF = re.compile(
    r"--max-(?:samples|steps)(?:\s*=\s*|\s+|[\"']\s*,\s*[\"'])0*[01](?![\d.])"
)
QUINT_CMD_WORD = re.compile(
    r"(?:^|[\s\"'(=])(?:\S*/)?quint(?=\s+(?:run|verify|typecheck|test|compile)\b|\s+-)",
    re.IGNORECASE,
)
CROSSHAIR_KEY_LINE = re.compile(
    r"(?m)^\s*(per_condition_timeout|per_path_timeout|max_iterations)\s*="
)
CONFIG_EXTRA_SUFFIXES = (".zsh", ".jsonc", ".cfg", ".ini")
WHITESPACE_RUN = re.compile(r"\s+")


def _compact(text: str) -> str:
    return WHITESPACE_RUN.sub(" ", text.strip())


def _line_for(offsets: list[int], index: int) -> int:
    return bisect_left(offsets, index) + 1


def _record(
    found: dict[tuple[int, str], None],
    pattern: re.Pattern[str],
    code: str,
    offsets: list[int],
    start: int = 0,
    end: int | None = None,
) -> None:
    limit = len(code) if end is None else end
    for hit in pattern.finditer(code, start, limit):
        found[(_line_for(offsets, hit.start()), _compact(hit[0]))] = None


def _balanced_end(text: str, open_idx: int, opener: str, closer: str) -> int:
    depth = 0
    for pos in range(open_idx, len(text)):
        char = text[pos]
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return pos
    return len(text)


def _arg_value_end(text: str, start: int, limit: int) -> int:
    depth = 0
    for pos in range(start, limit):
        char = text[pos]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return pos
            depth -= 1
        elif char == "," and depth == 0:
            return pos
    return limit


def _python_code_and_comments(text: str) -> tuple[str, list[tuple[int, str]]]:
    starts = [0]
    for line in text.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    template = getattr(tokenize, "TSTRING_MIDDLE", tokenize.STRING)
    string_kinds = {tokenize.STRING, tokenize.FSTRING_MIDDLE, template}
    spans: list[tuple[int, int]] = []
    comments: list[tuple[int, str]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            start = starts[tok.start[0] - 1] + tok.start[1]
            close = starts[tok.end[0] - 1] + tok.end[1]
            if tok.type == tokenize.COMMENT:
                comments.append((tok.start[0], tok.string))
                spans.append((start, close))
            elif tok.type in string_kinds and close - start > 2:
                spans.append((start + 1, close - 1))
    except (tokenize.TokenError, SyntaxError, IndexError):
        return text, []
    return blank_spans(text, spans, NOT_LINE_BREAK), comments


def _is_config_or_workflow(name: str) -> bool:
    base = PurePosixPath(name).name
    return (
        assigns_variables(name)
        or name.endswith(CONFIG_EXTRA_SUFFIXES)
        or name in {".cargo/config"}
        or name.endswith("/.cargo/config")
        or base.startswith(".env")
        or base == "Procfile"
    )


def _has_fast_keyword(text: str) -> bool:
    return any(word in text for word in PBT_FAST_WORDS)


def _py_phases_hits(
    code: str, start: int, end: int, offsets: list[int]
) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for match in PY_PHASES_ARG.finditer(code, start, end):
        val_end = _arg_value_end(code, match.end(), end)
        expr = code[match.end() : val_end].strip()
        bad = PY_EMPTY_PHASES.match(expr) or (
            "Phase." in expr
            and (
                not PY_PHASE_GENERATE.search(expr)
                or not PY_PHASE_SHRINK.search(expr)
                or PY_PHASE_EXCLUDE.search(expr)
            )
        )
        if bad:
            snip = _compact(code[match.start() : val_end])
            hits.append((_line_for(offsets, match.start()), snip))
    return hits


def _python_pbt_hits(text: str, offsets: list[int]) -> list[tuple[int, str]]:
    code, comments = _python_code_and_comments(text)
    found: dict[tuple[int, str], None] = {}
    for line, comment in comments:
        if hit := PY_CROSSHAIR_OFF.search(comment):
            found[(line, _compact(hit[0]))] = None
    for pattern in (PY_STATEFUL_STEPS, PY_SUPPRESS_ALL_HC):
        _record(found, pattern, code, offsets)
    for call in PY_SETTINGS_CALL.finditer(code):
        close = _balanced_end(code, call.end() - 1, "(", ")")
        _record(found, PY_MAX_EXAMPLES, code, offsets, call.end(), close)
        found.update(dict.fromkeys(_py_phases_hits(code, call.end(), close, offsets)))
    if "hypothesis" in text:
        _record(found, PY_MAX_EXAMPLES, code, offsets)
    return list(found)


def _js_top_arg_spans(code: str, start: int, end: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    cur, depth = start, 0
    for idx in range(start, end):
        ch = code[idx]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            spans.append((cur, idx))
            cur = idx + 1
    if code[cur:end].strip():
        spans.append((cur, end))
    return spans


def _js_options_span(kind: str, args: list[tuple[int, int]]) -> tuple[int, int] | None:
    if kind == "configureGlobal":
        return args[0] if args else None
    if kind in {"assert", "commands"} or len(args) == 2:
        return args[1] if len(args) >= 2 else None
    return args[3] if len(args) >= 4 else None


def _js_opt_refs(arg: str) -> list[tuple[str, str | None]]:
    if ref := JS_REF_EXPR.match(arg):
        return [(ref[1], ref[2])]
    if arg.lstrip().startswith("{"):
        return [(m[1], m[2]) for m in JS_SPREAD_REF.finditer(arg)]
    return []


def _add_fc_direct(direct: dict[str, str], body: str) -> None:
    for item in body.split(","):
        if (alias := JS_IMPORT_ALIAS.search(item)) and alias[1] in JS_FC_DIRECT_NAMES:
            direct[alias[2] or alias[1]] = alias[1]


def _js_fc_bindings(uncommented: str) -> tuple[set[str], dict[str, str]]:
    namespaces = {"fc", *(m[1] for m in JS_FC_NS_IMPORT.finditer(uncommented))}
    direct: dict[str, str] = {}
    for match in JS_FC_NAMED_IMPORT.finditer(uncommented):
        if match[1]:
            namespaces.add(match[1])
        _add_fc_direct(direct, match[2])
    for match in JS_FC_REQ_IMPORT.finditer(uncommented):
        if match[1]:
            _add_fc_direct(direct, match[1])
        elif match[2]:
            namespaces.add(match[2])
    return namespaces, direct


def _js_fc_calls(
    code: str, namespaces: set[str], direct: dict[str, str]
) -> list[tuple[int, int, str]]:
    calls = [
        (m.start(), m.end(), m[2])
        for m in JS_MEMBER_CALL.finditer(code)
        if m[1] in namespaces
    ]
    calls.extend((m.start(), m.end(), "prop") for m in JS_PROP_CALL.finditer(code))
    if direct:
        calls.extend(
            (m.start(), m.end(), direct[m[1]])
            for m in JS_BARE_CALL.finditer(code)
            if m[1] in direct
        )
    return calls


def _js_object_bindings(code: str) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for pat in (JS_BINDING_OBJ, JS_EXPORTS_PROP):
        for match in pat.finditer(code):
            brace = match.end() - 1
            out[match[1]] = (brace, _balanced_end(code, brace, "{", "}"))
    if match := JS_DEFAULT_OBJ.search(code):
        brace = match.end() - 1
        out["default"] = (brace, _balanced_end(code, brace, "{", "}"))
    elif (match := JS_DEFAULT_REF.search(code)) and match[1] in out:
        out["default"] = out[match[1]]
    return out


def _js_prop_span(
    code: str, span: tuple[int, int] | None, prop: str | None
) -> tuple[int, int] | None:
    if span is None or prop is None:
        return span
    for match in JS_PROP_OBJ.finditer(code, span[0] + 1, span[1]):
        if match[1] == prop:
            brace = match.end() - 1
            return brace, _balanced_end(code, brace, "{", "}")
    return None


def _add_js_aliases(imports: dict[str, tuple[str, str]], body: str, spec: str) -> None:
    for item in body.split(","):
        if alias := JS_IMPORT_ALIAS.search(item):
            imports[alias[2] or alias[1]] = (spec, alias[1])


def _js_relative_imports(uncommented: str) -> dict[str, tuple[str, str]]:
    imports: dict[str, tuple[str, str]] = {}
    for match in JS_NAMED_IMPORT.finditer(uncommented):
        if match[1]:
            imports[match[1]] = (match[3], "default")
        _add_js_aliases(imports, match[2], match[3])
    for match in JS_DEF_NS_IMPORT.finditer(uncommented):
        imports[match[2]] = (match[3], "*" if match[1] else "default")
    for match in JS_REQ_IMPORT.finditer(uncommented):
        if match[1]:
            _add_js_aliases(imports, match[1], match[3])
        elif match[2]:
            imports[match[2]] = (match[3], "*")
    return imports


def _load_js_candidate(
    cand: str, root: Path | None, texts: dict[str, str] | None, base: str | None
) -> str | None:
    if texts is not None and cand in texts:
        return texts[cand]
    if root is None:
        return None
    if base is not None:
        return _git_base_text(root, base, cand)
    disk = root / cand
    return _read_norm(disk) if disk.is_file() and not disk.is_symlink() else None


def _resolve_js_helper(
    name: str,
    spec: str,
    root: Path | None,
    texts: dict[str, str] | None,
    base: str | None = None,
) -> tuple[str, str] | None:
    parent = PurePosixPath(name).parent.as_posix()
    base_rel = posixpath.normpath(spec if parent in {"", "."} else f"{parent}/{spec}")
    if base_rel.startswith(".."):
        return None
    stems = [base_rel] + [
        base_rel[: -len(ext)]
        for ext in (".js", ".mjs", ".cjs")
        if base_rel.endswith(ext)
    ]
    for stem in stems:
        for ext in JS_RESOLVE_EXTS:
            cand = posixpath.normpath(stem + ext)
            if (loaded := _load_js_candidate(cand, root, texts, base)) is not None:
                return cand, loaded
    return None


def _js_imported_hits(
    name: str,
    ident: str,
    prop: str | None,
    imports: dict[str, tuple[str, str]],
    root: Path | None,
    texts: dict[str, str] | None,
    base: str | None = None,
) -> list[str]:
    entry = imports.get(ident)
    resolved = _resolve_js_helper(name, entry[0], root, texts, base) if entry else None
    if entry is None or resolved is None:
        return []
    hname, htext = resolved
    hcode = without_literals(hname, code_without_comments(htext, Path(hname).suffix))
    bindings = _js_object_bindings(hcode)
    exported = entry[1]
    if exported == "*":
        span = (
            bindings.get(prop) or _js_prop_span(hcode, bindings.get("default"), prop)
            if prop
            else bindings.get("default")
        )
    else:
        raw = bindings.get(exported) or _js_prop_span(
            hcode, bindings.get("default"), exported
        )
        span = _js_prop_span(hcode, raw, prop)
    if span is None:
        return []
    return [_compact(hit[0]) for hit in JS_FC_WEAK.finditer(hcode, span[0], span[1])]


def _js_pbt_hits(
    name: str,
    text: str,
    offsets: list[int],
    root: Path | None = None,
    texts: dict[str, str] | None = None,
    base: str | None = None,
) -> list[tuple[int, str]]:
    uncommented = code_without_comments(text, Path(name).suffix)
    code = without_literals(name, uncommented)
    namespaces, direct = _js_fc_bindings(uncommented)
    found: dict[tuple[int, str], None] = {}
    bindings: dict[str, tuple[int, int]] | None = None
    imports: dict[str, tuple[str, str]] | None = None
    for call_start, open_end, kind in _js_fc_calls(code, namespaces, direct):
        close = _balanced_end(code, open_end - 1, "(", ")")
        opt_span = _js_options_span(kind, _js_top_arg_spans(code, open_end, close))
        if opt_span is None:
            continue
        _record(found, JS_FC_WEAK, code, offsets, opt_span[0], opt_span[1])
        refs = _js_opt_refs(code[opt_span[0] : opt_span[1]])
        if not refs:
            continue
        if bindings is None:
            bindings, imports = (
                _js_object_bindings(code),
                _js_relative_imports(uncommented),
            )
        call_line = _line_for(offsets, call_start)
        for ident, prop in refs:
            if span := _js_prop_span(code, bindings.get(ident), prop):
                _record(found, JS_FC_WEAK, code, offsets, span[0], span[1])
            elif imports:
                for snippet in _js_imported_hits(
                    name, ident, prop, imports, root, texts, base
                ):
                    found[(call_line, snippet)] = None
    return list(found)


def _kani_proof_spans(code: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for proof in RS_KANI_PROOF.finditer(code):
        brace = code.find("{", proof.end())
        if brace != -1:
            spans.append((brace, _balanced_end(code, brace, "{", "}")))
    return spans


def _cfg_not_kani_guards_assert(code: str, pos: int, in_proof: bool) -> bool:
    if RS_ASSERT_START.match(code, pos):
        return True
    if RS_MOD_START.match(code, pos):
        return False
    if code[pos : pos + 1] == "{":
        close = _balanced_end(code, pos, "{", "}")
        return RS_ASSERT_ANY.search(code, pos, close + 1) is not None
    if not (in_proof or RS_CTRL_START.match(code, pos)):
        return False
    scan = pos
    while scan < len(code) and code[scan] not in "{;":
        scan += 1
    if scan < len(code) and code[scan] == "{":
        close = _balanced_end(code, scan, "{", "}")
        return RS_ASSERT_ANY.search(code, scan, close + 1) is not None
    return False


def _rust_cfg_not_kani_hits(code: str, offsets: list[int]) -> list[tuple[int, str]]:
    proof_spans = _kani_proof_spans(code)
    hits: list[tuple[int, str]] = []
    for match in RS_CFG_NOT_KANI.finditer(code):
        pos = match.end()
        is_test_attr = False
        while pos < len(code):
            while pos < len(code) and code[pos].isspace():
                pos += 1
            if code.startswith("#[", pos):
                attr_end = _balanced_end(code, pos + 1, "[", "]") + 1
                is_test_attr = is_test_attr or bool(
                    RS_TEST_ATTR.match(code, pos, attr_end)
                )
                pos = attr_end
                continue
            break
        if is_test_attr:
            continue
        in_proof = any(start < match.start() < end for start, end in proof_spans)
        if _cfg_not_kani_guards_assert(code, pos, in_proof):
            hits.append((_line_for(offsets, match.start()), _compact(match[0])))
    return hits


def _rust_qc_hits(
    code: str, offsets: list[int], found: dict[tuple[int, str], None]
) -> None:
    if "QuickCheck" not in code:
        return
    for hit in RS_QC_TESTS.finditer(code):
        line = _line_for(offsets, hit.start())
        if not any(ln == line and "tests(" in txt for ln, txt in found):
            found[(line, _compact(hit[0]))] = None


def _rust_proptest_and_qc_hits(
    code: str, offsets: list[int], found: dict[tuple[int, str], None]
) -> None:
    has_proptest = (
        "proptest" in code or "ProptestConfig" in code or "test_runner" in code
    )
    struct_patterns = (
        (RS_PROPTEST_STRUCT, RS_BARE_CONFIG_STRUCT)
        if "proptest" in code
        else (RS_PROPTEST_STRUCT,)
    )
    for struct_pattern in struct_patterns:
        for struct_hit in struct_pattern.finditer(code):
            close = _balanced_end(code, struct_hit.end() - 1, "{", "}")
            _record(found, RS_STRUCT_WEAK, code, offsets, struct_hit.end(), close)
    if "proptest" in code:
        _record(found, RS_BARE_WITH_CASES, code, offsets)
    if has_proptest:
        _record(found, RS_CASES_ASSIGN, code, offsets)
    _rust_qc_hits(code, offsets, found)


def _rust_pbt_hits(name: str, text: str, offsets: list[int]) -> list[tuple[int, str]]:
    code = without_literals(name, code_without_comments(text, ".rs"))
    found: dict[tuple[int, str], None] = {}
    for pattern in (
        RS_WITH_CASES,
        RS_SHRINK_ASSIGN,
        RS_QUICKCHECK_CHAIN,
        RS_KANI_UNWIND,
        RS_KANI_ASSUME_FALSE,
    ):
        _record(found, pattern, code, offsets)
    _rust_proptest_and_qc_hits(code, offsets, found)
    found.update(dict.fromkeys(_rust_cfg_not_kani_hits(code, offsets)))
    return list(found)


def _dart_pbt_hits(name: str, text: str, offsets: list[int]) -> list[tuple[int, str]]:
    code = without_literals(name, code_without_comments(text, ".dart"))
    found: dict[tuple[int, str], None] = {}
    has_pbt_lib = any(
        token in text for token in ("kiri_check", "KiriCheck", "Glados", "glados")
    )
    call_patterns = (
        (DART_EXPLORE_CALL, DART_KIRI_CALL) if has_pbt_lib else (DART_EXPLORE_CALL,)
    )
    for call_pattern in call_patterns:
        for call in call_pattern.finditer(code):
            close = _balanced_end(code, call.end() - 1, "(", ")")
            _record(found, DART_WEAK, code, offsets, call.end(), close)
    _record(found, DART_KIRI_SETTER, code, offsets)
    return list(found)


def _crosshair_toml_hits(text: str, offsets: list[int]) -> list[tuple[int, str]]:
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    crosshair = parsed.get("tool", {}).get("crosshair")
    if not isinstance(crosshair, dict):
        return []
    bad_keys: dict[str, object] = {}
    for key in ("per_condition_timeout", "per_path_timeout"):
        if (val := crosshair.get(key)) in (0, 0.0) and not isinstance(val, bool):
            bad_keys[key] = val
    max_iter = crosshair.get("max_iterations")
    if max_iter in (0, 1) and not isinstance(max_iter, bool):
        bad_keys["max_iterations"] = max_iter
    if not bad_keys:
        return []
    hits: list[tuple[int, str]] = []
    for match in CROSSHAIR_KEY_LINE.finditer(text):
        key = match.group(1)
        if key in bad_keys:
            hits.append((_line_for(offsets, match.start()), f"{key} = {bad_keys[key]}"))
            bad_keys.pop(key, None)
    return hits


def _json_quint_commands(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if QUINT_CMD_WORD.search(value) else []
    if isinstance(value, list):
        if all(isinstance(item, str) for item in value):
            joined = " ".join(value)
            return [joined] if QUINT_CMD_WORD.search(joined) else []
        return [cmd for item in value for cmd in _json_quint_commands(item)]
    if isinstance(value, dict):
        return [
            cmd for nested in value.values() for cmd in _json_quint_commands(nested)
        ]
    return []


def _quint_segment_hits(command: str) -> list[str]:
    found: list[str] = []
    for seg in SHELL_SEG_SPLIT.split(command):
        if QUINT_CMD_WORD.search(seg):
            found.extend(_compact(hit[0]) for hit in QUINT_CLI_OFF.finditer(seg))
    return found


def _json_quint_hits(
    uncommented: str, offsets: list[int]
) -> list[tuple[int, str]] | None:
    try:
        parsed = json.loads(uncommented)
    except ValueError:
        return None
    hits: list[tuple[int, str]] = []
    for command in _json_quint_commands(parsed):
        for snippet in _quint_segment_hits(command):
            pos = uncommented.find(snippet)
            if pos < 0:
                pos = uncommented.find(snippet.split()[0])
            line = _line_for(offsets, pos) if pos >= 0 else 1
            hits.append((line, snippet))
    return hits


def _quint_cli_hits(
    name: str, uncommented: str, offsets: list[int]
) -> list[tuple[int, str]]:
    if "quint" not in uncommented.lower():
        return []
    if name.endswith(".json"):
        parsed_hits = _json_quint_hits(uncommented, offsets)
        if parsed_hits is not None:
            return parsed_hits
    hits: list[tuple[int, str]] = []
    lines = uncommented.splitlines()
    idx = 0
    while idx < len(lines):
        start_line = idx + 1
        chunk = lines[idx]
        while chunk.rstrip().endswith("\\") and idx + 1 < len(lines):
            idx += 1
            chunk = chunk.rstrip()[:-1] + " " + lines[idx]
        for snippet in _quint_segment_hits(chunk):
            hits.append((start_line, snippet))
        idx += 1
    return hits


def _config_pbt_hits(name: str, text: str, offsets: list[int]) -> list[tuple[int, str]]:
    uncommented = HASH_COMMENT_LINE.sub(lambda m: " " * len(m[0]), text)
    found: dict[tuple[int, str], None] = {}
    _record(found, CONFIG_WEAK, uncommented, offsets)
    found.update(dict.fromkeys(_quint_cli_hits(name, uncommented, offsets)))
    if PurePosixPath(name).name == "pyproject.toml" and "crosshair" in text:
        found.update(dict.fromkeys(_crosshair_toml_hits(text, offsets)))
    return list(found)


def _pbt_raw_hits(
    name: str,
    text: str,
    root: Path | None = None,
    texts: dict[str, str] | None = None,
    base: str | None = None,
) -> list[tuple[int, str]]:
    if not _has_fast_keyword(text):
        return []
    suffix = Path(name).suffix
    offsets = newline_offsets(text)
    raw: list[tuple[int, str]] = []
    if suffix in {".py", ".pyi"}:
        raw.extend(_python_pbt_hits(text, offsets))
    elif suffix in JAVASCRIPT:
        raw.extend(_js_pbt_hits(name, text, offsets, root, texts, base))
    elif suffix == ".rs":
        raw.extend(_rust_pbt_hits(name, text, offsets))
    elif suffix == ".dart":
        raw.extend(_dart_pbt_hits(name, text, offsets))
    if _is_config_or_workflow(name):
        raw.extend(_config_pbt_hits(name, text, offsets))
    return sorted(set(raw))


def pbt_file_hits(
    name: str,
    text: str,
    verb: str = "holds",
    wanted: set[int] | None = None,
    *,
    root: Path | None = None,
    texts: dict[str, str] | None = None,
) -> list[str]:
    """Return anti-weakening findings for one file in linear time; fast-path skips unrelated files."""
    return [
        f"{name}:{line} {verb} {snippet!r}"
        for line, snippet in _pbt_raw_hits(name, text, root, texts)
        if wanted is None or line in wanted
    ]


def _git_base_text(root: Path, base: str, name: str) -> str | None:
    spec = f"{base}:{name}"
    shown = subprocess.run(
        ["git", "show", spec],
        cwd=root,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if shown.returncode != 0:
        return None
    return shown.stdout.replace("\r\n", "\n").replace("\r", "\n")


def _new_file_hits(
    root: Path,
    name: str,
    current: list[tuple[int, str]],
    added_lines: set[int],
    removed_lines: set[int],
    base: str | None,
) -> list[str]:
    if base is None:
        return [
            f"{name}:{line} adds {snippet!r}"
            for line, snippet in current
            if line in added_lines or (removed_lines and not added_lines)
        ]
    base_text = _git_base_text(root, base, name)
    if base_text is None:
        return [f"{name}:{line} adds {snippet!r}" for line, snippet in current]
    base_counts = Counter(
        snippet for _, snippet in _pbt_raw_hits(name, base_text, root, base=base)
    )
    found: list[tuple[int, str]] = []
    for line, snippet in current:
        if line in added_lines:
            found.append((line, snippet))
        elif base_counts[snippet] > 0:
            base_counts[snippet] -= 1
        else:
            found.append((line, snippet))
    return [f"{name}:{line} adds {snippet!r}" for line, snippet in sorted(found)]


def _is_weak_exported_js_helper(name: str, text: str) -> bool:
    suffix = Path(name).suffix
    if suffix not in JAVASCRIPT or ("export" not in text and "exports" not in text):
        return False
    code = without_literals(name, code_without_comments(text, suffix))
    return JS_FC_WEAK.search(code) is not None


def _helper_import_tokens(name: str) -> tuple[str, ...]:
    pure = PurePosixPath(name)
    if pure.stem == "index":
        base = (pure.parent.name,) if pure.parent.name else ()
        return (*base, "index", *INDEX_IMPORT_TOKENS)
    return (pure.stem,) if pure.stem else ()


def _js_candidate_paths(root: Path) -> list[str]:
    cmd = [*GIT_LISTING, "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    listed = subprocess.run(
        cmd, cwd=root, capture_output=True, text=True, errors="replace", check=False
    )
    if listed.returncode == 0:
        return [
            p for p in listed.stdout.split("\0") if p and Path(p).suffix in JAVASCRIPT
        ]
    paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in WALK_SKIP_DIRS)
        paths.extend(
            (Path(dirpath) / f).relative_to(root).as_posix()
            for f in sorted(filenames)
            if Path(f).suffix in JAVASCRIPT
        )
    return paths


def _read_norm(path: Path) -> str:
    return path.read_text(errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _walk_js_consumers(
    root: Path, tokens: tuple[str, ...], seen: set[str]
) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for rel in _js_candidate_paths(root):
        full = root / rel
        if (
            rel in seen
            or rel.startswith(UNOWNED)
            or not full.is_file()
            or full.is_symlink()
        ):
            continue
        ctext = _read_norm(full)
        if any(tok in ctext for tok in tokens) and (
            "fast-check" in ctext or "fc." in ctext or ".prop" in ctext
        ):
            found.append((rel, ctext))
    return found


def _helper_consumer_hits(
    root: Path, helpers: list[str], already_seen: set[str], base: str | None
) -> list[str]:
    marked_h = [h for h in helpers if hidden_by_exact_marks(root, h, GENERATED_KEYS)]
    skip_h = generated_sources(root, marked_h) if marked_h else set()
    tokens = tuple(
        {tok for h in helpers if h not in skip_h for tok in _helper_import_tokens(h)}
    )
    if not tokens:
        return []
    found: list[str] = []
    for rel, ctext in _walk_js_consumers(root, tokens, already_seen):
        curr = _pbt_raw_hits(rel, ctext, root)
        if not curr or (
            hidden_by_exact_marks(root, rel, GENERATED_KEYS)
            and rel in generated_sources(root, [rel])
        ):
            continue
        base_counts = (
            Counter(s for _, s in _pbt_raw_hits(rel, ctext, root, base=base))
            if base is not None
            else Counter()
        )
        for line, snippet in curr:
            if base_counts[snippet] > 0:
                base_counts[snippet] -= 1
            else:
                found.append(f"{rel}:{line} adds {snippet!r}")
    return found


def pbt_added_hits(
    root: Path,
    added: dict[str, list[tuple[int, str]]],
    removed: dict[str, list[tuple[int, str]]] | None = None,
    base: str | None = None,
    skipped: set[str] | None = None,
) -> list[str]:
    """Check added/edited/deletion-only changes for newly introduced PBT/formal weakening with 0 extra git calls on unrelated edits."""
    removed_map = removed or {}
    candidates = sorted(
        name
        for name in (added.keys() | removed_map.keys())
        if not name.startswith(UNOWNED) and (skipped is None or name not in skipped)
    )
    with_hits: list[tuple[str, list[tuple[int, str]]]] = []
    weak_helpers: list[str] = []
    for name in candidates:
        path = root / name
        if not path.is_file() or path.is_symlink():
            continue
        text = _read_norm(path)
        if not _has_fast_keyword(text):
            continue
        if current := _pbt_raw_hits(name, text, root):
            with_hits.append((name, current))
        elif _is_weak_exported_js_helper(name, text):
            weak_helpers.append(name)
    found: list[str] = []
    if with_hits:
        marked = [
            n for n, _ in with_hits if hidden_by_exact_marks(root, n, GENERATED_KEYS)
        ]
        extra = generated_sources(root, marked) if marked else set()
        for name, current in with_hits:
            if name not in extra:
                add_l = {line for line, _ in added.get(name, [])}
                rem_l = {line for line, _ in removed_map.get(name, [])}
                found.extend(_new_file_hits(root, name, current, add_l, rem_l, base))
    if weak_helpers:
        seen = {name for name, _ in with_hits} | set(weak_helpers)
        found.extend(_helper_consumer_hits(root, weak_helpers, seen, base))
    return found
