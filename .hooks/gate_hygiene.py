"""Deterministic anti-waste hygiene checks for hard-eng.gates.json."""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gate_config import Gate, GateConfig, Group, JsonObject

JS_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
BUNX_PASSTHROUGH_FLAGS = frozenset({"--bun", "--no-install", "--verbose", "--silent"})
TYPECHECK_PROJECT_FLAGS = frozenset({"-p", "--project", "-b", "--build"})
WORKSPACE_SERVICE_ROLES = frozenset({"lockfiles", "vulnerabilities", "freshness"})
OSV_VALUE_FLAGS = frozenset(
    {
        "--format",
        "--output-file",
        "--output",
        "--config",
        "--call-analysis",
        "--verbosity",
        "--sbom",
        "--docker",
        "--oci",
        "--ignore-file",
        "--gitter",
    }
)


def _cached_scripts(
    directory: Path, cache: dict[Path, dict[str, object]]
) -> dict[str, object]:
    resolved = directory.resolve()
    if resolved not in cache:
        from project_setup import project_scripts

        cache[resolved] = project_scripts(resolved)
    return cache[resolved]


def _unwrap_bunx_flags(args: Sequence[str], start: int) -> list[str]:
    index = start
    while index < len(args) and args[index] in BUNX_PASSTHROUGH_FLAGS:
        index += 1
    if index < len(args) and not args[index].startswith("-"):
        return list(args[index:])
    return list(args)


def _unwrap_js_runner(command: Sequence[str]) -> list[str]:
    args = list(command)
    if not args:
        return args
    head = Path(args[0]).name
    if head == "bunx":
        return _unwrap_bunx_flags(args, 1)
    if head == "bun" and args[1:2] == ["x"]:
        return _unwrap_bunx_flags(args, 2)
    if len(args) >= 2 and head in {"npx", "pnpx"} and not args[1].startswith("-"):
        return args[1:]
    return args


def bun_tsc_arg_start(command: Sequence[str]) -> int | None:
    """Return the index after bare `tsc`/`tsgo` (directly or via Bun `bunx`/`bun x`), else None."""
    if not command or Path(command[0]).name in {"npx", "pnpx"}:
        return None
    unwrapped = _unwrap_js_runner(command)
    if not unwrapped or unwrapped[0] not in {"tsc", "tsgo"}:
        return None
    return len(command) - len(unwrapped) + 1


def _has_enabled_flag(args: Sequence[str], flag: str) -> bool:
    lower = flag.lower()
    for index, arg in enumerate(args[1:], 1):
        item = arg.lower()
        if item == f"{lower}=true":
            return True
        if item == lower and (
            index + 1 >= len(args) or args[index + 1].lower() != "false"
        ):
            return True
    return False


def _without_skip_lib_check(args: Sequence[str]) -> list[str]:
    kept: list[str] = []
    index = 0
    while index < len(args):
        lower = args[index].lower()
        if lower == "--skiplibcheck=true":
            index += 1
            continue
        if lower == "--skiplibcheck":
            if index + 1 < len(args) and args[index + 1].lower() == "true":
                index += 2
                continue
            if index + 1 < len(args) and args[index + 1].lower() == "false":
                kept.extend(args[index : index + 2])
                index += 2
                continue
            index += 1
            continue
        kept.append(args[index])
        index += 1
    return kept


def is_default_strict_typecheck(command: Sequence[str]) -> bool:
    """True when command runs strict tsc/tsgo against the package's default tsconfig."""
    args = _unwrap_js_runner(command)
    if not args or args[0] not in {"tsc", "tsgo"}:
        return False
    if any(arg.split("=", 1)[0] in TYPECHECK_PROJECT_FLAGS for arg in args[1:]):
        return False
    return _has_enabled_flag(args, "--strict")


def is_plain_tsc_no_emit(command: Sequence[str]) -> bool:
    """True when command is plain `tsc --noEmit` (optionally with `--skipLibCheck`)."""
    args = _unwrap_js_runner(command)
    if not args or args[0] != "tsc":
        return False
    return _without_skip_lib_check(args[1:]) == ["--noEmit"]


def typecheck_subsumed(types_cmd: Sequence[str], project_cmd: Sequence[str]) -> bool:
    """True when a strict default-tsconfig `types` gate fully covers a plain `project-typecheck` gate."""
    if not (
        is_default_strict_typecheck(types_cmd) and is_plain_tsc_no_emit(project_cmd)
    ):
        return False
    types_args = _unwrap_js_runner(types_cmd)
    project_args = _unwrap_js_runner(project_cmd)
    return not _has_enabled_flag(types_args, "--skipLibCheck") or _has_enabled_flag(
        project_args, "--skipLibCheck"
    )


def native_typecheck_subsumed(scripts: JsonObject, checks: list[Gate]) -> bool:
    """A plain `tsc --noEmit` script repeats the native strict check on the same tsconfig."""
    raw = scripts.get("typecheck")
    if not isinstance(raw, str):
        return False
    try:
        words = shlex.split(raw)
    except ValueError:
        return False
    return not {"pretypecheck", "posttypecheck"} & scripts.keys() and any(
        gate.get("role") == "types" and typecheck_subsumed(gate["command"], words)
        for gate in checks
    )


def _resolve_script_call(
    args: list[str], scripts: dict[str, object]
) -> tuple[list[str], str, list[str]] | None:
    from command_words import PACKAGE_COMMANDS

    head = Path(args[0]).name
    if len(args) > 2 and args[1] in {"run", "run-script"}:
        if args[2].startswith("-"):
            return None
        canonical = [args[0], "run", *args[2:]]
        return canonical, canonical[2], canonical[3:]
    if (
        head in {"pnpm", "yarn", "bun"}
        and len(args) > 1
        and not args[1].startswith("-")
        and args[1] not in PACKAGE_COMMANDS
        and args[1] in scripts
    ):
        canonical = [args[0], "run", *args[1:]]
        return canonical, canonical[2], canonical[3:]
    return None


def _expand_script_step(
    args: list[str],
    cwd: Path,
    scripts_cache: dict[Path, dict[str, object]],
    seen_scripts: set[tuple[Path, str]],
) -> tuple[list[str], Path, bool]:
    from project_setup import package_directory

    try:
        args, cwd = package_directory(args, cwd)
    except ValueError:
        return args, cwd, False
    scripts = _cached_scripts(cwd, scripts_cache)
    resolved = _resolve_script_call(args, scripts)
    if resolved is None:
        return args, cwd, False
    args, script_name, tail = resolved
    body = scripts.get(script_name)
    if not isinstance(body, str) or (
        {f"pre{script_name}", f"post{script_name}"} & scripts.keys()
    ):
        return args, cwd, False
    identity = (cwd, script_name)
    if identity in seen_scripts:
        return args, cwd, False
    seen_scripts.add(identity)
    try:
        expanded = shlex.split(body)
    except ValueError:
        return args, cwd, False
    return ([*expanded, *tail], cwd, True) if expanded else (args, cwd, False)


def _normalize_launcher(args: list[str]) -> list[str]:
    if not args:
        return args
    head = Path(args[0]).name
    if head == "bun" and len(args) > 2 and args[1] == "x":
        return ["bunx", *args[2:]]
    if head == "pnpm" and len(args) > 2 and args[1] == "dlx":
        return ["pnpx", *args[2:]]
    if head == "npm" and len(args) > 2 and args[1] == "exec":
        rest = args[3:] if args[2] == "--" else args[2:]
        if rest and not rest[0].startswith("-"):
            return ["npx", *rest]
    return args


def normalize_gate_command(
    command: Sequence[str],
    directory: Path,
    scripts_cache: dict[Path, dict[str, object]],
) -> tuple[Path, tuple[str, ...]]:
    """Resolve `(resolved_cwd, normalized_command)` for equivalent launchers and hook-free JS scripts."""
    args = list(command)
    cwd = directory.resolve()
    seen_scripts: set[tuple[Path, str]] = set()
    while args:
        head = Path(args[0]).name
        if head in JS_MANAGERS:
            args, cwd, expanded = _expand_script_step(
                args, cwd, scripts_cache, seen_scripts
            )
            if expanded:
                continue
        normalized = _normalize_launcher(args)
        if normalized == args:
            break
        args = normalized
    return cwd, tuple(args)


def _check_duplicate_names(groups: list[tuple[str, Path, list[Gate]]]) -> None:
    for label, _, checks in groups:
        seen: set[str] = set()
        for gate in checks:
            name = gate.get("name") if isinstance(gate, dict) else None
            if not isinstance(name, str):
                continue
            normalized = name.strip()
            if normalized in seen:
                raise ValueError(
                    f"{label}: duplicate gate name `{normalized}`; give each gate in a group a unique name or remove the duplicate"
                )
            seen.add(normalized)


def _check_duplicate_commands(
    groups: list[tuple[str, Path, list[Gate]]],
    scripts_cache: dict[Path, dict[str, object]],
) -> dict[tuple[int, int], tuple[Path, tuple[str, ...]]]:
    normalized_by_gate: dict[tuple[int, int], tuple[Path, tuple[str, ...]]] = {}
    seen: dict[tuple[Path, tuple[str, ...]], tuple[str, str]] = {}
    for group_idx, (label, base_dir, checks) in enumerate(groups):
        for gate_idx, gate in enumerate(checks):
            command = gate.get("command") if isinstance(gate, dict) else None
            if not isinstance(command, list) or not command:
                continue
            key = normalize_gate_command(command, base_dir, scripts_cache)
            normalized_by_gate[(group_idx, gate_idx)] = key
            name = gate.get("name", "")
            if key in seen:
                first_group, first_name = seen[key]
                rendered = " ".join(key[1])
                raise ValueError(
                    f"{label}: gate `{name}` duplicates `{first_group}/{first_name}` (`{rendered}`); remove one redundant gate"
                )
            seen[key] = (label, name)
    return normalized_by_gate


def _check_group_subsumed_typecheck(
    group_idx: int,
    group: Group,
    normalized_by_gate: dict[tuple[int, int], tuple[Path, tuple[str, ...]]],
) -> None:
    strict_types: dict[Path, list[tuple[str, tuple[str, ...]]]] = {}
    for gate_idx, gate in enumerate(group["checks"]):
        if gate.get("role") != "types":
            continue
        resolved = normalized_by_gate.get((group_idx, gate_idx))
        if resolved and is_default_strict_typecheck(resolved[1]):
            strict_types.setdefault(resolved[0], []).append(
                (gate.get("name", "types"), resolved[1])
            )
    if not strict_types:
        return
    for gate_idx, gate in enumerate(group["checks"]):
        if gate.get("role") != "project-typecheck":
            continue
        resolved = normalized_by_gate.get((group_idx, gate_idx))
        if resolved is None or resolved[0] not in strict_types:
            continue
        for types_name, types_cmd in strict_types[resolved[0]]:
            if typecheck_subsumed(types_cmd, resolved[1]):
                raise ValueError(
                    f"{group['path']}: gate `{gate['name']}` runs plain `tsc --noEmit`, which is already subsumed by strict `{types_name}`; remove `{gate['name']}`"
                )


def _check_subsumed_typecheck(
    config: GateConfig,
    normalized_by_gate: dict[tuple[int, int], tuple[Path, tuple[str, ...]]],
) -> None:
    for group_idx, group in enumerate(config["packages"]):
        if group.get("language") == "javascript":
            _check_group_subsumed_typecheck(group_idx, group, normalized_by_gate)


def _standard_lockfile_tool(
    language: str, head: str, sub: str, sub2: tuple[str, ...]
) -> bool:
    if language == "javascript":
        return head in JS_MANAGERS and sub in {"install", "i", "ci"}
    if language == "python":
        return (head == "uv" and sub == "sync") or (
            head == "poetry" and sub in {"sync", "install"}
        )
    if language == "dart":
        return head in {"dart", "flutter"} and sub2 == ("pub", "get")
    return language == "deno" and head == "deno" and sub == "install"


def _standard_freshness_tool(
    language: str, head: str, sub: str, sub2: tuple[str, ...]
) -> bool:
    if language == "javascript":
        return head == "bun" and sub == "outdated"
    if language == "python":
        return (head == "uv" and sub == "tree") or (head == "poetry" and sub == "show")
    if language == "dart":
        return head in {"dart", "flutter"} and sub2 == ("pub", "outdated")
    return language == "deno" and head == "deno" and sub == "outdated"


def _standard_service_tool(language: str, role: str, command: Sequence[str]) -> bool:
    if not command:
        return False
    head = Path(command[0]).name.split("@", 1)[0]
    sub = command[1] if len(command) > 1 else ""
    sub2 = tuple(command[1:3])
    if role == "lockfiles":
        return _standard_lockfile_tool(language, head, sub, sub2)
    if role == "vulnerabilities":
        return head == "osv-scanner" or (
            language == "deno" and head == "deno" and sub == "audit"
        )
    if role == "freshness":
        return _standard_freshness_tool(language, head, sub, sub2)
    return False


def _parse_osv_lockfile_spec(spec: str, cwd: Path) -> Path:
    if ":" in spec:
        left, right = spec.split(":", 1)
        if len(left) > 1 and "/" not in left and "\\" not in left:
            spec = right
    return (cwd / spec).resolve()


def _parse_osv_recursive(command: Sequence[str], index: int) -> tuple[bool | None, int]:
    lower = command[index].lower()
    if lower in {"-r", "--recursive=true"}:
        return True, 1
    if lower == "--recursive=false":
        return False, 1
    if lower == "--recursive":
        if index + 1 < len(command) and command[index + 1].lower() in {"true", "false"}:
            return command[index + 1].lower() == "true", 2
        return True, 1
    return None, 0


def _osv_filter_flag(arg: str) -> tuple[bool, bool]:
    flag, has_eq, _ = arg.lower().partition("=")
    if flag in {"-c", "--config"} or (flag.startswith("--") and "exclude" in flag):
        return True, not has_eq
    return False, False


def _osv_targets(
    command: Sequence[str], cwd: Path
) -> tuple[set[Path], set[Path], bool, bool]:
    lockfiles: set[Path] = set()
    scan_dirs: set[Path] = set()
    recursive = False
    filtered = False
    index = 1
    while index < len(command) and command[index] in {"scan", "source"}:
        index += 1
    while index < len(command):
        arg = command[index]
        is_filter, takes_value = _osv_filter_flag(arg)
        if is_filter:
            filtered = True
            index += 2 if takes_value else 1
            continue
        rec_val, step = _parse_osv_recursive(command, index)
        if step:
            recursive = bool(rec_val)
            index += step
            continue
        if arg in {"--lockfile", "-L"} and index + 1 < len(command):
            lockfiles.add(_parse_osv_lockfile_spec(command[index + 1], cwd))
            index += 2
            continue
        if arg.startswith("--lockfile="):
            lockfiles.add(_parse_osv_lockfile_spec(arg.split("=", 1)[1], cwd))
        elif arg.startswith("-L") and len(arg) > 2:
            lockfiles.add(_parse_osv_lockfile_spec(arg[2:].lstrip("="), cwd))
        elif arg in OSV_VALUE_FLAGS:
            index += 2
            continue
        elif not arg.startswith("-"):
            scan_dirs.add((cwd / arg).resolve())
        index += 1
    return lockfiles, scan_dirs, recursive, filtered


def _osv_parent_covers_child(
    parent_cmd: Sequence[str],
    parent_cwd: Path,
    owner_dir: Path,
    child_cmd: Sequence[str],
    child_cwd: Path,
    child_dir: Path,
    lockfiles: tuple[str, ...],
) -> bool:
    p_locks, p_dirs, p_recursive, p_filtered = _osv_targets(parent_cmd, parent_cwd)
    c_locks, c_dirs, c_recursive, _ = _osv_targets(child_cmd, child_cwd)
    if p_filtered:
        p_dirs = set()
    ancestor_locks = {(owner_dir / name).resolve() for name in lockfiles}

    def dir_covers_lock(directory: Path, target: Path) -> bool:
        return target.parent == directory or (
            p_recursive and target.is_relative_to(directory)
        )

    def dir_covers_dir(parent_d: Path, child_d: Path) -> bool:
        return (
            child_d.is_relative_to(parent_d)
            if p_recursive
            else (not c_recursive and child_d == parent_d)
        )

    parent_has_ecosystem = bool(p_locks & ancestor_locks) or any(
        dir_covers_lock(directory, lock)
        for lock in ancestor_locks
        for directory in p_dirs
    )

    def covers_lock(target: Path) -> bool:
        if target in p_locks or any(dir_covers_lock(d, target) for d in p_dirs):
            return True
        return (
            target.parent == child_dir
            and target.name in lockfiles
            and not target.exists()
            and parent_has_ecosystem
        )

    if c_locks:
        return all(covers_lock(lock) for lock in c_locks) and all(
            any(dir_covers_dir(pd, directory) for pd in p_dirs) for directory in c_dirs
        )
    if not c_dirs:
        return False
    return all(
        any(dir_covers_dir(pd, directory) for pd in p_dirs) for directory in c_dirs
    )


def _parent_gate_covers_child(
    parent_cmd: Sequence[str],
    parent_cwd: Path,
    owner_dir: Path,
    child_cmd: Sequence[str],
    child_cwd: Path,
    child_dir: Path,
    language: str,
    role: str,
    lockfiles: tuple[str, ...],
) -> bool:
    if not _standard_service_tool(language, role, parent_cmd):
        return False
    if role == "lockfiles":
        return child_dir.is_relative_to(parent_cwd)
    if role == "freshness":
        if not child_dir.is_relative_to(parent_cwd):
            return False
        if language in {"javascript", "deno"}:
            return "-r" in parent_cmd or "--recursive" in parent_cmd
        return True
    p_head = Path(parent_cmd[0]).name.split("@", 1)[0]
    c_head = Path(child_cmd[0]).name.split("@", 1)[0]
    if p_head == "deno" and c_head == "deno":
        return child_dir.is_relative_to(parent_cwd)
    if p_head == "osv-scanner" and c_head == "osv-scanner":
        return _osv_parent_covers_child(
            parent_cmd,
            parent_cwd,
            owner_dir,
            child_cmd,
            child_cwd,
            child_dir,
            lockfiles,
        )
    return False


def _ancestor_gates_for_role(
    parent_idx: int,
    parent: Group,
    shared_idx: int,
    shared: Sequence[Gate],
    is_root: bool,
    role: str,
    normalized_by_gate: dict[tuple[int, int], tuple[Path, tuple[str, ...]]],
    owner_dir: Path,
) -> list[tuple[Path, tuple[str, ...]]]:
    gates: list[tuple[Path, tuple[str, ...]]] = []
    for gate_idx, gate in enumerate(parent["checks"]):
        if gate.get("role") == role:
            resolved = normalized_by_gate.get((parent_idx, gate_idx))
            gates.append(resolved or (owner_dir, tuple(gate["command"])))
    if is_root:
        for gate_idx, gate in enumerate(shared):
            if gate.get("role") == role:
                resolved = normalized_by_gate.get((shared_idx, gate_idx))
                gates.append(resolved or (owner_dir, tuple(gate["command"])))
    return gates


def _workspace_index(
    root: Path, config: GateConfig, manifests: set[tuple[str, str]]
) -> dict[tuple[Path, str], tuple[int, Group]]:
    by_directory: dict[tuple[Path, str], tuple[int, Group]] = {}
    for group_idx, group in enumerate(config["packages"]):
        directory = (root / group["path"]).resolve()
        if language := group.get("language"):
            by_directory[(directory, language)] = (group_idx, group)
    for group_idx, group in enumerate(config["packages"]):
        if group.get("language"):
            continue
        directory = (root / group["path"]).resolve()
        rel = str(Path(group["path"]))
        for manifest_path, manifest_lang in manifests:
            if manifest_path == rel:
                by_directory.setdefault((directory, manifest_lang), (group_idx, group))
    return by_directory


def _matching_workspace_ancestors(
    root: Path,
    directory: Path,
    language: str,
    by_directory: dict[tuple[Path, str], tuple[int, Group]],
    members_cache: dict[tuple[Path, str], list[str]],
) -> list[tuple[Path, int, Group]]:
    from project_setup import workspace_matches, workspace_members

    if language == "deno":
        from deno_setup import deno_workspace_matches

        matcher = deno_workspace_matches
    else:
        matcher = workspace_matches
    root_resolved = root.resolve()
    ancestors: list[tuple[Path, int, Group]] = []
    for owner in directory.parents:
        if not owner.is_relative_to(root_resolved):
            break
        entry = by_directory.get((owner, language))
        if entry is None:
            continue
        cache_key = (owner, language)
        if cache_key not in members_cache:
            members_cache[cache_key] = workspace_members(owner, language)
        members = members_cache[cache_key]
        if not members:
            continue
        relative = (
            directory.relative_to(owner).as_posix()
            if language == "deno"
            else str(directory.relative_to(owner))
        )
        if matcher(relative, members):
            ancestors.append((owner, entry[0], entry[1]))
    return ancestors


def _check_group_workspace_services(
    root: Path,
    group_idx: int,
    group: Group,
    language: str,
    lockfiles: tuple[str, ...],
    ancestors: list[tuple[Path, int, Group]],
    config: GateConfig,
    normalized_by_gate: dict[tuple[int, int], tuple[Path, tuple[str, ...]]],
) -> None:
    label = group["path"]
    child_dir = (root / label).resolve()
    root_resolved = root.resolve()
    shared_idx = len(config["packages"])
    for gate_idx, gate in enumerate(group["checks"]):
        role = gate.get("role", "")
        if role not in WORKSPACE_SERVICE_ROLES:
            continue
        child_cwd, child_cmd = normalized_by_gate.get(
            (group_idx, gate_idx), (child_dir, tuple(gate["command"]))
        )
        if not _standard_service_tool(language, role, child_cmd):
            continue
        for owner, parent_idx, parent in ancestors:
            parent_gates = _ancestor_gates_for_role(
                parent_idx,
                parent,
                shared_idx,
                config["shared"],
                owner == root_resolved,
                role,
                normalized_by_gate,
                owner,
            )
            if any(
                _parent_gate_covers_child(
                    parent_cmd,
                    parent_cwd,
                    owner,
                    child_cmd,
                    child_cwd,
                    child_dir,
                    language,
                    role,
                    lockfiles,
                )
                for parent_cwd, parent_cmd in parent_gates
            ):
                raise ValueError(
                    f"{label}: redundant {role} gate `{gate['name']}`; workspace root `{parent['path']}` already runs {role} for this member without its own lockfile — remove `{gate['name']}` from `{label}`"
                )


def _check_redundant_workspace_services(
    root: Path,
    config: GateConfig,
    manifests: set[tuple[str, str]],
    normalized_by_gate: dict[tuple[int, int], tuple[Path, tuple[str, ...]]],
) -> None:
    from gate_config import LOCKFILES

    by_directory = _workspace_index(root, config, manifests)
    manifest_langs = dict(manifests)
    members_cache: dict[tuple[Path, str], list[str]] = {}
    for group_idx, group in enumerate(config["packages"]):
        label = group["path"]
        language = group.get("language") or manifest_langs.get(str(Path(label)), "")
        if language not in LOCKFILES:
            continue
        lockfiles = LOCKFILES[language]
        directory = (root / label).resolve()
        if any((directory / name).exists() for name in lockfiles):
            continue
        ancestors = _matching_workspace_ancestors(
            root, directory, language, by_directory, members_cache
        )
        if ancestors:
            _check_group_workspace_services(
                root,
                group_idx,
                group,
                language,
                lockfiles,
                ancestors,
                config,
                normalized_by_gate,
            )


def validate_gate_hygiene(
    root: Path, config: GateConfig, manifests: set[tuple[str, str]]
) -> None:
    """Enforce deterministic anti-waste gate hygiene rules across hard-eng.gates.json."""
    groups: list[tuple[str, Path, list[Gate]]] = [
        *(
            (group["path"], root / group["path"], group["checks"])
            for group in config["packages"]
        ),
        ("shared", root, config["shared"]),
    ]
    scripts_cache: dict[Path, dict[str, object]] = {}
    _check_duplicate_names(groups)
    normalized_by_gate = _check_duplicate_commands(groups, scripts_cache)
    _check_subsumed_typecheck(config, normalized_by_gate)
    _check_redundant_workspace_services(root, config, manifests, normalized_by_gate)


def unique_gate_name(base: str, used: set[str]) -> str:
    """Return base if unused (stripped), else base-2, base-3, ..."""
    candidate = base.strip()
    if candidate not in used:
        return candidate
    suffix = 2
    while f"{candidate}-{suffix}" in used:
        suffix += 1
    return f"{candidate}-{suffix}"


def is_generated_project_typecheck(gate: Gate) -> bool:
    """True when gate is an uncustomized `project-typecheck` (or numbered copy) running `<js-manager> run typecheck`."""
    name = gate.get("name", "")
    suffix = name.removeprefix("project-typecheck-")
    numbered = (
        name.startswith("project-typecheck-") and suffix.isascii() and suffix.isdigit()
    )
    command = gate["command"]
    return (
        (name == "project-typecheck" or numbered)
        and gate.get("role") == "project-typecheck"
        and command[1:] == ["run", "typecheck"]
        and Path(command[0]).name in JS_MANAGERS
        and gate.get("parallel") in (None, True)
        and set(gate) <= {"name", "role", "command", "parallel"}
    )


def _runs_package_typecheck(
    command: Sequence[str],
    directory: Path,
    manager: str,
    scripts_cache: dict[Path, dict[str, object]],
) -> bool:
    if not command or Path(command[0]).name != manager:
        return False
    resolved = _resolve_script_call(
        list(command), _cached_scripts(directory, scripts_cache)
    )
    return resolved is not None and resolved[1] == "typecheck" and not resolved[2]


def _gate_covers_typecheck(
    gate: Gate,
    resolved_dir: Path,
    manager: str,
    target: tuple[Path, tuple[str, ...]],
    cache: dict[Path, dict[str, object]],
) -> bool:
    normalized = normalize_gate_command(gate["command"], resolved_dir, cache)
    return normalized == target or (
        normalized[0] == resolved_dir
        and _runs_package_typecheck(normalized[1], resolved_dir, manager, cache)
    )


def _dedupe_generated_typecheck_names(checks: list[Gate]) -> set[str]:
    used = {
        gate["name"].strip()
        for gate in checks
        if not is_generated_project_typecheck(gate)
    }
    for gate in checks:
        if not is_generated_project_typecheck(gate):
            continue
        name = gate["name"].strip()
        if name in used:
            name = unique_gate_name("project-typecheck", used)
            gate["name"] = name
        used.add(name)
    return used


def reconcile_project_typecheck(
    checks: list[Gate], directory: Path, manager: str
) -> None:
    """Ensure a distinct `typecheck` script is covered once using `manager` without duplicate names."""
    resolved_dir = directory.resolve()
    cache: dict[Path, dict[str, object]] = {}
    target = normalize_gate_command([manager, "run", "typecheck"], resolved_dir, cache)
    covered = any(
        not is_generated_project_typecheck(gate)
        and _gate_covers_typecheck(gate, resolved_dir, manager, target, cache)
        for gate in checks
    )
    keeper: Gate | None = None
    if not covered:
        generated = [gate for gate in checks if is_generated_project_typecheck(gate)]
        if generated:
            keeper = min(generated, key=lambda gate: bool(gate.get("parallel")))
            if Path(keeper["command"][0]).name != manager:
                keeper["command"] = [manager, "run", "typecheck"]
    checks[:] = [
        gate
        for gate in checks
        if not is_generated_project_typecheck(gate) or gate is keeper
    ]
    used = _dedupe_generated_typecheck_names(checks)
    if not covered and keeper is None:
        checks.append(
            {
                "name": unique_gate_name("project-typecheck", used),
                "role": "project-typecheck",
                "parallel": True,
                "command": [manager, "run", "typecheck"],
            }
        )


def _tsc_boolean_flags(args: Sequence[str]) -> dict[str, bool] | None:
    """Parse pure boolean tsc/tsgo CLI flags (case-insensitive names, lowercase values)."""
    flags: dict[str, bool] = {}
    index = 0
    while index < len(args):
        arg = args[index]
        if not arg.startswith("--") or "=" in arg:
            return None
        key = arg.lower()
        if index + 1 < len(args) and args[index + 1] in {"true", "false"}:
            flags[key] = args[index + 1] == "true"
            index += 2
        else:
            flags[key] = True
            index += 1
    return flags


def _bun_tsc_args(command: Sequence[str]) -> list[str] | None:
    start = bun_tsc_arg_start(command)
    return list(command[start:]) if start is not None else None


def _matches_typing_command(
    package: Group,
    required: Gate,
    command: list[str],
    accepted: list[list[str]],
) -> bool:
    if command in accepted:
        return True
    if (
        package.get("language") != "javascript"
        or required.get("role") != "types"
        or required["command"][:1] != ["tsc"]
    ):
        return False
    actual = _bun_tsc_args(command)
    expected = _tsc_boolean_flags(required["command"][1:])
    return (
        actual is not None
        and expected is not None
        and _tsc_boolean_flags(actual) == expected
    )


def _is_superseded_strict_copy(
    package: Group,
    gate: Gate,
    required: Gate,
    strict_name: str,
    accepted: list[list[str]],
) -> bool:
    if (
        required.get("role") != "types"
        or gate.get("role") != "project-types"
        or gate["name"].strip() not in {required["name"], strict_name}
        or gate["command"][:1] not in (["tsc"], ["tsgo"])
    ):
        return False
    from untrusted_input import upgraded_typescript_command

    upgraded = upgraded_typescript_command(gate["command"])
    return _matches_typing_command(package, required, upgraded, accepted)


def _dedupe_matching_names(checks: list[Gate], matching: Gate, required: Gate) -> None:
    target = matching["name"].strip()
    project_role = "project-" + required.get("role", "")
    used = {gate["name"].strip() for gate in checks}
    custom_collision = False
    for gate in checks:
        if gate is matching or gate["name"].strip() != target:
            continue
        if gate.get("role") == project_role:
            renamed = unique_gate_name("project-" + required["name"], used)
            gate["name"] = renamed
            used.add(renamed)
        else:
            custom_collision = True
    if custom_collision:
        matching["name"] = unique_gate_name(target, used)


def _add_strict_typing_gate(package: Group, required: Gate) -> None:
    from untrusted_input import retire_covered_annotations

    role = required.get("role", "")
    strict_name = "strict-" + required["name"]
    demoted: list[Gate] = []
    for gate in package["checks"]:
        if gate.get("role") == role:
            gate["role"] = "project-" + role
            demoted.append(gate)
    if role == "annotations":
        retire_covered_annotations(package, required)
    remaining = {id(gate) for gate in package["checks"]}
    counts: dict[str, int] = {}
    for gate in package["checks"]:
        name = gate["name"].strip()
        counts[name] = counts.get(name, 0) + 1
    reserved = set(counts) | {strict_name}
    for gate in demoted:
        if id(gate) in remaining and gate["name"].strip() == strict_name:
            counts[strict_name] -= 1
            if counts[strict_name] == 0:
                del counts[strict_name]
            renamed = unique_gate_name("project-" + required["name"], reserved)
            gate["name"] = renamed
            reserved.add(renamed)
            counts[renamed] = counts.get(renamed, 0) + 1
    required["name"] = unique_gate_name(strict_name, set(counts))
    package["checks"].append(required)


def reconcile_typing_gate(
    package: Group, required: Gate, extra_accepted: list[list[str]] | None = None
) -> None:
    """Promote a matching typing gate or demote existing ones and append strict-<name> with unique names."""
    accepted = [required["command"], *(extra_accepted or [])]
    matching = next(
        (
            gate
            for gate in package["checks"]
            if _matches_typing_command(package, required, gate["command"], accepted)
        ),
        None,
    )
    if matching is None:
        _add_strict_typing_gate(package, required)
        return
    matching["role"] = required.get("role", "")
    strict_name = "strict-" + required["name"]
    # Earlier installs could leave copies or a strict gate beside the owner.
    package["checks"][:] = [
        gate
        for gate in package["checks"]
        if gate is matching
        or (
            gate["command"] != matching["command"]
            and (gate["name"], gate["command"]) != (strict_name, required["command"])
            and not _is_superseded_strict_copy(
                package, gate, required, strict_name, accepted
            )
        )
    ]
    _dedupe_matching_names(package["checks"], matching, required)
