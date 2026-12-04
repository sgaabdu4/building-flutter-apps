"""The look records that back a head: its own, the clean verdicts and the no-Fail images of findings records that carry from earlier heads one image at a time, and the owner-check line of each rule that the reviewer does not decide."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from challenge import RESETS, git_text, store
from look_answer import KIND_TAG, Item, fail_parts, part_item, with_opening
from look_facts import claimed_state, decided_by_code
from look_facts import verdict as code_verdict
from plans import split_rule_line, usability_rules

STORE = "look"
CODE_FIX = "Fix: bring each item to its measured limit"
CODE_STAMP = " — code:"
FRAME = re.compile(r"image-\d+\.png")


def _read_record(path: Path) -> dict[str, object] | None:
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _newest_paths(root: Path) -> list[Path]:
    return sorted(
        _record_paths(root), key=lambda path: path.stat().st_mtime_ns, reverse=True
    )


def _record_paths(root: Path) -> list[Path]:
    folder = store(root, "records", STORE).parent
    return sorted(folder.glob("*-*.json")) if folder.is_dir() else []


def record_heads(root: Path, digests: set[str]) -> set[str]:
    """The commits that hold a look record of an image with one of these digests."""
    heads: set[str] = set()
    for path in _record_paths(root):
        record = _read_record(path)
        images = (
            cast(list[dict[str, object]], record.get("images", [])) if record else []
        )
        if any(item.get("sha256") in digests for item in images):
            heads.add(path.stem.rpartition("-")[0])
    return heads


def image_keys(
    root: Path | None,
    scope: str,
    design: str,
    design_digest: str,
    digests: list[str],
    unmeasured: bool,
    decisions: list[str] | None = None,
) -> list[str]:
    """One key for each image: its bytes, its ring boxes and measured values, the rules, the design documents, the plan scope and the plan decisions that the reviewer reads. A decision counts by its words, not by its place in the plan."""
    import look

    names = [f"image-{number}.png" for number in range(1, len(digests) + 1)]
    ringed, values, notes = look.image_inputs(root, names, digests)
    shared = look.sha256(
        json.dumps(
            [
                look.prompt_for(
                    [], design, scope=scope, unmeasured=unmeasured, decisions=decisions
                ),
                design_digest,
            ]
        ).encode()
    )
    return [
        look.sha256(
            json.dumps(
                [shared, digest, ringed.get(name, []), values.get(name, "")]
                + ([notes[name]] if name in notes else [])
            ).encode()
        )
        for name, digest in zip(names, digests, strict=True)
    ]


def _same(recorded: object, wanted: object) -> bool:
    """A recorded field that is missing never equals anything, so an old-format record cannot match by lacking the field."""
    return recorded is not None and recorded == wanted


def carried_record(
    root: Path,
    head: str,
    record: dict[str, object],
    evidence: Path | None = None,
    design_rev: str = "",
) -> dict[str, object] | None:
    """A clean record of another head, set to this head, when each image has the same key now; the browser records come from `evidence`, the design documents from `design_rev` or the disk."""
    images = record.get("images")
    if (
        record.get("outcome") != "clean"
        or not isinstance(images, list)
        or not all(isinstance(item, dict) and "inputs" in item for item in images)
    ):
        return None
    import look
    import look_dispute

    if not look_dispute.cites_hold(root, head, record):
        return None
    plan = record.get("plan")
    try:
        rel, scope, digest = (
            look.plan_scope(root, Path(plan), head)
            if isinstance(plan, str) and plan
            else ("", "", "")
        )
        decisions = look.plan_decisions(root, Path(rel), head) if rel else []
    except ValueError:
        return None
    entries = look.listed_images(record)
    try:
        design = look.design_text(root, design_rev)
    except look.DesignTooLarge:
        return None
    keys = image_keys(
        evidence or root,
        scope,
        design,
        look.design_hash(root, design_rev),
        [str(item["sha256"]) for item in entries],
        lacks_record(evidence or root, [str(item["sha256"]) for item in entries]),
        decisions,
    )
    if keys != [item["inputs"] for item in entries]:
        return None
    carried = {**record, "carried_from": record.get("head"), "head": head}
    if rel:
        carried["plan_sha256"] = digest
    if decisions:
        carried["decisions"] = decisions
    return carried


def branch_heads(root: Path, head: str, ref: str = "") -> set[str]:
    """The commits that the branch `ref` (default: the checked-out branch) has pointed at since it was made, from its reflog, when `head` is one of them; so a head from before a rebase stays a head of the branch."""
    try:
        ref = ref or "refs/heads/" + git_text(
            root, "symbolic-ref", "--short", "-q", "HEAD"
        )
        entries = git_text(root, "reflog", "--format=%H%x00%gs", ref).splitlines()
    except subprocess.CalledProcessError:
        return set()
    heads: set[str] = set()
    for entry in entries:
        commit, _, subject = entry.partition("\0")
        heads.add(commit)
        if subject.startswith(RESETS):
            break
    return heads if head in heads else set()


def of_branch(root: Path, commit: str, head: str, heads: set[str]) -> bool:
    """True for a commit that `head` holds or that the branch of `head` pointed at before a rebase (see `branch_heads`)."""
    return commit in heads or on_branch(root, commit, head)


def branch_records(
    root: Path, head: str, outcomes: tuple[str, ...] = ("clean", "findings")
) -> Iterator[tuple[Path, dict[str, object]]]:
    """The record files, newest first, of a run on the branch of `head` that ended in one of these outcomes."""
    heads = branch_heads(root, head)
    for path in _newest_paths(root):
        record = _read_record(path)
        owner = record.get("head") if record else None
        if (
            record is not None
            and record.get("outcome") in outcomes
            and isinstance(owner, str)
            and of_branch(root, owner, head, heads)
        ):
            yield path, record


HEX = frozenset("0123456789abcdef")


def _held_by(root: Path, owners: set[str], head: str) -> set[str]:
    """The owners that `head` holds, from one rev-list: an owner is held when it is not listed beyond `head`."""
    full = {owner for owner in owners if len(owner) in (40, 64) and set(owner) <= HEX}
    if not full:
        return full
    try:
        beyond = set(
            git_text(root, "rev-list", "--ignore-missing", *full, f"^{head}").split()
        )
        listed = subprocess.run(
            ["git", "cat-file", "--batch-check"],
            cwd=root,
            input="\n".join(full - beyond) + "\n",
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError:
        return {owner for owner in full if on_branch(root, owner, head)}
    return {line.split()[0] for line in listed.splitlines() if " commit " in line}


def _newest_earlier(
    root: Path, paths: list[Path], head: str, own_sets: set[str], reader: Path
) -> list[Path]:
    """For each image set that this head has no record for, the newest record file of an earlier head of its branch (see `of_branch`); `reader` is the checkout whose branch holds the reflog."""
    candidates = [
        (path, *path.stem.rpartition("-")[::2])
        for path in paths
        if path.stem.rpartition("-")[0] != head
        and path.stem.rpartition("-")[2] not in own_sets
    ]
    if not candidates:
        return []
    owners = {owner for _, owner, _ in candidates}
    held = _held_by(root, owners, head)
    if held != owners:
        from push_text import PUSH_REF

        held |= owners & branch_heads(reader, head, os.environ.get(PUSH_REF, ""))
    newest: dict[str, tuple[int, Path]] = {}
    for path, owner, image_set in candidates:
        if owner not in held:
            continue
        mtime = path.stat().st_mtime_ns
        if image_set not in newest or mtime > newest[image_set][0]:
            newest[image_set] = (mtime, path)
    return [path for _, path in newest.values()]


def record_files(
    root: Path, head: str, evidence: Path | None = None, design_rev: str = ""
) -> list[tuple[Path, dict[str, object]]]:
    """The records that back this head: its own, and for each image set without one, the newest clean record of an earlier head whose images all have the same key."""
    paths = _record_paths(evidence or root)
    found: list[tuple[Path, dict[str, object]]] = []
    for path in paths:
        if path.stem.rpartition("-")[0] == head and (
            (record := _read_record(path)) is not None
        ):
            found.append((path, record))
    own_sets = {path.stem.rpartition("-")[2] for path, _ in found}
    for path in _newest_earlier(root, paths, head, own_sets, evidence or root):
        record = _read_record(path)
        owned = bool(record) and record.get("head") == path.stem.rpartition("-")[0]
        carried = (
            carried_record(root, head, record, evidence, design_rev)
            if record and owned
            else None
        )
        if carried:
            found.append((path, carried))
    return found


def records_for(root: Path, head: str) -> list[dict[str, object]]:
    return [record for _, record in record_files(root, head, design_rev=head)]


def failing_images(record: dict[str, object]) -> set[str] | None:
    """The digests of the images that own a Fail item of the record: the image that each item names first, found through the entries of this record's own review. An owner-check line is left out, since code writes it again at each head. A piece with no image name (an opening sentence, or words after an item) belongs to the item before it. None when a Fail line names no image of that review at all, or an image that is not in it, or an entry has no name, or the record holds no Fail line at all (a findings verdict with only Pass lines), so no image can be told apart."""
    entries = cast(list[dict[str, object]], record.get("images", []))
    if not all(item.get("name") and item.get("sha256") for item in entries):
        return None
    own = {
        str(item["name"]): str(item["sha256"])
        for item in entries
        if "carried_from" not in item
    }
    prefixes = owner_prefixes()
    lines = [
        *(
            line
            for line in cast(list[str], record.get("rules", []))
            if not split_rule_line(line)[2].startswith(prefixes)
        ),
        *cast(list[str], record.get("reviewer_fails", [])),
    ]
    failing: set[str] = set()
    if not any(
        split_rule_line(line)[1] == "Fail"
        for line in (*cast(list[str], record.get("rules", [])), *lines)
    ):
        return None
    for line in lines:
        if split_rule_line(line)[1] != "Fail":
            continue
        named = [
            found[0] for part in fail_parts(line)[0] if (found := FRAME.search(part))
        ]
        if not named or any(name not in own for name in named):
            return None
        failing.update(own[name] for name in named)
    return failing


def covering_record(
    root: Path,
    head: str,
    wanted: dict[str, str],
    narrow: Callable[[dict[str, object], set[str]], set[str]],
) -> tuple[dict[str, object], set[str]] | None:
    """The clean or findings record of an earlier head on this branch that covers the most images with the wanted key (image digest to key), and the digests it covers. For each digest, only the newest record that holds it with that key decides, in the order of `_newest_paths`: an older record never covers an image that a newer record failed or did not read, and a record of this head holds its images without covering them. A findings record covers only the images that no Fail item names first, and never the whole set. `narrow` cuts the digests that a record covers before the records are ranked."""
    decided: set[str] = set()
    wanted_keys = set(wanted)
    found: list[tuple[int, dict[str, object], set[str]]] = []
    for path, record in branch_records(root, head):
        outcome = record.get("outcome")
        entries = [
            item
            for item in cast(list[dict[str, object]], record.get("images", []))
            if str(item.get("sha256")) not in decided
            and _same(item.get("inputs"), wanted.get(str(item.get("sha256"))))
        ]
        if not entries:
            continue
        if record.get("head") == head:
            decided.update(str(item["sha256"]) for item in entries)
            continue
        failing = set() if outcome == "clean" else failing_images(record)
        covered = {
            str(item["sha256"])
            for item in entries
            if failing is not None
            and item.get("read") is True
            and str(item["sha256"]) not in failing
        }
        decided.update(str(item["sha256"]) for item in entries)
        covered = narrow(record, covered)
        if covered and not (outcome == "findings" and covered >= wanted_keys):
            found.append((path.stat().st_mtime_ns, record, covered))
    best = max(found, key=lambda row: (len(row[2]), row[0]), default=None)
    return (best[1], best[2]) if best else None


@dataclass
class _LegacyIndex:
    by_head: dict[str, list[Path]] | None = None
    records: dict[str, list[dict[str, object]]] = field(default_factory=dict)

    def for_origin(self, root: Path, origin: str) -> list[dict[str, object]]:
        if origin not in self.records:
            if self.by_head is None:
                grouped: dict[str, list[Path]] = {}
                for path in _record_paths(root):
                    grouped.setdefault(path.stem.rpartition("-")[0], []).append(path)
                self.by_head = grouped
            self.records[origin] = [
                record
                for path in self.by_head.get(origin, ())
                if (record := _read_record(path)) is not None
                and record.get("head") == origin
            ]
        return self.records[origin]


def legacy_carried_heads(
    root: Path,
    pending: list[tuple[str, str, object]],
    index: _LegacyIndex | None = None,
) -> list[str]:
    """Earlier heads reachable via owned records matching exact `(sha256, read_at)`."""
    lookup = index if index is not None else _LegacyIndex()
    found: list[str] = []
    seen: set[tuple[str, str, object]] = set()
    while pending:
        hop = pending.pop()
        if hop in seen:
            continue
        seen.add(hop)
        origin, digest, read_at = hop
        for earlier in lookup.for_origin(root, origin):
            images = earlier.get("images")
            for item in images if isinstance(images, list) else ():
                if (
                    not isinstance(item, dict)
                    or item.get("sha256") != digest
                    or item.get("read_at") != read_at
                ):
                    continue
                if isinstance(heads := item.get("carried_heads"), list):
                    found.extend(v for v in heads if isinstance(v, str) and v)
                elif isinstance(parent := item.get("carried_from"), str) and parent:
                    found.append(parent)
                    pending.append((parent, digest, read_at))
    return list(dict.fromkeys(found))


def _carried_heads(
    item: dict[str, object],
    base: dict[str, object],
    root: Path | None = None,
    index: _LegacyIndex | None = None,
) -> list[str]:
    prior = item.get("carried_heads")
    legacy: list[str] = []
    if root is not None and not isinstance(prior, list):
        parent = item.get("carried_from")
        if isinstance(parent, str) and parent:
            legacy = legacy_carried_heads(
                root, [(parent, str(item["sha256"]), item.get("read_at"))], index
            )
    raw = (
        *legacy,
        *(prior if isinstance(prior, list) else ()),
        item.get("carried_from"),
        base.get("carried_from"),
        base.get("head"),
    )
    return list(dict.fromkeys(v for v in raw if isinstance(v, str) and v))


def combined(
    images: list[Path],
    digests: list[str],
    base: dict[str, object],
    covered: set[str],
    fresh: dict[str, object] | None,
    root: Path | None = None,
) -> dict[str, object]:
    """One record for all images: each covered image keeps its entry from the earlier record, the others come from the new review."""
    record = dict(fresh if fresh is not None else base)
    index = _LegacyIndex()
    kept = {
        str(item["sha256"]): {
            **item,
            "carried_from": base.get("head"),
            "carried_heads": _carried_heads(item, base, root, index),
        }
        for item in cast(list[dict[str, object]], base.get("images", []))
        if str(item["sha256"]) in covered
    }
    reviewed = iter(cast(list[dict[str, object]], fresh["images"]) if fresh else [])
    record["images"] = [
        {**kept[digest], "file": image.name}
        if digest in covered
        else {**next(reviewed), "file": image.name}
        for image, digest in zip(images, digests, strict=True)
    ]
    if fresh is None:
        for key in ("plan", "plan_sha256", "disputes"):
            record.pop(key, None)
    return record


def earlier_findings(
    root: Path,
    head: str,
    pairs: list[tuple[str, str, str]],
    judged: list[str],
    measured: dict[str, dict[str, object] | None],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The Fail lines of the newest clean or findings record on this branch for each file name: the (rule, text) items for the reviewer to recheck, and the (rule, item) Fails that code still finds in the record of this run. A measured item that code finds is decided by code now and is not listed; one that code cannot find stays on the list. A later clean record of a file ends its list. Frame names in a line are set to the names of this run. No line claims that a finding is fixed. `pairs` holds (prompt name, file name, digest)."""
    prefixes = owner_prefixes()
    owned: dict[tuple[str, str], None] = {}
    current = {file: name for name, file, _ in pairs}
    items: dict[str, tuple[str, list[str]]] = {}
    claimed: set[str] = set()
    for _, record in branch_records(root, head):
        entries = cast(list[dict[str, object]], record.get("images", []))
        then = {
            str(item.get("name")): str(item.get("file"))
            for item in entries
            if "carried_from" not in item
        }
        recorded = {str(item.get("file")) for item in entries}
        unclaimed = [
            file for file in current if file not in claimed and file in recorded
        ]
        claimed.update(unclaimed)
        files = [file for file in unclaimed if file in then.values()]
        if not files or record.get("outcome") != "findings":
            continue
        names = [current[file] for file in files]

        def now(found: re.Match[str], table: dict[str, str] = then) -> str:
            file = table.get(found[0], found[0])
            return current.get(file, file)

        lines = [
            *cast(list[str], record.get("rules", [])),
            *cast(list[str], record.get("reviewer_fails", [])),
        ]
        for line in lines:
            label, verdict, text, _ = split_rule_line(line)
            live = _without_held(line, then, {file: current[file] for file in files})
            if (
                verdict == "Fail"
                and split_rule_line(live)[1] == "Fail"
                and label in judged
                and not text.startswith(prefixes)
            ):
                shown, fails = earlier_split(FRAME.sub(now, live), measured)
                owned.update({(label, fail): None for fail in fails})
                if shown:
                    items.setdefault(shown, (label, []))[1].extend(
                        name for name in names if name not in items[shown][1]
                    )
    return (
        [
            (label, f"{line} (frames: {', '.join(names)})")
            for line, (label, names) in items.items()
        ],
        list(owned),
    )


def _without_held(line: str, then: dict[str, str], current: dict[str, str]) -> str:
    """The Fail line without the items of an image that this run does not hold, since that image has its own record with no Fail on it; a line with no part left is a Pass line, so no Fail parts reach the list."""
    parts, fix = fail_parts(line)
    if split_rule_line(line)[1] != "Fail":
        return line
    live = [
        part
        for part in parts
        if not (frames := FRAME.findall(part))
        or any(frame not in then or then[frame] in current for frame in frames)
    ]
    if len(live) == len(parts):
        return line
    head = line.partition(": Fail")[0]
    kept = "; ".join(with_opening(parts, live))
    return f"{head}: Fail — {kept} {fix}" if live else f"{head}: Pass"


def _lost_stamp(part: str) -> bool:
    item = part_item(part)[1]
    return CODE_STAMP in part and item is not None and not decided_by_code(item.kind)


def earlier_split(
    line: str, measured: dict[str, dict[str, object] | None]
) -> tuple[str, list[str]]:
    """The text of an earlier Fail line to recheck (its judgement items, other parts and the measured items that code cannot find; empty when none is left), and the item text of each measured item that code still fails now. A measured item that code passes is dropped, and so is a code-stamped part that code no longer decides (an old align Fail): code stamped it, not the reviewer, so nothing is left to recheck."""
    kept, passed, failed, fix = sort_parts(line, measured)
    stamped = [part for part in kept if _lost_stamp(part)]
    if not passed and not failed and not stamped:
        return line, []
    head = line.partition(": Fail")[0]
    own = [part for part in kept if part not in stamped]
    return (f"{head}: Fail — {'; '.join(own)} {fix}" if own else ""), failed


def on_branch(root: Path, ancestor: str, head: str) -> bool:
    done = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, head],
        cwd=root,
        capture_output=True,
        check=False,
    )
    return done.returncode == 0


def owner_prefixes() -> tuple[str, ...]:
    """The text starts that mark a line from an owner check, not from the reviewer."""
    from ui_measure import PROOF_KINDS

    kinds = {kind for found in PROOF_KINDS.values() for kind in found}
    return tuple(f"{kind}:" for kind in sorted(kinds - {"judgement"}))


def lacks_record(root: Path | None, digests: list[str]) -> bool:
    """True when an image has no `.hard-eng/browser` measure record, as a mockup or a native screen has none."""
    if root is None:
        return True
    from ui_proof import browser_record_files

    recorded = {record["sha256"] for _, record in browser_record_files(root)}
    return any(digest not in recorded for digest in digests)


def stale_problem(
    root: Path, images: list[Path], digests: list[str], head: str
) -> str | None:
    """Each input image that is a stale copy: its digest has `.hard-eng/browser` capture records and none that counts at the head (see `capture_fresh.capture_current`). An image with no record is a mockup or a native screen and stays allowed."""
    from capture_fresh import capture_current
    from ui_proof import browser_record_files

    records = [record for _, record in browser_record_files(root)]
    stale = []
    for image, digest in zip(images, digests, strict=True):
        own = [record for record in records if record["sha256"] == digest]
        if not own or any(
            capture_current(root, record, head, allow_dirty=True) for record in own
        ):
            continue
        old = own[0]
        newer = sorted(
            str(record["image"])
            for record in records
            if capture_current(root, record, head, allow_dirty=True)
            and record.get("width") == old.get("width")
            and record.get("route") == old.get("route")
        )
        use = (
            f"use .hard-eng/browser/{newer[0]}"
            if newer
            else "run `browser capture` again at this head"
        )
        taken = str(old.get("commit", ""))[:12]
        stale.append(
            f"{image} is a stale copy of the capture {old['image']} taken at {taken}, not at the head; {use}"
        )
    return "; ".join(stale) or None


def code_fails(root: Path, head: str, digests: list[str]) -> dict[str, str]:
    """A Fail text for each judged rule that code decides: a measure finding of a rule that owns it. A rule without a fault is absent, so the reviewer's line for it stands."""
    from ui_measure import FINDING_RULES
    from ui_proof import measure_found

    found: dict[str, list[str]] = {}
    for _, record in measure_found(root, head, digests):
        names: dict[str, set[str]] = {}
        for item in cast(list[dict[str, object]], record.get("findings") or []):
            if rule := FINDING_RULES.get(str(item.get("rule"))):
                names.setdefault(rule, set()).add(str(item["rule"]))
        for rule, kinds in names.items():
            found.setdefault(rule, []).append(
                f"{record['image']} has findings ({', '.join(sorted(kinds))})"
            )
    fails = {
        rule: "; ".join(texts) + "; fix the screen and capture it again"
        for rule, texts in found.items()
    }
    return fails


def owner_lines(
    root: Path, head: str, digests: list[str], plan: dict[str, tuple[str, str]] | None
) -> dict[str, str]:
    """One line for each rule that code decides, from its owner check: a measured rule from the browser records, a test rule from the plan's Rules line, which a finding of a rule that owns it fails. A finding in a record fails a measured rule always; a measured rule with an unmeasured image keeps the reviewer's line unless a record fails. A rule with the judgement kind gets a line only for a code Fail, which the reviewer cannot overrule."""
    from ui_measure import PROOF_KINDS
    from ui_proof import measure_verdict

    measure = measure_verdict(root, head, digests)
    reviewed = lacks_record(root, digests)
    fails = code_fails(root, head, digests)
    lines: dict[str, str] = {}
    for name, _ in usability_rules():
        kinds = PROOF_KINDS[name]
        if name in fails and ("judgement" in kinds or "measured" not in kinds):
            lines[name] = f"{name}: Fail — measured: {fails[name]}"
            continue
        if "judgement" in kinds:
            continue
        if "measured" in kinds:
            verdict, text = measure
            if verdict == "N/A" or (verdict == "Pass" and reviewed):
                continue
        elif plan is None:
            verdict, text = "N/A", "no plan given; the plan check decides"
        else:
            verdict, text = plan.get(
                name,
                ("N/A", "the plan has no line for this rule; the plan check decides"),
            )
        lines[name] = f"{name}: {verdict} — {kinds[0]}: {text or 'no text'}"
    return lines


def with_owner_lines(
    record: dict[str, object],
    root: Path,
    head: str,
    digests: list[str],
    plan: dict[str, tuple[str, str]] | None,
) -> None:
    """Give the record one line for each Usability rule, in rule order: the reviewer's line for a judged rule, the owner's line for the others. An owner Fail makes the run findings, and the reviewer's own Fail that it replaces stays under `reviewer_fails`, so the next run still rechecks it."""
    if record["outcome"] not in ("clean", "findings"):
        return
    owned = owner_lines(root, head, digests, plan)
    own = {split_rule_line(line)[0]: line for line in cast(list[str], record["rules"])}
    if replaced := [
        own[name]
        for name in owned
        if name in own and split_rule_line(own[name])[1] == "Fail"
    ]:
        record["reviewer_fails"] = replaced
    record["rules"] = [owned.get(name) or own[name] for name, _ in usability_rules()]
    if any(split_rule_line(line)[1] == "Fail" for line in owned.values()):
        record["outcome"] = "findings"


def decide_item(
    item: Item, measured: dict[str, dict[str, object] | None]
) -> tuple[bool, str] | None:
    """Code's Pass (True) or Fail (False) for an item of a measured kind whose element it finds in the record of that image; None leaves the item to the reviewer."""
    values = measured.get(item.frame)
    return code_verdict(item.kind, item.element, values, item.note) if values else None


def code_item(item: Item, why: str) -> str:
    state = claimed_state(item.kind, item.note)
    claim = f" {state}" if state else ""
    return f"{item.frame}: {item.element} [{item.kind}]{claim}{CODE_STAMP} {why}"


def sort_parts(
    line: str, measured: dict[str, dict[str, object] | None]
) -> tuple[list[str], list[str], list[str], str]:
    """The parts of a Fail line that code does not decide, the text of each item that code passes, the text of each item that code fails, and the Fix part."""
    parts, fix = fail_parts(line)
    kept: list[str] = []
    failed: list[str] = []
    passed: list[str] = []
    for part in parts:
        prose, item = part_item(part)
        decided = (
            decide_item(item, measured)
            if item
            and not any(
                (
                    FRAME.search(prose),
                    FRAME.search(item.note),
                    KIND_TAG.search(item.note),
                )
            )
            else None
        )
        if item is None or decided is None:
            kept += [part.strip()] if part.strip() else []
        elif decided[0]:
            passed.append(f"{item.frame}: {item.element} [{item.kind}] {decided[1]}")
        else:
            failed.append(code_item(item, decided[1]))
    return with_opening(parts, kept), passed, failed, fix


def decide_line(line: str, measured: dict[str, dict[str, object] | None]) -> str:
    """A reviewer Fail line with each item that code decides replaced by code's verdict: a Pass item leaves the line, a Fail item stays with code's reason, every other item and part stays. A line with no item left to fail becomes a Pass."""
    kept, passed, failed, fix = sort_parts(line, measured)
    if not passed and not failed:
        return line
    head = line.partition(": Fail")[0]
    if not any(kept) and not failed:
        return f"{head}: Pass — code checked: {'; '.join(passed)}"
    own = "; ".join((*kept, *failed))
    return f"{head}: Fail — {own} {fix if kept else CODE_FIX}"


def decide_lines(
    rule_lines: list[str],
    measured: dict[str, dict[str, object] | None],
) -> list[str]:
    """The reviewer's rule lines with the measured items that code decides replaced by code's verdict."""
    return [
        decide_line(line, measured) if split_rule_line(line)[1] == "Fail" else line
        for line in rule_lines
    ]


def with_code_decisions(
    outcome: str,
    rule_lines: list[str],
    measured: dict[str, dict[str, object] | None],
) -> tuple[str, list[str]]:
    """The outcome and the rule lines after code decides the measured items: findings while a Fail line remains, else clean."""
    decided = decide_lines(rule_lines, measured)
    if decided == rule_lines:
        return outcome, rule_lines
    failed = any(split_rule_line(line)[1] == "Fail" for line in decided)
    return ("findings" if failed else "clean"), decided


def with_earlier_fails(
    outcome: str, rule_lines: list[str], fails: list[tuple[str, str]]
) -> tuple[str, list[str]]:
    """The rule lines with each earlier measured Fail that code still finds: added to the Fail line of its rule, or turning a Pass line into a Fail line. The outcome is findings when any was added."""
    lines = list(rule_lines)
    for rule, text in fails:
        for index, line in enumerate(lines):
            label, verdict, _, _ = split_rule_line(line)
            if label != rule or text.partition(CODE_STAMP)[0] in line:
                continue
            head = line.partition(f": {verdict}")[0]
            if verdict == "Fail":
                parts, fix = fail_parts(line)
                own = "; ".join([*(p.strip() for p in parts if p.strip()), text])
                lines[index] = f"{head}: Fail — {own} {fix}"
            else:
                lines[index] = f"{head}: Fail — {text} {CODE_FIX}"
            outcome = "findings"
    return outcome, lines


def changed_input(
    root: Path, head: str, digests: list[str], design_digest: str, scope: str
) -> str:
    """The notice for the newest clean record of an earlier head on this branch that holds one of these images, when it cannot carry because DESIGN.md or the plan's Outcome + scope changed since; empty when that record still matches or none qualifies."""
    wanted = set(digests)
    for _, record in branch_records(root, head, ("clean",)):
        owner = str(record["head"])
        entries = cast(list[dict[str, object]], record.get("images", []))
        if owner == head or not wanted & {str(item.get("sha256")) for item in entries}:
            continue
        changed = [
            name
            for name, differs in (
                ("DESIGN.md", record.get("design_doc", "") != design_digest),
                (
                    "the plan's Outcome + scope",
                    _scope_changed(root, record, owner, scope),
                ),
            )
            if differs
        ]
        if not changed:
            return ""
        return (
            f"Hard Eng: look: {' and '.join(changed)} changed since {owner[:12]}, so the "
            "clean verdict of that head does not carry. All {count} images are reviewed again."
        )
    return ""


def _scope_changed(
    root: Path, record: dict[str, object], owner: str, scope: str
) -> bool:
    import look

    plan = record.get("plan")
    if not isinstance(plan, str) or not plan:
        return False
    spec = f"{owner}:{plan}"
    shown = subprocess.run(
        ["git", "show", spec], cwd=root, capture_output=True, check=False
    )
    try:
        return shown.returncode == 0 and look.bounded_scope(shown.stdout, plan) != scope
    except ValueError:
        return False
