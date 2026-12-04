"""Fail-closed verification, merging, pr-text, and UI attachment checks for GitLab MRs."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast
from urllib.parse import quote, urlparse

from agent_hooks import reject_attribution
from forge import (
    gitlab_mr,
    gitlab_origin,
    glab_api,
    glab_api_items,
    glab_api_json,
    parse_gitlab_mr_url,
    project_api_path,
)
from gate_config import JsonValue
from gitlab_tools import (
    gitlab_upload_api_endpoint,
    glab_api_bytes,
    sniff_media_type,
    split_http_response,
)
from shipping import (
    _SHA,
    PendingCheck,
    Shipment,
    ShippingError,
    ShippingPolicy,
    _branch,
    _clean,
    _delivered,
    _delivery,
    _object,
    _optional_text,
    _PullRequest,
    _root_and_branch,
    _sha,
    _text,
    _timestamp,
    git,
    load_policy,
    newest_run,
    require_open,
    wait_for_delivered_checks,
)

GITLAB_PENDING_STATUSES = frozenset(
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
GITLAB_SKIPPED_STATUSES = frozenset(("skipped", "manual"))
GITLAB_DEPENDENCY_BOTS = frozenset(
    ("renovate", "renovate-bot", "dependabot", "dependabot-gitlab")
)
HTTP_STATUS_LINE = re.compile(r"(?m)^HTTP/\S+\s+(\d{3})\b")
CONTENT_TYPE_HEADER = re.compile(r"(?im)^content-type:\s*([^;\r\n]+)")
CONTENT_LENGTH_HEADER = re.compile(r"(?im)^content-length:\s*(\d+)\s*$")


def gitlab_project(root: Path, host: str, project: str) -> dict[str, JsonValue]:
    endpoint = f"projects/{project_api_path(project)}"
    return _object(
        glab_api_json(root, endpoint, "GitLab project", hostname=host),
        "GitLab project",
    )


def fetch_gitlab_pull(
    root: Path,
    host: str,
    project: str,
    iid: int,
    proj: dict[str, JsonValue] | None = None,
) -> tuple[_PullRequest, dict[str, JsonValue]]:
    """Fetch a GitLab MR, project settings (unless given), and commit count as a normalized _PullRequest."""
    enc = project_api_path(project)
    mr = _object(gitlab_mr(root, host, project, iid), "MR response")
    proj = gitlab_project(root, host, project) if proj is None else proj
    commits = glab_api_items(
        root,
        f"projects/{enc}/merge_requests/{iid}/commits",
        "MR commits",
        hostname=host,
    )
    raw_state = _text(mr, "state", "MR")
    merged = raw_state == "merged"
    state = "open" if raw_state == "opened" else "closed"
    draft_raw = mr.get("draft")
    wip_raw = mr.get("work_in_progress")
    if draft_raw is not None and not isinstance(draft_raw, bool):
        raise ShippingError("MR draft state is invalid")
    draft = bool(draft_raw) or bool(wip_raw)
    body = mr.get("description")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise ShippingError("MR description is invalid")
    source_pid = mr.get("source_project_id")
    target_pid = mr.get("target_project_id")
    repo_lower = project.lower()
    same_project = (
        isinstance(source_pid, int)
        and isinstance(target_pid, int)
        and source_pid == target_pid
    )
    head_repo = repo_lower if same_project else f"fork/{source_pid}"
    diff_refs = mr.get("diff_refs")
    base_sha_raw = diff_refs.get("base_sha") if isinstance(diff_refs, dict) else None
    head_sha = _sha(mr.get("sha"), "MR head")
    merge_sha_raw = (
        mr.get("merge_commit_sha")
        or mr.get("squash_commit_sha")
        or (head_sha if merged else None)
    )
    mergeable, mergeable_state, rebaseable = _gitlab_mergeability(mr)
    pull = _PullRequest(
        state=state,
        draft=draft,
        head_ref=_branch(_text(mr, "source_branch", "MR head"), "MR head"),
        head_sha=head_sha,
        head_repository=head_repo,
        base_ref=_branch(_text(mr, "target_branch", "MR base"), "MR base"),
        base_repository=repo_lower,
        body=body,
        mergeable=mergeable,
        mergeable_state=mergeable_state,
        merged=merged,
        merged_at=_optional_text(mr, "merged_at", "MR"),
        merge_commit_sha=None
        if merge_sha_raw is None
        else _sha(merge_sha_raw, "MR merge"),
        commits=len(commits),
        rebaseable=rebaseable,
        default_branch=_optional_text(proj, "default_branch", "GitLab project"),
        base_sha=None if base_sha_raw is None else _sha(base_sha_raw, "MR base"),
    )
    return pull, proj


def _gitlab_mergeability(
    mr: dict[str, JsonValue],
) -> tuple[bool | None, str | None, bool | None]:
    dms = mr.get("detailed_merge_status") or mr.get("merge_status")
    status = dms if isinstance(dms, str) and dms.strip() else "unchecked"
    conflicts = mr.get("has_conflicts")
    if status in {"checking", "unchecked", "preparing"} or conflicts is None:
        return None, status, None
    if conflicts is True or status == "conflict":
        return False, "dirty", False
    if status == "need_rebase":
        return False, "behind", False
    if status in {"mergeable", "can_be_merged"} and conflicts is False:
        return True, "clean", True
    return False, status, None


def gitlab_changed_files(
    root: Path, host: str, project: str, iid: int
) -> list[dict[str, JsonValue]]:
    """Return GitLab MR diffs normalized to filename/previous_filename/status/patch."""
    enc = project_api_path(project)
    diffs = glab_api_items(
        root, f"projects/{enc}/merge_requests/{iid}/diffs", "MR diffs", hostname=host
    )
    items: list[dict[str, JsonValue]] = []
    for entry in diffs:
        new_path = entry.get("new_path")
        old_path = entry.get("old_path")
        if not isinstance(new_path, str) or not new_path.strip():
            raise ShippingError("MR diffs query has an invalid new_path")
        if entry.get("deleted_file") is True:
            status = "removed"
        elif entry.get("new_file") is True:
            status = "added"
        elif entry.get("renamed_file") is True:
            status = "renamed"
        else:
            status = "modified"
        item: dict[str, JsonValue] = {
            "filename": new_path,
            "status": status,
            "patch": entry.get("diff") if isinstance(entry.get("diff"), str) else None,
        }
        if isinstance(old_path, str) and old_path and old_path != new_path:
            item["previous_filename"] = old_path
        items.append(item)
    return items


def _check_discussions(root: Path, host: str, project: str, iid: int) -> None:
    enc = project_api_path(project)
    discussions = glab_api_items(
        root,
        f"projects/{enc}/merge_requests/{iid}/discussions",
        "MR discussions",
        hostname=host,
    )
    for discussion in discussions:
        notes = discussion.get("notes")
        if not isinstance(notes, list):
            raise ShippingError("MR discussions response is invalid")
        for note in notes:
            if (
                isinstance(note, dict)
                and note.get("resolvable") is True
                and note.get("resolved") is not True
            ):
                raise ShippingError("a review conversation is unresolved")


def _check_current_with_base(
    root: Path,
    host: str,
    project: str,
    pull: _PullRequest,
    shipping_base: str,
) -> None:
    from ship_record import route

    if route(root, pull, shipping_base) in ("release", "join"):
        return
    enc = project_api_path(project)
    endpoint = (
        f"projects/{enc}/repository/compare"
        f"?from={pull.head_sha}&to={quote(pull.base_ref, safe='')}"
    )
    data = _object(
        glab_api_json(root, endpoint, "base comparison", hostname=host),
        "base comparison",
    )
    if data.get("compare_timeout") is True:
        raise ShippingError("MR comparison with its base timed out")
    commits = data.get("commits")
    if not isinstance(commits, list):
        raise ShippingError("MR comparison with its base is invalid")
    if commits:
        raise ShippingError(
            f"MR is {len(commits)} commit(s) behind {pull.base_ref}; "
            "rebase on it, push and rerun the checks"
        )


def matching_mr_pipelines(
    root: Path, host: str, project: str, mr_iid: int, revision: str
) -> tuple[list[dict[str, JsonValue]], set[str]]:
    """Return MR pipelines matching revision directly or as a merged-results/train parent."""
    enc = project_api_path(project)
    listed = glab_api_items(
        root,
        f"projects/{enc}/merge_requests/{mr_iid}/pipelines",
        "MR pipelines",
        hostname=host,
    )
    matched: list[dict[str, JsonValue]] = []
    valid_shas: set[str] = {revision}
    merge_refs = {
        f"refs/merge-requests/{mr_iid}/merge",
        f"refs/merge-requests/{mr_iid}/train",
    }
    for pipeline in listed:
        psha = str(pipeline.get("sha") or "").lower()
        if psha == revision:
            matched.append(pipeline)
            continue
        if str(pipeline.get("ref") or "") in merge_refs and _SHA.fullmatch(psha):
            try:
                commit = _object(
                    glab_api_json(
                        root,
                        f"projects/{enc}/repository/commits/{psha}",
                        "merged-results commit",
                        hostname=host,
                    ),
                    "merged-results commit",
                )
            except ShippingError:
                continue
            parents = commit.get("parent_ids")
            if isinstance(parents, list) and revision in [
                str(parent).lower() for parent in parents
            ]:
                matched.append(pipeline)
                valid_shas.add(psha)
    return matched, valid_shas


def _pipelines_for_revision(
    root: Path,
    host: str,
    project: str,
    revision: str,
    *,
    mr_iid: int | None = None,
    push_only: bool = False,
    branch: str | None = None,
) -> tuple[list[dict[str, JsonValue]], set[str]]:
    enc = project_api_path(project)
    if mr_iid is not None and not push_only:
        matched, valid_shas = matching_mr_pipelines(
            root, host, project, mr_iid, revision
        )
        if matched:
            return matched, valid_shas
    query = f"sha={revision}"
    if push_only and branch:
        query += f"&ref={quote(branch, safe='')}"
    listed = glab_api_items(
        root, f"projects/{enc}/pipelines?{query}", "pipelines query", hostname=host
    )
    if push_only:
        return [p for p in listed if p.get("source") == "push"], {revision}
    return listed, {revision}


def _job_duration(job: dict[str, JsonValue], name: str) -> float:
    raw = job.get("duration")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    started = _timestamp(job.get("started_at"), f"check {name}")
    finished = _timestamp(job.get("finished_at"), f"check {name}")
    return finished - started


def _collect_pipeline_jobs(
    root: Path,
    host: str,
    project: str,
    pipelines: list[dict[str, JsonValue]],
    check_names: list[str],
    completed_only: bool,
) -> dict[str, list[dict[str, JsonValue]]]:
    enc = project_api_path(project)
    by_name: dict[str, list[dict[str, JsonValue]]] = {name: [] for name in check_names}
    for pipeline in pipelines:
        pid = pipeline.get("id")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            raise ShippingError("pipeline has no valid id")
        jobs = glab_api_items(
            root,
            f"projects/{enc}/pipelines/{pid}/jobs?include_retried=true",
            "pipeline jobs",
            hostname=host,
        )
        for job in jobs:
            name = job.get("name")
            status = job.get("status")
            finished = status not in GITLAB_PENDING_STATUSES and status != "canceled"
            if (
                isinstance(name, str)
                and name in by_name
                and (finished or not completed_only)
            ):
                by_name[name].append(job)
    return by_name


def _verify_job_result(
    job: dict[str, JsonValue], name: str, valid_shas: set[str], budget: float
) -> PendingCheck | None:
    commit = job.get("commit")
    if (
        isinstance(commit, dict)
        and str(commit.get("id") or "").lower() not in valid_shas
    ):
        raise ShippingError(f"required check is stale: {name}")
    if job.get("allow_failure") is True:
        raise ShippingError(f"required check sets allow_failure: {name}")
    status = job.get("status")
    if status in GITLAB_PENDING_STATUSES:
        return PendingCheck(f"required check has not completed: {name}")
    if status in GITLAB_SKIPPED_STATUSES:
        raise ShippingError(
            f"required check was skipped; gate its steps, not the job: {name}"
        )
    if status != "success":
        raise ShippingError(f"required check is not successful: {name}")
    duration = _job_duration(job, name)
    if duration < 0 or duration > budget:
        raise ShippingError(f"required check is outside the CI budget: {name}")
    return None


def gitlab_checks(
    root: Path,
    host: str,
    project: str,
    revision: str,
    policy: ShippingPolicy,
    *,
    mr_iid: int | None = None,
    push_only: bool = False,
    branch: str | None = None,
    completed_only: bool = False,
) -> None:
    """Verify every required shipping check succeeded on revision within ci_seconds."""
    pipelines, valid_shas = _pipelines_for_revision(
        root, host, project, revision, mr_iid=mr_iid, push_only=push_only, branch=branch
    )
    by_name = _collect_pipeline_jobs(
        root, host, project, pipelines, policy["checks"], completed_only
    )
    waiting: PendingCheck | None = None
    for name, candidates in by_name.items():
        if not candidates:
            waiting = waiting or PendingCheck(f"required check missing: {name}")
            continue
        pending = _verify_job_result(
            newest_run(candidates), name, valid_shas, policy["ci_seconds"]
        )
        waiting = waiting or pending
    if waiting is not None:
        raise waiting


def _stage_gitlab_checks(
    root: Path,
    host: str,
    project: str,
    revision: str,
    policy: ShippingPolicy,
    stage: str,
    branch: str,
    mr_iid: int,
) -> None:
    if stage != "delivered":
        return gitlab_checks(root, host, project, revision, policy, mr_iid=mr_iid)
    wait_for_delivered_checks(
        policy["ci_seconds"],
        lambda: gitlab_checks(
            root, host, project, revision, policy, push_only=True, branch=branch
        ),
    )


def gitlab_branch_rule_note(
    root: Path,
    host: str,
    project: str,
    proj: dict[str, JsonValue],
    base: str,
) -> str | None:
    enc = project_api_path(project)
    if proj.get("only_allow_merge_if_pipeline_succeeds") is False:
        raise ShippingError(
            f"{project} does not require pipelines to succeed before merge, so an MR "
            "can merge while required checks are missing or failed. Enable it with: "
            f"glab api -X PUT projects/{enc} -F only_allow_merge_if_pipeline_succeeds=true"
        )
    try:
        glab_api_json(
            root,
            f"projects/{enc}/protected_branches/{quote(base, safe='')}",
            "protected branch",
            hostname=host,
        )
    except ShippingError as error:
        return f"Not checked: whether {base} is protected on GitLab ({error})."
    return None


def gitlab_merge_method(
    root: Path,
    proj: dict[str, JsonValue],
    pull: _PullRequest,
    base: str,
) -> str:
    from ship_record import route

    found = route(root, pull, base)
    if found is not None:
        if proj.get("merge_method") == "ff":
            raise ShippingError(
                "A release or join MR needs a merge commit, but this GitLab project "
                "uses fast-forward merges only."
            )
        return "join" if found == "join" else "merge"
    if proj.get("squash_option") == "always":
        return "squash"
    if proj.get("merge_method") in {"ff", "rebase_merge"}:
        return "rebase"
    return "merge"


def _validated_upload_target(url: str, *, host: str | None = None) -> tuple[str, str]:
    parsed = urlparse(url)
    expected_host = host.lower().removesuffix(":443") if host else None
    url_host = parsed.netloc.lower().removesuffix(":443") if parsed.hostname else ""
    endpoint = gitlab_upload_api_endpoint(parsed.path)
    if (
        parsed.scheme != "https"
        or not url_host
        or (expected_host and url_host != expected_host)
        or parsed.query
        or parsed.fragment
        or endpoint is None
    ):
        raise ShippingError("UI evidence URL is not an allowed GitLab upload")
    return url_host, endpoint


def check_gitlab_attachment(
    root: Path, url: str, *, host: str | None = None, full: bool = False
) -> tuple[str, bytes]:
    """Read a GitLab MR upload via the REST uploads API: its image or video type, and its bytes (only the first ones unless `full`)."""
    target_host, endpoint = _validated_upload_target(url, host=host)
    extra = ("--method", "GET", "--include")
    try:
        if full:
            raw = glab_api_bytes(
                root, endpoint, hostname=target_host, extra=extra, timeout=120.0
            )
        else:
            try:
                raw = glab_api_bytes(
                    root,
                    endpoint,
                    hostname=target_host,
                    extra=(*extra, "-H", "Range: bytes=0-63"),
                    timeout=30.0,
                )
            except ShippingError:
                raw = glab_api_bytes(
                    root, endpoint, hostname=target_host, extra=extra, timeout=30.0
                )
    except ShippingError as error:
        raise ShippingError(
            f"UI evidence attachment is unavailable: {url} ({error})"
        ) from error
    header_text, body = split_http_response(raw)
    statuses = HTTP_STATUS_LINE.findall(header_text)
    if not statuses or not 200 <= int(statuses[-1]) < 300:
        raise ShippingError(f"UI evidence attachment is unavailable: {url}")
    types = CONTENT_TYPE_HEADER.findall(header_text)
    content_type = types[-1].lower() if types else ""
    if not content_type.startswith(("image/", "video/")):
        sniffed = (
            sniff_media_type(body)
            if content_type in {"", "application/octet-stream"}
            else None
        )
        if sniffed is None:
            raise ShippingError("UI evidence attachment is not image or video")
        content_type = sniffed
    lengths = CONTENT_LENGTH_HEADER.findall(header_text)
    if not body or (lengths and int(lengths[-1]) <= 0):
        raise ShippingError("UI evidence attachment has invalid length")
    return content_type, body


def gitlab_raw_file(
    root: Path, host: str, project: str, file_path: str, ref: str
) -> str:
    enc = project_api_path(project)
    encoded_file = quote(file_path, safe="")
    endpoint = (
        f"projects/{enc}/repository/files/{encoded_file}/raw?ref={quote(ref, safe='')}"
    )
    return glab_api(root, endpoint, hostname=host)


def _gitlab_ready_state(
    root: Path,
    pull: _PullRequest,
    policy: ShippingPolicy,
    branch: str,
    local_head: str,
    host: str,
    project: str,
    iid: int,
) -> list[dict[str, JsonValue]] | None:
    require_open(pull, "MR")
    if branch != pull.head_ref or local_head != pull.head_sha:
        raise ShippingError("local task branch or HEAD does not match MR")
    if branch == policy["base"] and pull.base_ref == policy["base"]:
        raise ShippingError("shipping requires a task branch distinct from base")
    _check_discussions(root, host, project, iid)
    from change_size import commits_problem
    from pr_text import body_problem
    from ship_record import route

    found = route(root, pull, policy["base"])
    files = (
        gitlab_changed_files(root, host, project, iid) if policy["ui_paths"] else None
    )
    if problem := (
        gitlab_mr_text_problem(pull, root, host, project, iid, files)
        or body_problem(pull.body)
        or (None if found in ("release", "join") else commits_problem(pull.commits))
    ):
        raise ShippingError(problem)
    _check_current_with_base(root, host, project, pull, policy["base"])
    if pull.mergeable is not True or pull.mergeable_state != "clean":
        gitlab_checks(root, host, project, pull.head_sha, policy, mr_iid=iid)
        raise ShippingError(
            f"MR mergeability is not clean ({pull.mergeable_state or 'unknown'})"
        )
    return files


def _resolve_gitlab_scope(
    resolved_root: Path,
    plan: Path | None,
    pull: _PullRequest,
    policy: ShippingPolicy,
) -> tuple[Path | None, str]:
    from ship_record import route
    from ship_scope import delivery_scope, target_problem

    try:
        resolved_plan, target = delivery_scope(resolved_root, plan, policy["delivery"])
    except ShippingError:
        if plan is not None or route(resolved_root, pull, policy["base"]) not in (
            "release",
            "join",
        ):
            raise
        resolved_plan, target = None, "Deploy" if policy["delivery"] else "Merge"
    if problem := target_problem(target, policy["delivery"]):
        raise ShippingError(problem)
    return resolved_plan, target


def _verify_gitlab_files(
    resolved_root: Path,
    pull: _PullRequest,
    policy: ShippingPolicy,
    resolved_plan: Path | None,
    stage: str,
    host: str,
    project: str,
    iid: int,
    files: list[dict[str, JsonValue]] | None,
    merged_sha: str | None,
) -> None:
    from ship_scope import plan_in
    from ui_proof import ui_evidence

    if not (policy["ui_paths"] or (stage == "delivered" and resolved_plan is None)):
        return
    if files is None:
        files = gitlab_changed_files(resolved_root, host, project, iid)
    if (
        stage == "delivered"
        and resolved_plan is None
        and (named := plan_in(resolved_root, pull.base_sha, pull.head_sha, files))
    ):
        raise ShippingError(
            f"--plan is missing: this MR changed {named}; pass --plan {named}"
        )
    if not policy["ui_paths"]:
        return
    try:
        ui_evidence(
            resolved_root,
            pull,
            files,
            policy["ui_paths"],
            resolved_plan,
            lambda r, u: check_gitlab_attachment(r, u, host=host)[0],
            merged_sha,
            gitlab=(host, project),
            fetch=lambda r, u: check_gitlab_attachment(r, u, host=host, full=True),
        )
    except ValueError as error:
        raise ShippingError(str(error)) from error


def verify_gitlab(root: Path, plan: Path | None, mr_url: str, stage: str) -> Shipment:
    """Verify a GitLab merge request at stage ready or delivered."""
    from review_bypass import Noted
    from ship_record import base_matches

    if stage not in {"ready", "delivered"}:
        raise ShippingError("shipping stage must be ready or delivered")
    parsed = parse_gitlab_mr_url(mr_url)
    if parsed is None:
        raise ShippingError("MR URL must be an https GitLab merge request URL")
    host, project, iid = parsed
    policy = cast(ShippingPolicy, load_policy(root, required=True))
    resolved_root, branch, local_head = _root_and_branch(root, stage == "ready")
    origin_url = git(root, "remote", "get-url", "origin").strip()
    origin_host, origin_project = gitlab_origin(origin_url)
    url = f"https://{host}/{project}/-/merge_requests/{iid}"
    if origin_host != host or origin_project != project.lower():
        raise ShippingError("MR URL repository does not match origin")
    _clean(resolved_root)
    pull, proj = fetch_gitlab_pull(resolved_root, host, project, iid)
    resolved_plan, target = _resolve_gitlab_scope(resolved_root, plan, pull, policy)
    reject_attribution(resolved_root, "pr", pull.body, "MR description", ShippingError)
    if not base_matches(resolved_root, pull, policy["base"]):
        raise ShippingError("MR target branch does not match shipping policy")
    if pull.base_repository != origin_project or pull.head_repository != origin_project:
        raise ShippingError("MR repository or source project does not match origin")
    rule_note = (
        gitlab_branch_rule_note(resolved_root, host, project, proj, pull.base_ref)
        if stage == "ready"
        else None
    )
    with Noted(rule_note):
        if stage == "ready":
            files = _gitlab_ready_state(
                resolved_root, pull, policy, branch, local_head, host, project, iid
            )
            revision, merged_sha = pull.head_sha, None
        else:
            revision = _delivered(resolved_root, pull, pull.base_ref, origin_url)
            merged_sha, files = revision, None
        _verify_gitlab_files(
            resolved_root,
            pull,
            policy,
            resolved_plan,
            stage,
            host,
            project,
            iid,
            files,
            merged_sha,
        )
        _stage_gitlab_checks(
            resolved_root, host, project, revision, policy, stage, pull.base_ref, iid
        )
        if stage == "delivered" and target == "Deploy":
            _delivery(resolved_root, policy, revision, url)
        current, _ = fetch_gitlab_pull(resolved_root, host, project, iid, proj)
        if _pull_changed(pull, current):
            raise ShippingError("MR changed during shipping verification")
        if stage == "ready":
            _check_current_with_base(
                resolved_root, host, project, current, policy["base"]
            )
    method = gitlab_merge_method(resolved_root, proj, pull, policy["base"])
    return Shipment(
        root=resolved_root,
        plan=resolved_plan,
        pr_url=url,
        repository=project,
        remote="origin",
        remote_url=origin_url,
        branch=pull.head_ref,
        head_sha=pull.head_sha,
        base=policy["base"],
        merged_sha=merged_sha,
        delivery_target=target,
        review_bypass=False,
        rule_note=rule_note,
        method=method,
    )


def _pull_changed(before: _PullRequest, after: _PullRequest) -> bool:
    stable = (
        before.state == after.state
        and before.draft == after.draft
        and before.head_ref == after.head_ref
        and before.head_sha == after.head_sha
        and before.head_repository == after.head_repository
        and before.base_ref == after.base_ref
        and before.base_repository == after.base_repository
        and before.body == after.body
        and before.merged == after.merged
        and before.merged_at == after.merged_at
        and before.merge_commit_sha == after.merge_commit_sha
        and before.commits == after.commits
    )
    if not stable:
        return True
    if after.mergeable is False and before.mergeable is not False:
        return True
    return after.mergeable != before.mergeable and after.mergeable_state not in {
        "checking",
        "unchecked",
        "preparing",
    }


def _gitlab_before_reader(
    root: Path, host: str, project: str, base_sha: str | None
) -> Callable[[str], str | None] | None:
    if not base_sha:
        return None
    sha = base_sha

    def _read(plan: str) -> str | None:
        try:
            return gitlab_raw_file(root, host, project, plan, sha)
        except (OSError, ValueError):
            return None

    return _read


def gitlab_mr_text_problem(
    pull: _PullRequest,
    root: Path,
    host: str,
    project: str,
    iid: int,
    files: list[dict[str, JsonValue]] | None = None,
) -> str | None:
    """Run Hard Eng's PR text + UI form rules against a GitLab MR."""
    from pr_text import _ui_form_problems, body_problems
    from update_runner import UPDATE_BRANCH

    if pull.head_ref == UPDATE_BRANCH and pull.head_repository == pull.base_repository:
        return None
    try:
        policy = load_policy(root, required=False)
    except ShippingError:
        policy = None
    if policy is not None and pull.base_ref != policy["base"]:
        return None
    problems = body_problems(pull.body)
    if policy is not None and policy["ui_paths"]:
        try:
            if files is None:
                files = gitlab_changed_files(root, host, project, iid)
        except ShippingError as error:
            problems.append(
                f"The list of files that the MR changes is unavailable ({error})"
            )
        else:
            problems.extend(
                _ui_form_problems(
                    files,
                    pull.body,
                    policy["ui_paths"],
                    lambda plan: gitlab_raw_file(
                        root, host, project, plan, pull.head_sha
                    ),
                    gitlab=(host, project),
                    read_before=_gitlab_before_reader(
                        root, host, project, pull.base_sha
                    ),
                )
            )
    if problems:
        joined = "\n".join(problems)
        return f"{joined}. Edit the MR description, then re-run `pr-text` or trigger a new MR pipeline."
    return None


def gitlab_pr_text_command(root: Path, mr: str) -> int:
    """Run the MR text check on a GitLab MR given by URL or IID."""
    origin_url = git(root, "remote", "get-url", "origin").strip()
    origin_host, origin_project = gitlab_origin(origin_url)
    if mr.isdecimal():
        host, project, iid = origin_host, origin_project, int(mr)
    else:
        parsed = parse_gitlab_mr_url(mr)
        if parsed is None:
            print(
                "Hard Eng: MR must be a GitLab merge request URL or numeric IID",
                file=sys.stderr,
            )
            return 1
        host, project, iid = parsed
        if host != origin_host or project.lower() != origin_project:
            print(
                f"Hard Eng: the MR URL repository does not match origin ({origin_project}); "
                "its policy is the one that this checkout holds",
                file=sys.stderr,
            )
            return 1
    pull, _ = fetch_gitlab_pull(root, host, project, iid)
    problem = gitlab_mr_text_problem(pull, root, host, project, iid)
    if problem:
        print(f"Hard Eng: {problem}", file=sys.stderr)
        return 1
    print(f"PASS pr-text: {project}!{iid}")
    return 0


def gitlab_event_problem(root: Path = Path()) -> int:
    """Check MR description inside GitLab CI via GitLab API (or CI_MERGE_REQUEST_* fallback)."""
    from gitlab_tools import event_mr_fields
    from pr_text import DEPENDENCY_BOTS, body_problem
    from update_runner import UPDATE_BRANCH

    source_branch, target_branch, author, body, truncated = event_mr_fields()
    bots = set(DEPENDENCY_BOTS) | set(GITLAB_DEPENDENCY_BOTS)
    if source_branch == UPDATE_BRANCH or author.lower() in bots:
        return 0
    try:
        policy = load_policy(root, required=False)
    except ShippingError:
        policy = None
    if policy is not None and target_branch and target_branch != policy["base"]:
        return 0
    if problem := body_problem(body):
        note = (
            " (CI_MERGE_REQUEST_DESCRIPTION is truncated at 2,700 chars; ensure "
            "CI_API_V4_URL and GITLAB_TOKEN or CI_JOB_TOKEN can read the MR)"
            if truncated
            else ""
        )
        print(
            f"Hard Eng: {problem}{note}. Edit the MR description, then trigger a new MR pipeline.",
            file=sys.stderr,
        )
        return 1
    if truncated:
        print(
            "Hard Eng: CI_MERGE_REQUEST_DESCRIPTION reached GitLab's 2,700-char limit and "
            "the full description could not be read from CI_API_V4_URL; set GITLAB_TOKEN or "
            "allow CI_JOB_TOKEN MR API read.",
            file=sys.stderr,
        )
        return 1
    return 0


def gitlab_passed_branch_point(root: Path, point: str, policy: ShippingPolicy) -> bool:
    """Return True when the shipping-base commit passed required GitLab checks."""
    try:
        remote = git(root, "remote", "get-url", "origin").strip()
        host, project = gitlab_origin(remote)
        gitlab_checks(root, host, project, point, policy)
    except ShippingError:
        return False
    return True
