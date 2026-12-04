"""The clean reads of each look image: every run that sends an image to the reviewer and finds no counted Fail on it adds one commit id to the `passes` of its entry. Ship ready needs one read that counts at the current content of each image, and `look` holds an image back only when it has one."""

from pathlib import Path
from typing import cast

from look_records import (
    _same,
    branch_heads,
    branch_records,
    failing_images,
    of_branch,
    on_branch,
)

NEEDED = 1
VERDICTS = ("clean", "findings")


def branch_point(root: Path, head: str) -> str:
    """The commit where the branch left the base of the shipping policy, as `ui_proof.merge_base` finds it for ship ready; empty when the project has no policy, the base is unknown, or the head is on the base itself, so that every read in its history counts."""
    from shipping import ShippingError, load_policy
    from ui_proof import merge_base

    try:
        policy = load_policy(root, required=False)
    except ShippingError:
        return ""
    point = merge_base(root, policy["base"], head=head) if policy else ""
    return "" if point == head else point


def counted(root: Path, head: str, point: str, passes: list[str]) -> int:
    """How many of these passes are reads on this branch: a commit of the branch of `head` (see `of_branch`) that is not `point` or before it."""
    heads = branch_heads(root, head)
    on = {
        commit: of_branch(root, commit, head, heads)
        and not (point and on_branch(root, commit, point))
        for commit in set(passes)
    }
    return sum(on[commit] for commit in passes)


def entry_passes(record: dict[str, object], item: dict[str, object]) -> list[str]:
    """The passes of an image entry. A record from before this field holds one pass, the head of its run, when the entry was read by that run and no Fail names the image; none when the record holds a disproved dispute, since a disproved Fail does not make its read clean."""
    stored = item.get("passes")
    if isinstance(stored, list):
        return [commit for commit in stored if isinstance(commit, str)]
    owner = record.get("carried_from") or record.get("head")
    disputed = any(
        entry.get("verdict") == "disproved"
        for entry in cast(list[dict[str, object]], record.get("disputes", []))
    )
    if item.get("read") is not True or "carried_from" in item or not owner or disputed:
        return []
    outcome = record.get("outcome")
    if outcome == "clean":
        return [str(owner)]
    failing = failing_images(record) if outcome == "findings" else None
    return (
        [str(owner)]
        if failing is not None and item.get("sha256") not in failing
        else []
    )


def _verdicts(root: Path, head: str) -> list[dict[str, object]]:
    """The clean and findings records of this branch, newest first."""
    return [record for _, record in branch_records(root, head, VERDICTS)]


def _earlier(records: list[dict[str, object]], item: dict[str, object]) -> list[str]:
    """The passes of the newest record that holds this digest under this key."""
    for record in records:
        for other in cast(list[dict[str, object]], record.get("images", [])):
            if other.get("sha256") == item.get("sha256") and _same(
                other.get("inputs"), item.get("inputs")
            ):
                return entry_passes(record, other)
    return []


def _failing(record: dict[str, object]) -> set[str] | None:
    """The digests that a Fail names in a findings record, none in any other record, and None when the Fails name no image."""
    return failing_images(record) if record.get("outcome") == "findings" else set()


def with_passes(
    root: Path,
    record: dict[str, object],
    head: str,
    sent: set[str],
    base: dict[str, object],
) -> None:
    """Set the passes of each image entry of a record that this run writes. `sent` holds the digests that the run gave to the reviewer; each other entry was carried from `base` and keeps the passes that it had there."""
    records = _verdicts(root, head)
    failing = _failing(record)
    kept = {
        str(item.get("sha256")): item
        for item in cast(list[dict[str, object]], base.get("images", []))
    }
    for item in cast(list[dict[str, object]], record["images"]):
        digest = str(item.get("sha256"))
        if digest not in sent:
            item["passes"] = entry_passes(base, kept[digest])
            continue
        passes: list[str] = _earlier(records, item)
        if (
            item.get("read") is True
            and "carried_from" not in item
            and record.get("outcome") in VERDICTS
        ):
            held = failing is None or digest in failing
            passes = [] if held else [*passes, head]
        item["passes"] = passes


def with_cleared(record: dict[str, object], head: str, frames: set[str]) -> None:
    """After a dispute by a Decision line, give the pass of this head to each image of these frames that its own run read and that no counted Fail names any more."""
    failing = _failing(record)
    for item in cast(list[dict[str, object]], record["images"]):
        passes = cast(list[str], item.get("passes", []))
        if (
            item.get("name") in frames
            and item.get("read") is True
            and "carried_from" not in item
            and failing is not None
            and item.get("sha256") not in failing
            and head not in passes
        ):
            item["passes"] = [*passes, head]


def held_back(
    root: Path, head: str, point: str, base: dict[str, object], covered: set[str]
) -> set[str]:
    """The covered digests whose entry in `base` has the passes that let `look` hold it back."""
    entries = {
        str(item.get("sha256")): item
        for item in cast(list[dict[str, object]], base.get("images", []))
    }
    return {
        digest
        for digest in covered
        if digest in entries
        and counted(root, head, point, entry_passes(base, entries[digest])) >= NEEDED
    }


def short_images(root: Path, head: str, point: str, record: dict[str, object]) -> int:
    """How many images of a record have no counted pass."""
    return sum(
        counted(root, head, point, cast(list[str], item.get("passes", []))) < NEEDED
        for item in cast(list[dict[str, object]], record["images"])
    )


def read_notice(root: Path, head: str, point: str, record: dict[str, object]) -> None:
    """Print the step that gives a clean read when a clean record has images with no counted pass."""
    if short := short_images(root, head, point, record):
        total = len(cast(list[object], record["images"]))
        print(
            f"Hard Eng: look: {short} of {total} images have no clean read at their "
            "current content. Run `look` on the same images again."
        )


def clean_read_problem(
    root: Path,
    head: str,
    backing: dict[str, object],
    digests: list[str],
    point: str,
) -> str | None:
    """None when each of these After images has a counted pass in the record that backs the head: a clean read on this branch at its current content, by a look run after the branch left the base at `point`."""
    entries = {
        str(item.get("sha256")): item
        for item in cast(list[dict[str, object]], backing.get("images", []))
    }
    wanted = set(digests)
    short = [
        digest
        for digest in wanted
        if digest not in entries
        or counted(root, head, point, entry_passes(backing, entries[digest])) < NEEDED
    ]
    if not short:
        return None
    plan = backing.get("plan")
    scope = f" --plan {plan}" if isinstance(plan, str) and plan else ""
    own = branch_point(root, head)
    held = any(
        digest in entries
        and counted(root, head, own, entry_passes(backing, entries[digest])) >= NEEDED
        for digest in short
    )
    again = " --all" if held else ""
    return (
        f"Look review: {len(short)} of {len(wanted)} After images lack a clean read on this branch; "
        f"run `python3 .hooks/hard-eng.py look{scope}{again} <After images>` again, "
        "paste its block into the PR body, then run ready again"
    )
