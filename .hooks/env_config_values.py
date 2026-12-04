"""HE-ENV-CONFIG: strict JSON parsing, URL/loopback checks, secret detection, and key classification."""

from __future__ import annotations

import base64
import ipaddress
import json
import math
import re
import socket
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, unquote, urlsplit

ENV_DIR = "environments"
MAX_JSON_DEPTH = 64

CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[._/-]+")
B64URL_SEG_RE = re.compile(r"^[A-Za-z0-9_-]+$")
ALWAYS_SECRET_WORDS = frozenset(
    [
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "pwd",
        "credential",
        "credentials",
        "bearer",
        "hmac",
    ]
)
SENSITIVE_ANCESTOR_WORDS = frozenset(
    ["servicerole", "private", "credentials", "credential", "secrets", "secret"]
)
_SECRET_COMPOUND_ROOTS = [
    "privatekey",
    "servicerole",
    "servicerolekey",
    "apikey",
    "databaseurl",
    "dburl",
    "connectionstring",
    "signingkey",
    "encryptionkey",
    "masterkey",
    "authkey",
    "accesskey",
    "certkey",
    "webhookkey",
]
SECRET_COMPOUNDS = frozenset(
    word for root in _SECRET_COMPOUND_ROOTS for word in (root, f"{root}s")
)
PUBLIC_API_QUALIFIERS = frozenset(
    ["public", "publishable", "site", "vapid", "firebase"]
)
NON_SECRET_TOKEN_PREFIXES = frozenset(
    [
        "max",
        "min",
        "budget",
        "context",
        "input",
        "output",
        "prompt",
        "completion",
        "window",
        "chunk",
        "total",
    ]
)
URL_SUFFIXES = frozenset({"url", "uri", "endpoint"})
METADATA_SUFFIXES = frozenset(
    [
        "url",
        "uri",
        "endpoint",
        "issuer",
        "ttl",
        "seconds",
        "ms",
        "minutes",
        "hours",
        "days",
        "header",
        "headername",
        "name",
        "prefix",
        "type",
        "claim",
        "expiry",
        "lifetime",
        "length",
        "minlength",
        "maxlength",
        "algorithm",
        "alg",
        "policy",
        "format",
        "version",
    ]
)
AUTH_WRAPPER_RE = re.compile(r"^(?:Bearer|Basic|Token)\s+(\S+)$", re.IGNORECASE)
SECRET_VALUE_RE = re.compile(
    r"^(?:sk_(?:live|test)_|rk_(?:live|test)_|whsec_|sb_secret_|sbp_|gh[pousr]_|"
    r"github_pat_|glpat-|gloas-|glrt-|xox[bpas]-|(?:AKIA|ASIA)[0-9A-Z]{16}|"
    r"SG\.[A-Za-z0-9_-]{10,}|re_[A-Za-z0-9_-]{16,}|"
    r"-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE\s+KEY(?:\s+BLOCK)?-----)"
)
SECRET_WEBHOOK_URL_RE = re.compile(
    r"^https?://(?:[^/@\s]*@)?(?:"
    r"hooks\.slack(?:-gov)?\.com(?::\d+)?/services/[A-Za-z0-9]+/[A-Za-z0-9]+/[A-Za-z0-9_-]{8,}|"
    r"(?:(?:ptb|canary)\.)?discord(?:app)?\.com(?::\d+)?/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9_-]{16,}|"
    r"api\.telegram\.org(?::\d+)?/bot\d+:[A-Za-z0-9_-]{20,}|"
    r"webhook\.office\.com(?::\d+)?/webhookb2/[0-9a-f-]+@[0-9a-f-]+/IncomingWebhook/[0-9a-f]+/[0-9a-f-]+)",
    re.IGNORECASE,
)
GOOGLE_API_KEY_RE = re.compile(r"^AIza[0-9A-Za-z_-]{20,}$")
STRIPE_TEST_KEY_RE = re.compile(r"^(?:pk|rk)_test_")
STRIPE_LIVE_KEY_RE = re.compile(r"^pk_live_")
PLACEHOLDER_RE = re.compile(
    r"^(?:TODO|FIXME|TBD|CHANGEME|REPLACE[-_]?ME|PLACEHOLDER|YOUR[_-].*|<[^<>\n]+>)$",
    re.IGNORECASE,
)
PLACEHOLDER_HOST_RE = re.compile(r"<[^<>\n]+>")
SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
WEB_SCHEME_COLON_RE = re.compile(r"^(?:https?|wss?):", re.IGNORECASE)
BARE_DOMAIN_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,24}|xn--[a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?)$",
    re.IGNORECASE,
)
HOST_KEY_WORDS = frozenset(
    {"host", "hostname", "domain", "origin", "url", "uri", "endpoint"}
)
SHARED_API_ROOT_KEYS = frozenset({"apiurl", "baseurl", "endpoint"})
PROJECT_ID_KEYS = frozenset(
    {"projectid", "projectref", "tenantid", "accountid", "appid"}
)
ISOLATING_KEY_COMPOUNDS = frozenset(
    [
        "appurl",
        "siteurl",
        "weburl",
        "frontendurl",
        "baseurl",
        "apiurl",
        "origin",
        "domain",
        "hostname",
        "webhookurl",
        "callbackurl",
        "redirecturl",
        "redirecturi",
        "supabaseurl",
        "projectid",
        "projectref",
        "siteid",
        "appid",
        "wabaid",
        "phonenumberid",
        "measurementid",
        "workername",
        "publishablekey",
        "anonkey",
        "vapidpublickey",
        "sitekey",
    ]
)
PER_PROJECT_HOST_RE = re.compile(
    r"(?:\.supabase\.co|\.workers\.dev|\.pages\.dev|\.vercel\.app|"
    r"\.netlify\.app|\.fly\.dev|\.run\.app|\.firebaseapp\.com|\.web\.app)$",
    re.IGNORECASE,
)
DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443, "ftp": 21}
HOST_REQUIRED_SCHEMES = frozenset({"http", "https", "ws", "wss", "ftp"})
URL_CREDENTIAL_PARAM_KEYS = frozenset(
    [
        "sig",
        "signature",
        "sas",
        "sastoken",
        "sharedaccesssignature",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-goog-signature",
        "x-goog-credential",
    ]
)
BAD_HOST_CHARS = frozenset('#?%[]<>"{}|^`\\/@ ')

type KeyPath = tuple[str, ...]
type FlatEnv = dict[KeyPath, tuple[str, object]]


def escape_unsafe_chars(text: str) -> str:
    """Escape control characters and lone UTF-16 surrogates for safe diagnostics."""
    if not any(
        0xD800 <= ord(ch) <= 0xDFFF or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text
    ):
        return text
    return "".join(
        f"\\u{ord(ch):04x}"
        if 0xD800 <= ord(ch) <= 0xDFFF or ord(ch) < 0x20 or ord(ch) == 0x7F
        else ch
        for ch in text
    )


def has_symlink_component(root: Path, name: str) -> bool:
    """True when `name` or any parent directory under `root` is a symlink."""
    current = root
    for part in PurePosixPath(name).parts:
        if part in {"", "."}:
            continue
        current = current / part
        if current.is_symlink():
            return True
    return False


def _reject_json_constant(constant: str) -> object:
    raise ValueError(f"unsupported JSON constant {constant}")


def _unique_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in JSON object")
        result[key] = value
    return result


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in text)


def _check_json_structure(root_value: object) -> str | None:
    stack: list[tuple[object, int]] = [(root_value, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            return f"exceeds maximum nesting depth ({MAX_JSON_DEPTH})"
        if isinstance(value, str) and _has_lone_surrogate(value):
            return "contains an invalid UTF-16 surrogate"
        if isinstance(value, float) and not math.isfinite(value):
            return "holds a non-finite number"
        if isinstance(value, list):
            stack.extend((item, depth + 1) for item in value)
        elif isinstance(value, dict):
            for key, item in value.items():
                if isinstance(key, str) and _has_lone_surrogate(key):
                    return "contains an invalid UTF-16 surrogate"
                stack.append((item, depth + 1))
    return None


def load_env_json(path: str, text: str) -> tuple[dict[str, object] | None, list[str]]:
    """Parse one `environments/<name>.json` string strictly as a non-empty JSON object."""
    try:
        parsed = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_json_pairs,
        )
    except json.JSONDecodeError as error:
        return None, [
            f"{path}:1 is not valid JSON (line {error.lineno} column {error.colno}: {error.msg})"
        ]
    except (ValueError, RecursionError) as error:
        return None, [f"{path}:1 is not valid JSON ({escape_unsafe_chars(str(error))})"]
    if not isinstance(parsed, dict):
        return None, [f"{path}:1 must hold a JSON object"]
    if not parsed:
        return None, [f"{path}:1 must not be empty"]
    if struct_error := _check_json_structure(parsed):
        return None, [f"{path}:1 {struct_error}"]
    return parsed, []


def json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    return "object"


def flatten_json(data: dict[str, object], prefix: KeyPath = ()) -> FlatEnv:
    """Flatten nested JSON objects to tuple leaf key paths with `(type_name, value)`."""
    leaves: FlatEnv = {}
    for key, value in data.items():
        path = (*prefix, key)
        if isinstance(value, dict):
            if not value:
                leaves[path] = ("object", {})
            else:
                leaves.update(flatten_json(value, path))
        else:
            leaves[path] = (json_type(value), value)
    return leaves


def key_words(text: str) -> list[str]:
    return [word.lower() for word in CAMEL_SPLIT_RE.split(text) if word]


def display_key(key_path: KeyPath) -> str:
    return ".".join(
        "<redacted-key>" if is_secret_value(part) else escape_unsafe_chars(part)
        for part in key_path
    )


def _is_metadata_leaf(words: list[str]) -> bool:
    if len(words) < 2:
        return False
    return words[-1] in METADATA_SUFFIXES or "".join(words[-2:]) in METADATA_SUFFIXES


def _ends_with_secret_compound(words: list[str]) -> bool:
    tails = {"".join(words[-size:]) for size in (2, 3)}
    return bool((tails & SECRET_COMPOUNDS) - {"apikey", "apikeys"})


def _is_setting_leaf(leaf_words: list[str]) -> bool:
    """True for a leaf that names a setting of a secret (length, algorithm, ttl), never a URL."""
    if not leaf_words or leaf_words[-1] in URL_SUFFIXES:
        return False
    return (
        leaf_words[-1] in METADATA_SUFFIXES
        or "".join(leaf_words[-2:]) in METADATA_SUFFIXES
    )


def _is_sensitive_ancestor(anc_words: list[str], leaf_words: list[str]) -> bool:
    if not anc_words or _is_metadata_leaf(anc_words) or _is_setting_leaf(leaf_words):
        return False
    if _ends_with_secret_compound(anc_words):
        return True
    joined = "".join(anc_words)
    is_public_api = bool(set(anc_words) & PUBLIC_API_QUALIFIERS)
    if joined in {"apikey", "apikeys"} and is_public_api:
        return False
    if (
        set(anc_words) & ALWAYS_SECRET_WORDS
        or joined in SENSITIVE_ANCESTOR_WORDS
        or joined in SECRET_COMPOUNDS
    ):
        return True
    if "private" in anc_words and ("key" in anc_words or "keys" in anc_words):
        return True
    if anc_words[-2:] in (["api", "key"], ["api", "keys"]) and not is_public_api:
        return True
    if anc_words[-1] in {"token", "tokens"}:
        return len(anc_words) < 2 or anc_words[-2] not in NON_SECRET_TOKEN_PREFIXES
    return False


def _is_secret_leaf_words(leaf_words: list[str]) -> bool:
    if _is_metadata_leaf(leaf_words):
        return False
    if set(leaf_words) & ALWAYS_SECRET_WORDS:
        return True
    if "private" in leaf_words and ("key" in leaf_words or "keys" in leaf_words):
        return True
    if leaf_words[-2:] in (["api", "key"], ["api", "keys"]) and not (
        set(leaf_words) & PUBLIC_API_QUALIFIERS
    ):
        return True
    if (
        leaf_words[-1] == "tokens"
        and len(leaf_words) >= 2
        and leaf_words[-2] in NON_SECRET_TOKEN_PREFIXES
    ):
        return False
    return leaf_words[-1] in {"token", "tokens"}


def is_secret_key(key_path: KeyPath) -> bool:
    """True when a key path or sensitive ancestor section names a secret."""
    if not key_path:
        return False
    if any(is_secret_value(part) for part in key_path):
        return True
    leaf_words = key_words(key_path[-1])
    if any(
        _is_sensitive_ancestor(key_words(part), leaf_words) for part in key_path[:-1]
    ):
        return True
    if not leaf_words:
        return False
    joined_leaf = "".join(leaf_words)
    if joined_leaf in SECRET_COMPOUNDS:
        parent_firebase = len(key_path) >= 2 and "firebase" in key_words(key_path[-2])
        return not (
            joined_leaf in {"apikey", "apikeys"}
            and (parent_firebase or bool(set(leaf_words) & PUBLIC_API_QUALIFIERS))
        )
    return _ends_with_secret_compound(leaf_words) or _is_secret_leaf_words(leaf_words)


def _decode_b64url_json_obj(segment: str) -> dict[str, object] | None:
    if len(segment) < 2 or not B64URL_SEG_RE.fullmatch(segment):
        return None
    padded = segment + ("=" * (-len(segment) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def is_jwt_token(text: str) -> bool:
    parts = text.split(".")
    if len(parts) != 3:
        return False
    header_seg, payload_seg, sig_seg = parts
    header = _decode_b64url_json_obj(header_seg)
    if header is None or not isinstance(header.get("alg"), str):
        return False
    if _decode_b64url_json_obj(payload_seg) is None:
        return False
    if header["alg"].lower() == "none" and sig_seg == "":
        return True
    return len(sig_seg) >= 8 and bool(B64URL_SEG_RE.fullmatch(sig_seg))


def _token_is_secret(text: str, *, allow_google_key: bool = False) -> bool:
    if SECRET_VALUE_RE.search(text) or is_jwt_token(text):
        return True
    if (match := AUTH_WRAPPER_RE.match(text)) and len(match.group(1)) >= 8:
        return True
    return not allow_google_key and bool(GOOGLE_API_KEY_RE.fullmatch(text))


def raw_url_authority(text: str) -> str | None:
    candidate = f"https:{text}" if text.startswith("//") else text
    if not SCHEME_RE.match(candidate):
        return None
    after = candidate.split("://", 1)[1]
    end = min(
        (pos for sep in "/?#" if (pos := after.find(sep)) >= 0),
        default=len(after),
    )
    return after[:end]


def parse_valid_port(port_part: str) -> int | None:
    if not (port_part and port_part.isascii() and port_part.isdigit()):
        return None
    trimmed = port_part.lstrip("0")
    if not trimmed or len(trimmed) > 5:
        return None
    val = int(trimmed)
    return val if 1 <= val <= 65535 else None


def _parse_ipv4_shorthand(host: str) -> ipaddress.IPv4Address | None:
    if not host or not host.isascii() or "/" in host:
        return None
    try:
        return ipaddress.IPv4Address(socket.inet_aton(host))
    except OSError:
        return None


def parse_url_safe(
    text: str,
) -> tuple[str | None, str | None, int | None, str | None, str | None, bool]:
    """Return `(scheme, host, port, username, password, malformed)` using stdlib `urlsplit`."""
    if not (SCHEME_RE.match(text) or text.startswith("//")):
        if WEB_SCHEME_COLON_RE.match(text):
            return None, None, None, None, None, True
        return None, None, None, None, None, False
    if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        return None, None, None, None, None, True
    candidate = f"https:{text}" if text.startswith("//") else text
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None, None, None, None, None, True
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if not host:
        malformed = scheme in HOST_REQUIRED_SCHEMES or text.startswith("//")
        return scheme, None, port, parsed.username, parsed.password, malformed
    if any(ch in BAD_HOST_CHARS for ch in host):
        return scheme, None, port, parsed.username, parsed.password, True
    return scheme, host.lower(), port, parsed.username, parsed.password, False


def is_loopback_host(host: str) -> bool:
    """True for localhost, *.localhost, IPv4/IPv6 loopback, 0.0.0.0, IPv4-mapped IPv6, and shorthand IPv4."""
    clean = host.strip()
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    clean = clean.rstrip(".").lower()
    if not clean:
        return False
    if clean == "localhost" or clean.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        addr4 = _parse_ipv4_shorthand(clean)
        return addr4 is not None and (addr4.is_loopback or addr4.is_unspecified)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        mapped = addr.ipv4_mapped
        return mapped.is_loopback or mapped.is_unspecified
    return addr.is_loopback or addr.is_unspecified


def bare_host_candidate(key_path: KeyPath, text: str) -> str | None:
    if not key_path or any(ch.isspace() for ch in text) or "/" in text:
        return None
    if not (set(key_words(key_path[-1])) & HOST_KEY_WORDS):
        return None
    if text.startswith("[") and "]" in text:
        host_part, rest = text[1:].split("]", 1)
        if not rest or (
            rest.startswith(":") and parse_valid_port(rest[1:]) is not None
        ):
            return host_part
        return None
    if text.count(":") == 1:
        host_part, port_part = text.split(":", 1)
        return host_part if parse_valid_port(port_part) is not None else None
    return text


def canonical_url_and_host(text: str) -> tuple[str | None, str | None]:
    """Return `(canonical_url, lowercase_host)` for valid URLs."""
    stripped = text.strip()
    scheme, host, port, _, _, malformed = parse_url_safe(stripped)
    if malformed or not scheme or not host:
        return None, None
    clean_host = host.rstrip(".").lower()
    if ":" in clean_host:
        try:
            clean_host = str(ipaddress.IPv6Address(clean_host))
        except ValueError:
            pass
        host_part = f"[{clean_host}]"
    else:
        if (ipv4 := _parse_ipv4_shorthand(clean_host)) is not None:
            clean_host = str(ipv4)
        host_part = clean_host
    candidate = f"https:{stripped}" if stripped.startswith("//") else stripped
    parsed = urlsplit(candidate)
    port_part = (
        f":{port}" if port is not None and port != DEFAULT_PORTS.get(scheme) else ""
    )
    path_part = parsed.path.rstrip("/")
    query_part = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{host_part}{port_part}{path_part}{query_part}", clean_host


def canonical_bare_domain(value: str) -> str | None:
    """Return lowercase bare DNS hostname (without trailing dot or port) when `value` is a bare domain."""
    stripped = value.strip()
    if not stripped or any(ch.isspace() for ch in stripped) or "/" in stripped:
        return None
    cand = stripped
    if cand.count(":") == 1:
        host_part, port_part = cand.split(":", 1)
        if parse_valid_port(port_part) is None:
            return None
        cand = host_part
    cand = cand.rstrip(".").lower()
    return cand if BARE_DOMAIN_RE.fullmatch(cand) else None


def per_project_hosts(value: str) -> list[str]:
    """Return lowercase per-project vendor hosts from a URL or bare host[:port]."""
    stripped = value.strip()
    if not stripped:
        return []
    _, host = canonical_url_and_host(stripped)
    if host and PER_PROJECT_HOST_RE.search(host):
        return [host]
    cand = canonical_bare_domain(stripped)
    return [cand] if cand and PER_PROJECT_HOST_RE.search(cand) else []


def _url_query_has_secret(text: str, *, allow_google_key: bool) -> bool:
    candidate = f"https:{text}" if text.startswith("//") else text
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return False
    return any(
        (param.lower() in URL_CREDENTIAL_PARAM_KEYS and len(raw_val.strip()) >= 8)
        or _token_is_secret(raw_val.strip(), allow_google_key=allow_google_key)
        for param, raw_val in parse_qsl(parsed.query, keep_blank_values=False)
    )


def is_secret_value(value: object, key_path: KeyPath = ()) -> bool:
    """True when a leaf holds a known secret prefix, auth header, JWT, webhook secret, or URL credential."""
    if not isinstance(value, str) or not (text := value.strip()):
        return False
    words = {word for part in key_path for word in key_words(part)}
    allow_google_key = bool(words & {"firebase", "public", "publishable"})
    if _token_is_secret(
        text, allow_google_key=allow_google_key
    ) or SECRET_WEBHOOK_URL_RE.search(text):
        return True
    scheme, _, _, username, password, _ = parse_url_safe(text)
    if password or (
        username and _token_is_secret(unquote(username).strip(), allow_google_key=False)
    ):
        return True
    return scheme is not None and _url_query_has_secret(
        text, allow_google_key=allow_google_key
    )


def is_isolating_key(key_path: KeyPath) -> bool:
    """True when a key identifies an environment-specific host, project, or public key."""
    if not key_path:
        return False
    words = key_words(key_path[-1])
    if "".join(words) in ISOLATING_KEY_COMPOUNDS:
        return True
    if len(words) >= 2 and "".join(words[-2:]) in ISOLATING_KEY_COMPOUNDS:
        return True
    return words[-1:] == ["domain"]
