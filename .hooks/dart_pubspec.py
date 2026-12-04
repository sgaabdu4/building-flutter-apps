"""O(depth) Dart `pubspec.yaml` indexing using PyYAML `BaseLoader` (in-process or via `uv`)."""

import json
import os
import site
import subprocess
import sys
import tempfile
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import ModuleType

from python_package_layout import ancestor_dirs

_PUBSPEC_KEYS = ("name", "dependencies", "dev_dependencies", "dependency_overrides")
_MISSING_YAML_MSG = "Dart pubspec.yaml parsing requires PyYAML or uv on PATH"
_STRIP_ENV = frozenset(
    {
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "UV_CONFIG_FILE",
        "UV_WORKING_DIR",
        "UV_PROJECT",
        "UV_PROJECT_ENVIRONMENT",
    }
)
_TEMP_ENV_VARS = ("TMPDIR", "TEMP", "TMP")
_RESOLVE_ENV_VARS = (
    "UV_CACHE_DIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "HOME",
    "APPDATA",
    "USERPROFILE",
    *_TEMP_ENV_VARS,
)
_SYSTEM_UV_CONFIGS: tuple[str, ...] = ("/etc/uv/uv.toml",)
_UV_TRUTHY = frozenset({"1", "true", "t", "yes", "y", "on"})
_FALLBACK_TEMP_DIRS = ("/tmp", "/var/tmp", "/usr/tmp")
_NO_SAFE_TEMP_MSG = (
    "Dart pubspec.yaml audit could not find a writable temporary directory "
    "outside the repository"
)
_YAML_IMPORT_LOCK = threading.Lock()
_PUBSPEC_LOADER_SCRIPT = (
    "import json, pathlib, sys, yaml\n"
    "payload = json.loads(sys.stdin.read())\n"
    "root = pathlib.Path(payload['root'])\n"
    "keys = ('name', 'dependencies', 'dev_dependencies', 'dependency_overrides')\n"
    "out = []\n"
    "for rel in payload['paths']:\n"
    "    try:\n"
    "        data = yaml.load((root / rel).read_text(errors='replace'), Loader=yaml.BaseLoader)\n"
    "    except (OSError, yaml.YAMLError):\n"
    "        continue\n"
    "    if isinstance(data, dict):\n"
    "        out.append([rel, {k: data[k] for k in keys if k in data}])\n"
    "json.dump(out, sys.stdout, default=str)\n"
)


@dataclass(frozen=True)
class _PubspecInfo:
    name: str | None
    path_deps: dict[str, str | None]


@dataclass(frozen=True)
class DartIndex:
    packages: dict[str, list[str]]
    by_dir: dict[str, _PubspecInfo]


def _norm_dart_dir(parent_dir: str, rel_path: str) -> str | None:
    base = PurePosixPath(parent_dir) if parent_dir else PurePosixPath(".")
    joined = os.path.normpath((base / rel_path).as_posix())
    if joined == ".." or joined.startswith("../"):
        return None
    return "" if joined == "." else joined.rstrip("/")


def _local_dep_dir(spec: object, parent_dir: str) -> str | None:
    if (
        isinstance(spec, dict)
        and "git" not in spec
        and isinstance(raw_path := spec.get("path"), str)
    ):
        return _norm_dart_dir(parent_dir, raw_path)
    return None


def _collect_dep_section(
    section: object, parent_dir: str, raw_deps: dict[str, str | None]
) -> None:
    if not isinstance(section, dict):
        return
    for dep_name, spec in section.items():
        if not isinstance(dep_name, str) or not isinstance(spec, dict):
            continue
        if "git" in spec:
            raw_deps[dep_name] = None
        elif (norm := _local_dep_dir(spec, parent_dir)) is not None:
            raw_deps[dep_name] = norm


def _extract_pubspec_deps(
    data: dict[object, object], parent_dir: str
) -> dict[str, str | None]:
    raw_deps: dict[str, str | None] = {}
    _collect_dep_section(data.get("dependencies"), parent_dir, raw_deps)
    _collect_dep_section(data.get("dev_dependencies"), parent_dir, raw_deps)
    overrides = data.get("dependency_overrides")
    if isinstance(overrides, dict):
        for dep_name, spec in overrides.items():
            if isinstance(dep_name, str):
                raw_deps[dep_name] = _local_dep_dir(spec, parent_dir)
    return raw_deps


def _parse_worker_json(stdout: str) -> list[tuple[str, dict[object, object]]]:
    try:
        parsed = json.loads(stdout)
    except ValueError as error:
        raise RuntimeError(
            f"Dart pubspec.yaml audit received invalid JSON from uv PyYAML worker: {error}"
        ) from error
    if not isinstance(parsed, list):
        return []
    return [
        (rel, data)
        for item in parsed
        if isinstance(item, list)
        and len(item) == 2
        and isinstance(rel := item[0], str)
        and isinstance(data := item[1], dict)
    ]


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _is_under_dir(
    candidate: Path,
    target_resolved: Path,
    target_id: tuple[int, int] | None,
) -> bool:
    if candidate == target_resolved or candidate.is_relative_to(target_resolved):
        return True
    if target_id is None:
        return False
    cur = candidate
    while True:
        if _dir_identity(cur) == target_id:
            return True
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def _trusted_site_dirs() -> tuple[tuple[Path, tuple[int, int] | None], ...]:
    dirs: list[tuple[Path, tuple[int, int] | None]] = []
    for entry in site.getsitepackages():
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        dirs.append((resolved, _dir_identity(resolved)))
    return tuple(dirs)


def _is_untrusted_checkout_path(
    path: Path,
    root_resolved: Path,
    root_id: tuple[int, int] | None,
    site_dirs: tuple[tuple[Path, tuple[int, int] | None], ...],
) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return True
    if not _is_under_dir(resolved, root_resolved, root_id):
        return False
    return not any(
        _is_under_dir(resolved, site_dir, site_id) for site_dir, site_id in site_dirs
    )


def _module_is_untrusted(
    mod: ModuleType,
    root_resolved: Path,
    root_id: tuple[int, int] | None,
    site_dirs: tuple[tuple[Path, tuple[int, int] | None], ...],
) -> bool:
    mod_file = getattr(mod, "__file__", None)
    if isinstance(mod_file, str) and _is_untrusted_checkout_path(
        Path(mod_file), root_resolved, root_id, site_dirs
    ):
        return True
    mod_paths = getattr(mod, "__path__", None)
    if mod_paths is not None:
        return any(
            isinstance(entry, str)
            and _is_untrusted_checkout_path(
                Path(entry), root_resolved, root_id, site_dirs
            )
            for entry in mod_paths
        )
    return False


def _safe_import_yaml(root: Path) -> ModuleType | None:
    root_resolved = root.resolve()
    root_id = _dir_identity(root_resolved)
    site_dirs = _trusted_site_dirs()
    with _YAML_IMPORT_LOCK:
        existing = sys.modules.get("yaml")
        if existing is not None and _module_is_untrusted(
            existing, root_resolved, root_id, site_dirs
        ):
            return None
        saved = sys.path[:]
        sys.path[:] = [
            entry
            for entry in saved
            if not _is_untrusted_checkout_path(
                Path(entry or "."), root_resolved, root_id, site_dirs
            )
        ]
        try:
            import yaml
        except ModuleNotFoundError:
            return None
        finally:
            sys.path[:] = saved
        if _module_is_untrusted(yaml, root_resolved, root_id, site_dirs):
            return None
        return yaml


def _resolve_env_path(
    raw: str, root_resolved: Path, root_id: tuple[int, int] | None
) -> Path | None:
    try:
        expanded = Path(raw).expanduser()
        lexical = Path(os.path.abspath(expanded))
        resolved = expanded.resolve()
    except (OSError, RuntimeError):
        return None
    if _is_under_dir(lexical, root_resolved, root_id) or _is_under_dir(
        resolved, root_resolved, root_id
    ):
        return None
    return resolved


def _uv_config_candidates(
    root_resolved: Path, root_id: tuple[int, int] | None
) -> list[str]:
    candidates: list[str] = []
    raw_xdg = os.environ.get("XDG_CONFIG_HOME")
    safe_xdg = _resolve_env_path(raw_xdg, root_resolved, root_id) if raw_xdg else None
    if safe_xdg is not None:
        candidates.append(str(safe_xdg / "uv" / "uv.toml"))
    else:
        raw_home = os.environ.get("HOME")
        candidates.append(str(Path(raw_home or "~") / ".config" / "uv" / "uv.toml"))
        if raw_appdata := os.environ.get("APPDATA"):
            candidates.append(str(Path(raw_appdata) / "uv" / "uv.toml"))
    if raw_dirs := os.environ.get("XDG_CONFIG_DIRS"):
        candidates.extend(
            str(Path(part) / "uv" / "uv.toml")
            for part in raw_dirs.split(os.pathsep)
            if part
        )
    candidates.extend(_SYSTEM_UV_CONFIGS)
    return candidates


def _find_safe_uv_config(
    root_resolved: Path, root_id: tuple[int, int] | None
) -> str | None:
    if (raw_cfg := os.environ.get("UV_CONFIG_FILE")) and (
        safe_cfg := _resolve_env_path(raw_cfg, root_resolved, root_id)
    ):
        return str(safe_cfg)
    if os.environ.get("UV_NO_CONFIG", "").strip().lower() in _UV_TRUTHY:
        return None
    for raw in _uv_config_candidates(root_resolved, root_id):
        safe = _resolve_env_path(raw, root_resolved, root_id)
        if safe is None:
            continue
        try:
            if safe.is_file():
                return str(safe)
        except OSError:
            continue
    return None


def _config_cache_in_checkout(
    cfg_path: str,
    root_resolved: Path,
    root_id: tuple[int, int] | None,
    empty_cwd: str,
) -> bool:
    cfg = Path(cfg_path)
    try:
        data = tomllib.loads(cfg.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    raw_cache = data.get("cache-dir")
    if not isinstance(raw_cache, str) or not raw_cache:
        return False
    cache_path = Path(raw_cache).expanduser()
    candidates = (
        raw_cache,
        str(cfg.parent / cache_path),
        str(Path(empty_cwd) / cache_path),
    )
    return any(
        _resolve_env_path(cand, root_resolved, root_id) is None for cand in candidates
    )


def _apply_cache_guard(
    env: dict[str, str],
    safe_config: str | None,
    root_resolved: Path,
    root_id: tuple[int, int] | None,
    empty_cwd: str,
) -> dict[str, str]:
    if (
        safe_config is None
        or "UV_CACHE_DIR" in env
        or not _config_cache_in_checkout(safe_config, root_resolved, root_id, empty_cwd)
    ):
        return env
    return {**env, "UV_CACHE_DIR": str(Path(empty_cwd) / "uv-cache")}


def _sanitize_xdg_config_dirs(
    env: dict[str, str], root_resolved: Path, root_id: tuple[int, int] | None
) -> None:
    raw_dirs = env.get("XDG_CONFIG_DIRS")
    if not raw_dirs:
        return
    kept: list[str] = []
    for part in raw_dirs.split(os.pathsep):
        if part and (safe := _resolve_env_path(part, root_resolved, root_id)):
            kept.append(str(safe))
    if kept:
        env["XDG_CONFIG_DIRS"] = os.pathsep.join(kept)
    else:
        env.pop("XDG_CONFIG_DIRS", None)


def _worker_env(root_resolved: Path, root_id: tuple[int, int] | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    for var in _RESOLVE_ENV_VARS:
        if raw := env.get(var):
            safe = _resolve_env_path(raw, root_resolved, root_id)
            if safe is None:
                env.pop(var, None)
            else:
                env[var] = str(safe)
    _sanitize_xdg_config_dirs(env, root_resolved, root_id)
    return env


def _safe_temp_base(root_resolved: Path, root_id: tuple[int, int] | None) -> str:
    candidates: list[str] = [
        raw for var in _TEMP_ENV_VARS if (raw := os.environ.get(var))
    ]
    candidates.extend(_FALLBACK_TEMP_DIRS)
    if sys_root := os.environ.get("SystemRoot"):
        candidates.append(str(Path(sys_root) / "Temp"))
    for raw in candidates:
        safe = _resolve_env_path(raw, root_resolved, root_id)
        if safe is None:
            continue
        try:
            if safe.is_dir() and os.access(safe, os.W_OK | os.X_OK):
                return str(safe)
        except OSError:
            continue
    raise RuntimeError(_NO_SAFE_TEMP_MSG)


def safe_temp_base(root: Path) -> str:
    """Return an existing writable temp dir outside `root` without probing `root`."""
    root_resolved = root.resolve()
    return _safe_temp_base(root_resolved, _dir_identity(root_resolved))


def _load_pubspec_dicts_via_uv(
    root: Path, ordered: list[str]
) -> list[tuple[str, dict[object, object]]]:
    root_resolved = root.resolve()
    root_id = _dir_identity(root_resolved)
    worker_env = _worker_env(root_resolved, root_id)
    safe_config = _find_safe_uv_config(root_resolved, root_id)
    temp_base = _safe_temp_base(root_resolved, root_id)
    try:
        with tempfile.TemporaryDirectory(dir=temp_base) as empty_cwd:
            command = [
                "uv",
                "run",
                "--directory",
                empty_cwd,
                "--no-project",
                "--no-config",
                *(("--config-file", safe_config) if safe_config else ()),
                "--with",
                "pyyaml",
                "--python",
                sys.executable,
                "python",
                "-I",
                "-c",
                _PUBSPEC_LOADER_SCRIPT,
            ]
            run_env = _apply_cache_guard(
                worker_env, safe_config, root_resolved, root_id, empty_cwd
            )
            done = subprocess.run(
                command,
                cwd=empty_cwd,
                env=run_env,
                input=json.dumps({"root": str(root_resolved), "paths": ordered}),
                capture_output=True,
                text=True,
                check=False,
            )
    except FileNotFoundError as error:
        raise RuntimeError(_MISSING_YAML_MSG) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            f"Dart pubspec.yaml audit failed while running uv PyYAML worker: {error}"
        ) from error
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        suffix = f": {detail}" if detail else f" (exit {done.returncode})"
        raise RuntimeError(
            f"Dart pubspec.yaml audit failed while running uv PyYAML worker{suffix}"
        )
    return _parse_worker_json(done.stdout)


def _load_pubspec_dicts(
    root: Path, ordered: list[str]
) -> list[tuple[str, dict[object, object]]]:
    if _safe_import_yaml(root) is None:
        return _load_pubspec_dicts_via_uv(root, ordered)
    import yaml

    loaded: list[tuple[str, dict[object, object]]] = []
    for rel in ordered:
        try:
            data = yaml.load(
                (root / rel).read_text(errors="replace"), Loader=yaml.BaseLoader
            )
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict):
            loaded.append((rel, {k: data[k] for k in _PUBSPEC_KEYS if k in data}))
    return loaded


def load_dart_index(root: Path, pubspecs: list[str]) -> DartIndex:
    """Index tracked Dart packages and local `path:` deps for O(depth) lookup."""
    if not pubspecs:
        return DartIndex(packages={}, by_dir={})
    packages: dict[str, list[str]] = {}
    dir_to_name: dict[str, str] = {}
    raw_by_dir: dict[str, dict[str, str | None]] = {}
    ordered = sorted(pubspecs, key=lambda rel: (len(PurePosixPath(rel).parts), rel))
    for rel, loaded in _load_pubspec_dicts(root, ordered):
        parent = PurePosixPath(rel).parent.as_posix()
        parent_dir = "" if parent == "." else parent
        prefix = "" if not parent_dir else f"{parent_dir}/"
        pkg_name = loaded.get("name")
        if isinstance(pkg_name, str) and pkg_name:
            dir_to_name[parent_dir] = pkg_name
            bucket = packages.setdefault(pkg_name, [])
            if prefix not in bucket:
                bucket.append(prefix)
        raw_by_dir[parent_dir] = _extract_pubspec_deps(loaded, parent_dir)
    by_dir: dict[str, _PubspecInfo] = {}
    for parent_dir, deps in raw_by_dir.items():
        verified: dict[str, str | None] = {
            dep: ("" if not target else f"{target}/")
            if target is not None and dir_to_name.get(target) == dep
            else None
            for dep, target in deps.items()
        }
        by_dir[parent_dir] = _PubspecInfo(
            name=dir_to_name.get(parent_dir), path_deps=verified
        )
    return DartIndex(packages=packages, by_dir=by_dir)


def resolve_dart_package(rel: str, pkg: str, dart: DartIndex) -> str | None:
    checked_deps = False
    for anc in ancestor_dirs(rel):
        if info := dart.by_dir.get(anc):
            if not checked_deps:
                checked_deps = True
                if pkg in info.path_deps:
                    return info.path_deps[pkg]
            if info.name == pkg:
                return "" if not anc else f"{anc}/"
    prefixes = dart.packages.get(pkg)
    return prefixes[0] if prefixes else None
