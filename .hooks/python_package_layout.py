"""O(depth) Python package layout indexing, import resolution, and entry-point discovery."""

import os
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from comments import UNOWNED

PY_MANIFEST_NAMES = frozenset({"pyproject.toml", "setup.py", "setup.cfg"})
PY_PACKAGING_TOOLS = frozenset({"setuptools", "poetry", "flit", "pdm", "maturin"})


def ancestor_dirs(rel: str) -> Iterator[str]:
    """Yield repository-relative parent directories from deepest to root `""` in O(depth)."""
    cur, sep, _ = rel.rpartition("/")
    while sep:
        yield cur
        cur, sep, _ = cur.rpartition("/")
    yield ""


def _join_rel_dir(manifest_dir: str, rel_dir: str) -> str:
    base = PurePosixPath(manifest_dir) if manifest_dir else PurePosixPath(".")
    joined = os.path.normpath((base / rel_dir).as_posix())
    return "" if joined == "." else joined


def _manifest_dir_of(rel: str) -> str:
    parent = PurePosixPath(rel).parent.as_posix()
    return "" if parent == "." else parent


def _add_pkg_map(mapping: dict[str, list[str]], pkg_name: str, target_dir: str) -> None:
    clean = pkg_name.strip(".")
    if not clean:
        return
    bucket = mapping.setdefault(clean, [])
    if target_dir not in bucket:
        bucket.append(target_dir)


def _is_packaging_pyproject(data: dict[str, object]) -> bool:
    if isinstance(data.get("project"), dict) or isinstance(
        data.get("build-system"), dict
    ):
        return True
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return False
    hatch = tool.get("hatch")
    if isinstance(hatch, dict) and isinstance(hatch.get("build"), dict):
        return True
    return any(isinstance(tool.get(key), dict) for key in PY_PACKAGING_TOOLS)


def _setuptools_pkg_path(pkg_name: str, pkg_dir: dict[str, str]) -> str:
    parts = pkg_name.split(".")
    for size in range(len(parts), 0, -1):
        prefix = ".".join(parts[:size])
        if prefix in pkg_dir:
            base = pkg_dir[prefix].rstrip("/")
            tail = "/".join(parts[size:])
            return f"{base}/{tail}" if base and tail else base or tail
    default_base = pkg_dir.get("", "").rstrip("/")
    sub = "/".join(parts)
    return f"{default_base}/{sub}" if default_base else sub


def _setuptools_manifest(
    tool: dict[str, object],
    m_dir: str,
    explicit: dict[str, list[str]],
    roots: list[str],
) -> None:
    setuptools = tool.get("setuptools")
    if not isinstance(setuptools, dict):
        return
    pkg_dir: dict[str, str] = {}
    raw_pkg_dir = setuptools.get("package-dir")
    if isinstance(raw_pkg_dir, dict):
        for key, val in raw_pkg_dir.items():
            if not isinstance(key, str) or not isinstance(val, str):
                continue
            pkg_dir[key] = val
            if not key:
                roots.append(_join_rel_dir(m_dir, val))
            else:
                _add_pkg_map(explicit, key, _join_rel_dir(m_dir, val))
    packages = setuptools.get("packages")
    if isinstance(packages, list):
        for item in packages:
            if isinstance(item, str) and item.strip():
                rel = _setuptools_pkg_path(item.strip(), pkg_dir)
                _add_pkg_map(explicit, item.strip(), _join_rel_dir(m_dir, rel))
    elif isinstance(packages, dict):
        find = packages.get("find")
        where = find.get("where") if isinstance(find, dict) else None
        items = (
            [where]
            if isinstance(where, str)
            else where
            if isinstance(where, list)
            else []
        )
        roots.extend(_join_rel_dir(m_dir, w) for w in items if isinstance(w, str))


def _hatch_target_name(clean_pkg: str, sources: dict[str, str]) -> str | None:
    for src_prefix, dest in sorted(sources.items(), key=lambda kv: -len(kv[0])):
        trimmed = src_prefix.strip("/")
        dest_clean = dest.strip("/")
        if clean_pkg == trimmed:
            return dest_clean.replace("/", ".") if dest_clean else None
        if trimmed and clean_pkg.startswith(f"{trimmed}/"):
            tail = clean_pkg[len(trimmed) + 1 :]
            joined = f"{dest_clean}/{tail}" if dest_clean else tail
            return joined.replace("/", ".")
    return PurePosixPath(clean_pkg).name


def _hatch_sources_map(raw_sources: object) -> dict[str, str]:
    if isinstance(raw_sources, dict):
        return {
            k: v
            for k, v in raw_sources.items()
            if isinstance(k, str) and isinstance(v, str)
        }
    if isinstance(raw_sources, list):
        return {item: "" for item in raw_sources if isinstance(item, str)}
    return {}


def _hatch_manifest(
    tool: dict[str, object],
    m_dir: str,
    explicit: dict[str, list[str]],
    roots: list[str],
) -> None:
    hatch = tool.get("hatch")
    build = hatch.get("build") if isinstance(hatch, dict) else None
    targets = build.get("targets") if isinstance(build, dict) else None
    wheel = targets.get("wheel") if isinstance(targets, dict) else None
    if not isinstance(wheel, dict):
        return
    sources = _hatch_sources_map(wheel.get("sources"))
    pkgs = wheel.get("packages")
    if isinstance(pkgs, list):
        for item in pkgs:
            if not isinstance(item, str) or not item.strip("/"):
                continue
            clean = item.strip("/")
            target_dir = _join_rel_dir(m_dir, clean)
            pkg_name = _hatch_target_name(clean, sources)
            if pkg_name is None:
                roots.append(target_dir)
            else:
                _add_pkg_map(explicit, pkg_name, target_dir)
    elif sources:
        roots.extend(_join_rel_dir(m_dir, k) for k, v in sources.items() if not v)


def _poetry_manifest(
    tool: dict[str, object],
    m_dir: str,
    explicit: dict[str, list[str]],
    roots: list[str],
) -> None:
    poetry = tool.get("poetry")
    pkgs = poetry.get("packages") if isinstance(poetry, dict) else None
    if not isinstance(pkgs, list):
        return
    for item in pkgs:
        if not isinstance(item, dict):
            continue
        inc = item.get("include")
        raw_from = item.get("from", ".")
        if not isinstance(inc, str) or not isinstance(raw_from, str):
            continue
        if "*" in inc or "?" in inc:
            roots.append(_join_rel_dir(m_dir, raw_from))
            continue
        clean = inc.strip("/").removesuffix(".py")
        if not clean:
            continue
        rel = f"{raw_from}/{clean}" if raw_from not in ("", ".") else clean
        to_prefix = item.get("to")
        pkg_name = clean.replace("/", ".")
        if isinstance(to_prefix, str) and to_prefix.strip("/"):
            pkg_name = f"{to_prefix.strip('/').replace('/', '.')}.{pkg_name}"
        _add_pkg_map(explicit, pkg_name, _join_rel_dir(m_dir, rel))


@dataclass(frozen=True)
class _PkgManifest:
    manifest_dir: str
    explicit_packages: dict[str, tuple[str, ...]]
    dir_to_pkg: dict[str, tuple[str, ...]]
    search_roots: tuple[str, ...]
    search_root_set: frozenset[str]
    default_roots: tuple[str, ...]


def _default_roots_for(m_dir: str) -> tuple[str, ...]:
    subs = (".", "src", "lib", ".hooks") if not m_dir else (".", "src", "lib")
    return tuple(dict.fromkeys(_join_rel_dir(m_dir, sub) for sub in subs))


def _build_manifest(m_dir: str, data: dict[str, object] | None = None) -> _PkgManifest:
    explicit: dict[str, list[str]] = {}
    roots: list[str] = []
    tool = data.get("tool") if isinstance(data, dict) else None
    if isinstance(tool, dict):
        _setuptools_manifest(tool, m_dir, explicit, roots)
        _hatch_manifest(tool, m_dir, explicit, roots)
        _poetry_manifest(tool, m_dir, explicit, roots)
    rev: dict[str, list[str]] = {}
    for pkg_name, dirs in explicit.items():
        for target_dir in dirs:
            bucket = rev.setdefault(target_dir, [])
            if pkg_name not in bucket:
                bucket.append(pkg_name)
    unique_roots = tuple(dict.fromkeys(roots))
    return _PkgManifest(
        manifest_dir=m_dir,
        explicit_packages={k: tuple(v) for k, v in explicit.items()},
        dir_to_pkg={k: tuple(v) for k, v in rev.items()},
        search_roots=unique_roots,
        search_root_set=frozenset(unique_roots),
        default_roots=_default_roots_for(m_dir),
    )


def _py_module_parts(rel: str) -> list[str]:
    posix = PurePosixPath(rel)
    parts = list(posix.parts)
    if parts[-1] == "__init__.py":
        return parts[:-1]
    parts[-1] = posix.stem
    return parts


def python_module_names(rel: str) -> list[str]:
    """Candidate importable dotted module names for a repository-relative Python path."""
    parts = _py_module_parts(rel)
    if not parts:
        return []
    names = [".".join(parts)]
    if len(parts) > 1 and parts[0] in {"src", "lib", ".hooks"}:
        names.append(".".join(parts[1:]))
    return list(dict.fromkeys(names))


def _file_module_names(rel: str, manifest: _PkgManifest) -> list[str]:
    """Compute importable dotted module names for `rel` from its owning manifest in O(depth)."""
    parts = _py_module_parts(rel)
    if not parts:
        return []
    names = [".".join(parts)]
    full_stem = "/".join(parts)
    if pkgs := manifest.dir_to_pkg.get(full_stem):
        names.extend(pkgs)
    has_configured = bool(manifest.explicit_packages or manifest.search_roots)
    root_set = (
        manifest.search_root_set
        if has_configured
        else frozenset(manifest.default_roots)
    )
    for idx in range(1, len(parts)):
        prefix_dir = "/".join(parts[:idx])
        tail = ".".join(parts[idx:])
        if pkgs := manifest.dir_to_pkg.get(prefix_dir):
            names.extend(f"{pkg}.{tail}" for pkg in pkgs)
        if prefix_dir in root_set:
            names.append(tail)
    return list(dict.fromkeys(names))


@dataclass(frozen=True)
class PyLayout:
    index: dict[str, list[str]]
    file_set: set[str]
    manifests: dict[str, _PkgManifest]


def _read_manifest_files(
    root: Path, texts: dict[str, str] | None, repo_paths: list[str] | None
) -> tuple[set[str], list[tuple[str, str]]]:
    setup_dirs: set[str] = set()
    pyprojects: list[tuple[str, str]] = []
    if texts is not None:
        for name, content in texts.items():
            if name.startswith(UNOWNED):
                continue
            fname = PurePosixPath(name).name
            if fname in {"setup.py", "setup.cfg"}:
                setup_dirs.add(_manifest_dir_of(name))
            elif fname == "pyproject.toml":
                pyprojects.append((name, content))
        return setup_dirs, pyprojects
    candidates = repo_paths if repo_paths is not None else list(PY_MANIFEST_NAMES)
    for name in candidates:
        if name.startswith(UNOWNED):
            continue
        fname = PurePosixPath(name).name
        if fname not in PY_MANIFEST_NAMES or not (root / name).is_file():
            continue
        if fname == "pyproject.toml":
            pyprojects.append((name, (root / name).read_text(errors="replace")))
        else:
            setup_dirs.add(_manifest_dir_of(name))
    return setup_dirs, pyprojects


def _enclosing_manifest(rel: str, manifests: dict[str, _PkgManifest]) -> _PkgManifest:
    for anc in ancestor_dirs(rel):
        if found := manifests.get(anc):
            return found
    return manifests[""]


def build_py_layout(
    root: Path,
    files: list[str],
    texts: dict[str, str] | None = None,
    repo_paths: list[str] | None = None,
) -> PyLayout:
    """Index Python modules in O(N) time with manifest-backed O(depth) package lookup."""
    setup_dirs, pyprojects = _read_manifest_files(root, texts, repo_paths)
    manifests: dict[str, _PkgManifest] = {
        m_dir: _build_manifest(m_dir) for m_dir in setup_dirs
    }
    for manifest_rel, content in pyprojects:
        try:
            data = tomllib.loads(content)
        except tomllib.TOMLDecodeError:
            continue
        if not _is_packaging_pyproject(data):
            continue
        m_dir = _manifest_dir_of(manifest_rel)
        manifests[m_dir] = _build_manifest(m_dir, data)
    manifests.setdefault("", _build_manifest(""))
    index: dict[str, list[str]] = {}
    ordered = sorted(
        (rel for rel in files if rel.endswith(".py")),
        key=lambda rel: (len(PurePosixPath(rel).parts), rel),
    )
    for rel in ordered:
        owner = _enclosing_manifest(rel, manifests)
        for mod in _file_module_names(rel, owner):
            bucket = index.setdefault(mod, [])
            if rel not in bucket:
                bucket.append(rel)
    return PyLayout(index=index, file_set=set(ordered), manifests=manifests)


def _lookup_in_roots(
    roots: tuple[str, ...] | list[str], mod_name: str, file_set: set[str]
) -> list[str]:
    rel_sub = mod_name.replace(".", "/")
    hits: list[str] = []
    for base in roots:
        stem = f"{base}/{rel_sub}" if base else rel_sub
        for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
            if candidate in file_set and candidate not in hits:
                hits.append(candidate)
    return hits


def _lookup_explicit_packages(
    manifest: _PkgManifest, mod_name: str, file_set: set[str]
) -> list[str]:
    if not manifest.explicit_packages:
        return []
    parts = mod_name.split(".")
    hits: list[str] = []
    for size in range(len(parts), 0, -1):
        prefix_key = ".".join(parts[:size])
        dirs = manifest.explicit_packages.get(prefix_key)
        if not dirs:
            continue
        tail = parts[size:]
        for base in dirs:
            stem = "/".join([base, *tail]) if base else "/".join(tail)
            if not stem:
                continue
            for candidate in (f"{stem}.py", f"{stem}/__init__.py"):
                if candidate in file_set and candidate not in hits:
                    hits.append(candidate)
        if hits:
            return hits
    return hits


def _resolve_in_manifest(
    manifest: _PkgManifest, mod_name: str, file_set: set[str]
) -> list[str]:
    if hits := _lookup_explicit_packages(manifest, mod_name, file_set):
        return hits
    if manifest.search_roots and (
        hits := _lookup_in_roots(manifest.search_roots, mod_name, file_set)
    ):
        return hits
    return []


def resolve_py_targets(
    caller_rel: str, mod_name: str, layout: PyLayout
) -> tuple[str, ...]:
    """Resolve a dotted Python module in O(depth) against the caller's package manifest."""
    manifest = _enclosing_manifest(caller_rel, layout.manifests)
    if hits := _resolve_in_manifest(manifest, mod_name, layout.file_set):
        return tuple(hits)
    if hits := _lookup_in_roots(manifest.default_roots, mod_name, layout.file_set):
        return tuple(hits)
    return tuple(layout.index.get(mod_name, ()))


def _match_relative_parts(
    rel: str, target_parts: list[str], layout: PyLayout
) -> tuple[str, ...]:
    if not target_parts:
        return ()
    prefix = "/".join(target_parts)
    for hit in (f"{prefix}.py", f"{prefix}/__init__.py"):
        if hit in layout.file_set:
            return (hit,)
    return resolve_py_targets(rel, ".".join(target_parts), layout)


def resolve_python_relative(
    rel: str, level: int, module: str | None, layout: PyLayout
) -> tuple[str, ...]:
    """Resolve a relative Python import (`level > 0`) to tracked file path(s)."""
    parts = list(PurePosixPath(rel).parts[:-1])
    suffix = module.split(".") if module else []
    up = level - 1
    if up <= len(parts):
        base = parts[: len(parts) - up] if up else parts
        if hits := _match_relative_parts(rel, [*base, *suffix], layout):
            return hits
    stripped = parts[1:] if parts and parts[0] in {"src", "lib", ".hooks"} else parts
    if up > len(stripped):
        return ()
    base = stripped[: len(stripped) - up] if up else stripped
    return resolve_py_targets(rel, ".".join([*base, *suffix]), layout)


def _extract_spec_strings(table: object) -> list[str]:
    if not isinstance(table, dict):
        return []
    specs: list[str] = []
    for value in table.values():
        if isinstance(value, str):
            specs.append(value)
        elif isinstance(value, dict):
            callable_spec = value.get("callable")
            if isinstance(callable_spec, str):
                specs.append(callable_spec)
            else:
                specs.extend(v for v in value.values() if isinstance(v, str))
    return specs


def _manifest_entry_specs(data: dict[str, object]) -> list[str]:
    specs: list[str] = []
    project = data.get("project")
    if isinstance(project, dict):
        for key in ("scripts", "gui-scripts", "entry-points"):
            specs.extend(_extract_spec_strings(project.get(key)))
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict):
        for key in ("scripts", "plugins"):
            specs.extend(_extract_spec_strings(poetry.get(key)))
    return specs


def _resolve_manifest_module(
    manifest_rel: str, mod_name: str, manifest: _PkgManifest, layout: PyLayout
) -> str | None:
    if hits := _resolve_in_manifest(manifest, mod_name, layout.file_set):
        return hits[0]
    m_dir = manifest.manifest_dir
    if hits := _lookup_in_roots(
        (m_dir, _join_rel_dir(m_dir, "src")), mod_name, layout.file_set
    ):
        return hits[0]
    fallback = resolve_py_targets(manifest_rel, mod_name, layout)
    return fallback[0] if fallback else None


def _load_manifest_texts(
    root: Path, texts: dict[str, str] | None, manifest_paths: list[str] | None
) -> list[tuple[str, str]]:
    if texts is not None:
        return [
            (name, content)
            for name, content in texts.items()
            if PurePosixPath(name).name == "pyproject.toml"
            and not name.startswith(UNOWNED)
        ]
    names = (
        manifest_paths
        if manifest_paths is not None
        else (["pyproject.toml"] if (root / "pyproject.toml").is_file() else [])
    )
    return [
        (name, (root / name).read_text(errors="replace"))
        for name in names
        if (root / name).is_file()
    ]


def _collect_manifest_entries(
    manifest_rel: str,
    content: str,
    layout: PyLayout,
    pairs: set[tuple[str, str]],
    modules: set[str],
) -> None:
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        return
    m_dir = _manifest_dir_of(manifest_rel)
    manifest = layout.manifests.get(m_dir) or _build_manifest(m_dir, data)
    for spec in _manifest_entry_specs(data):
        clean = spec.split("[", 1)[0].strip()
        mod_name, has_colon, attr = clean.partition(":")
        mod_name = mod_name.strip()
        if not mod_name:
            continue
        target = _resolve_manifest_module(manifest_rel, mod_name, manifest, layout)
        if not target:
            continue
        modules.add(target)
        if has_colon:
            symbol = attr.strip().split(".", 1)[0].strip()
            if symbol:
                pairs.add((target, symbol))


def declared_entry_points(
    root: Path,
    layout: PyLayout,
    texts: dict[str, str] | None = None,
    manifest_paths: list[str] | None = None,
) -> tuple[set[tuple[str, str]], set[str]]:
    """Return `(callable_pairs, entry_modules)` declared in tracked `pyproject.toml` files."""
    pairs: set[tuple[str, str]] = set()
    modules: set[str] = set()
    for manifest_rel, content in _load_manifest_texts(root, texts, manifest_paths):
        _collect_manifest_entries(manifest_rel, content, layout, pairs, modules)
    return pairs, modules
