"""Detect GitHub vs GitLab and provide GitLab remote, MR URL, and glab primitives."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request
from collections.abc import Callable
from pathlib import Path
from time import sleep
from typing import cast
from urllib.parse import quote, urlparse

from gate_config import JsonValue

SEGMENT = re.compile(r"^[A-Za-z0-9_.-]+$")
SCP_REMOTE = re.compile(r"^[^@\s/:]+@([^:\s/]+):(.+)$")
GITLAB_MR_URL = re.compile(
    r"^https://([^/\s?#]+)/(.+?)/-/merge_requests/([1-9][0-9]*)/?$"
)
GITLAB_SSH_PREFIX = re.compile(
    r"^(?:ssh://)?[^@\s/:]+@(?:gitlab\.[^:/\s]+|[^:/\s]+\.gitlab\.[^:/\s]+)[:/]",
    re.IGNORECASE,
)
RATE_LIMITED = re.compile(r"\brate limited\b|\(HTTP 429\)")
RETRY_AFTER = re.compile(r"retry after ((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)")
DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
DURATION_SECONDS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
READ_TRIES = 5
READ_WAIT_SECONDS = 300.0
READ_BACKOFF_SECONDS = 10.0
_GIVEN_UP: list[str] = []


def valid_project_path(raw: str) -> str | None:
    """Validate an owner/repo or group/subgroup/project path without .git."""
    cleaned = raw.strip("/").removesuffix(".git")
    parts = cleaned.split("/") if cleaned else []
    if len(parts) < 2:
        return None
    if any(
        part in {"", ".", "..", "-"} or not SEGMENT.fullmatch(part) for part in parts
    ):
        return None
    return "/".join(parts)


def parse_remote_url(remote_url: str) -> tuple[str, str, str] | None:
    """Return (scheme, lowercase host, project path) for a Git remote."""
    value = remote_url.strip()
    if not value:
        return None
    if match := SCP_REMOTE.fullmatch(value):
        scheme, host, raw_path = "ssh", match.group(1).lower(), match.group(2)
    else:
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"https", "ssh", "http", "git"}
            or not parsed.hostname
            or parsed.query
            or parsed.fragment
        ):
            return None
        scheme = parsed.scheme
        hostname = parsed.hostname.lower()
        default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
        host = (
            f"{hostname}:{parsed.port}"
            if scheme in {"https", "http"}
            and parsed.port is not None
            and parsed.port != default_port
            else hostname
        )
        raw_path = parsed.path
    project = valid_project_path(raw_path)
    return (scheme, host, project) if project is not None else None


def is_github_host(host: str) -> bool:
    """Whether a hostname or SSH alias clearly identifies GitHub."""
    lower = host.lower().split(":", 1)[0]
    return (
        lower == "github.com"
        or lower.endswith(".github.com")
        or lower.startswith(("github.", "github-"))
    )


def is_gitlab_host(host: str) -> bool:
    """Whether a hostname clearly identifies GitLab SaaS or a GitLab host."""
    lower = host.lower().split(":", 1)[0]
    return lower == "gitlab.com" or lower.startswith("gitlab.") or ".gitlab." in lower


def is_gitlab_ci() -> bool:
    return os.environ.get("GITLAB_CI") == "true"


def is_gitlab_only() -> bool:
    return is_gitlab_ci() and os.environ.get("GITHUB_ACTIONS") != "true"


def is_ci_env() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true" or is_gitlab_ci()


def remote_origin_url(root: Path) -> str:
    done = subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else ""


def _has_github_workflows(root: Path) -> bool:
    folder = root / ".github/workflows"
    return folder.is_dir() and any(
        path.is_file() and path.suffix in {".yml", ".yaml"} for path in folder.glob("*")
    )


def configured_forge(root: Path) -> str | None:
    """Return explicit shipping.forge ('github' or 'gitlab') from hard-eng.gates.json if set."""
    gates = root / "hard-eng.gates.json"
    if not gates.is_file():
        return None
    try:
        data = json.loads(gates.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    shipping = data.get("shipping") if isinstance(data, dict) else None
    forge = shipping.get("forge") if isinstance(shipping, dict) else None
    return forge if forge in {"github", "gitlab"} else None


def verify_forge_match(root: Path, pr_url: str) -> bool:
    """Return True for a GitLab MR URL, raising if shipping.forge contradicts the URL."""
    from shipping import ShippingError

    gitlab = is_gitlab_mr_url(pr_url)
    explicit = configured_forge(root)
    if gitlab and explicit == "github":
        raise ShippingError("shipping policy sets forge=github for a GitLab MR URL")
    if not gitlab and explicit == "gitlab":
        raise ShippingError("shipping policy sets forge=gitlab for a non-GitLab URL")
    return gitlab


def repo_root_for(cwd: Path) -> Path:
    """Return the Git worktree top-level directory for cwd, falling back to cwd."""
    done = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    top = done.stdout.strip()
    return Path(top) if done.returncode == 0 and top else cwd


def detect_forge(root: Path) -> str:
    """Return 'gitlab' only when GitLab signals apply; default to 'github'."""
    if explicit := configured_forge(root):
        return explicit
    parsed = parse_remote_url(remote_origin_url(root))
    if parsed is not None:
        _, host, _ = parsed
        if is_github_host(host):
            return "github"
        if is_gitlab_host(host):
            return "gitlab"
    if is_gitlab_ci() and os.environ.get("GITHUB_ACTIONS") != "true":
        return "gitlab"
    if (
        parsed is not None
        and (root / ".gitlab-ci.yml").is_file()
        and not _has_github_workflows(root)
    ):
        return "gitlab"
    return "github"


def parse_gitlab_mr_url(url: str) -> tuple[str, str, int] | None:
    """Return (host, project_path, iid) for an https GitLab merge request URL."""
    match = GITLAB_MR_URL.fullmatch(url.strip())
    if match is None:
        return None
    host = match.group(1).lower().removesuffix(":443")
    if is_github_host(host):
        return None
    project = valid_project_path(match.group(2))
    if project is None:
        return None
    return host, project, int(match.group(3))


def is_gitlab_mr_url(url: str) -> bool:
    return parse_gitlab_mr_url(url) is not None


def gitlab_origin(remote_url: str) -> tuple[str, str]:
    """Return (host, lowercase project_path) for a GitLab origin remote."""
    from shipping import ShippingError

    parsed = parse_remote_url(remote_url)
    if parsed is None or is_github_host(parsed[1]):
        raise ShippingError("origin must be a GitLab remote")
    return parsed[1], parsed[2].lower()


def project_api_path(project: str) -> str:
    return quote(project, safe="")


def glab_host_env(hostname: str | None) -> dict[str, str] | None:
    if not hostname:
        return None
    value = f"https://{hostname}" if ":" in hostname else hostname
    return os.environ | {"GITLAB_HOST": value}


def glab_repo_arg(host: str, project: str) -> str:
    return project if ":" in host else f"{host}/{project}"


def glab(
    root: Path, *args: str, hostname: str | None = None, timeout: float = 30.0
) -> str:
    from shipping import _run

    return _run(root, "glab", args, timeout, env=glab_host_env(hostname))


def rate_limit_wait(message: str, tries: int) -> float | None:
    """Seconds to wait before a refused read runs again: the time glab names, else a backoff; None when the refusal is no rate limit."""
    if not RATE_LIMITED.search(message):
        return None
    if found := RETRY_AFTER.search(message):
        parts = DURATION_PART.findall(found[1])
        return max(1.0, sum(float(n) * DURATION_SECONDS[unit] for n, unit in parts))
    return READ_BACKOFF_SECONDS * 2 ** (tries - 1)


def glab_read[T](read: Callable[[], T]) -> T:
    """Run one GitLab read; a rate limit waits and reads again, at most READ_TRIES tries and READ_WAIT_SECONDS of waiting. Once one read gives up, every later refusal of the process fails with its error."""
    from shipping import ShippingError

    tries, waited = 0, 0.0
    while True:
        tries += 1
        try:
            return read()
        except ShippingError as error:
            wait = rate_limit_wait(str(error), tries)
            if wait is None:
                raise
            if _GIVEN_UP:
                raise ShippingError(_GIVEN_UP[0]) from error
            if tries >= READ_TRIES or waited + wait > READ_WAIT_SECONDS:
                _GIVEN_UP.append(
                    f"{error}; waited {waited:g} seconds over {tries} tries"
                )
                raise ShippingError(_GIVEN_UP[0]) from error
            sleep(wait)
            waited += wait


def glab_api(
    root: Path,
    endpoint: str,
    *,
    hostname: str | None = None,
    paginate: bool = False,
    extra: tuple[str, ...] = (),
) -> str:
    host_args = ["--hostname", hostname] if hostname and ":" not in hostname else []
    args = [
        "api",
        *host_args,
        *(["--paginate"] if paginate else []),
        *extra,
        endpoint,
    ]
    return glab_read(lambda: glab(root, *args, hostname=hostname))


def parse_paginated_json(text: str, description: str) -> list[dict[str, JsonValue]]:
    """Parse JSON array, concatenated arrays ([...][...]), or NDJSON objects into a list of dicts."""
    from shipping import ShippingError

    decoder = json.JSONDecoder()
    items: list[dict[str, JsonValue]] = []
    pos, length = 0, len(text)
    while pos < length:
        while pos < length and text[pos].isspace():
            pos += 1
        if pos >= length:
            break
        try:
            value, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError as error:
            raise ShippingError(f"{description} returned invalid JSON") from error
        pos = end
        if isinstance(value, list):
            if any(not isinstance(item, dict) for item in value):
                raise ShippingError(f"{description} must return a list of objects")
            items.extend(cast(list[dict[str, JsonValue]], value))
        elif isinstance(value, dict):
            items.append(cast(dict[str, JsonValue], value))
        else:
            raise ShippingError(f"{description} must return a list of objects")
    return items


def _ci_api_candidates() -> tuple[str, list[dict[str, str]]] | None:
    base = os.environ.get("CI_API_V4_URL", "").rstrip("/")
    if not base.startswith("https://"):
        return None
    headers_list: list[dict[str, str]] = []
    if token := os.environ.get("GITLAB_TOKEN"):
        headers_list.append({"PRIVATE-TOKEN": token})
    if token := os.environ.get("CI_JOB_TOKEN"):
        headers_list.append({"JOB-TOKEN": token})
    return (base, headers_list) if headers_list else None


def _ci_api_request(
    url: str, headers: dict[str, str], description: str
) -> tuple[str, str]:
    import http.client

    import https_open
    from shipping import ShippingError

    req = urllib.request.Request(url, headers=headers)
    try:
        with https_open.open_https(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
            next_page = (resp.headers.get("X-Next-Page") or "").strip()
            return body, next_page
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise ShippingError(
            f"{description} failed via GitLab CI API: {error}"
        ) from error


def _ci_api_request_with_fallback(
    url: str, candidates: list[dict[str, str]], description: str
) -> tuple[str, str]:
    from shipping import ShippingError

    last_error: ShippingError | None = None
    for headers in candidates:
        try:
            return _ci_api_request(url, headers, description)
        except ShippingError as error:
            last_error = error
    assert last_error is not None
    raise last_error


def gitlab_ci_api_json(endpoint: str, description: str) -> JsonValue | None:
    """Fetch a JSON endpoint directly via CI_API_V4_URL + GITLAB_TOKEN/CI_JOB_TOKEN when configured."""
    from shipping import _json

    cfg = _ci_api_candidates()
    if cfg is None:
        return None
    base, candidates = cfg
    body, _ = _ci_api_request_with_fallback(
        f"{base}/{endpoint.lstrip('/')}", candidates, description
    )
    return _json(body, description)


def _ci_api_items(endpoint: str, description: str) -> list[dict[str, JsonValue]] | None:
    cfg = _ci_api_candidates()
    if cfg is None:
        return None
    base, candidates = cfg
    items: list[dict[str, JsonValue]] = []
    page = "1"
    sep = "&" if "?" in endpoint else "?"
    while True:
        url = f"{base}/{endpoint.lstrip('/')}{sep}page={page}"
        body, next_page = _ci_api_request_with_fallback(url, candidates, description)
        items.extend(parse_paginated_json(body, description))
        if not next_page.isdigit() or next_page == page:
            break
        page = next_page
    return items


def glab_api_json(
    root: Path,
    endpoint: str,
    description: str,
    *,
    hostname: str | None = None,
    paginate: bool = False,
) -> JsonValue:
    from shipping import _json

    if (
        is_gitlab_ci()
        and shutil.which("glab") is None
        and (direct := gitlab_ci_api_json(endpoint, description)) is not None
    ):
        return direct
    return _json(
        glab_api(root, endpoint, hostname=hostname, paginate=paginate), description
    )


def gitlab_mr(root: Path, host: str, project: str, iid: int) -> JsonValue:
    """One read of a merge request alone."""
    endpoint = f"projects/{project_api_path(project)}/merge_requests/{iid}"
    return glab_api_json(root, endpoint, "MR query", hostname=host)


def glab_api_items(
    root: Path,
    endpoint: str,
    description: str,
    *,
    hostname: str | None = None,
) -> list[dict[str, JsonValue]]:
    if (
        is_gitlab_ci()
        and shutil.which("glab") is None
        and (direct := _ci_api_items(endpoint, description)) is not None
    ):
        return direct
    text = glab_api(
        root,
        endpoint,
        hostname=hostname,
        paginate=True,
        extra=("--output", "ndjson"),
    )
    return parse_paginated_json(text, description)
