"""Deno test switch-off scanners and isolated Biome typing-style validation."""

import re
from pathlib import Path, PurePosixPath

from deno_guards import DENO_SUFFIXES, is_deno_test_file
from source_scan import scanned_spans, unescape_js_string
from untrusted_input import CAST_RULE

DENO_TEST_CALL = re.compile(
    r"""\bDeno\s*(?:\??\.\s*test|(?:\?\.)?\s*\[\s*['"`]test['"`]\s*\])\s*(?:\?\.\s*)?\("""
)
DENO_BDD_TEST_CALL = re.compile(r"""(?<!\.)\b(?:it|describe|test)\s*(?:\?\.\s*)?\(""")
DENO_STEP_CALL = re.compile(
    r"""(?:\??\.\s*step|(?:\?\.)?\s*\[\s*['"`]step['"`]\s*\])\s*(?:\?\.\s*)?\("""
)
DENO_TEST_PROP_OFF = re.compile(
    r"""\bDeno\s*(?:\??\.\s*test|(?:\?\.)?\s*\[\s*['"`]test['"`]\s*\])\s*"""
    r"""(?:\??\.\s*(?:ignore|only)|(?:\?\.)?\s*\[\s*['"`](?:ignore|only)['"`]\s*\])\s*(?:\?\.\s*)?\("""
)
DENO_TEST_OPT_OFF = re.compile(
    r"""(?:\b(?:skip|ignore|only)|(?:\[\s*)?['"`](?:skip|ignore|only)['"`](?:\s*\])?)\s*:(?=\s*(?!false\b|undefined\b|null\b|0\b)\S)"""
)
DENO_BRACKET_TEST_KEYS = frozenset({"test", "step", "ignore", "only"})
DENO_NORMALIZED_KEYS = frozenset({"test", "step", "skip", "ignore", "only"})
JS_IDENT_UNICODE = re.compile(r"\\u(?:\{([0-9A-Fa-f]+)\}|([0-9A-Fa-f]{4}))")
DENO_ISOLATED_BIOME_JSON = (
    '{"root": true, "vcs": {"enabled": false}, "files": {"maxSize": 104857600}}\n'
)


def _blank_span(buf: list[str], start: int, end: int) -> None:
    for pos in range(start, end):
        if buf[pos] != "\n":
            buf[pos] = " "


def _is_preserved_literal(
    text: str, no_comments: list[str], start: int, end: int
) -> bool:
    length = len(no_comments)
    cursor = end
    while cursor < length and no_comments[cursor] in " \t\r\n":
        cursor += 1
    if cursor < length and no_comments[cursor] == "]":
        after = cursor + 1
        while after < length and no_comments[after] in " \t\r\n":
            after += 1
        if after < length and no_comments[after] == ":":
            return True
        before = start - 1
        while before >= 0 and no_comments[before] in " \t\r\n":
            before -= 1
        if before >= 0 and no_comments[before] == "[":
            inner = text[start + 1 : end - 1] if end >= start + 2 else ""
            return unescape_js_string(inner) in DENO_BRACKET_TEST_KEYS
        return False
    return cursor < length and no_comments[cursor] == ":"


def _decode_ident_unicode(text: str) -> str:
    if "\\u" not in text:
        return text

    def repl(match: re.Match[str]) -> str:
        code = int(match.group(1) or match.group(2), 16)
        if 0 <= code <= 0x10FFFF:
            ch = chr(code)
            if ch != "\n":
                return ch
        return match.group(0)

    return JS_IDENT_UNICODE.sub(repl, text)


def _normalize_preserved_literal(
    text: str, out: list[str], start: int, end: int
) -> None:
    raw = text[start:end]
    if "\\" not in raw or end < start + 2:
        return
    quote = raw[0]
    decoded = unescape_js_string(raw[1:-1])
    if decoded not in DENO_NORMALIZED_KEYS:
        return
    newlines = raw.count("\n")
    out[start] = f"{quote}{decoded}{quote}" + ("\n" * newlines)
    for pos in range(start + 1, end):
        out[pos] = ""


def _mask_non_key_literals(text: str, suffix: str) -> str:
    spans = scanned_spans(text, suffix)
    no_comments = list(text)
    for is_comment, start, end, _ in spans:
        if is_comment:
            _blank_span(no_comments, start, end)
    out = list(no_comments)
    for is_comment, start, end, _ in spans:
        if is_comment:
            continue
        if _is_preserved_literal(text, no_comments, start, end):
            _normalize_preserved_literal(text, out, start, end)
        else:
            _blank_span(out, start, end)
    return _decode_ident_unicode("".join(out))


def has_deno_test_call(path: Path) -> bool:
    """True when a JS/TS file invokes Deno.test(...) or Deno['test'](...) outside comments and strings."""
    if path.suffix not in DENO_SUFFIXES or not path.is_file():
        return False
    raw = path.read_text(errors="replace")
    if "Deno" not in raw and "\\u" not in raw:
        return False
    masked = _mask_non_key_literals(raw, path.suffix)
    return (
        DENO_TEST_CALL.search(masked) is not None
        or DENO_TEST_PROP_OFF.search(masked) is not None
    )


def _scan_deno_test_call(masked: str, start: int) -> list[tuple[int, str]]:
    blocks: list[tuple[int, str]] = []
    idx, paren, brace, last = start, 1, 0, "("
    opt_start: int | None = None
    buf: list[str] = []
    while idx < len(masked) and paren > 0:
        ch = masked[idx]
        if ch == "{":
            if paren == 1 and brace == 0 and last in "(,":
                opt_start, buf = idx, ["{"]
            elif opt_start is not None:
                buf.append(" ")
            brace += 1
        elif ch == "}":
            brace = max(0, brace - 1)
            if opt_start is not None:
                closing = paren == 1 and brace == 0
                buf.append("}" if closing else " ")
                if closing:
                    blocks.append((opt_start, "".join(buf)))
                    opt_start = None
        else:
            paren += (ch == "(") - (ch == ")")
            if opt_start is not None:
                buf.append(ch if (paren == 1 and brace == 1) or ch == "\n" else " ")
        if ch not in " \t\r\n":
            last = ch
        idx += 1
    return blocks


def _scan_opt_calls(
    masked: str,
    pattern: re.Pattern[str],
    name: str,
    verb: str,
    added_lines: set[int],
) -> list[str]:
    found: list[str] = []
    for call in pattern.finditer(masked):
        for base_offset, block in _scan_deno_test_call(masked, call.end()):
            base_line = masked.count("\n", 0, base_offset) + 1
            for match in DENO_TEST_OPT_OFF.finditer(block):
                start_line = base_line + block.count("\n", 0, match.start())
                end_line = start_line + match.group(0).count("\n")
                if any(line in added_lines for line in range(start_line, end_line + 1)):
                    found.append(
                        f"{name}:{start_line} {verb} {' '.join(match.group(0).split())!r}"
                    )
    return found


def _in_deno_package(root: Path, target: Path) -> bool:
    root_res = root.resolve()
    folder = target.resolve().parent
    while True:
        if (folder / "package.json").is_file():
            return False
        if (folder / "deno.json").is_file() or (folder / "deno.jsonc").is_file():
            return True
        if folder == root_res or folder.parent == folder:
            return False
        folder = folder.parent


def dedup_switch_offs(base: list[str], extra: list[str]) -> list[str]:
    seen = {hit.split(" ", 1)[0] for hit in base}
    return [hit for hit in extra if hit.split(" ", 1)[0] not in seen]


def deno_test_switch_offs(
    root: Path, name: str, added: list[tuple[int, str]], verb: str
) -> list[str]:
    """Catch skip/ignore/only options on Deno.test(...), t.step(...), and Deno BDD calls across any key form or escape."""
    suffix = Path(name).suffix
    if suffix not in DENO_SUFFIXES:
        return []
    target = root / name
    if not target.is_file():
        return []
    raw = target.read_text(errors="replace")
    in_deno = _in_deno_package(root, target)
    has_deno_hint = "Deno" in raw or "@std/testing" in raw or "\\u" in raw
    if not in_deno and not has_deno_hint:
        return []
    masked = _mask_non_key_literals(raw, suffix)
    added_lines = {number for number, _ in added}
    found: list[str] = []
    for prop in DENO_TEST_PROP_OFF.finditer(masked):
        start_line = masked.count("\n", 0, prop.start()) + 1
        end_line = start_line + prop.group(0).count("\n")
        if any(line in added_lines for line in range(start_line, end_line + 1)):
            found.append(
                f"{name}:{start_line} {verb} {' '.join(prop.group(0).split())!r}"
            )
    found.extend(_scan_opt_calls(masked, DENO_TEST_CALL, name, verb, added_lines))
    deno_test_ctx = (
        DENO_TEST_CALL.search(masked) is not None
        or "TestContext" in masked
        or (in_deno and is_deno_test_file(PurePosixPath(name)))
        or "@std/testing" in raw
    )
    if deno_test_ctx:
        found.extend(_scan_opt_calls(masked, DENO_STEP_CALL, name, verb, added_lines))
        found.extend(
            _scan_opt_calls(masked, DENO_BDD_TEST_CALL, name, verb, added_lines)
        )
    return found


def _collect_mapping_specs(
    map_cfg: dict[str, object],
    locked: dict[str, str],
    seen: list[tuple[str, str]],
    seen_set: set[tuple[str, str]],
) -> None:
    from deno_setup import _add_inline_spec

    mappings: list[object] = [map_cfg.get("imports")]
    scopes = map_cfg.get("scopes")
    if isinstance(scopes, dict):
        mappings.extend(scopes.values())
    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        for val in mapping.values():
            if isinstance(val, str) and val.startswith(("npm:", "jsr:")):
                _add_inline_spec(val, locked, seen, seen_set)


def deno_manifest_specs(
    directory: Path, *, external_only: bool = False
) -> list[tuple[str, str]]:
    """Return distinct (canonical npm/jsr package, current version) pairs from deno.json or external import maps."""
    from deno_setup import (
        _config_import_maps,
        _lock_specifiers,
        _workspace_member_manifests,
        deno_manifest,
        read_deno_config,
    )

    locked = _lock_specifiers(directory)
    seen: list[tuple[str, str]] = []
    seen_set: set[tuple[str, str]] = set()
    manifest = deno_manifest(directory)
    if manifest is None:
        return seen
    for current in (manifest, *_workspace_member_manifests(directory)):
        try:
            cfg = read_deno_config(current)
        except (OSError, ValueError, TypeError):
            continue
        if external_only and (
            isinstance(cfg.get("imports"), dict) or isinstance(cfg.get("scopes"), dict)
        ):
            continue
        sources, _ = _config_import_maps(current.parent, cfg)
        for _, map_cfg in sources:
            _collect_mapping_specs(map_cfg, locked, seen, seen_set)
    return seen


def deno_freshness_step_text(
    directory: Path, command: list[str], stale: list[tuple[str, str, str]]
) -> str:
    """Return an accurate repair instruction covering manifest, external import-map, and inline Deno dependencies."""
    from deno_setup import (
        _entrypoint_args_hint,
        deno_inline_specs,
        deno_update_filters,
        inline_external_files,
    )

    names_list = list(dict.fromkeys(name for name, _, _ in stale))
    inline_pkgs = {pkg for pkg, _ in deno_inline_specs(directory)}
    map_pkgs = {pkg for pkg, _ in deno_manifest_specs(directory, external_only=True)}
    manifest_filters = list(
        dict.fromkeys(
            alias
            for name in names_list
            for alias in deno_update_filters(directory, [name])
        )
    )
    stale_maps = [name for name in names_list if name in map_pkgs]
    stale_inline = [name for name in names_list if name in inline_pkgs]
    recursive = "-r " if "-r" in command or "--recursive" in command else ""
    parts: list[str] = []
    if manifest_filters:
        joined = " ".join(manifest_filters)
        parts.append(
            f"Run `deno update {recursive}--latest --min-dep-age=P2D {joined}`"
        )
    if stale_maps:
        parts.append(
            "update pinned specifier(s) in external import map for "
            f"{', '.join(stale_maps)} and run `deno install --lockfile-only`"
        )
    if stale_inline:
        entry_hint = _entrypoint_args_hint(inline_external_files(directory))
        parts.append(
            "update inline specifier(s) in source files for "
            f"{', '.join(stale_inline)} and run `deno install --lockfile-only{entry_hint}`"
        )
    if not parts:
        parts.append(f"Run `deno update {recursive}--latest --min-dep-age=P2D`")
    joined_steps = "; and ".join(parts)
    return f"{joined_steps[0].upper()}{joined_steps[1:]} in a separate PR first (baseline repair)."


IGNORED_FN_DIRS = frozenset(
    ("node_modules", ".git", ".deno", "vendor", "dist", "build", "coverage")
)


def _unowned_shared_message(
    rel_fn: str, rel: str, fn_dirs: list[Path], has_pkg_json: bool
) -> str:
    members = ", ".join(f'"./{folder.name}"' for folder in fn_dirs)
    if has_pkg_json:
        return (
            f"{rel_fn} contains unowned Deno source {rel} alongside per-function "
            f"deno.json manifests and a shadowing {rel_fn}/package.json; add a "
            f"deno.json inside its subfolder or remove {rel_fn}/package.json and "
            f'add {rel_fn}/deno.json with "workspace": [{members}]'
        )
    return (
        f"{rel_fn} contains unowned shared Deno source {rel} alongside per-function "
        f'deno.json manifests; add {rel_fn}/deno.json with "workspace": [{members}] '
        "so Hard Eng checks shared code under Deno"
    )


def _reject_unowned_in_dir(
    fn_root: Path, manifests: list[Path], manifest_dirs: set[Path], root: Path
) -> None:
    if not fn_root.is_dir() or fn_root.resolve() in manifest_dirs:
        return
    fn_dirs = sorted(
        {
            m.parent.resolve()
            for m in manifests
            if m.name in {"deno.json", "deno.jsonc"}
            and m.parent.resolve().parent == fn_root.resolve()
        }
    )
    if not fn_dirs:
        return
    local_dirs = {d for d in manifest_dirs if d.is_relative_to(fn_root.resolve())}
    has_pkg_json = (fn_root / "package.json").is_file()
    for item in sorted(fn_root.rglob("*")):
        if not item.is_file() or item.suffix not in DENO_SUFFIXES:
            continue
        rel_parts = item.relative_to(fn_root).parts
        if IGNORED_FN_DIRS & set(rel_parts) or (has_pkg_json and len(rel_parts) == 1):
            continue
        res = item.resolve()
        if any(res.is_relative_to(folder) for folder in local_dirs):
            continue
        rel = item.relative_to(root).as_posix()
        rel_fn = fn_root.relative_to(root.resolve()).as_posix()
        raise ValueError(_unowned_shared_message(rel_fn, rel, fn_dirs, has_pkg_json))


def reject_unowned_supabase_shared(manifests: list[Path], root: Path | None) -> None:
    """Refuse supabase/functions/<fn>/deno.json + sibling unowned _shared TS/JS files at any depth without a workspace manifest."""
    if root is None:
        return
    manifest_dirs = {
        m.parent.resolve()
        for m in manifests
        if m.name in {"deno.json", "deno.jsonc"}
        and not (m.parent / "package.json").is_file()
    }
    fn_roots = sorted(
        {
            m.parent.resolve().parent
            for m in manifests
            if m.name in {"deno.json", "deno.jsonc"}
            and m.parent.resolve().parent.name == "functions"
            and m.parent.resolve().parent.parent.name == "supabase"
        }
    )
    for fn_root in fn_roots:
        _reject_unowned_in_dir(fn_root, manifests, manifest_dirs, root)


DENO_SHELL_CMD = re.compile(
    r"(?:^|[;&|]\s*)(?:env\s+(?:\w+=\S+\s+)*)?(?:\S*/)?deno(?:\s|$)"
)


def wrapped_deno_command(command: list[str], directory: Path | None) -> bool:
    """True when a shell wrapper or package.json script invokes `deno` indirectly."""
    if not command:
        return False
    exe = Path(command[0]).name
    if exe in {"sh", "bash", "zsh", "dash"} and "-c" in command[1:]:
        idx = command.index("-c")
        if idx + 1 < len(command) and DENO_SHELL_CMD.search(command[idx + 1]):
            return True
    if exe == "env":
        rest = [a for a in command[1:] if not a.startswith("-") and "=" not in a]
        if rest and Path(rest[0]).name == "deno":
            return True
    if directory is not None and exe in {"bun", "npm", "pnpm", "yarn"}:
        from project_setup import package_script_arguments

        try:
            expanded = package_script_arguments(command, directory)
        except (ValueError, TypeError, OSError):
            return False
        if (
            expanded != command
            and expanded
            and (
                Path(expanded[0]).name == "deno" or wrapped_deno_command(expanded, None)
            )
        ):
            return True
    return False


def validate_deno_biome_typing(command: list[str]) -> None:
    """Require a direct bare `biome lint` gate enforcing noUnsafeTypeAssertion across the whole Deno package."""
    if not command or command[0] != "biome" or command[1:2] != ["lint"]:
        actual = command[0] if command else ""
        raise ValueError(
            f"HE-NO-SWITCH-OFF: Deno typing-style gate must invoke `biome lint` directly instead of {actual!r}"
        )
    args = command[2:]
    if CAST_RULE not in args:
        raise ValueError(
            f"HE-NO-SWITCH-OFF: Deno typing-style gate must pass {CAST_RULE}"
        )
    if "--error-on-warnings" not in args:
        raise ValueError(
            "HE-NO-SWITCH-OFF: Deno typing-style gate must pass --error-on-warnings"
        )
    if "." not in args:
        raise ValueError(
            "HE-NO-SWITCH-OFF: Deno typing-style gate must target `.` to check the whole package"
        )
    for arg in args:
        if arg not in {".", "--error-on-warnings"} and not arg.startswith("--only="):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: Deno typing-style gate cannot pass {arg!r}"
            )


def deno_isolated_biome_config() -> Path:
    """Return a clean Biome config directory so parent biome.json excludes cannot hide Deno type casts."""
    from tool_setup import temporary_root

    cfg_dir = temporary_root() / "hard-eng-deno-biome"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = cfg_dir / "biome.json"
    if (
        not cfg_file.is_file()
        or cfg_file.read_text(encoding="utf-8") != DENO_ISOLATED_BIOME_JSON
    ):
        cfg_file.write_text(DENO_ISOLATED_BIOME_JSON, encoding="utf-8")
    return cfg_dir


def deno_positional_targets(subcommand: str, flags: list[str]) -> list[str]:
    from deno_guards import DENO_SUBCOMMAND_VALUE_FLAGS

    value_flags = DENO_SUBCOMMAND_VALUE_FLAGS.get(subcommand, frozenset())
    targets: list[str] = []
    skip_next = False
    for argument in flags:
        if skip_next:
            skip_next = False
            continue
        if argument == "--":
            break
        if argument.startswith("-"):
            if "=" not in argument and argument in value_flags:
                skip_next = True
            continue
        targets.append(argument)
    return targets


def validate_deno_flag_list(subcommand: str, flags: list[str]) -> None:
    from deno_guards import DENO_ALLOWED_FLAGS, DENO_SUBCOMMAND_VALUE_FLAGS

    allowed = DENO_ALLOWED_FLAGS.get(subcommand)
    if allowed is None:
        return
    value_flags = DENO_SUBCOMMAND_VALUE_FLAGS.get(subcommand, frozenset())
    index = 0
    while index < len(flags):
        argument = flags[index]
        if argument == "--":
            if subcommand != "test":
                raise ValueError(
                    f"HE-NO-SWITCH-OFF: `deno {subcommand}` cannot pass `--`"
                )
            break
        if not argument.startswith("-"):
            index += 1
            continue
        flag, has_eq, value = argument.partition("=")
        if flag not in allowed and not (
            subcommand in {"check", "test", "lint", "fmt", "install"}
            and flag.startswith("--unstable-")
            and len(flag) > len("--unstable-")
        ):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: `deno {subcommand}` cannot pass {flag}"
            )
        if (
            flag in {"--frozen", "--frozen-lockfile"}
            and has_eq
            and value.lower() == "false"
        ):
            raise ValueError(
                f"HE-NO-SWITCH-OFF: `deno {subcommand}` cannot disable frozen lockfile with {argument}"
            )
        if flag == "--rules-tags":
            tag_value = (
                value
                if has_eq
                else (flags[index + 1] if index + 1 < len(flags) else "")
            )
            tags = {tag.strip() for tag in tag_value.split(",") if tag.strip()}
            if "recommended" not in tags:
                raise ValueError(
                    "HE-NO-SWITCH-OFF: `deno lint --rules-tags` must include 'recommended'"
                )
        index += 2 if not has_eq and flag in value_flags else 1


def deno_entrypoints(flags: list[str]) -> list[str]:
    entries: list[str] = []
    index = 0
    while index < len(flags):
        arg = flags[index]
        if arg == "--":
            break
        if arg == "--entrypoint" and index + 1 < len(flags):
            entries.append(flags[index + 1])
            index += 2
        elif arg.startswith("--entrypoint="):
            entries.append(arg.removeprefix("--entrypoint="))
            index += 1
        else:
            index += 1
    return entries


def active_deno_flags(flags: list[str]) -> list[str]:
    return flags[: flags.index("--")] if "--" in flags else flags


def reject_deno_test_targets(command: list[str], arguments: list[str]) -> None:
    from gate_config import performance_suites

    tail = arguments[2:] if arguments[:2] == ["deno", "test"] else arguments
    try:
        validate_deno_flag_list("test", tail)
    except ValueError as error:
        raise ValueError(
            f"Focused test selection is not allowed in the full-suite gate: {error}"
        ) from error
    if performance_suites(command):
        return
    if targets := deno_positional_targets("test", tail):
        raise ValueError(
            f"Focused test selection is not allowed in the full-suite gate: {targets[0]}"
        )
