"""Send the merge of a reviewed head, wait out a rate limit, and prove a merge that landed while its command failed."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import sleep

from forge import gitlab_mr, glab, glab_repo_arg, parse_gitlab_mr_url
from merge_guard import record_for
from shipping import (
    NotOpen,
    PendingCheck,
    Shipment,
    ShippingError,
    _object,
    _pr_url,
    _pull,
    _PullRequest,
    _sha,
    _text,
    git,
)

RATE_LIMIT = re.compile(r"rate.limit|too many requests", re.IGNORECASE)
RATE_WAITS = (15.0, 30.0, 60.0)
SENT = "Merge command succeeded"
CONFIRMED = "The forge shows the merge at the reviewed head"
Verify = Callable[[Path, Path | None, str, str], Shipment]


@dataclass(frozen=True)
class Request:
    """A request parsed once from its URL, and a read of its state and head alone."""

    url: str
    noun: str
    parts: tuple[str, str, int]
    read: Callable[[Path], tuple[str, str]]


def request(url: str) -> Request:
    if (parsed := parse_gitlab_mr_url(url)) is not None:
        return Request(url, "MR", parsed, lambda root: _gitlab_state(root, *parsed))
    owner, name, number = _pr_url(url)
    return Request(
        url,
        "PR",
        (owner, name, number),
        lambda root: state_of(_pull(root, owner, name, number)),
    )


def state_of(pull: _PullRequest) -> tuple[str, str]:
    return ("merged" if pull.merged else pull.state), pull.head_sha


def _gitlab_state(root: Path, host: str, project: str, iid: int) -> tuple[str, str]:
    mr = _object(gitlab_mr(root, host, project, iid), "MR response")
    state = {"merged": "merged", "opened": "open"}.get(_text(mr, "state", "MR"))
    return state or "closed", _sha(mr.get("sha"), "MR head")


def authorize_merge(target: str) -> None:
    if target.strip().upper() == "PR":
        raise ValueError("The plan authorizes PR delivery, not merging")


def judge(found: Request, state: tuple[str, str], head: str) -> bool:
    """True when the request is merged at head, False while it is open; any other state is refused."""
    status, merged_head = state
    if status == "merged" and merged_head == head:
        return True
    if status == "merged":
        raise ShippingError(
            f"{found.noun} was merged at {merged_head}, not at the reviewed head {head}"
        )
    if status != "open":
        raise ShippingError(f"{found.noun} was closed without merge")
    return False


def _judged(
    found: Request,
    read: Callable[[], tuple[str, str]],
    head: str,
    error: ShippingError,
) -> bool:
    try:
        return judge(found, read(), head)
    except ShippingError as unread:
        raise ShippingError(f"{error}; then {unread}") from error


def send_merge(
    root: Path, found: Request, head: str, command: Callable[[], object]
) -> str:
    """Send the merge; after a failure read the request, so a merge that landed is never sent again."""
    waits = iter(RATE_WAITS)
    while True:
        try:
            command()
            return SENT
        except ShippingError as error:
            pause = next(waits, None) if RATE_LIMIT.search(str(error)) else None
            if pause is not None:
                sleep(pause)
            if _judged(found, lambda: found.read(root), head, error):
                return CONFIRMED
            if pause is None:
                raise


def prove_merged(
    root: Path, plan: Path | None, found: Request, verify: Verify, how: str
) -> Shipment:
    """Run the delivered proof after a merge; a failure there never reads as an undone merge."""
    try:
        return verify(root, plan, found.url, "delivered")
    except PendingCheck as error:
        raise ShippingError(
            f"Merged; base-branch CI has not finished ({error}). Run ship "
            "--stage delivered once it completes; do not retry the merge."
        ) from error
    except ShippingError as error:
        raise ShippingError(
            f"{how}; post-merge delivery verification is pending or failed: "
            f"{error}. Inspect the {found.noun} before retrying and do not claim "
            "that the merge was undone."
        ) from error


def merge_gitlab(
    target: Path, plan: Path | None, shipment: Shipment, method: str, verify: Verify
) -> Shipment:
    """Merge a verified GitLab MR with --auto-merge=false --yes --sha, then verify delivery."""
    authorize_merge(shipment.delivery_target)
    found = request(shipment.pr_url)
    if found.noun != "MR":
        raise ShippingError("MR URL must be an https GitLab merge request URL")
    host, project, iid = found.parts
    args = [
        "mr",
        "merge",
        str(iid),
        "--repo",
        glab_repo_arg(host, project),
        "--auto-merge=false",
        "--yes",
        "--sha",
        shipment.head_sha,
        *(["--squash"] if method == "squash" else []),
    ]
    how = send_merge(
        target, found, shipment.head_sha, lambda: glab(target, *args, hostname=host)
    )
    return prove_merged(target, plan, found, verify, how)


def merged_before(
    root: Path, plan: Path | None, found: Request, refused: NotOpen, verify: Verify
) -> Shipment:
    """After the ready proof refused, prove a merge that landed at the head `ship ready` passed; else raise the refusal."""
    head = git(root, "rev-parse", "HEAD").strip()
    if not _judged(found, lambda: state_of(refused.pull), head, refused):
        raise refused
    record = record_for(str(root), found.parts[2]) or {}
    if record.get("result") != "passed" or record.get("head") != head:
        raise ShippingError(
            f"{found.noun} was merged at {head}, but no passed ship ready "
            "is recorded for that head; prove it with ship --stage delivered"
        ) from refused
    target = record.get("delivery_target")
    if record.get("method") == "join" or not isinstance(target, str):
        raise refused
    authorize_merge(target)
    return prove_merged(root, plan, found, verify, CONFIRMED)


def stage_proof(
    root: Path, plan: Path | None, url: str, stage: str, verify: Verify
) -> tuple[Shipment, bool]:
    """The proof of a ship stage, and whether a merge run found its merge already landed."""
    proof = "ready" if stage in {"ready", "merge"} else "delivered"
    try:
        return verify(root, plan, url, proof), False
    except NotOpen as refused:
        if stage != "merge" or refused.pull.state == "open":
            raise
        return merged_before(root, plan, request(url), refused, verify), True
