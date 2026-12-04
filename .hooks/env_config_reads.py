"""HE-ENV-CONFIG: linear-time environment-variable read scanner and string-literal extractor."""

from __future__ import annotations

import ast
import io
import re
import tokenize
from bisect import bisect_right
from pathlib import PurePosixPath

from source_scan import (
    JAVASCRIPT,
    SLASH,
    blank_spans,
    code_without_comments,
    newline_offsets,
    scanned_spans,
    unescape_js_string,
    without_literals,
)

# JS / TS patterns
JS_IMPORT_PROC_NAMED_RE = re.compile(
    r"\bimport\s*\{([^}]*)\}\s*from\s*['\"](?:node:)?process['\"]"
)
JS_IMPORT_PROC_DEFAULT_RE = re.compile(
    r"\bimport\s+(?:\*\s+as\s+)?([A-Za-z_$][\w$]*)\s+from\s*['\"](?:node:)?process['\"]"
)
JS_REQUIRE_PROC_NAMED_RE = re.compile(
    r"\b(?:const|let|var)\s*\{([^}]*)\}\s*=\s*require\s*\(\s*['\"](?:node:)?process['\"]\s*\)"
)
JS_REQUIRE_PROC_DEFAULT_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*require\s*\(\s*['\"](?:node:)?process['\"]\s*\)"
)
JS_IMPORT_ENV_ITEM_RE = re.compile(
    r"\benv\s*(?:as\s+([A-Za-z_$][\w$]*)|:\s*([A-Za-z_$][\w$]*))?"
)
JS_DIRECT_ENV_RE = re.compile(
    r"(?<![A-Za-z0-9_$.])(?:"
    r"import\s*\.\s*meta\s*(?:\?\.|\.)\s*env\b"
    r"|(?:Deno|Bun)\s*(?:\?\.|\.)\s*env\b"
    r"|(?P<proc>[A-Za-z_$][\w$]*)\s*(?:\?\.|\.)\s*env\b"
    r")"
)
JS_BRACKET_ENV_RE = re.compile(
    r"(?<![A-Za-z0-9_$.])([A-Za-z_$][\w$]*)\s*(?:\?\.)?\s*\[\s*['\"]env['\"]\s*\]"
)
JS_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_$.])([A-Za-z_$][\w$]*)")
JS_DCE_NODE_ENV_RE = re.compile(
    r"^\s*(?:(?:\?\.|\.)\s*NODE_ENV\b|(?:\?\.)?\s*\[\s*['\"]NODE_ENV['\"]\s*\])"
)
JS_DCE_META_RE = re.compile(
    r"^\s*(?:(?:\?\.|\.)\s*(?:DEV|PROD|SSR|MODE|BASE_URL)\b|(?:\?\.)?\s*\[\s*['\"](?:DEV|PROD|SSR|MODE|BASE_URL)['\"]\s*\])"
)
JS_MUTATION_AFTER_RE = re.compile(
    r"^\s*(?:\+\+|--|\?(?=\.)|\.|\[|(?:[+\-*/%&|^]|<<|>>|>>>|\?\?|\|\||&&)?=(?!=|>))"
)
JS_DELETE_OR_INC_BEFORE_RE = re.compile(r"(?:\bdelete\s+|\+\+\s*|--\s*)$")

# Python fallback
PY_OS_ATTRS = frozenset({"environ", "environb", "getenv", "getenvb"})
PY_FALLBACK_RE = re.compile(r"\bos\s*\.\s*(?:environ|environb|getenv|getenvb)\b")

# Go patterns
GO_TOKEN_RE = re.compile(
    r"//[^\n]*|/\*[\s\S]*?\*/|`[^`]*`|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'"
)
GO_IMPORT_BLOCK_RE = re.compile(r"\bimport\s*\(([^)]*)\)")
GO_IMPORT_SINGLE_RE = re.compile(r'\bimport\s+(?:([A-Za-z_.\w]*)\s+)?"os"')
GO_IMPORT_ENTRY_RE = re.compile(r'(?:^|[\n;])\s*(?:([A-Za-z_.\w]*)\s+)?"os"')
GO_ENV_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:([A-Za-z_]\w*)\s*\.\s*)?(Getenv|LookupEnv|Environ|ExpandEnv)\b"
)

# Rust patterns
RUST_USE_ENV_ALIAS_RE = re.compile(r"\buse\s+(?:::)?std::env\s+as\s+([A-Za-z_]\w*)\s*;")
RUST_USE_ENV_ITEMS_RE = re.compile(
    r"\buse\s+(?:::)?std::env::(?:\{([^}]*)\}|([A-Za-z_]\w*(?:\s+as\s+[A-Za-z_]\w*)?))\s*;"
)
RUST_ENV_FUNCS = frozenset({"var", "var_os", "vars", "vars_os"})
RUST_MOD_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_:])(?:(?:::)?std\s*::\s*)?([A-Za-z_]\w*)\s*::\s*(var|var_os|vars|vars_os)\b"
)
RUST_MACRO_RE = re.compile(r"(?<![A-Za-z0-9_:])(?:option_env|env)\s*!\s*\(")
RUST_BARE_CALL_RE = re.compile(r"(?<![A-Za-z0-9_:.])([A-Za-z_]\w*)\s*\(")

# Dart and Swift patterns
DART_ENV_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:[A-Za-z_]\w*\s*\.\s*)?(?:Platform\s*\.\s*environment|(?:String|int|bool)\s*\.\s*fromEnvironment|dotenv\s*\.\s*env)\b"
)
SWIFT_ENV_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(?:ProcessInfo\s*\.\s*processInfo\s*\.\s*environment\b|getenv\s*\()"
)


def _offset_to_line(offsets: list[int], pos: int) -> int:
    return bisect_right(offsets, pos) + 1


def _js_import_aliases(
    code: str,
) -> tuple[set[str], set[str], list[tuple[int, int]]]:
    proc_names = {"process"}
    env_names: set[str] = set()
    decl_spans: list[tuple[int, int]] = []
    for regex in (JS_IMPORT_PROC_DEFAULT_RE, JS_REQUIRE_PROC_DEFAULT_RE):
        for match in regex.finditer(code):
            proc_names.add(match.group(1))
            decl_spans.append(match.span())
    for regex in (JS_IMPORT_PROC_NAMED_RE, JS_REQUIRE_PROC_NAMED_RE):
        for match in regex.finditer(code):
            decl_spans.append(match.span())
            for item in match.group(1).split(","):
                if sub := JS_IMPORT_ENV_ITEM_RE.search(item):
                    env_names.add(sub.group(1) or sub.group(2) or "env")
    return proc_names, env_names, decl_spans


def _in_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _is_js_dce_readonly(raw_code: str, start: int, end: int, *, is_meta: bool) -> bool:
    before = raw_code[max(0, start - 20) : start]
    if JS_DELETE_OR_INC_BEFORE_RE.search(before):
        return False
    after_pattern = JS_DCE_META_RE if is_meta else JS_DCE_NODE_ENV_RE
    dce_match = after_pattern.match(raw_code[end:])
    if dce_match is None:
        return False
    rest = raw_code[end + dce_match.end() :]
    return JS_MUTATION_AFTER_RE.match(rest) is None


def _js_alias_read_lines(
    code: str,
    masked: str,
    offsets: list[int],
    proc_names: set[str],
    env_names: set[str],
    decl_spans: list[tuple[int, int]],
) -> set[int]:
    lines: set[int] = set()
    for match in JS_BRACKET_ENV_RE.finditer(code):
        if match.group(1) not in proc_names:
            continue
        if masked[match.start() : match.start() + len(match.group(1))] != match.group(
            1
        ):
            continue
        if not _is_js_dce_readonly(code, match.start(), match.end(), is_meta=False):
            lines.add(_offset_to_line(offsets, match.start()))
    if env_names:
        for match in JS_IDENT_RE.finditer(masked):
            if match.group(1) not in env_names or _in_spans(match.start(), decl_spans):
                continue
            if not _is_js_dce_readonly(code, match.start(), match.end(), is_meta=False):
                lines.add(_offset_to_line(offsets, match.start()))
    return lines


def _js_env_read_lines(name: str, text: str) -> list[int]:
    code = code_without_comments(text, PurePosixPath(name).suffix)
    masked = without_literals(name, code)
    offsets = newline_offsets(text)
    proc_names, env_names, decl_spans = _js_import_aliases(code)
    lines = _js_alias_read_lines(
        code, masked, offsets, proc_names, env_names, decl_spans
    )
    for match in JS_DIRECT_ENV_RE.finditer(masked):
        proc = match.group("proc")
        is_meta = match.group(0).lstrip().startswith("import")
        if proc is not None and proc not in proc_names:
            continue
        if (proc is not None or is_meta) and _is_js_dce_readonly(
            code, match.start(), match.end(), is_meta=is_meta
        ):
            continue
        lines.add(_offset_to_line(offsets, match.start()))
    return sorted(lines)


def _python_os_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    os_names = {"os"}
    direct_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name in PY_OS_ATTRS:
                    direct_names.add(alias.asname or alias.name)
    return os_names, direct_names


def _python_env_read_lines(name: str, text: str) -> list[int]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        masked = without_literals(name, text)
        offsets = newline_offsets(text)
        return sorted(
            {
                _offset_to_line(offsets, m.start())
                for m in PY_FALLBACK_RE.finditer(masked)
            }
        )
    os_names, direct_names = _python_os_aliases(tree)
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Attribute, ast.Name)) and (
            (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id in os_names
                and node.attr in PY_OS_ATTRS
            )
            or (isinstance(node, ast.Name) and node.id in direct_names)
        ):
            lines.add(node.lineno)
    return sorted(lines)


def _strip_go_comments_and_strings(text: str) -> str:
    spans = [m.span() for m in GO_TOKEN_RE.finditer(text)]
    return blank_spans(text, spans)


def _go_os_aliases(text: str) -> tuple[set[str], bool]:
    aliases = {"os"}
    dot_import = False
    code_only = blank_spans(
        text,
        [
            m.span()
            for m in GO_TOKEN_RE.finditer(text)
            if m.group(0).startswith(("/", "/*"))
        ],
    )
    for match in GO_IMPORT_SINGLE_RE.finditer(code_only):
        alias = (match.group(1) or "").strip()
        if alias == ".":
            dot_import = True
        elif alias and alias != "_":
            aliases.add(alias)
    for block in GO_IMPORT_BLOCK_RE.finditer(code_only):
        for entry in GO_IMPORT_ENTRY_RE.finditer(block.group(1)):
            alias = (entry.group(1) or "").strip()
            if alias == ".":
                dot_import = True
            elif alias and alias != "_":
                aliases.add(alias)
    return aliases, dot_import


def _go_env_read_lines(text: str) -> list[int]:
    aliases, dot_import = _go_os_aliases(text)
    masked = _strip_go_comments_and_strings(text)
    offsets = newline_offsets(text)
    lines: set[int] = set()
    for match in GO_ENV_CALL_RE.finditer(masked):
        prefix = match.group(1)
        if (prefix is not None and prefix in aliases) or (
            prefix is None and dot_import
        ):
            lines.add(_offset_to_line(offsets, match.start()))
    return sorted(lines)


def _rust_env_aliases(
    masked: str,
) -> tuple[set[str], set[str], list[tuple[int, int]]]:
    mod_aliases = {"env"}
    fn_aliases: set[str] = set()
    use_spans: list[tuple[int, int]] = []
    for match in RUST_USE_ENV_ALIAS_RE.finditer(masked):
        mod_aliases.add(match.group(1))
        use_spans.append(match.span())
    for match in RUST_USE_ENV_ITEMS_RE.finditer(masked):
        use_spans.append(match.span())
        raw_items = match.group(1) or match.group(2) or ""
        for item in raw_items.split(","):
            parts = item.strip().split()
            if not parts or parts[0] not in RUST_ENV_FUNCS:
                continue
            if len(parts) == 3 and parts[1] == "as":
                fn_aliases.add(parts[2])
            elif len(parts) == 1:
                fn_aliases.add(parts[0])
    return mod_aliases, fn_aliases, use_spans


def _rust_env_read_lines(name: str, text: str) -> list[int]:
    code = code_without_comments(text, ".rs")
    masked = without_literals(name, code)
    offsets = newline_offsets(text)
    mod_aliases, fn_aliases, use_spans = _rust_env_aliases(masked)
    lines: set[int] = set()
    for match in RUST_MOD_CALL_RE.finditer(masked):
        if match.group(1) in mod_aliases and not _in_spans(match.start(), use_spans):
            lines.add(_offset_to_line(offsets, match.start()))
    for match in RUST_MACRO_RE.finditer(masked):
        lines.add(_offset_to_line(offsets, match.start()))
    if fn_aliases:
        for match in RUST_BARE_CALL_RE.finditer(masked):
            if match.group(1) in fn_aliases and not _in_spans(match.start(), use_spans):
                lines.add(_offset_to_line(offsets, match.start()))
    return sorted(lines)


def _pattern_env_read_lines(
    name: str, text: str, pattern: re.Pattern[str]
) -> list[int]:
    code = code_without_comments(text, PurePosixPath(name).suffix)
    masked = without_literals(name, code)
    offsets = newline_offsets(text)
    return sorted(
        {_offset_to_line(offsets, m.start()) for m in pattern.finditer(masked)}
    )


def env_read_lines(name: str, text: str) -> list[int]:
    """Return sorted 1-based line numbers where `name` directly reads environment variables."""
    suffix = PurePosixPath(name).suffix
    if suffix in JAVASCRIPT:
        return _js_env_read_lines(name, text)
    if suffix == ".py":
        return _python_env_read_lines(name, text)
    if suffix == ".go":
        return _go_env_read_lines(text)
    if suffix == ".rs":
        return _rust_env_read_lines(name, text)
    if suffix == ".dart":
        return _pattern_env_read_lines(name, text, DART_ENV_RE)
    if suffix == ".swift":
        return _pattern_env_read_lines(name, text, SWIFT_ENV_RE)
    return []


def _unquote_slash_literal(raw: str, suffix: str) -> str | None:
    if raw.startswith("/"):
        return None
    if suffix == ".rs" and raw.startswith(("r", "br")):
        trimmed = raw.removeprefix("b").removeprefix("r")
        hashes = len(trimmed) - len(trimmed.lstrip("#"))
        body = trimmed[hashes:]
        if body.startswith('"') and body.endswith('"' + "#" * hashes):
            return body[1 : len(body) - 1 - hashes]
        return None
    if suffix == ".dart" and raw.startswith("r") and len(raw) >= 3:
        raw = raw[1:]
    if raw.startswith(('"""', "'''")) and len(raw) >= 6:
        inner = raw[3:-3]
    elif suffix in JAVASCRIPT and raw.startswith(("`", "}")) and raw.endswith("${"):
        inner = raw[1:-2]
    elif (suffix in JAVASCRIPT and raw.startswith("}") and raw.endswith("`")) or (
        len(raw) >= 2 and raw[0] in {'"', "'", "`"} and raw[-1] == raw[0]
    ):
        inner = raw[1:-1]
    else:
        return None
    return unescape_js_string(inner) if suffix in JAVASCRIPT else inner


def _python_string_literals(text: str) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    template_mid = getattr(tokenize, "TSTRING_MIDDLE", tokenize.STRING)
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return []
    for tok in tokens:
        if tok.type == tokenize.STRING:
            try:
                val = ast.literal_eval(tok.string)
            except (ValueError, SyntaxError):
                continue
            if isinstance(val, str):
                found.append((tok.start[0], val))
        elif tok.type in {tokenize.FSTRING_MIDDLE, template_mid}:
            found.append((tok.start[0], tok.string))
    return found


def _go_string_literals(text: str) -> list[tuple[int, str]]:
    offsets = newline_offsets(text)
    found: list[tuple[int, str]] = []
    for match in GO_TOKEN_RE.finditer(text):
        raw = match.group(0)
        if raw.startswith("`") and raw.endswith("`") and len(raw) >= 2:
            found.append((_offset_to_line(offsets, match.start()), raw[1:-1]))
        elif raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
            found.append(
                (_offset_to_line(offsets, match.start()), unescape_js_string(raw[1:-1]))
            )
    return found


def string_literals(name: str, text: str) -> list[tuple[int, str]]:
    """Return `(line_no, decoded_text)` pairs for string literals in `name`."""
    suffix = PurePosixPath(name).suffix
    if suffix == ".py":
        return _python_string_literals(text)
    if suffix == ".go":
        return _go_string_literals(text)
    if suffix not in SLASH:
        return []
    offsets = newline_offsets(text)
    found: list[tuple[int, str]] = []
    for is_comment, start, end, _ in scanned_spans(text, suffix):
        if is_comment:
            continue
        if (val := _unquote_slash_literal(text[start:end], suffix)) is not None:
            found.append((_offset_to_line(offsets, start), val))
    return found
