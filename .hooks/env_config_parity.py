"""HE-ENV-CONFIG: recursive parity, hosted value validation, and cross-environment collision checks."""

from __future__ import annotations

import ipaddress
import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from env_config_values import (
    ENV_DIR,
    HOST_KEY_WORDS,
    PLACEHOLDER_HOST_RE,
    PLACEHOLDER_RE,
    PROJECT_ID_KEYS,
    SHARED_API_ROOT_KEYS,
    STRIPE_LIVE_KEY_RE,
    STRIPE_TEST_KEY_RE,
    FlatEnv,
    KeyPath,
    bare_host_candidate,
    canonical_bare_domain,
    canonical_url_and_host,
    display_key,
    escape_unsafe_chars,
    flatten_json,
    is_isolating_key,
    is_loopback_host,
    is_secret_key,
    is_secret_value,
    json_type,
    key_words,
    parse_url_safe,
    parse_valid_port,
    per_project_hosts,
)

SENTRY_DSN_PATH_RE = re.compile(r"^/(?:.+/)?[0-9]+$")
NON_HOST_SCHEMES = frozenset(
    {"mailto", "tel", "urn", "data", "blob", "about", "javascript", "sms"}
)
BARE_HOST_ONLY_WORDS = frozenset({"host", "hostname", "domain"})

type CollisionRecord = tuple[str, bool, dict[str, object] | None]


def safe_owner_pattern(raw: str) -> str:
    """Return a diagnostic-safe owner pattern, redacting any secret-shaped token or segment."""
    if is_secret_value(raw) or any(
        is_secret_value(part) for part in PurePosixPath(raw).parts if part
    ):
        return "<redacted-pattern>"
    return escape_unsafe_chars(raw)


def _object_group_parity(key: KeyPath, env_vals: dict[str, list[object]]) -> list[str]:
    flat_by_env = {
        env: [flatten_json(item) for item in vals if isinstance(item, dict)]
        for env, vals in env_vals.items()
    }
    flat_by_env = {env: objs for env, objs in flat_by_env.items() if objs}
    if not flat_by_env:
        return []
    all_sub_keys = sorted(
        {sub for objs in flat_by_env.values() for obj in objs for sub in obj}
    )
    findings: list[str] = []
    for env, objs in sorted(flat_by_env.items()):
        missing = [
            display_key((*key, *sub))
            for sub in all_sub_keys
            if any(sub not in obj for obj in objs)
        ]
        if missing:
            findings.append(
                f"{ENV_DIR}/{env}.json:1 misses keys present in other environments: "
                + ", ".join(missing)
            )
    for sub in all_sub_keys:
        sub_vals = {
            env: [obj[sub][1] for obj in objs if sub in obj]
            for env, objs in flat_by_env.items()
        }
        findings.extend(_value_group_parity((*key, *sub), sub_vals))
    return findings


def _list_group_parity(key: KeyPath, env_vals: dict[str, list[object]]) -> list[str]:
    elems_by_env = {
        env: [elem for item in vals if isinstance(item, list) for elem in item]
        for env, vals in env_vals.items()
    }
    active = {env: elems for env, elems in elems_by_env.items() if elems}
    if not active:
        return []
    return _value_group_parity((*key, "[]"), active)


def _value_group_parity(key: KeyPath, env_vals: dict[str, list[object]]) -> list[str]:
    active = {env: vals for env, vals in env_vals.items() if vals}
    if not active:
        return []
    kinds_by_env = {env: {json_type(v) for v in vals} for env, vals in active.items()}
    non_null = {kind for ks in kinds_by_env.values() for kind in ks if kind != "null"}
    has_null = any("null" in ks for ks in kinds_by_env.values())
    if len(non_null) > 1 or (has_null and non_null & {"object", "list"}):
        return [
            f"{ENV_DIR}: key {display_key(key)} has mismatched array element types across environments"
        ]
    if non_null == {"object"}:
        return _object_group_parity(key, active)
    if non_null == {"list"}:
        return _list_group_parity(key, active)
    return []


def parity_findings(parsed: dict[str, FlatEnv]) -> list[str]:
    """Verify key-path parity and JSON/array element type parity across environments."""
    if len(parsed) < 2:
        return []
    findings: list[str] = []
    all_keys = sorted({key for leaves in parsed.values() for key in leaves})
    for env, leaves in sorted(parsed.items()):
        missing = [display_key(key) for key in all_keys if key not in leaves]
        if missing:
            findings.append(
                f"{ENV_DIR}/{env}.json:1 misses keys present in other environments: "
                + ", ".join(missing)
            )
    for key in all_keys:
        kinds = {env: leaves[key][0] for env, leaves in parsed.items() if key in leaves}
        non_null = {kind for kind in kinds.values() if kind != "null"}
        if len(non_null) > 1 or (
            "null" in kinds.values() and non_null & {"object", "list"}
        ):
            summary = ", ".join(f"{env}={kind}" for env, kind in sorted(kinds.items()))
            findings.append(
                f"{ENV_DIR}: key {display_key(key)} has mismatched JSON types across environments ({summary})"
            )
        elif non_null == {"list"}:
            env_lists = {
                env: [leaves[key][1]]
                for env, leaves in parsed.items()
                if key in leaves and isinstance(leaves[key][1], list)
            }
            findings.extend(_list_group_parity(key, env_lists))
    return findings


def _canonical_num(value: float) -> int | float:
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _normalized_scalar_id(value: object) -> tuple[str, object] | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return ("num", _canonical_num(value))
    if isinstance(value, str) and (stripped := value.strip()):
        return ("str", stripped)
    return None


def _is_sentry_dsn(
    key_path: KeyPath, raw_text: str, canon_url: str, host: str | None
) -> bool:
    scheme = canon_url.split("://", 1)[0].lower() if "://" in canon_url else ""
    if scheme not in {"http", "https"}:
        return False
    candidate = f"https:{raw_text}" if raw_text.startswith("//") else raw_text
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    if (
        not parsed.username
        or parsed.password
        or not SENTRY_DSN_PATH_RE.fullmatch(parsed.path.rstrip("/") or "/")
    ):
        return False
    if host and (host == "sentry.io" or host.endswith(".sentry.io")):
        return True
    words = {w for part in key_path for w in key_words(part)}
    return "sentry" in words and "dsn" in words


def _canonical_bare_domain_token(text: str) -> str | None:
    bare = canonical_bare_domain(text)
    if bare is None:
        return None
    if text.count(":") == 1:
        _, port_part = text.split(":", 1)
        if (port_num := parse_valid_port(port_part)) is not None:
            return f"domain:{bare}:{port_num}"
    return f"domain:{bare}"


def _scalar_collision_token(
    key_path: KeyPath, value: object
) -> tuple[str, bool] | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return (
            (f"num:{_canonical_num(value)}", False)
            if is_isolating_key(key_path)
            else None
        )
    if not isinstance(value, str) or not (text := value.strip()):
        return None
    canon_url, host = canonical_url_and_host(text)
    if canon_url is not None:
        return (
            None
            if _is_sentry_dsn(key_path, text, canon_url, host)
            else (f"url:{canon_url}", False)
        )
    is_host_key = bool(key_path and (set(key_words(key_path[-1])) & HOST_KEY_WORDS))
    if is_isolating_key(key_path) or is_host_key:
        if dom_tok := _canonical_bare_domain_token(text):
            return (dom_tok, False)
        if is_isolating_key(key_path):
            return (f"str:{text}", False)
    return None


def _index_project_id_siblings(leaves: FlatEnv) -> dict[KeyPath, dict[str, object]]:
    by_prefix: dict[KeyPath, dict[str, object]] = {}
    for key_path, (_, val) in leaves.items():
        if key_path and "".join(key_words(key_path[-1])) in PROJECT_ID_KEYS:
            by_prefix.setdefault(key_path[:-1], {})[key_path[-1]] = val
    return by_prefix


def _walk_collision_value(
    key_path: KeyPath,
    value: object,
    pid_sibs: dict[str, object] | None,
    records: dict[KeyPath, list[CollisionRecord]],
    hosts: dict[str, set[KeyPath]],
) -> None:
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                sub_leaves = flatten_json(item)
                sub_pid = _index_project_id_siblings(sub_leaves)
                for sub_path, (_, sub_val) in sub_leaves.items():
                    _walk_collision_value(
                        (*key_path, "[]", *sub_path),
                        sub_val,
                        sub_pid.get(sub_path[:-1]),
                        records,
                        hosts,
                    )
            else:
                _walk_collision_value(key_path, item, pid_sibs, records, hosts)
        return
    if isinstance(value, str) and (stripped := value.strip()):
        canon_url, host = canonical_url_and_host(stripped)
        if canon_url is not None and _is_sentry_dsn(
            key_path, stripped, canon_url, host
        ):
            return
        if proj_hosts := per_project_hosts(stripped):
            for proj in proj_hosts:
                hosts.setdefault(proj, set()).add(key_path)
                records.setdefault(key_path, []).append((f"host:{proj}", True, None))
            return
    if (token_entry := _scalar_collision_token(key_path, value)) is not None:
        is_api_root = bool(
            key_path and "".join(key_words(key_path[-1])) in SHARED_API_ROOT_KEYS
        )
        records.setdefault(key_path, []).append(
            (*token_entry, pid_sibs if is_api_root else None)
        )


def _shares_with_production(shared_envs: list[str]) -> bool:
    return len(shared_envs) > 1 and "production" in shared_envs


def _distinct_sibling_ids(
    shared_envs: list[str], env_sibs: dict[str, list[dict[str, object] | None]]
) -> bool:
    """True when one sibling project ID keeps production apart from every other environment."""
    if any(sib is None for env in shared_envs for sib in env_sibs[env]):
        return False
    first_sibs = [sib for sib in env_sibs[shared_envs[0]] if sib is not None]
    for sib_key in {k for sib in first_sibs for k in sib}:
        ids: dict[str, set[tuple[str, object]]] = {}
        for env in shared_envs:
            norms = [
                _normalized_scalar_id(sib.get(sib_key))
                for sib in env_sibs[env]
                if sib is not None
            ]
            if not norms or any(norm is None for norm in norms):
                break
            ids[env] = {norm for norm in norms if norm is not None}
        else:
            others = set().union(
                *(found for env, found in ids.items() if env != "production")
            )
            if not ids.get("production", set()) & others:
                return True
    return False


def _key_collision_findings(
    key: KeyPath,
    envs: list[str],
    env_records: dict[str, dict[KeyPath, list[CollisionRecord]]],
    reported_hosts: set[str],
    reported_token_envs: dict[str, set[str]],
) -> list[str]:
    seen: dict[tuple[str, bool], dict[str, list[dict[str, object] | None]]] = {}
    for env in envs:
        for token, is_proj_host, siblings in env_records[env].get(key, ()):
            seen.setdefault((token, is_proj_host), {}).setdefault(env, []).append(
                siblings
            )
    findings: list[str] = []
    is_api_root = bool(key and "".join(key_words(key[-1])) in SHARED_API_ROOT_KEYS)
    for (token, is_proj_host), env_sibs in seen.items():
        shared_envs = sorted(env_sibs)
        if not _shares_with_production(shared_envs):
            continue
        if (
            not is_proj_host
            and is_api_root
            and _distinct_sibling_ids(shared_envs, env_sibs)
        ):
            continue
        reported_token_envs.setdefault(token, set()).update(shared_envs)
        if is_proj_host:
            reported_hosts.add(token.removeprefix("host:"))
        pair = " and ".join(f"{ENV_DIR}/{env}.json" for env in shared_envs)
        findings.append(
            f"{pair} share the same {display_key(key)} value; production needs its own isolated value"
        )
    return findings


def _cross_field_token_collisions(
    envs: list[str],
    env_records: dict[str, dict[KeyPath, list[CollisionRecord]]],
    reported_token_envs: dict[str, set[str]],
) -> list[str]:
    by_token: dict[str, dict[str, list[tuple[KeyPath, dict[str, object] | None]]]] = {}
    for env in envs:
        for key, items in env_records[env].items():
            for token, is_proj_host, siblings in items:
                if not is_proj_host:
                    by_token.setdefault(token, {}).setdefault(env, []).append(
                        (key, siblings)
                    )
    findings: list[str] = []
    for token, env_hits in sorted(by_token.items()):
        shared_envs = sorted(env_hits)
        if not _shares_with_production(shared_envs) or set(
            shared_envs
        ) <= reported_token_envs.get(token, set()):
            continue
        raw_keys = sorted({key for hits in env_hits.values() for key, _ in hits})
        if len(raw_keys) <= 1:
            continue
        all_api_roots = all(
            bool(key) and "".join(key_words(key[-1])) in SHARED_API_ROOT_KEYS
            for key in raw_keys
        )
        env_sibs = {env: [sib for _, sib in hits] for env, hits in env_hits.items()}
        if all_api_roots and _distinct_sibling_ids(shared_envs, env_sibs):
            continue
        pair = " and ".join(f"{ENV_DIR}/{env}.json" for env in shared_envs)
        labels = ", ".join(sorted(display_key(key) for key in raw_keys))
        findings.append(
            f"{pair} share the same isolated value across fields ({labels}); "
            "production needs its own isolated value"
        )
    return findings


def collision_findings(parsed: dict[str, FlatEnv]) -> list[str]:
    """Detect values that production shares with another environment (same-key, cross-field, vendor host)."""
    envs = sorted(parsed)
    if len(envs) < 2:
        return []
    env_records: dict[str, dict[KeyPath, list[CollisionRecord]]] = {}
    host_owners: dict[str, list[str]] = {}
    host_fields: dict[str, set[KeyPath]] = {}
    for env in envs:
        records: dict[KeyPath, list[CollisionRecord]] = {}
        hosts: dict[str, set[KeyPath]] = {}
        pid_by_prefix = _index_project_id_siblings(parsed[env])
        for key_path, (_, value) in sorted(parsed[env].items()):
            _walk_collision_value(
                key_path, value, pid_by_prefix.get(key_path[:-1]), records, hosts
            )
        env_records[env] = records
        for host, keys in sorted(hosts.items()):
            host_owners.setdefault(host, []).append(env)
            host_fields.setdefault(host, set()).update(keys)
    findings: list[str] = []
    reported_hosts: set[str] = set()
    reported_token_envs: dict[str, set[str]] = {}
    for key in sorted({k for recs in env_records.values() for k in recs}):
        findings.extend(
            _key_collision_findings(
                key, envs, env_records, reported_hosts, reported_token_envs
            )
        )
    findings.extend(
        _cross_field_token_collisions(envs, env_records, reported_token_envs)
    )
    for host, shared_envs in sorted(host_owners.items()):
        if not _shares_with_production(shared_envs) or host in reported_hosts:
            continue
        pair = " and ".join(f"{ENV_DIR}/{env}.json" for env in shared_envs)
        fields = ", ".join(sorted(display_key(key) for key in host_fields[host]))
        findings.append(
            f"{pair} share the same per-project backend host across fields ({fields}); "
            "production needs its own isolated backend"
        )
    return findings


def _has_malformed_bare_port(key_path: KeyPath, stripped: str) -> bool:
    if not key_path or "/" in stripped or any(ch.isspace() for ch in stripped):
        return False
    leaf_words = set(key_words(key_path[-1]))
    if not (leaf_words & HOST_KEY_WORDS):
        return False
    if stripped.startswith("["):
        if "]" not in stripped:
            return True
        host_part, rest = stripped[1:].split("]", 1)
        if rest and (not rest.startswith(":") or parse_valid_port(rest[1:]) is None):
            return True
        try:
            ipaddress.IPv6Address(host_part)
        except ValueError:
            return True
        return False
    if stripped.count(":") != 1:
        return False
    host_part, port_part = stripped.split(":", 1)
    if host_part.lower() in NON_HOST_SCHEMES:
        return False
    looks_host = (
        not host_part
        or "." in host_part
        or host_part.lower() == "localhost"
        or bool(leaf_words & BARE_HOST_ONLY_WORDS)
    )
    return looks_host and (not host_part or parse_valid_port(port_part) is None)


def _host_and_key_mode_findings(
    env: str,
    path: str,
    label: str,
    key_path: KeyPath,
    stripped: str,
    *,
    redact_value: bool = False,
) -> list[str]:
    findings: list[str] = []
    _, host, _, _, _, malformed = parse_url_safe(stripped)
    if malformed:
        findings.append(f"{path}:1 holds a malformed URL at {label}")
    elif host is not None:
        if env != "local" and is_loopback_host(host):
            shown = (
                "<redacted>"
                if (redact_value or is_secret_value(host, key_path))
                else host
            )
            findings.append(
                f"{path}:1 points {label} at loopback host {shown} in {env}"
            )
    elif _has_malformed_bare_port(key_path, stripped):
        findings.append(f"{path}:1 holds a malformed host/port at {label}")
    elif (
        env != "local"
        and (bare := bare_host_candidate(key_path, stripped))
        and is_loopback_host(bare)
    ):
        shown = (
            "<redacted>" if (redact_value or is_secret_value(bare, key_path)) else bare
        )
        findings.append(f"{path}:1 points {label} at loopback host {shown} in {env}")
    if env == "production" and STRIPE_TEST_KEY_RE.search(stripped):
        findings.append(f"{path}:1 uses a test key at {label} in production")
    if env != "production" and STRIPE_LIVE_KEY_RE.search(stripped):
        findings.append(f"{path}:1 uses a live publishable key at {label} in {env}")
    return findings


def _scalar_value_findings(
    env: str, path: str, label: str, key_path: KeyPath, kind: str, value: object
) -> list[str]:
    from env_config_values import raw_url_authority

    findings: list[str] = []
    secret_val = is_secret_value(value, key_path)
    if secret_val:
        findings.append(
            f"{path}:1 stores a secret value at {label}; move secrets to CI or gitignored .env.local"
        )
    if kind == "null" and env != "local":
        findings.append(
            f"{path}:1 sets {label} to null; hosted environments need real values"
        )
    if not isinstance(value, str):
        return findings
    stripped = value.strip()
    authority = raw_url_authority(stripped)
    has_placeholder = bool(
        PLACEHOLDER_RE.fullmatch(stripped)
        or (authority is not None and PLACEHOLDER_HOST_RE.search(authority))
    )
    if not stripped and env != "local":
        findings.append(
            f"{path}:1 leaves {label} blank; hosted environments need real values"
        )
    elif has_placeholder and env != "local":
        findings.append(f"{path}:1 leaves placeholder value at {label}")
    redact_val = secret_val or is_secret_key(key_path)
    findings.extend(
        _host_and_key_mode_findings(
            env, path, label, key_path, stripped, redact_value=redact_val
        )
    )
    return findings


def _array_value_findings(
    env: str, path: str, label: str, key_path: KeyPath, items: list[object]
) -> list[str]:
    findings: list[str] = []
    for idx, item in enumerate(items):
        item_label = f"{label}[{idx}]"
        if isinstance(item, dict):
            for sub_path, (sub_kind, sub_val) in sorted(flatten_json(item).items()):
                full_path = (*key_path, *sub_path)
                full_label = f"{item_label}.{display_key(sub_path)}"
                if is_secret_key(full_path):
                    findings.append(
                        f"{path}:1 stores secret key {full_label}; move secrets to CI or gitignored .env.local"
                    )
                if sub_kind == "list" and isinstance(sub_val, list):
                    findings.extend(
                        _array_value_findings(env, path, full_label, full_path, sub_val)
                    )
                else:
                    findings.extend(
                        _scalar_value_findings(
                            env, path, full_label, full_path, sub_kind, sub_val
                        )
                    )
        elif isinstance(item, list):
            findings.extend(
                _array_value_findings(env, path, item_label, key_path, item)
            )
        else:
            findings.extend(
                _scalar_value_findings(
                    env, path, item_label, key_path, json_type(item), item
                )
            )
    return findings


def value_findings(env: str, path: str, leaves: FlatEnv) -> list[str]:
    """Validate every flattened key path (including array members) for one environment file."""
    findings: list[str] = []
    for key_path, (kind, value) in sorted(leaves.items()):
        label = display_key(key_path)
        if is_secret_key(key_path):
            findings.append(
                f"{path}:1 stores secret key {label}; move secrets to CI or gitignored .env.local"
            )
        if kind == "list" and isinstance(value, list):
            findings.extend(_array_value_findings(env, path, label, key_path, value))
        else:
            findings.extend(
                _scalar_value_findings(env, path, label, key_path, kind, value)
            )
    return findings
