"""Select PR attachments from declared, inspected visual comparison evidence."""

from __future__ import annotations

import fnmatch
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from ui_proof import Described

BEFORE_AFTER_LABEL = re.compile(r"(?m)^\s*(?:Before|After):")
UI_APPEARANCE_UNCHANGED = re.compile(
    r"^UI appearance: unchanged(?:[ \t]*—[ \t]*(.*))?$", re.MULTILINE
)

_ASSET_URL = r"https://github\.com/user-attachments/assets/[^)\s?#]+"
_BEFORE = re.compile(
    rf"^\s*Before:\s*!\[[^\]\r\n]*\]\(({_ASSET_URL})\)\s*$",
    re.MULTILINE,
)
_AFTER = re.compile(
    rf"^\s*After:\s*!\[[^\]\r\n]*\]\(({_ASSET_URL})\)\s*$",
    re.MULTILINE,
)
_RAW_BEFORE = re.compile(
    rf"^[ \t]*Before:[ \t]*\r?\n(?:[ \t]*\r?\n)*[ \t]*({_ASSET_URL})[ \t]*\r?$",
    re.MULTILINE,
)
_RAW_AFTER = re.compile(
    rf"^[ \t]*After:[ \t]*\r?\n(?:[ \t]*\r?\n)*[ \t]*({_ASSET_URL})[ \t]*\r?$",
    re.MULTILINE,
)


_GL_UPLOAD_ABS = r"https://[^/\s?#]+/(?:[^)\s?#]+/)?(?:-/project/\d+/)?uploads/[0-9a-f]{32}/[^)\s?#]+"
_GL_UPLOAD_REL = r"/(?:-/project/\d+/)?uploads/[0-9a-f]{32}/[^)\s?#]+"
_GL_UPLOAD_URL = rf"(?:{_GL_UPLOAD_ABS}|{_GL_UPLOAD_REL})"
_GL_BEFORE = re.compile(
    rf"^\s*Before:\s*!\[[^\]\r\n]*\]\(({_GL_UPLOAD_URL})\)\s*$",
    re.MULTILINE,
)
_GL_AFTER = re.compile(
    rf"^\s*After:\s*!\[[^\]\r\n]*\]\(({_GL_UPLOAD_URL})\)\s*$",
    re.MULTILINE,
)
_GL_RAW_BEFORE = re.compile(
    rf"^[ \t]*Before:[ \t]*\r?\n(?:[ \t]*\r?\n)*[ \t]*({_GL_UPLOAD_URL})[ \t]*\r?$",
    re.MULTILINE,
)
_GL_RAW_AFTER = re.compile(
    rf"^[ \t]*After:[ \t]*\r?\n(?:[ \t]*\r?\n)*[ \t]*({_GL_UPLOAD_URL})[ \t]*\r?$",
    re.MULTILINE,
)


def _resolve_gitlab_urls(
    urls: list[str], gitlab_host: str, gitlab_project: str | None
) -> list[str]:
    host = gitlab_host.lower().removesuffix(":443")
    resolved: list[str] = []
    for url in urls:
        if url.startswith("/-/project/"):
            resolved.append(f"https://{host}{url}")
        elif url.startswith("/uploads/"):
            proj = f"/{gitlab_project.strip('/')}" if gitlab_project else ""
            resolved.append(f"https://{host}{proj}{url}")
        elif url.lower().startswith("https://"):
            parsed = urlparse(url)
            url_host = parsed.netloc.lower().removesuffix(":443")
            if url_host == host:
                resolved.append(f"https://{host}{parsed.path}")
    return resolved


def attachment_urls(
    body: str,
    paths: list[str],
    patterns: list[str],
    *,
    gitlab_host: str | None = None,
    gitlab_project: str | None = None,
    gitlab: tuple[str, str | None] | None = None,
) -> list[str]:
    if gitlab is not None:
        gitlab_host, gitlab_project = gitlab
    if not any(
        fnmatch.fnmatchcase(path, pattern) for path in paths for pattern in patterns
    ):
        return []
    unchanged = UI_APPEARANCE_UNCHANGED.findall(body)
    if unchanged:
        if (
            len(unchanged) != 1
            or not unchanged[0].strip()
            or BEFORE_AFTER_LABEL.search(body)
        ):
            raise ValueError(
                "Unchanged UI requires one comparison note and no Before/After attachments"
            )
        return []
    if gitlab_host is not None:
        before = _resolve_gitlab_urls(
            _GL_BEFORE.findall(body) + _GL_RAW_BEFORE.findall(body),
            gitlab_host,
            gitlab_project,
        )
        after = _resolve_gitlab_urls(
            _GL_AFTER.findall(body) + _GL_RAW_AFTER.findall(body),
            gitlab_host,
            gitlab_project,
        )
    else:
        before = _BEFORE.findall(body) + _RAW_BEFORE.findall(body)
        after = _AFTER.findall(body) + _RAW_AFTER.findall(body)
    urls = before + after
    if not before or len(before) != len(after) or len(set(urls)) != len(urls):
        upload_hint = (
            "Upload with GitLab MR attachments or `glab api -X POST projects/:id/uploads -F file=@<path>` "
            "and place the returned `/uploads/...` links under `Before:`/`After:` with "
            "`glab mr update <iid> --description-file <body.md>` (`glab mr update --attach` appends unlabelled links at the end) "
            if gitlab_host is not None
            else "Upload with `gh pr edit <url> --body-file <body.md> --attach <before> --attach <after>` "
        )
        raise ValueError(
            "UI changes require distinct Before and After attachments or an explained unchanged appearance. "
            "The body needs a `Before:` line and an `After:` line, each followed by its image or video "
            "(a local path in the body file before `--attach`, or an uploaded asset). "
            "An `--attach` with no labelled local reference appends unlabelled images that do not count. "
            + upload_hint
            + "(he-ship checks: UI evidence in the PR)"
        )
    return urls


def after_attachment_count(
    body: str, gitlab: tuple[str, str | None] | None = None
) -> int:
    """Number of unique labelled After attachments in the body, even when Before is missing."""
    if gitlab is not None:
        urls = _resolve_gitlab_urls(
            _GL_AFTER.findall(body) + _GL_RAW_AFTER.findall(body),
            gitlab[0],
            gitlab[1],
        )
    else:
        urls = _AFTER.findall(body) + _RAW_AFTER.findall(body)
    return len(dict.fromkeys(urls))


def later_base_commits(
    root: Path, merged: str, base_ref: str, head: str, digests: set[str]
) -> tuple[list[str], list[str]]:
    """The commits of the capture and look records of the After images (by digest) that delivered also judges."""
    from look_records import on_branch, record_heads
    from ui_proof import browser_record_files
    from update import COMMIT_ID

    taken = {
        str(record.get("commit"))
        for _, record in browser_record_files(root)
        if record.get("sha256") in digests
    }
    judged: list[str] = []
    refused: list[str] = []
    for commit in sorted(
        name
        for name in taken | record_heads(root, digests)
        if COMMIT_ID.fullmatch(name)
    ):
        if commit in (merged, head) or on_branch(root, commit, merged):
            continue
        if not on_branch(root, merged, commit):
            refused.append(
                f"The capture at {commit[:12]} is not judged: it is not a commit that holds the merge commit ({merged[:12]})."
            )
        elif not on_branch(root, commit, f"refs/remotes/origin/{base_ref}"):
            refused.append(
                f"The capture at {commit[:12]} is not judged: it is not on the remote base branch ({base_ref})."
            )
        else:
            judged.append(commit)
    return judged, refused


def kept_captures(root: Path, head: str) -> Path | None:
    """The folder of the capture records that ready kept for this head, when ready kept any."""
    from challenge import store

    folder = store(root, head, "browser")
    return folder if folder.is_dir() else None


def merged_problem(
    root: Path,
    pull: Described,
    merged: str,
    problem: str,
    judged_at: Callable[[str], str | None],
    after_urls: list[str],
    downloaded: dict[str, bytes] | None = None,
) -> str | None:
    """What a merged PR lacks when its head cannot be judged: None when the same screen evidence passes at the merge commit, or at a later base commit; else the head's problem, the route and what each commit lacked."""
    from ui_proof import MERGE_ROUTE, _download_all, sha256

    notes: list[str] = []
    at_merge = judged_at(merged)
    if at_merge is None:
        return None
    if at_merge != problem:
        notes.append(f"At the merge commit: {at_merge}")
    try:
        digests = {sha256(data) for data in _download_all(root, after_urls, downloaded)}
    except ValueError:
        digests = set()
    later, refused = later_base_commits(
        root, merged, pull.base_ref, pull.head_sha, digests
    )
    for commit in later:
        at_later = judged_at(commit)
        if at_later is None:
            return None
        notes.append(f"At the later base commit ({commit[:12]}): {at_later}")
    route = MERGE_ROUTE.format(commit=merged[:12])
    return " ".join([f"{problem}. {route}", *notes, *refused])


def keep_captures(
    root: Path,
    pull: Described,
    digests: set[str],
    files: Sequence[Mapping[str, object]],
    patterns: list[str],
    plan_text: str,
) -> None:
    """Keep the capture records that ready judged for this head where every checkout of the repository finds them: every width of each capture set of an After image or of an image of the look record whose block the body holds, and both sets of the unchanged pair when a visible change judged it. Nothing is written when no capture record was judged."""
    from challenge import store
    from look import block_text, listed_images
    from look_records import records_for
    from ui_proof import (
        UNCHANGED_LINE,
        _stem,
        browser_record_files,
        pair_stems,
        reference_section,
        visible_changes,
    )

    if digests:
        text = pull.body.replace("\r\n", "\n")
        digests |= {
            str(item["sha256"])
            for record in records_for(root, pull.head_sha)
            if block_text(record) in text
            for item in listed_images(record)
        }
    items = browser_record_files(root)
    stems = {_stem(record) for _, record in items if record["sha256"] in digests}
    pair = visible_changes(root, files, patterns)[1] and UNCHANGED_LINE.match(
        reference_section(plan_text)
    )
    stems |= set(pair_stems(root, pair)[0] if pair else [])
    folder = store(root, pull.head_sha, "browser")
    if folder.is_dir():
        shutil.rmtree(folder)
    if not stems:
        return
    folder.mkdir(parents=True)
    for path, record in items:
        if _stem(record) in stems:
            (folder / path.name).write_bytes(path.read_bytes())
