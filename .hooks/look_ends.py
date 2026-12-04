"""The end of the design review: the plan decisions that the reviewer judges with, which reads of a picture are closing reads, which pictures the change did not touch, and the items that do not count. Every item that does not count stays in the record and in the printed block, with its reason."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from look_answer import (
    Item,
    fail_parts,
    part_item,
    reviewer_measured_names,
    with_opening,
)
from look_records import branch_records, on_branch
from plans import SECTION_HEADING, split_rule_line

DECISION = re.compile(r"Decision:\s*(\S.*?)\s+—\s+(\S.*)")
NEW = "new in a closing read"
UNTOUCHED = "picture not touched by this change"
NONE_COUNTED = "no counted item; each Fail item is listed under not counted"
CLOSING_NOTE = (
    "\n\nThese images already had their open read on this branch: {names}. This is "
    "a closing read of them: report again only an earlier point that is still shown, "
    "under the same rule and with its element written exactly as before, or drop it. "
    "Code does not count a new [judgement] item on them; an item of a measured kind "
    "still counts."
)
UNTOUCHED_NOTE = (
    "\n\nThis change did not touch these images, since a capture of the base branch "
    "has the same bytes: {names}. Code does not count a [judgement] item on them; an "
    "item of a measured kind still counts."
)
MEASURED_NOTE = (
    " These images have no measured values, so an item under one of these rules also "
    "counts in every read. Report each one that the images show, also a new one: "
    "{rules}."
)
NO_POINT = (
    "Hard Eng: look: this head has no branch point (the base is not known, or the head "
    "is on the base itself), so no picture counts as untouched."
)


def decisions_of(rel: str, committed: bytes) -> list[str]:
    """Each `Decision:` line of the ux_reference section of the committed plan, as `<plan>:<line> <the line>`. A Decision line needs the choice, then a dash and the maintainer's words or the place where it was approved; any other form is refused."""
    lines = (
        committed.decode("utf-8", errors="replace").replace("\r\n", "\n").split("\n")
    )
    found: list[str] = []
    inside = False
    for number, raw in enumerate(lines, 1):
        if heading := SECTION_HEADING.match(raw + "\n"):
            inside = heading[1].strip() == "ux_reference"
            continue
        line = raw.strip()
        if not inside or not line.startswith("Decision:"):
            continue
        if not DECISION.fullmatch(line):
            raise ValueError(
                f"look: {rel}:{number}: a Decision line needs the choice, then ` — ` "
                f"and the maintainer's words or the place where it was approved: {line}"
            )
        found.append(f"{rel}:{number} {line}")
    return found


def decision_text(entry: str) -> str:
    """The Decision line of a stored entry, without its place in the plan."""
    return entry.partition(" ")[2]


def folded(text: str) -> str:
    return " ".join(text.split()).lower()


def held(part: str) -> str:
    """The item of a part, with the sentence that may open the part left out."""
    shown = part_item(part)[1]
    return " ".join((shown.text if shown else part).split())


@dataclass(frozen=True)
class Ends:
    """The frames of this run that are in a closing read, the frames of pictures that the change did not touch, the earlier points (rule, frame, folded element) that a closing read may keep, and the identity of the picture of each frame."""

    closing: frozenset[str] = frozenset()
    untouched: frozenset[str] = frozenset()
    points: frozenset[tuple[str, str, str]] = field(default_factory=frozenset)
    ids: dict[str, str] = field(default_factory=dict)

    def reason(self, label: str, item: Item) -> str | None:
        """Why a judgement item does not count, or None when it counts. An item of a measured kind, and an item under a measured rule that the reviewer judges on a screen with no measure record, always counts."""
        from ui_measure import MEASURED_KINDS

        if item.kind in MEASURED_KINDS or label in reviewer_measured_names():
            return None
        if item.frame in self.untouched:
            return UNTOUCHED
        point = (label, item.frame, folded(item.element))
        return NEW if item.frame in self.closing and point not in self.points else None

    def mark(self, entries: list[dict[str, object]]) -> None:
        """Keep the picture of each image entry of the run, so that a later read can tell it."""
        for entry in entries:
            if picture := self.ids.get(str(entry["name"])):
                entry["picture"] = picture

    def note(self, unmeasured: bool = False) -> str:
        """The text that tells the reviewer which images are in a closing read and which ones the change did not touch; for images with no measure record, also the measured rules whose items still count."""
        closing = sorted(self.closing - self.untouched)
        text = CLOSING_NOTE.format(names=", ".join(closing)) if closing else ""
        if self.untouched:
            text += UNTOUCHED_NOTE.format(names=", ".join(sorted(self.untouched)))
        if text and unmeasured:
            text += MEASURED_NOTE.format(
                rules=", ".join(sorted(reviewer_measured_names()))
            )
        return text


def read_pictures(root: Path, head: str, point: str) -> set[str]:
    """The pictures that a run on this branch already read: an entry that its own run read, in a clean or findings record of a head after the branch point."""
    found: set[str] = set()
    for _, record in branch_records(root, head):
        if point and on_branch(root, str(record["head"]), point):
            continue
        found.update(
            str(item.get("picture") or item.get("file"))
            for item in cast(list[dict[str, object]], record.get("images", []))
            if item.get("read") is True and "carried_from" not in item
        )
    return found


def untouched(
    root: Path, point: str, digest: str, captures: list[dict[str, object]]
) -> bool:
    """True when a capture taken from a clean checkout at the branch point or before it has the same bytes as this picture."""
    return bool(point) and any(
        record.get("sha256") == digest
        and record.get("dirty") is False
        and isinstance(commit := record.get("commit"), str)
        and bool(commit)
        and on_branch(root, commit, point)
        for record in captures
    )


def ends_of(
    root: Path,
    head: str,
    point: str,
    pictures: list[tuple[str, str, str]],
    earlier: list[tuple[str, str]],
) -> Ends:
    """The ends of a run on these pictures, (frame, file name, digest) each, with the earlier points that the run rechecks. A picture is its file name, which a capture again after a fix keeps, and the route of its capture when it has one, since every route can take the default name."""
    from ui_proof import browser_record_files

    if not point:
        print(NO_POINT)
    captures = [record for _, record in browser_record_files(root)]
    routes = {
        str(record["sha256"]): str(record.get("route") or "") for record in captures
    }
    ids = {
        name: f"{file} {routes[digest]}" if routes.get(digest) else file
        for name, file, digest in pictures
    }
    done = read_pictures(root, head, point)
    return Ends(
        closing=frozenset(name for name, picture in ids.items() if picture in done),
        untouched=frozenset(
            name
            for name, _, digest in pictures
            if untouched(root, point, digest, captures)
        ),
        ids=ids,
        points=frozenset(
            (label, item.frame, folded(item.element))
            for label, text in earlier
            for part in fail_parts(text)[0]
            if (item := part_item(part)[1])
        ),
    )


def drop_parts(
    rule_lines: list[str], reason_of: Callable[[str, str], str | None]
) -> tuple[list[str], list[dict[str, str]]]:
    """The rule lines without each Fail part that has a reason not to count, and an entry for each such part. A Fail line with no part left becomes a Pass line that says so."""
    lines: list[str] = []
    moved: list[dict[str, str]] = []
    for line in rule_lines:
        label, verdict = split_rule_line(line)[:2]
        parts, fix = fail_parts(line) if verdict == "Fail" else ([], "")
        why = {part: reason_of(label, part) for part in parts}
        gone = [part for part in parts if why[part]]
        if not gone:
            lines.append(line)
            continue
        moved += [
            {"rule": label, "item": held(part), "reason": str(why[part])}
            for part in gone
        ]
        stay = [part.strip() for part in parts if not why[part]]
        kept = "; ".join(with_opening(parts, stay))
        lines.append(
            f"{label}: Fail — {kept} {fix}"
            if stay
            else f"{label}: Pass — {NONE_COUNTED}"
        )
    return lines, moved


def without_uncounted(
    outcome: str, rule_lines: list[str], ends: Ends
) -> tuple[str, list[str], list[dict[str, str]]]:
    """The outcome and rule lines once each judgement item that does not count has left its Fail line, and the entries of those items. With no Fail line left the outcome is clean."""

    def reason_of(label: str, part: str) -> str | None:
        item = part_item(part)[1]
        return None if item is None else ends.reason(label, item)

    lines, moved = drop_parts(rule_lines, reason_of)
    if not moved:
        return outcome, rule_lines, []
    failed = any(split_rule_line(line)[1] == "Fail" for line in lines)
    return ("findings" if failed else "clean"), lines, moved


def block_lines(record: dict[str, object]) -> list[str]:
    """The lines of the PR block that name each decision passed to the reviewer and each item that does not count, with its reason."""
    decisions = cast(list[str], record.get("decisions", []))
    moved = cast(list[dict[str, str]], record.get("not_counted", []))
    return [
        *(f"- decision: {entry}" for entry in decisions),
        *(
            f"- not counted: {entry['rule']}: {entry['item']} ({entry['reason']})"
            for entry in moved
        ),
    ]
