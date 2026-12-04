"""Native Dart and Swift UI asset classification at a judged commit or working tree."""

import fnmatch
import json
import os
import re
import subprocess
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from gate_config import listed_names, nonproduction_source
from source_scan import (
    blank_spans,
    code_without_comments,
    comment_end,
    without_literals,
)

NATIVE_LANGUAGES = frozenset(("dart", "swift"))
ASSETS = frozenset(
    (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".ico", ".svg")
    + (".woff", ".woff2", ".ttf", ".otf")
)
NATIVE_NON_SWIFT = (".dart", ".arb", ".storyboard", ".xib") + (
    ".xcstrings",
    ".strings",
    ".stringsdict",
)
NATIVE = (".swift", *NATIVE_NON_SWIFT)
NATIVE_ASSET_EXTRAS = frozenset((".icns", ".pdf", ".plist"))
NATIVE_BUNDLE_DIR_SUFFIXES = (".xcassets", ".lproj")
GUIDELINES = (
    "textContrastGuideline",
    "labeledTapTargetGuideline",
    "iOSTapTargetGuideline",
    "androidTapTargetGuideline",
)
WEB_LANGUAGES = frozenset(("javascript", "deno"))
WEB_MANIFESTS = frozenset(("package.json", "deno.json", "deno.jsonc"))
SWIFT_WEB_APP_SUFFIXES = frozenset(
    (".tsx", ".jsx", ".vue", ".svelte", ".astro", ".leaf")
    + (".erb", ".ejs", ".hbs", ".pug", ".jinja", ".jinja2")
)
WEB_STYLE_SUFFIXES = frozenset((".css", ".scss", ".sass", ".less"))
WEB_DOC_SUFFIXES = frozenset((".html", ".htm"))
WEB_SCRIPT_SUFFIXES = frozenset((".js", ".ts", ".mjs", ".cjs"))
WEB_DOC_OR_SCRIPT_SUFFIXES = WEB_DOC_SUFFIXES | WEB_SCRIPT_SUFFIXES
WEB_BLOCKED_SUFFIXES = (
    SWIFT_WEB_APP_SUFFIXES | WEB_STYLE_SUFFIXES | WEB_DOC_OR_SCRIPT_SUFFIXES
)
SWIFT_WEB_PACKAGE = re.compile(
    r"""(?i)"""
    r"""["'][^"']*(?:github\.com[/:](?:vapor/(?:vapor|leaf)|hummingbird-project/hummingbird)|://[^"']*/(?:vapor|leaf|hummingbird))(?:\.git)?/?["']"""
    r"""|["']\.\./(?:[^"'\n]*/)?(?:vapor|leaf|hummingbird)(?:\.git)?/?["']"""
    r"""|\.package\s*\([^)]*\bpath\s*:\s*["'](?:[^"']*/)?(?:vapor|leaf|hummingbird)/?["']"""
    r"""|\.product\s*\([^)]*\b(?:name|package)\s*:\s*["'](?:vapor|leaf|hummingbird)["']"""
)
SWIFT_HTTP_PRODUCT = re.compile(
    r"""(?i)\.product\s*\([^)]*\bname\s*:\s*["']niohttp[12]["']"""
)
SWIFT_TEST_TARGET = re.compile(r"\.testTarget\s*\(")
SWIFT_WEB_RESOURCE_DIRS = frozenset(("views", "public"))
ROOT_PKG = PurePosixPath(".")
_CODE = 0
_STRING = 1
_COMMENT = 2
NATIVE_UI_SUFFIXES = frozenset(NATIVE_NON_SWIFT)
SWIFT_UI_IMPORT = re.compile(r"\bimport\s+(?:SwiftUI|UIKit|AppKit|Cocoa)\b")
SWIFT_UI_CONFORMANCE = re.compile(
    r"\b(?:struct|class|enum|extension)\s+[A-Za-z_]\w*(?:<[^<>{}]*>)?\s*:[^{]*\b"
    r"(?:View|App|Scene|ViewModifier|Shape|InsettableShape|PreviewProvider|Commands"
    r"|UIViewRepresentable|UIViewControllerRepresentable"
    r"|NSViewRepresentable|NSViewControllerRepresentable"
    r"|(?:Primitive)?ButtonStyle|ToggleStyle|LabelStyle|TextFieldStyle|PickerStyle"
    r"|MenuStyle|ProgressViewStyle|GroupBoxStyle|GaugeStyle|DisclosureGroupStyle"
    r"|TableStyle|ListStyle)\b"
)
SWIFTUI_BODY = re.compile(r"@ViewBuilder\b|\bsome\s+(?:View|Scene)\b|\bAnyView\b")
APPLE_UI_SYMBOL = re.compile(
    r"\b(?:"
    r"NS(?:"
    r"View|ViewController|Window|WindowController|Panel|Control|Button|StackView|Box"
    r"|TableView|OutlineView|CollectionView|CollectionViewItem|TableCellView|TableRowView"
    r"|TextField|SecureTextField|SearchField|TextView|ScrollView|ClipView"
    r"|SplitView|SplitViewController|TabView|TabViewController|PageController"
    r"|Popover|Alert|Menu|MenuItem|StatusItem|StatusBar|StatusBarButton"
    r"|Toolbar|ToolbarItem|VisualEffectView|ImageView|GridView"
    r"|OpenPanel|SavePanel|ColorPanel|FontPanel|ColorWell|ComboBox|DatePicker"
    r"|LevelIndicator|PathControl|PopUpButton|ProgressIndicator"
    r"|SegmentedControl|Slider|Stepper|Switch"
    r"|HostingView|HostingController|LayoutConstraint|LayoutGuide"
    r"|ApplicationDelegate|WindowDelegate|MenuDelegate|PopoverDelegate"
    r"|TableViewDelegate|TableViewDataSource|OutlineViewDelegate|OutlineViewDataSource"
    r")"
    r"|UI(?:"
    r"View|ViewController|Window|Control|Button|Label"
    r"|TableView|TableViewController|TableViewCell|TableViewHeaderFooterView"
    r"|CollectionView|CollectionViewController|CollectionViewCell|CollectionReusableView"
    r"|NavigationController|TabBarController|SplitViewController|PageViewController"
    r"|AlertController|AlertAction|SearchController|ScrollView|StackView"
    r"|TextField|TextView|ImageView|Switch|Slider|SegmentedControl"
    r"|PickerView|DatePicker|SearchBar|Toolbar|NavigationBar|TabBar|BarButtonItem"
    r"|Menu|Action|PresentationController|SheetPresentationController"
    r"|PopoverPresentationController|HostingController|VisualEffectView"
    r"|ActivityIndicatorView|ProgressView|RefreshControl|Stepper|PageControl|LayoutGuide"
    r"|ApplicationDelegate|WindowSceneDelegate"
    r")"
    r")\b"
)
DART_UI = re.compile(
    r"Widget"
    r"|\b(?:extends|implements|with|on)\s+(?:[A-Za-z_]\w*\.)*"
    r"(?:(?:Consumer)?State\s*<"
    r"|(?:CustomPainter|CustomClipper|BoxPainter"
    r"|RenderObject|RenderBox|RenderSliver|RenderProxyBox|RenderShiftedBox"
    r"|ThemeExtension|Decoration|ShapeBorder|OutlinedBorder|InputBorder"
    r"|PageRoute|ModalRoute|PopupRoute|FlowDelegate"
    r"|CustomSingleChildLayoutDelegate|CustomMultiChildLayoutDelegate"
    r"|SliverGridDelegate)\b)"
    r"|\bBuildContext\b"
)
SWIFT_TOKEN = re.compile(r'//|/\*|#*"""|#*"|[()]')
SWIFT_STRING_STOP = re.compile(r'["\\\n]')
DART_TOKEN = re.compile(r"""//|/\*|r?(?:'''|\"\"\"|'|\")|[{}]""")
DART_STRING_STOP = re.compile(r"""['"\\$\n]""")
HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
SKIP_DIRS = frozenset(
    (".agents", ".hooks", ".claude", ".git", "node_modules")
    + (".build", ".dart_tool", ".venv", "vendor")
)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)


def _commit_if_present(root: Path, head: str | None) -> str | None:
    if not head or not (root / ".git").exists():
        return None
    return (
        head
        if _git(root, "cat-file", "-e", f"{head}^{{commit}}").returncode == 0
        else None
    )


def _is_sparse_omitted(root: Path, rel_path: str) -> bool:
    if not (root / ".git").exists():
        return False
    probe = _git(root, "ls-files", "-v", "--", rel_path)
    return probe.returncode == 0 and probe.stdout.startswith(b"S ")


def _git_show(root: Path, commit: str, rel_path: str) -> str | None:
    result = _git(root, "show", f"{commit}:{rel_path}")
    return (
        None
        if result.returncode != 0
        else result.stdout.decode("utf-8", errors="ignore")
    )


def _read_at(root: Path, rel_path: str, commit: str | None) -> str | None:
    if commit is not None:
        return _git_show(root, commit, rel_path)
    path = root / rel_path
    if path.is_file():
        try:
            return path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return None
    if _is_sparse_omitted(root, rel_path):
        return _git_show(root, "HEAD", rel_path)
    return None


def _gate_ui_context(
    root: Path,
    commit: str | None = None,
) -> tuple[list[tuple[PurePosixPath, str]], list[str]]:
    text = _read_at(root, "hard-eng.gates.json", commit)
    if text is None:
        return [], []
    try:
        raw = json.loads(text)
    except ValueError:
        return [], []
    if not isinstance(raw, dict):
        return [], []
    raw_packages = raw.get("packages")
    packages = (
        [
            (PurePosixPath(item["path"]), item["language"])
            for item in raw_packages
            if isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and isinstance(item.get("language"), str)
        ]
        if isinstance(raw_packages, list)
        else []
    )
    shipping = raw.get("shipping")
    raw_ui = shipping.get("ui_paths") if isinstance(shipping, dict) else None
    ui_paths = (
        [item for item in raw_ui if isinstance(item, str)]
        if isinstance(raw_ui, list)
        else []
    )
    return packages, ui_paths


def _is_flutter_web_asset(target: PurePosixPath, pkg: PurePosixPath) -> bool:
    web_root = PurePosixPath("web") if pkg == PurePosixPath(".") else pkg / "web"
    return target.is_relative_to(web_root)


_StringSpec = tuple[str, str, str, bool, re.Pattern[str]]


def _scan_interp_string(
    text: str, pos: int, spec: _StringSpec
) -> tuple[int, int, bool]:
    close_q, esc, interp_open, triple, stop_re = spec
    while hit := stop_re.search(text, pos):
        at = hit.start()
        if text[at] == "\n" and not triple:
            return at, at, False
        if interp_open and text.startswith(interp_open, at):
            return at, at + len(interp_open), True
        if esc and text.startswith(esc, at):
            pos = at + len(esc) + 1
            continue
        if text.startswith(close_q, at):
            end = at + len(close_q)
            return end, end, False
        pos = at + 1
    return len(text), len(text), False


def _consume_interp_string(
    text: str,
    span_start: int,
    body_start: int,
    spec: _StringSpec,
    spans: list[tuple[bool, int, int]],
    interp: list[tuple[int, _StringSpec]],
) -> int:
    blank_end, pos, entered = _scan_interp_string(text, body_start, spec)
    spans.append((False, span_start, blank_end))
    if entered:
        interp.append((0, spec))
    return pos


def _step_interp_delim[T](
    token: str,
    opener: str,
    interp: list[tuple[int, T]],
) -> T | None:
    if not interp:
        return None
    depth, spec = interp[-1]
    if token == opener:
        interp[-1] = (depth + 1, spec)
        return None
    if depth > 0:
        interp[-1] = (depth - 1, spec)
        return None
    return interp.pop()[1]


def _dart_string_spec(text: str, start: int, token: str) -> tuple[int, _StringSpec]:
    if token[0] != "r":
        return start, (token, "\\", "${", len(token) == 3, DART_STRING_STOP)
    raw = start == 0 or not (text[start - 1].isalnum() or text[start - 1] == "_")
    quote = token[1:]
    esc, interp_open = ("", "") if raw else ("\\", "${")
    return (
        start if raw else start + 1,
        (quote, esc, interp_open, len(quote) == 3, DART_STRING_STOP),
    )


def _open_string_spec(
    text: str, start: int, token: str, suffix: str
) -> tuple[int, _StringSpec]:
    if suffix == ".dart":
        return _dart_string_spec(text, start, token)
    triple = token.endswith('"""')
    hashes = "#" * (len(token) - (3 if triple else 1))
    esc = "\\" + hashes
    return start, (
        ('"""' if triple else '"') + hashes,
        esc,
        esc + "(",
        triple,
        SWIFT_STRING_STOP,
    )


def _interp_spans(text: str, suffix: str) -> list[tuple[bool, int, int]]:
    token_re, opener, closer = (
        (SWIFT_TOKEN, "(", ")") if suffix == ".swift" else (DART_TOKEN, "{", "}")
    )
    spans: list[tuple[bool, int, int]] = []
    interp: list[tuple[int, _StringSpec]] = []
    pos = 0
    while hit := token_re.search(text, pos):
        start, end, token = hit.start(), hit.end(), hit.group(0)
        if token in {"//", "/*"}:
            if suffix == ".dart" and start > 0 and text[start - 1] == "~":
                pos = start + 1
            else:
                pos = comment_end(text, start, suffix)
                spans.append((True, start, pos))
        elif token in {opener, closer}:
            spec = _step_interp_delim(token, opener, interp)
            pos = (
                end
                if spec is None
                else _consume_interp_string(text, end, end, spec, spans, interp)
            )
        else:
            span_start, spec = _open_string_spec(text, start, token, suffix)
            pos = _consume_interp_string(text, span_start, end, spec, spans, interp)
    return spans


def _swift_code_only(text: str) -> str:
    return blank_spans(
        text, ((start, end) for _, start, end in _interp_spans(text, ".swift"))
    )


def _swift_code_is_visible(code: str) -> bool:
    return bool(
        SWIFT_UI_CONFORMANCE.search(code)
        or SWIFTUI_BODY.search(code)
        or APPLE_UI_SYMBOL.search(code)
    )


def is_swift_visible(text: str) -> bool:
    return _swift_code_is_visible(_swift_code_only(text))


def swift_change_is_visible(patch: str, text: str) -> bool:
    if is_swift_visible(text):
        return True
    old_lines = _reconstruct_old_lines(patch, text.splitlines())
    if old_lines is not None:
        return is_swift_visible("\n".join(old_lines))
    deleted = "\n".join(
        line[1:]
        for line in patch.splitlines()
        if line.startswith("-") and not line.startswith("---")
    )
    return bool(deleted) and is_swift_visible(deleted)


def is_dart_visible(text: str) -> bool:
    code = without_literals("a.dart", code_without_comments(text, ".dart"))
    return bool(DART_UI.search(code))


def _reconstruct_old_lines(patch: str, new_lines: list[str]) -> list[str] | None:
    old_lines: list[str] = []
    cursor = 0
    saw_hunk = False
    in_hunk = False
    for raw in patch.splitlines():
        if match := HUNK_HEADER.match(raw):
            saw_hunk, in_hunk = True, True
            new_start = int(match[3])
            new_count = 1 if match[4] is None else int(match[4])
            target = new_start if new_count == 0 else new_start - 1
            if target < cursor or target > len(new_lines):
                return None
            old_lines.extend(new_lines[cursor:target])
            cursor = target
            continue
        if not in_hunk or raw.startswith("\\"):
            continue
        prefix, content = raw[:1], raw[1:]
        if prefix == "-":
            old_lines.append(content)
        elif prefix in {" ", "+"}:
            if cursor >= len(new_lines) or new_lines[cursor] != content:
                return None
            if prefix == " ":
                old_lines.append(content)
            cursor += 1
        else:
            return None
    if not saw_hunk:
        return None
    old_lines.extend(new_lines[cursor:])
    return old_lines


def _has_content(items: Sequence[tuple[int, str]]) -> bool:
    return any(
        kind == _STRING or (kind == _CODE and bool(piece.strip(" \t\r")))
        for kind, piece in items
    )


def _merge_code_into(out: list[tuple[bool, str]], text: str) -> None:
    if not text:
        return
    if out and not out[-1][0]:
        out[-1] = (False, out[-1][1] + text)
    else:
        out.append((False, text))


def _rstrip_last_code(out: list[tuple[bool, str]]) -> None:
    if out and not out[-1][0]:
        trimmed = out[-1][1].rstrip(" \t\r")
        if trimmed:
            out[-1] = (False, trimmed)
        else:
            out.pop()


def _apply_line_comment(
    out: list[tuple[bool, str]],
    rest: Sequence[tuple[int, str]],
) -> None:
    if not any(is_str or text.strip(" \t\r") for is_str, text in out):
        return
    _rstrip_last_code(out)
    if _has_content(rest):
        _merge_code_into(out, " ")


def _flush_canonical_line(
    current: list[tuple[int, str]],
    lines: list[list[tuple[bool, str]]],
) -> None:
    items = list(current)
    current.clear()
    if not _has_content(items):
        return
    out: list[tuple[bool, str]] = []
    after_comment = False
    for index, (kind, piece) in enumerate(items):
        if kind == _COMMENT:
            _apply_line_comment(out, items[index + 1 :])
            after_comment = True
        elif kind == _STRING:
            out.append((True, piece))
            after_comment = False
        elif text := (piece.lstrip(" \t\r") if after_comment else piece):
            _merge_code_into(out, text)
            after_comment = False
    if out:
        lines.append(out)


def _canonical_stream(
    text: str, spans: Sequence[tuple[bool, int, int]]
) -> list[list[tuple[bool, str]]]:
    lines: list[list[tuple[bool, str]]] = []
    current: list[tuple[int, str]] = []
    last = 0

    def add_code(chunk: str) -> None:
        parts = chunk.split("\n")
        current.append((_CODE, parts[0]))
        for part in parts[1:]:
            _flush_canonical_line(current, lines)
            current.append((_CODE, part))

    for is_comment, start, end in spans:
        if start < last:
            continue
        if start > last:
            add_code(text[last:start])
        if is_comment:
            current.append((_COMMENT, ""))
            if "\n" in text[start:end]:
                _flush_canonical_line(current, lines)
                current.append((_COMMENT, ""))
        else:
            current.append((_STRING, text[start:end]))
        last = end
    if last < len(text):
        add_code(text[last:])
    _flush_canonical_line(current, lines)
    return lines


def _canonical_code(text: str, suffix: str) -> list[list[tuple[bool, str]]]:
    return _canonical_stream(text, _interp_spans(text, suffix))


def is_comment_only_patch(suffix: str, patch: str, text: str | None) -> bool | None:
    """Whether a unified Swift or Dart patch over `text` changes only comments or blank lines outside strings; None otherwise."""
    if text is None or suffix not in {".swift", ".dart"}:
        return None
    new_lines = text.splitlines()
    old_lines = _reconstruct_old_lines(patch, new_lines)
    if old_lines is None:
        return None
    return _canonical_code("\n".join(old_lines), suffix) == _canonical_code(
        "\n".join(new_lines), suffix
    )


def _deepest_owners(
    name: str,
    packages: list[tuple[PurePosixPath, str]],
) -> list[tuple[PurePosixPath, str]]:
    target = PurePosixPath(name)
    owners = [
        (len(pkg.parts) if pkg != PurePosixPath(".") else 0, pkg, language)
        for pkg, language in packages
        if pkg == PurePosixPath(".") or target.is_relative_to(pkg)
    ]
    if not owners:
        return []
    max_depth = max(depth for depth, _, _ in owners)
    return [(pkg, language) for depth, pkg, language in owners if depth == max_depth]


def _in_flutter_web(
    name: str,
    packages: list[tuple[PurePosixPath, str]],
) -> bool:
    target = PurePosixPath(name)
    return any(
        language == "dart" and _is_flutter_web_asset(target, pkg)
        for pkg, language in _deepest_owners(name, packages)
    )


def _asset_is_native(
    name: str,
    packages: list[tuple[PurePosixPath, str]],
) -> bool | None:
    deepest = _deepest_owners(name, packages)
    if not deepest:
        return None
    target = PurePosixPath(name)
    if any(
        language == "dart" and _is_flutter_web_asset(target, pkg)
        for pkg, language in deepest
    ):
        return False
    return all(language in NATIVE_LANGUAGES for _, language in deepest)


def _repo_paths(root: Path, commit: str | None = None) -> list[PurePosixPath]:
    if commit is not None:
        result = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "-z", commit],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return [
                PurePosixPath(name)
                for name in result.stdout.decode("utf-8", errors="ignore").split("\0")
                if name
            ]
    if (root / ".git").exists():
        try:
            return [PurePosixPath(name) for name in listed_names(root)]
        except (subprocess.CalledProcessError, OSError):
            pass
    found: list[PurePosixPath] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        rel_dir = Path(current).relative_to(root)
        for filename in files:
            rel = PurePosixPath(*(rel_dir / filename).parts)
            if rel.parts and rel.parts[0] not in SKIP_DIRS:
                found.append(rel)
    return found


def _is_native_marker(
    root: Path, path: PurePosixPath, commit: str | None = None
) -> bool:
    suffix = path.suffix.lower()
    if path.name == "pubspec.yaml" or suffix in NATIVE_UI_SUFFIXES:
        return True
    if suffix != ".swift":
        return False
    text = _read_at(root, path.as_posix(), commit)
    if not text:
        return False
    code = _swift_code_only(text)
    return bool(SWIFT_UI_IMPORT.search(code) or _swift_code_is_visible(code))


def _is_resources_web_dir(path: PurePosixPath) -> bool:
    parts = [part.lower() for part in path.parts[:-1]]
    return any(
        part == "resources"
        and index + 1 < len(parts)
        and parts[index + 1] in SWIFT_WEB_RESOURCE_DIRS
        for index, part in enumerate(parts)
    )


def _is_swift_bundled_resource(path: PurePosixPath) -> bool:
    parts = [part.lower() for part in path.parts[:-1]]
    return "resources" in parts and not _is_resources_web_dir(path)


def _is_web_doc_or_script(
    path: PurePosixPath,
    ui_paths: list[str],
    pkg: PurePosixPath,
    *,
    strict_html: bool = False,
) -> bool:
    suffix = path.suffix.lower()
    if suffix not in WEB_DOC_OR_SCRIPT_SUFFIXES:
        return False
    rel = path if pkg == ROOT_PKG else path.relative_to(pkg)
    if [part.lower() for part in rel.parts[:-1][:1]] == [
        "public"
    ] or _is_resources_web_dir(path):
        return True
    if strict_html and suffix in WEB_DOC_SUFFIXES:
        return True
    if not ui_paths:
        return suffix in WEB_DOC_SUFFIXES
    name = path.as_posix()
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in ui_paths)


def _without_test_targets(code: str) -> str:
    out: list[str] = []
    pos = 0
    while hit := SWIFT_TEST_TARGET.search(code, pos):
        out.append(code[pos : hit.start()])
        depth, index = 1, hit.end()
        while depth and index < len(code):
            depth += (code[index] == "(") - (code[index] == ")")
            index += 1
        pos = index
    out.append(code[pos:])
    return "".join(out)


def _swift_package_is_web(text: str) -> bool:
    code = code_without_comments(text, ".swift")
    return bool(
        SWIFT_WEB_PACKAGE.search(code)
        or SWIFT_HTTP_PRODUCT.search(_without_test_targets(code))
    )


def _is_web_marker(
    root: Path,
    path: PurePosixPath,
    ui_paths: list[str],
    commit: str | None = None,
    *,
    swift_resources_exempt: bool = False,
    strict_html: bool = False,
    pkg: PurePosixPath = ROOT_PKG,
) -> bool:
    suffix = path.suffix.lower()
    if path.name.lower() in WEB_MANIFESTS or suffix in SWIFT_WEB_APP_SUFFIXES:
        return True
    if path.name == "Package.swift":
        text = _read_at(root, path.as_posix(), commit)
        return bool(text and _swift_package_is_web(text))
    if swift_resources_exempt and _is_swift_bundled_resource(path):
        return False
    return suffix in WEB_STYLE_SUFFIXES or _is_web_doc_or_script(
        path, ui_paths, pkg, strict_html=strict_html
    )


def _swift_pkg_has_web_marker(
    root: Path,
    swift_pkgs: set[PurePosixPath],
    packages: list[tuple[PurePosixPath, str]],
    ui_paths: list[str],
    commit: str | None,
    *,
    exempt_resources: bool = True,
) -> bool:
    if any(
        language in WEB_LANGUAGES
        and any(pkg == ROOT_PKG or web_pkg.is_relative_to(pkg) for pkg in swift_pkgs)
        for web_pkg, language in packages
    ):
        return True
    for path in _repo_paths(root, commit):
        if (path.parts and path.parts[0] in SKIP_DIRS) or nonproduction_source(
            Path(path.as_posix())
        ):
            continue
        for pkg in swift_pkgs:
            if (pkg == ROOT_PKG or path.is_relative_to(pkg)) and _is_web_marker(
                root,
                path,
                ui_paths,
                commit,
                swift_resources_exempt=exempt_resources,
                strict_html=not exempt_resources,
                pkg=pkg,
            ):
                return True
    return False


def _repo_is_native_only(
    root: Path,
    packages: list[tuple[PurePosixPath, str]],
    ui_paths: list[str],
    commit: str | None = None,
    *,
    exempt_swift_resources: bool = True,
) -> bool:
    if any(language in WEB_LANGUAGES for _, language in packages):
        return False
    repo_paths = _repo_paths(root, commit)
    has_swift = any(language == "swift" for _, language in packages) or any(
        path.suffix.lower() == ".swift" for path in repo_paths
    )
    has_native = any(language in NATIVE_LANGUAGES for _, language in packages)
    for path in repo_paths:
        if (path.parts and path.parts[0] in SKIP_DIRS) or nonproduction_source(
            Path(path.as_posix())
        ):
            continue
        deepest = _deepest_owners(path.as_posix(), packages)
        pkg = deepest[0][0] if len(deepest) == 1 else ROOT_PKG
        if _is_web_marker(
            root,
            path,
            ui_paths,
            commit,
            swift_resources_exempt=has_swift and exempt_swift_resources,
            strict_html=not exempt_swift_resources,
            pkg=pkg,
        ):
            return False
        if not has_native and _is_native_marker(root, path, commit):
            has_native = True
    return has_native


def _resolve_heads(
    root: Path,
    head: str | Sequence[str] | None,
) -> list[str | None] | None:
    in_git = (root / ".git").exists()
    if head is None or isinstance(head, str):
        commit = _commit_if_present(root, head)
        return None if head is not None and in_git and commit is None else [commit]
    unique = list(dict.fromkeys(head))
    if not unique:
        return None
    if not in_git:
        return [None]
    commits = [_commit_if_present(root, item) for item in unique]
    if commits[0] is None:
        return None
    return [commit for commit in commits if commit is not None]


def _swift_owners(
    visible: list[str],
    packages: list[tuple[PurePosixPath, str]],
) -> set[PurePosixPath]:
    found = {
        pkg
        for name in visible
        for pkg, lang in _deepest_owners(name, packages)
        if lang == "swift"
    }
    if not found and any(
        name.endswith(".swift") and not _deepest_owners(name, packages)
        for name in visible
    ):
        return {ROOT_PKG}
    return found


def _commit_is_native(
    visible: list[str],
    others: list[str],
    root: Path,
    commit: str | None,
    *,
    verify_native: bool = False,
) -> bool:
    packages, ui_paths = _gate_ui_context(root, commit)
    if any(_in_flutter_web(name, packages) for name in visible):
        return False
    exempt = not verify_native
    swift_pkgs = _swift_owners(visible, packages)
    if swift_pkgs and _swift_pkg_has_web_marker(
        root, swift_pkgs, packages, ui_paths, commit, exempt_resources=exempt
    ):
        return False
    if not others:
        return True
    flags = [_asset_is_native(name, packages) for name in others]
    if any(flag is False for flag in flags):
        return False
    if all(flag is True for flag in flags):
        return True
    return _repo_is_native_only(
        root, packages, ui_paths, commit, exempt_swift_resources=exempt
    )


def _is_native_asset_path(name: str, asset_suffixes: frozenset[str]) -> bool:
    path = PurePosixPath(name)
    suffix = path.suffix.lower()
    if suffix in WEB_BLOCKED_SUFFIXES:
        return False
    if suffix in asset_suffixes:
        return True
    return any(
        part.lower().endswith(NATIVE_BUNDLE_DIR_SUFFIXES) for part in path.parts[:-1]
    )


def native_visible_set(
    visible: list[str],
    root: Path | None,
    native_suffixes: tuple[str, ...],
    asset_suffixes: frozenset[str],
    head: str | Sequence[str] | None = None,
    *,
    verify_native: bool = False,
) -> bool:
    """True when visible changes are native Dart/Swift files or assets owned by native packages."""
    if not visible:
        return False
    if not all(
        name.endswith(native_suffixes) or _is_native_asset_path(name, asset_suffixes)
        for name in visible
    ):
        return False
    others = (
        list(visible)
        if verify_native
        else [name for name in visible if not name.endswith(native_suffixes)]
    )
    if root is None:
        if verify_native:
            return False
        return (not others) or any(name.endswith(native_suffixes) for name in visible)
    commits = _resolve_heads(root, head)
    if commits is None:
        return False
    return all(
        _commit_is_native(visible, others, root, commit, verify_native=verify_native)
        for commit in commits
    )


def guideline_problem(root: Path, visible: list[str]) -> str | None:
    """Each changed Flutter screen file has a widget test that imports it and checks the four accessibility guidelines."""
    from flutter_screens import flutter_packages, screen_files

    screens = [name for name in screen_files(root, visible) if name.endswith(".dart")]
    packages = flutter_packages(root)
    for screen in screens:
        base = next(item for item in packages if screen.startswith(f"{item}lib/"))
        inside = screen.removeprefix(f"{base}lib/")
        tests = [
            path.read_text(errors="replace")
            for path in sorted((root / base / "test").rglob("*_test.dart"))
        ]
        covering = [
            text for text in tests if inside in text and "meetsGuideline" in text
        ]
        if not covering:
            return f"the Flutter screen {screen} changed, but no widget test imports it and calls meetsGuideline; add one"
        for guideline in GUIDELINES:
            if not any(guideline in text for text in covering):
                return f"the widget test for {screen} does not check {guideline}; add it with meetsGuideline"
    return None


_RETRY_NATIVE_HEADS: ContextVar[tuple[str, ...]] = ContextVar(
    "_RETRY_NATIVE_HEADS", default=()
)


def native_heads(head: str) -> str | tuple[str, ...]:
    extra = _RETRY_NATIVE_HEADS.get()
    return (head, *extra) if extra else head


@contextmanager
def retry_native_heads(
    commit: str, pull_head: str, merged: str | None
) -> Generator[None]:
    extra = (
        () if commit == pull_head else tuple(ref for ref in (merged, pull_head) if ref)
    )
    token = _RETRY_NATIVE_HEADS.set(extra)
    try:
        yield
    finally:
        _RETRY_NATIVE_HEADS.reset(token)


def is_native(
    visible: list[str],
    root: Path | None = None,
    head: str | Sequence[str] | None = None,
    *,
    verify_native: bool = False,
) -> bool:
    return native_visible_set(
        visible,
        root,
        NATIVE,
        ASSETS | NATIVE_ASSET_EXTRAS,
        head,
        verify_native=verify_native,
    )


def _record_origins(
    root: Path, record: dict[str, object], digests: set[str]
) -> list[str]:
    from look_records import legacy_carried_heads

    images = record.get("images")
    matched = [
        item
        for item in (images if isinstance(images, list) else ())
        if isinstance(item, dict) and item.get("sha256") in digests
    ]
    found = [
        value
        for value in (record.get("carried_from"), record.get("head"))
        if isinstance(value, str) and value
    ]
    legacy: list[tuple[str, str, object]] = []
    for item in matched:
        if isinstance(heads := item.get("carried_heads"), list):
            found.extend(v for v in heads if isinstance(v, str) and v)
        elif isinstance(value := item.get("carried_from"), str) and value:
            found.append(value)
            legacy.append((value, str(item["sha256"]), item.get("read_at")))
    if legacy:
        found.extend(legacy_carried_heads(root, legacy))
    return list(dict.fromkeys(found))


def _origin_is_native(
    visible: list[str],
    root: Path,
    origin: str,
    *,
    verify_native: bool = False,
) -> bool:
    if not is_native(visible, root, origin, verify_native=verify_native):
        return False
    commit = _commit_if_present(root, origin)
    if (root / ".git").exists() and commit is None:
        return False
    packages, ui_paths = _gate_ui_context(root, commit)
    return _repo_is_native_only(
        root, packages, ui_paths, commit, exempt_swift_resources=not verify_native
    )


def backing_record_is_web(
    root: Path,
    head: str,
    visible: list[str],
    digests: set[str],
    matches: Callable[[dict[str, object]], bool],
    *,
    verify_native: bool = False,
) -> bool:
    from look_records import records_for

    for record in records_for(root, head):
        if not matches(record):
            continue
        return any(
            origin != head
            and not _origin_is_native(
                visible, root, origin, verify_native=verify_native
            )
            for origin in _record_origins(root, record, digests)
        )
    return False
