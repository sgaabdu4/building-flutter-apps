"""GitLab support for update-pr, ci-usage, reused-MR check skipping, and idle-branch tidying."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote

from forge import (
    gitlab_ci_api_json,
    gitlab_origin,
    glab,
    glab_api_items,
    glab_host_env,
    glab_read,
    glab_repo_arg,
    is_gitlab_ci,
    parse_gitlab_mr_url,
    project_api_path,
)
from gate_config import JsonValue
from shipping import ShippingError, ShippingPolicy, _sha, git

GITLAB_FAILED = frozenset(("failed", "canceled"))
GITLAB_SKIPPED = frozenset(("skipped", "manual"))
GITLAB_PENDING = frozenset(
    (
        "created",
        "waiting_for_resource",
        "preparing",
        "pending",
        "running",
        "scheduled",
        "waiting_for_callback",
        "canceling",
    )
)


def gitlab_open_mr(
    root: Path, update_branch: str, base: str | None = None
) -> dict[str, JsonValue] | None:
    """Return the open same-project hard-eng/update MR matching base (if given), or None."""
    host, project = gitlab_origin(git(root, "remote", "get-url", "origin").strip())
    enc = project_api_path(project)
    endpoint = (
        f"projects/{enc}/merge_requests?state=opened"
        f"&source_branch={quote(update_branch, safe='')}"
        + (f"&target_branch={quote(base, safe='')}" if base else "")
    )
    rows = glab_api_items(root, endpoint, "update MR query", hostname=host)
    for row in rows:
        if row.get("source_project_id") == row.get("target_project_id") and (
            base is None or row.get("target_branch") == base
        ):
            return row
    return None


def _numeric_id(entry: dict[str, JsonValue]) -> int:
    raw = entry.get("id")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0


def gitlab_mr_check_state(
    root: Path,
    mr: dict[str, JsonValue],
    required: list[str] | None = None,
) -> str:
    """Return 'passing', 'pending', or 'failing' for a GitLab update MR."""
    from gitlab_ship import matching_mr_pipelines

    host, project = gitlab_origin(git(root, "remote", "get-url", "origin").strip())
    enc = project_api_path(project)
    iid = mr.get("iid")
    head = str(mr.get("sha") or "").lower()
    if not isinstance(iid, int) or not head:
        return "pending"
    matched, _ = matching_mr_pipelines(root, host, project, iid, head)
    if not matched:
        return "pending"
    newest = max(matched, key=_numeric_id)
    jobs = glab_api_items(
        root,
        f"projects/{enc}/pipelines/{newest['id']}/jobs?include_retried=true",
        "MR pipeline jobs",
        hostname=host,
    )
    by_name: dict[str, dict[str, JsonValue]] = {}
    for job in jobs:
        name = job.get("name")
        if isinstance(name, str):
            prev = by_name.get(name)
            if prev is None or _numeric_id(job) > _numeric_id(prev):
                by_name[name] = job
    entries = list(by_name.values())
    req_set = set(required or [])
    if any(
        e.get("status") in GITLAB_FAILED
        and (e.get("allow_failure") is not True or e.get("name") in req_set)
        for e in entries
    ):
        return "failing"
    named = (
        [by_name[name] for name in required if name in by_name] if required else entries
    )
    if required and any(
        e.get("status") in GITLAB_SKIPPED or e.get("allow_failure") is True
        for e in named
    ):
        return "failing"
    pending = not entries or (bool(required) and len(named) < len(req_set))
    if any(e.get("status") in GITLAB_PENDING for e in entries):
        pending = True
    if not pending and not any(e.get("status") == "success" for e in named):
        return "pending"
    return "pending" if pending else "passing"


def gitlab_create_or_update_mr(
    root: Path,
    base: str,
    update_branch: str,
    title: str,
    body: str,
) -> tuple[str, dict[str, JsonValue] | None]:
    host, project = gitlab_origin(git(root, "remote", "get-url", "origin").strip())
    mr = gitlab_open_mr(root, update_branch, base)
    if mr is None:
        created = glab(
            root,
            "mr",
            "create",
            "--repo",
            glab_repo_arg(host, project),
            "--source-branch",
            update_branch,
            "--target-branch",
            base,
            "--title",
            title,
            "--description",
            body,
            "--push=false",
            "--yes",
            hostname=host,
        )
        mr = gitlab_open_mr(root, update_branch, base)
        url = (
            str(mr.get("web_url"))
            if mr and mr.get("web_url")
            else created.strip().splitlines()[-1]
        )
        return url, mr
    url = str(mr["web_url"])
    iid = str(mr["iid"])
    if mr.get("title") != title:
        glab(
            root,
            "mr",
            "update",
            iid,
            "--repo",
            glab_repo_arg(host, project),
            "--title",
            title,
            "--yes",
            hostname=host,
        )
    return url, gitlab_open_mr(root, update_branch, base)


def gitlab_settle_mr(
    root: Path,
    url: str,
    head: str,
    state: str,
    merge: bool,
    fix_steps: str,
    update_command: str,
) -> int:
    print(f"Hard Eng update MR {url}: checks {state}.")
    if state == "failing":
        print(fix_steps)
        return 1
    if state != "passing":
        option = "" if merge else " --no-merge"
        print(
            f"Not merged yet. Run `{update_command}{option}` again once the checks pass."
        )
        return 0
    parsed = parse_gitlab_mr_url(url)
    if parsed is None:
        raise ShippingError("update MR URL is invalid")
    host, project, iid = parsed
    merging = [
        "mr",
        "merge",
        str(iid),
        "--repo",
        glab_repo_arg(host, project),
        "--auto-merge=false",
        "--yes",
        "--sha",
        head,
    ]
    if not merge:
        prefix = f"GITLAB_HOST={shlex.quote(f'https://{host}')} " if ":" in host else ""
        print(
            "Not merged (--no-merge); ask the user to merge it with "
            f"`{prefix}{shlex.join(['glab', *merging])}`."
        )
        return 0
    glab(root, *merging, hostname=host)
    print(f"Merge requested for {head[:12]}.")
    return 0


def gitlab_publish_mr(
    root: Path,
    base: str,
    update_branch: str,
    title: str,
    body: str,
    merge: bool,
    fix_steps: str,
    update_command: str,
) -> int:
    from shipping import load_policy

    url, mr = gitlab_create_or_update_mr(root, base, update_branch, title, body)
    head = git(root, "rev-parse", f"refs/heads/{update_branch}").strip()
    policy = load_policy(root, required=False)
    state = (
        gitlab_mr_check_state(root, mr, policy["checks"] if policy else None)
        if mr is not None
        else "pending"
    )
    if mr is not None and str(mr.get("sha") or "").lower() != head.lower():
        state = "pending"
    return gitlab_settle_mr(root, url, head, state, merge, fix_steps, update_command)


def _collect_gitlab_usage(
    root: Path, host: str, enc: str, pipelines: list[dict[str, JsonValue]]
) -> tuple[dict[tuple[str, str], list[float]], dict[str, float], dict[str, int]]:
    from project_files import parallel_map

    grouped: dict[tuple[str, str], list[float]] = {}
    minutes = {"total": 0.0, "canceled": 0.0, "failed": 0.0}
    counts = {"running": 0, "jobs": 0}
    valid = [
        (pid, str(pipeline.get("source") or "unknown"))
        for pipeline in pipelines
        if isinstance(pid := pipeline.get("id"), int) and not isinstance(pid, bool)
    ]

    def fetch_jobs(item: tuple[int, str]) -> tuple[str, list[dict[str, JsonValue]]]:
        pid, source = item
        return source, glab_api_items(
            root,
            f"projects/{enc}/pipelines/{pid}/jobs?per_page=100",
            "jobs",
            hostname=host,
        )

    for source, jobs in parallel_map(fetch_jobs, valid):
        for job in jobs:
            counts["jobs"] += 1
            status = str(job.get("status") or "")
            if status in GITLAB_PENDING:
                counts["running"] += 1
                continue
            raw_dur = job.get("duration")
            seconds = (
                float(raw_dur)
                if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool)
                else 0.0
            )
            mins = seconds / 60.0
            minutes["total"] += mins
            if status in {"canceled", "failed"}:
                minutes[status] += mins
            grouped.setdefault((source, str(job.get("name") or "")), []).append(seconds)
    return grouped, minutes, counts


def gitlab_ci_usage(
    root: Path, repository: str | None, days: int, limit: int | None = None
) -> int:
    """Report GitLab pipeline/job durations, cancellations, failures, and push+MR overlap."""
    host, default_project = gitlab_origin(
        git(root, "remote", "get-url", "origin").strip()
    )
    project = repository or default_project
    enc = project_api_path(project)
    if limit is None:
        since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        endpoint = f"projects/{enc}/pipelines?per_page=100&updated_after={quote(since, safe='')}"
    else:
        endpoint = f"projects/{enc}/pipelines?per_page={min(limit, 100)}"
    pipelines = glab_api_items(root, endpoint, "pipelines", hostname=host)
    if limit is not None:
        pipelines = pipelines[:limit]
    grouped, minutes, counts = _collect_gitlab_usage(root, host, enc, pipelines)
    window = f"last {limit} pipelines" if limit else f"last {days} days"
    print(
        f"{project}, {window}: {len(pipelines)} pipelines, {counts['jobs']} jobs. "
        f"Total {minutes['total']:.1f} min; canceled {minutes['canceled']:.1f}, "
        f"failed {minutes['failed']:.1f}; {counts['running']} jobs still running."
    )
    print("  min  runs  median s  p90 s  source / job")
    for (source, name), durations in sorted(
        grouped.items(), key=lambda item: -sum(item[1])
    )[:25]:
        ordered = sorted(durations)
        print(
            f"{sum(ordered) / 60:5.1f}  {len(ordered):4}  "
            f"{ordered[len(ordered) // 2]:8.0f}  "
            f"{ordered[int(0.9 * (len(ordered) - 1))]:5.0f}  {source} / {name}"
        )
    repeated = {
        name
        for source, name in grouped
        if source == "push" and ("merge_request_event", name) in grouped
    }
    for name in sorted(repeated):
        push_m = sum(grouped["push", name]) / 60
        mr_m = sum(grouped["merge_request_event", name]) / 60
        print(
            f"Runs on push and merge_request_event: {name} "
            f"(push {push_m:.1f} min, merge_request_event {mr_m:.1f} min)"
        )
    return 0


def gitlab_reused_pull_request(
    root: Path, base: str, policy: ShippingPolicy
) -> str | None:
    """Return covering MR head SHA when a GitLab base push lands one already-passed MR."""
    from gitlab_ship import gitlab_checks

    if not is_gitlab_ci() or os.environ.get("CI_PIPELINE_SOURCE") != "push":
        return None
    branch = os.environ.get("CI_COMMIT_BRANCH", "")
    project = os.environ.get("CI_PROJECT_PATH", "")
    host = os.environ.get("CI_SERVER_HOST", "gitlab.com")
    if not branch or not project or git(root, "status", "--porcelain"):
        return None
    try:
        revision = _sha(git(root, "rev-parse", "HEAD").strip(), "HEAD")
        enc = project_api_path(project)
        mrs = glab_api_items(
            root,
            f"projects/{enc}/repository/commits/{revision}/merge_requests",
            "commit MRs",
            hostname=host,
        )
        merged = [
            mr
            for mr in mrs
            if mr.get("state") == "merged" and mr.get("target_branch") == branch
        ]
        if len(merged) != 1:
            return None
        mr = merged[0]
        head = _sha(mr.get("sha"), "MR head")
        iid = mr.get("iid")
        if not isinstance(iid, int):
            return None
        if (
            git(root, "rev-parse", f"{head}^{{tree}}").strip()
            != git(root, "rev-parse", "HEAD^{tree}").strip()
        ):
            return None
        gitlab_checks(root, host, project, head, policy, mr_iid=iid)
        return head
    except ShippingError as error:
        print(
            f"Running the checks again; the merged MR's checks do not cover this push: {error}",
            flush=True,
        )
        return None


def event_mr_fields() -> tuple[str, str, str, str, bool]:
    """Read MR branch, author, description, and truncation flag from GitLab CI API or env."""
    source_branch = os.environ.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "")
    target_branch = os.environ.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "")
    author = os.environ.get("GITLAB_USER_LOGIN", "")
    body = os.environ.get("CI_MERGE_REQUEST_DESCRIPTION", "")
    pid = os.environ.get("CI_PROJECT_ID", "")
    iid = os.environ.get("CI_MERGE_REQUEST_IID", "")
    if pid and iid:
        try:
            mr = gitlab_ci_api_json(f"projects/{pid}/merge_requests/{iid}", "MR query")
        except ShippingError:
            mr = None
        if isinstance(mr, dict):
            desc = mr.get("description")
            body = desc if isinstance(desc, str) else ""
            if isinstance(sb := mr.get("source_branch"), str):
                source_branch = sb
            if isinstance(tb := mr.get("target_branch"), str):
                target_branch = tb
            mr_author = mr.get("author")
            if isinstance(mr_author, dict) and isinstance(
                username := mr_author.get("username"), str
            ):
                author = username
            return source_branch, target_branch, author, body, False
    return source_branch, target_branch, author, body, len(body) >= 2700


def tidy_gitlab_mrs(
    root: Path, host: str, project: str, state: str, branch: str, base: str
) -> list[dict[str, JsonValue]] | None:
    """Query GitLab MRs for stale-branch tidying; return None on failure."""
    enc = project_api_path(project)
    gl_state = "opened" if state == "open" else "merged"
    endpoint = (
        f"projects/{enc}/merge_requests?state={gl_state}"
        f"&source_branch={quote(branch, safe='')}"
        + (f"&target_branch={quote(base, safe='')}" if gl_state == "merged" else "")
    )
    try:
        return glab_api_items(root, endpoint, "MR tidying query", hostname=host)
    except ShippingError:
        return None


_UPLOAD_BY_ID = re.compile(
    r"^/(?:[^/?#\s]+/)*-/project/(\d+)/uploads/([0-9a-f]{32})/([^/?#\s]+)$"
)
_UPLOAD_BY_PATH = re.compile(
    r"^/([^/?#\s]+(?:/[^/?#\s]+)*)/uploads/([0-9a-f]{32})/([^/?#\s]+)$"
)


def gitlab_upload_api_endpoint(path: str) -> str | None:
    """Map a GitLab upload URL path to the REST API uploads endpoint."""
    if ".." in unquote(path).split("/"):
        return None
    if match := _UPLOAD_BY_ID.fullmatch(path):
        pid, secret, filename = match.groups()
        return f"projects/{pid}/uploads/{secret}/{quote(unquote(filename), safe='')}"
    if match := _UPLOAD_BY_PATH.fullmatch(path):
        project, secret, filename = match.groups()
        enc = project_api_path(unquote(project).strip("/"))
        return f"projects/{enc}/uploads/{secret}/{quote(unquote(filename), safe='')}"
    return None


def sniff_media_type(data: bytes) -> str | None:
    """Identify image or video media type from leading file bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "video/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None


def split_http_response(raw: bytes) -> tuple[str, bytes]:
    """Split one or more HTTP response header blocks from the binary body."""
    headers: list[bytes] = []
    rest = raw
    while rest.startswith(b"HTTP/"):
        sep = b"\r\n\r\n" if b"\r\n\r\n" in rest else b"\n\n"
        if sep not in rest:
            headers.append(rest)
            rest = b""
            break
        head, _, rest = rest.partition(sep)
        headers.append(head)
    return b"\r\n\r\n".join(headers).decode("latin-1"), rest


def glab_api_bytes(
    root: Path,
    endpoint: str,
    *,
    hostname: str | None = None,
    extra: tuple[str, ...] = (),
    timeout: float = 120.0,
) -> bytes:
    """Run `glab api` in binary mode for non-UTF-8 attachment payloads."""
    host_args = ["--hostname", hostname] if hostname and ":" not in hostname else []
    cmd = ["glab", "api", *host_args, *extra, endpoint]

    def read() -> bytes:
        try:
            result = subprocess.run(
                cmd,
                cwd=root,
                capture_output=True,
                timeout=timeout,
                env=glab_host_env(hostname),
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise ShippingError(f"glab timed out after {timeout:g} seconds") from error
        except OSError as error:
            raise ShippingError("glab query unavailable") from error
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            reason = stderr.rpartition("\n")[2]
            raise ShippingError(f"glab query failed: {reason}".removesuffix(": "))
        return result.stdout

    return glab_read(read)
