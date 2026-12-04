"""HE-ENV-CONFIG: stdlib-only entry point for policy, activation, full/quick checks, and CLI."""

from __future__ import annotations

import re
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, NoReturn

if TYPE_CHECKING:
    from env_config_values import FlatEnv
    from gate_config import JsonValue

ENV_DIR = "environments"
ENV_CONFIG_HEADER = (
    "HE-ENV-CONFIG: A project that declares environments keeps non-secret settings per environment in "
    "environments/<name>.json (local always, plus each declared environment), "
    "keeps secrets out of Git, and reads environment values through declared config owners; "
    "fix the cause, never suppress it."
)
ENV_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
SCHEMA_SUFFIX = ".schema.json"


def _bad_policy(message: str) -> NoReturn:
    from shipping import ShippingError

    raise ShippingError(message)


def _validate_owner_entries(owners: object) -> None:
    from env_config_parity import safe_owner_pattern

    if not isinstance(owners, list) or any(
        not isinstance(item, str) or not item.strip() for item in owners
    ):
        _bad_policy("shipping config_owners must be non-empty path strings")
    for item in owners:
        pattern = str(item).strip()
        parts = PurePosixPath(pattern).parts
        if pattern.startswith("/") or ".." in parts:
            _bad_policy(
                f"shipping config_owners entry {safe_owner_pattern(pattern)} must stay inside the repository"
            )
        if "**" in parts or "**" in pattern:
            _bad_policy(
                f"shipping config_owners entry {safe_owner_pattern(pattern)} cannot use '**'"
            )
        if pattern in {"*", "./*"}:
            _bad_policy(
                f"shipping config_owners entry {safe_owner_pattern(pattern)} cannot match the whole repository"
            )


def validate_shipping_env_keys(raw: dict[str, JsonValue]) -> None:
    """Validate optional `environments` and `config_owners` keys inside `shipping`."""
    if "environments" in raw:
        envs = raw["environments"]
        if not isinstance(envs, list) or any(
            not isinstance(item, str) or not ENV_NAME_RE.fullmatch(item)
            for item in envs
        ):
            _bad_policy(
                "shipping environments must be lowercase names (letters, digits, hyphens)"
            )
        names = [str(item) for item in envs]
        if len(set(names)) != len(names):
            _bad_policy("shipping environments must be unique")
        if names and "local" not in names:
            _bad_policy('shipping environments must include "local"')
    if "config_owners" in raw:
        _validate_owner_entries(raw["config_owners"])


def read_env_policy(
    root: Path, *, strict: bool = False
) -> tuple[bool, list[str] | None, list[str], str | None]:
    """Return `(has_shipping, environments_or_none, config_owners, policy_error)`."""
    from project_files import read_project_file

    path = root / "hard-eng.gates.json"
    if not path.is_file():
        return False, None, [], None
    try:
        payload = read_project_file(path, root)
    except (OSError, ValueError, TypeError, RecursionError) as error:
        return False, None, [], str(error) if strict else None
    if not isinstance(payload, dict):
        return (
            False,
            None,
            [],
            "hard-eng.gates.json must be a JSON object" if strict else None,
        )
    if "shipping" not in payload:
        return False, None, [], None
    shipping = payload["shipping"]
    if not isinstance(shipping, dict):
        return True, None, [], "shipping policy must be an object" if strict else None
    if strict:
        try:
            validate_shipping_env_keys(shipping)
        except ValueError as error:
            return True, None, [], str(error)
    raw_envs = shipping.get("environments")
    envs = (
        [item for item in raw_envs if isinstance(item, str)]
        if isinstance(raw_envs, list)
        else None
    )
    raw_owners = shipping.get("config_owners")
    owners = (
        [item for item in raw_owners if isinstance(item, str)]
        if isinstance(raw_owners, list)
        else []
    )
    return True, envs, owners, None


def _is_schema_file(name: str) -> bool:
    base = PurePosixPath(name).name.lower()
    return base == "schema.json" or base.endswith(SCHEMA_SUFFIX)


def all_env_entries(root: Path, names: list[str]) -> list[str]:
    """All live tracked/untracked entries at or under `environments/` (excluding schemas)."""
    from env_config_values import has_symlink_component

    found: list[str] = []
    seen: set[str] = set()
    env_dir = root / ENV_DIR
    if env_dir.is_symlink():
        found.append(ENV_DIR)
        seen.add(ENV_DIR)
    elif env_dir.is_dir():
        for child in sorted(env_dir.iterdir(), key=lambda p: p.name):
            if child.is_symlink():
                rel = f"{ENV_DIR}/{child.name}"
                found.append(rel)
                seen.add(rel)
    for name in sorted(names):
        if name in seen or not (name == ENV_DIR or name.startswith(f"{ENV_DIR}/")):
            continue
        is_link = has_symlink_component(root, name)
        if _is_schema_file(name) and name.count("/") == 1 and not is_link:
            continue
        if is_link or (root / name).exists():
            found.append(name)
            seen.add(name)
    return found


def env_json_files(names: list[str]) -> list[str]:
    """Direct `environments/*.json` files (excluding schemas)."""
    return sorted(
        name
        for name in names
        if name.startswith(f"{ENV_DIR}/")
        and name.count("/") == 1
        and name.endswith(".json")
        and not _is_schema_file(name)
    )


def load_env_json_file(
    root: Path, path: str, fallback_text: str | None = None
) -> tuple[dict[str, object] | None, list[str]]:
    """Decode `environments/<name>.json` as strict UTF-8 and parse as a non-empty JSON object."""
    from env_config_values import has_symlink_component, load_env_json

    if has_symlink_component(root, path):
        return None, [
            f"{path}:1 is a symlink; keep environment configs as regular files"
        ]
    full = root / path
    if full.is_file():
        try:
            text = full.read_bytes().decode("utf-8")
        except UnicodeDecodeError as error:
            return None, [f"{path}:1 is not valid UTF-8 ({error.reason})"]
    elif fallback_text is not None:
        text = fallback_text
    else:
        return None, [f"{path}:1 cannot be read"]
    return load_env_json(path, text)


def _env_layout_findings(root: Path, entries: list[str]) -> tuple[list[str], list[str]]:
    from env_config_values import has_symlink_component

    findings: list[str] = []
    valid_paths: list[str] = []
    env_dir_is_link = (root / ENV_DIR).is_symlink()
    if env_dir_is_link:
        findings.append(
            f"{ENV_DIR}:1 is a symlink; keep environment configs as regular files"
        )
    for name in entries:
        if name == ENV_DIR or env_dir_is_link:
            continue
        if has_symlink_component(root, name):
            findings.append(
                f"{name}:1 is a symlink; keep environment configs as regular files"
            )
            continue
        if name.count("/") != 1 or not name.endswith(".json"):
            findings.append(
                f"{name}:1 is unsupported inside {ENV_DIR}/; store environments as flat {ENV_DIR}/<name>.json files"
            )
            continue
        valid_paths.append(name)
    return valid_paths, findings


def validate_env_files(
    root: Path,
    names: list[str],
    texts: dict[str, str],
    required: list[str],
    declared: list[str] | None,
) -> tuple[dict[str, FlatEnv], list[str]]:
    """Validate required/present `environments/*.json` files, returning parsed leaves and findings."""
    from env_config_parity import collision_findings, parity_findings, value_findings
    from env_config_values import flatten_json

    entries = all_env_entries(root, names)
    valid_paths, findings = _env_layout_findings(root, entries)
    present_by_env: dict[str, str] = {}
    for path in valid_paths:
        stem = PurePosixPath(path).stem
        if not ENV_NAME_RE.fullmatch(stem):
            findings.append(
                f"{path}:1 has invalid environment name {stem!r}; use lowercase letters, digits and hyphens"
            )
            continue
        present_by_env[stem] = path
    for env in required:
        if env not in present_by_env:
            or_declare = (
                ", or list this project's environments in shipping.environments"
                if declared is None and env == "production"
                else ""
            )
            findings.append(
                f"{ENV_DIR}/{env}.json:1 is missing; create non-secret config for the {env} environment{or_declare}"
            )
    if declared is not None:
        for env in sorted(set(present_by_env) - set(declared)):
            findings.append(
                f"{present_by_env[env]}:1 is not listed in shipping.environments"
            )
    parsed: dict[str, FlatEnv] = {}
    for env, path in sorted(present_by_env.items()):
        data, errors = load_env_json_file(root, path, texts.get(path))
        findings.extend(errors)
        if data is not None:
            leaves = flatten_json(data)
            parsed[env] = leaves
            findings.extend(value_findings(env, path, leaves))
    findings.extend(parity_findings(parsed))
    findings.extend(collision_findings(parsed))
    return parsed, findings


def activation_state(
    root: Path, names: list[str], *, strict_policy_file: bool = False
) -> tuple[bool, list[str] | None, list[str], list[str]]:
    """Return `(active, declared, owners, early_findings)`; a project opts in by declaring environments."""
    has_shipping, declared, owners, policy_error = read_env_policy(root, strict=True)
    env_entries = all_env_entries(root, names)
    if policy_error and (has_shipping or env_entries or strict_policy_file):
        return True, declared, owners, [f"hard-eng.gates.json: {policy_error}"]
    return bool(env_entries or declared), declared or None, owners, []


def _present(root: Path, name: str) -> bool:
    return (root / name).exists() or (root / name).is_symlink()


def required_environments(
    root: Path, declared: list[str] | None
) -> tuple[list[str], str | None]:
    """Required environment names, plus the declaration that requires staging when one does."""
    reasons = {
        "hard-eng.gates.json (shipping.environments)": "staging" in (declared or ()),
        f"{ENV_DIR}/staging.json": _present(root, f"{ENV_DIR}/staging.json"),
        "trello.json": _present(root, "trello.json"),
    }
    staging = next((reason for reason, holds in reasons.items() if holds), None)
    required = ["local"] if declared else ["local", "production"]
    if staging is not None:
        required.append("staging")
    for env in declared or ():
        if env not in required:
            required.append(env)
    return required, staging


def env_config_findings(
    root: Path,
    names: list[str] | None = None,
    texts: dict[str, str] | None = None,
) -> list[str]:
    """Run all whole-project HE-ENV-CONFIG checks; empty list when clean or inactive."""
    from env_config_dotenv import dotenv_findings
    from env_config_scan import scan_source_findings
    from whole_project import listed_names, text_files

    all_names = listed_names(root) if names is None else names
    all_texts = text_files(root, all_names) if texts is None else texts
    active, declared, owners, early = activation_state(root, all_names)
    if early:
        return early
    if not active:
        return []
    required, staging = required_environments(root, declared)
    findings: list[str] = []
    if declared is not None and staging is not None and "staging" not in declared:
        findings.append(
            f'hard-eng.gates.json: {staging} requires staging; add "staging" to shipping.environments'
        )
    parsed, file_errors = validate_env_files(
        root, all_names, all_texts, required, declared
    )
    findings.extend(file_errors)
    dotenv_envs = sorted(
        set(required)
        | set(parsed)
        | {PurePosixPath(p).stem.lower() for p in env_json_files(all_names)}
    )
    findings.extend(dotenv_findings(root, all_names, dotenv_envs))
    findings.extend(scan_source_findings(root, all_names, all_texts, parsed, owners))
    return findings


def _is_config_path(name: str) -> bool:
    from env_config_scan import PACKAGE_MANIFESTS

    base = PurePosixPath(name).name
    low = base.lower()
    if name in {"hard-eng.gates.json", "trello.json", ENV_DIR} or name.startswith(
        f"{ENV_DIR}/"
    ):
        return True
    if base in {".gitignore", ".gitattributes"} or base in PACKAGE_MANIFESTS:
        return True
    return low == ".env" or low.startswith(".env.")


def _cached_repo_names(root: Path, changed: set[str]) -> list[str] | None:
    gm = sys.modules.get("generated_marks")
    listed = gm.LISTINGS.get(root.resolve()) if gm is not None else None
    if listed is None:
        return None
    all_set = {
        entry.partition("\t")[2] or entry for entry in listed.split("\0") if entry
    }
    if any(name not in all_set and (root / name).exists() for name in changed):
        return None
    return sorted(all_set)


def _quick_source_findings(
    root: Path,
    added: dict[str, list[tuple[int, str]]],
    changed: set[str],
    changed_sources: list[str],
) -> list[str]:
    from env_config_scan import is_exempt_source, scan_source_findings
    from env_config_values import flatten_json
    from whole_project import listed_names, text_files

    all_names = _cached_repo_names(root, changed)
    if all_names is None:
        all_names = listed_names(root)
    active, _, owners, early = activation_state(root, all_names)
    if early:
        return early
    if not active:
        return []
    needed = sorted(
        set(changed_sources)
        | set(env_json_files(all_names))
        | {name for name in all_names if not is_exempt_source(name)}
    )
    texts = text_files(root, needed)
    parsed: dict[str, FlatEnv] = {}
    for path in env_json_files(all_names):
        data, _ = load_env_json_file(root, path, texts.get(path))
        if data is not None:
            parsed[PurePosixPath(path).stem] = flatten_json(data)
    return scan_source_findings(root, all_names, texts, parsed, owners, added=added)


def env_config_quick_check(
    root: Path,
    added: dict[str, list[tuple[int, str]]],
    changed: set[str],
) -> None:
    """Fast quick-mode gate: full check on config edits, changed-line scan on source edits."""
    env_dir = root / ENV_DIR
    has_env_dir = env_dir.exists() or env_dir.is_symlink()
    has_shipping = read_env_policy(root, strict=False)[0]
    if not has_env_dir and not has_shipping:
        return
    if any(_is_config_path(name) for name in changed):
        found = env_config_findings(root)
    else:
        from env_config_scan import is_exempt_source

        changed_sources = [name for name in sorted(added) if not is_exempt_source(name)]
        found: list[str] = (
            _quick_source_findings(root, added, changed, changed_sources)
            if changed_sources
            else []
        )
    if found:
        raise ValueError(
            "\n".join([ENV_CONFIG_HEADER, *(f"  {item}" for item in found)])
        )


def env_config_command(root: Path) -> int:
    """CLI entry point for `python3 .hooks/hard-eng.py env-config`."""
    from env_config_values import escape_unsafe_chars
    from whole_project import listed_names, text_files

    names = listed_names(root)
    texts = text_files(root, names)
    active, _, _, early = activation_state(root, names, strict_policy_file=True)
    if early:
        print(
            "\n".join(
                escape_unsafe_chars(line)
                for line in [ENV_CONFIG_HEADER, *(f"  {item}" for item in early)]
            )
        )
        return 1
    if not active:
        print(
            "HE-ENV-CONFIG: inactive (no environments/ files and no shipping.environments)."
        )
        return 0
    if found := env_config_findings(root, names, texts):
        print(
            "\n".join(
                escape_unsafe_chars(line)
                for line in [ENV_CONFIG_HEADER, *(f"  {item}" for item in found)]
            )
        )
        return 1
    print("HE-ENV-CONFIG: clean.")
    return 0
