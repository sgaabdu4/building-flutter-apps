"""The reviewer's answer to a look run: its lines, the rules it decides, and why a line cannot stand."""

import re
from collections.abc import Mapping
from typing import NamedTuple

from look_facts import GROUPED_KIND, claim_in, claim_word, decided_by_code
from plans import split_rule_line, usability_lines, usability_rules
from ui_measure import NO_REACH_CONTROLS

WORD = re.compile(r"\w")
FIX_PART = re.compile(r"(?i)\bfix:\s*\S")
ITEM_START = re.compile(r"image-\d+\.png\s*:")
ITEM_SPLIT = re.compile(r";(?=\s*(?:image-\d+\.png\s*:|$))")
KIND_TAG = re.compile(r"\[([A-Za-z-]+)\]")
CLAIM = re.compile(
    r"(?i)\d+(?:\.\d+)?\s*(?:px|pt|rem|em)\b|\d+(?:\.\d+)?\s*:\s*1\b|#(?:[0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})\b|#(?=\d*[a-f])[0-9a-f]{4}\b|\b(?:rgb|hsl)a?\("
)
FRAME = re.compile(r"image-\d+\.png")
DOC_HEADING = re.compile(r"(?m)^### (?:DESIGN|UI-LIBRARY)\.md$")
QUOTE = re.compile(r"[\"“]([^\"”]+)[\"”]")
CITE_MIN = 8
CLAIM_NOTES = {
    "radius": "Start the note with the claim, such as `square corners`, only when you claim that the corners are square; any other note is judgement",
    "align": "Start the note with the claim, such as `centred`, only when you claim that the text is centred; write `not centred` when you claim that it is not. Code only disproves a false claim: a Design system item still quotes the DESIGN.md words it breaks",
    "gap": "Start the note with the claim, such as `chips touch`, only when you claim that the neighbours touch; any other note is judgement",
    "tap": "Code decides the tap size of this control from its measured size, so write the note as `too small to tap`",
    "far": "Code decides the distance from this control to its text from the measured row, so write the note as `far from its text`",
}
NO_REACH = (
    f"no reach fact in that image, so code cannot prove it: {NO_REACH_CONTROLS}, "
    "or a control with no text before it in its row, has no reach fact. "
    "Drop the item"
)
RECHECK_LINE = re.compile(r"(?i)^recheck\s+R(\d+)\s*:\s*(still shown|gone)\b(.*)")
NUMBER = re.compile(r"\d+")
COUNT_LIST = r"\d+(?:\s*/\s*\d+)*"
REMOVED_AFTER = re.compile(rf"(?i)\bremoved\s*:?\s*({COUNT_LIST})")
REMOVED_BEFORE = re.compile(rf"(?i)\b({COUNT_LIST})\s+removed\b")
BULLET = re.compile(r"^[-*•]\s+")
COUNT_NOTE = re.compile(r"([^:(]+?)\s*(\([^)]*\))\s*:\s*(.*)")
NOTE_AFTER_VERDICT = re.compile(
    r"(?!Image )([^:(]+): (Pass|Fail|N/A)\s+(\([^()]*(?:[A-Za-z]:?\s*\d|\d\s+[A-Za-z])[^()]*\))\s*[.:—–-]?\s*(\S.*)"
)
PLAIN_VERDICT = re.compile(r"(?!Image )([^:]+): (Pass|Fail|N/A)(?:\.|\s[-–])\s*(\S.*)")
IMAGE_DETAIL = re.compile(r"Image (\S+?\.png)\s*[:—–-]+\s*(.+)")
ROUND = str.maketrans("[]", "()")
VERDICT_WORDS = frozenset(("pass", "fail", "n/a"))
VERDICTS = {"VERDICT: clean": "clean", "VERDICT: findings": "findings"}
VERDICT_OUTCOMES = frozenset(VERDICTS.values())
WRONG_FORM = "not done: a rule line or an image detail is empty or has the wrong form"
CONTRADICT = (
    "contradict each other; give each rule one verdict, "
    "and write each of its faults as an item of a Fail line"
)
NO_ITEM = (
    "not done: a rule with more than one Fail line needs an item "
    "`image-N.png: <element> [kind]` before the `Fix:` of each line, and this line has none"
)


def clean_line(line: str) -> str:
    """A reviewer line in the stored form `Rule: Pass — text`: no bullet or bold marks, a count note such as `(clicks: 2)`, before the colon or right after the verdict, moved after the text, and the plain verdict forms `Pass. text` and `Pass - text` set to the stored dash."""
    text = line.strip().replace("**", "").replace("`", "")
    text = BULLET.sub("", text)
    found = COUNT_NOTE.match(text)
    text = f"{found[1]}: {found[3]} {found[2]}" if found else text
    after = NOTE_AFTER_VERDICT.fullmatch(text)
    if after:
        return f"{after[1]}: {after[2]} — {after[4]} {after[3]}"
    plain = PLAIN_VERDICT.fullmatch(text)
    return f"{plain[1]}: {plain[2]} — {plain[3]}" if plain else text


def answer_lines(raw: list[str]) -> list[str]:
    """The answer's lines in the stored form, with each rule's block (its rule line and every line below it up to the next rule line or image line) joined into one line."""
    names = {name for name, _ in usability_rules()}
    groups: list[list[str]] = []
    in_rule = False
    for text in raw:
        cleaned = clean_line(text)
        label, verdict, _, _ = split_rule_line(cleaned)
        if label in names and (
            verdict.lower() in VERDICT_WORDS or not text[:1].isspace()
        ):
            groups.append([text])
            in_rule = True
        elif (
            in_rule
            and not IMAGE_DETAIL.match(cleaned)
            and not RECHECK_LINE.match(cleaned)
        ):
            if cleaned:
                groups[-1].append(BULLET.sub("", text.strip()))
        else:
            groups.append([text])
            in_rule = False
    return [clean_line(" ".join(group)) for group in groups]


def nothing_removed(line: str) -> bool:
    """True when the line gives removed counts, one for each screen, and every one is 0. A count after the word `removed` wins over one before it, so `kept 34 removed 0` reads 0."""
    found = list(REMOVED_AFTER.finditer(line)) or list(REMOVED_BEFORE.finditer(line))
    counts = [int(number) for match in found for number in NUMBER.findall(match[1])]
    return bool(counts) and not any(counts)


class Item(NamedTuple):
    text: str
    frame: str
    element: str
    kind: str
    note: str


def fail_parts(line: str) -> tuple[list[str], str]:
    """The parts of a Fail line before its last `Fix:`, and the Fix part. A part ends only at a `;` that the next `image-N.png:` item or the `Fix:` follows, so a `;` inside a quoted DESIGN.md line or an item's own words cuts nothing, whatever the quote marks; the opening sentence may come before the first item."""
    text = split_rule_line(line)[2]
    fixes = list(FIX_PART.finditer(text))
    cut = fixes[-1].start() if fixes else len(text)
    return [part for part in ITEM_SPLIT.split(text[:cut]) if part.strip()], text[cut:]


def image_problem(rule_lines: list[str], keys: "Keys | None" = None) -> str | None:
    """Why a Fail line cannot stand: a `;` piece that holds more than one item, or that names an image that does not start its item. An item names exactly one image, first; the opening sentence and the words after an item name none. An image name inside the item's own element key does not count when that key is a measured key of the item's image."""
    for line in rule_lines:
        if split_rule_line(line)[1] != "Fail":
            continue
        for part in fail_parts(line)[0]:
            starts = len(ITEM_START.findall(part))
            if starts > 1:
                return (
                    f"not done: `{part.strip()}` holds more than one item; "
                    "join items with `;`"
                )
            item = part_item(part)[1]
            inside = (
                len(FRAME.findall(item.element))
                if item
                and keys
                and item.element in keys.get(item.frame, {}).get(item.kind, ())
                else 0
            )
            if len(FRAME.findall(part)) - inside > starts:
                return (
                    f"not done: `{part.strip()}` names an image that does not start an item; "
                    "write one item per image, with its image name first"
                )
    return None


def part_item(part: str) -> tuple[str, Item | None]:
    """The words of a part before its item, and its item `image-N.png: <element> [kind]`, if it has one."""
    found = ITEM_START.search(part)
    if not found:
        return part, None
    text = part[found.start() :].strip()
    frame, _, rest = text.partition(":")
    tag = KIND_TAG.search(rest)
    element = (rest[: tag.start()] if tag else rest).strip()
    note = rest[tag.end() :].strip(" -:—") if tag else ""
    kind = tag[1].lower() if tag else ""
    return part[: found.start()], Item(text, frame.strip(), element, kind, note)


Keys = Mapping[str, Mapping[str, frozenset[str]]]


def item_problem(rule_lines: list[str], keys: Keys | None = None) -> str | None:
    """Why a Fail line cannot stand: a size, ratio or colour stated anywhere but in an item of a measured kind, or, when the keys of the images are given, an item of a measured kind whose element is not a key of its image for that kind. A missing or unknown kind is a judgement item and never refuses the line."""
    from ui_measure import MEASURED_KINDS

    for line in rule_lines:
        if split_rule_line(line)[1] != "Fail":
            continue
        for part in fail_parts(line)[0]:
            prose, item = part_item(part)
            states = CLAIM.search(prose) or (
                None if item and item.kind in MEASURED_KINDS else CLAIM.search(part)
            )
            if states:
                return (
                    f"not done: a Fail line states {states[0]} outside an item of a measured kind "
                    f"({', '.join(sorted(MEASURED_KINDS))}); write `image-N.png: <key> [kind]` or leave the number out: {line}"
                )
            if keys is not None and item and (found := key_problem(item, keys, line)):
                return found
    return None


def _folded(text: str) -> str:
    plain = text.replace("*", "").replace("`", "").replace("’", "'")
    return " ".join(plain.lower().split())


def _is_cite(quote: str, design: str) -> bool:
    words = _folded(quote)
    return len(words) >= CITE_MIN and words in _folded(DOC_HEADING.sub("", design))


def without_cites(line: str, design: str) -> str:
    """The Design system line with each double-quoted text that the design text holds taken out, so the words of DESIGN.md never count as the reviewer's own claim, number or key; any other line stays whole. The file heading that `look` adds is no part of the design text."""
    return (
        _uncited(line, design) if split_rule_line(line)[0] == "Design system" else line
    )


def _uncited(text: str, design: str) -> str:
    return QUOTE.sub(lambda hit: "" if _is_cite(hit[1], design) else hit[0], text)


def cite_problem(rule_lines: list[str], design: str) -> str | None:
    """Why a Design system Fail line cannot stand: an item that code does not decide and quotes no DESIGN.md words and names no token or component of the design text, in double quotes, in its own part or in the opening sentence of its line."""
    for line in rule_lines:
        if split_rule_line(line)[:2] != ("Design system", "Fail"):
            continue
        parts = fail_parts(line)[0]
        opening, first = part_item(parts[0]) if parts else ("", None)
        if first is not None and _uncited(opening, design) != opening:
            continue
        for part in parts:
            item = part_item(part)[1]
            if (
                item
                and not decided_by_code(item.kind)
                and _uncited(part, design) == part
            ):
                return (
                    f"not done: `{item.text}` breaks a Design system rule but cites no source. "
                    f"Quote, in double quotes, the DESIGN.md words it breaks, or name the token or component, "
                    f"{CITE_MIN} characters or more, exactly as DESIGN.md writes it, or drop the item: {line}"
                )
    return None


def key_problem(item: Item, keys: Keys, line: str) -> str | None:
    """Why an item cannot stand by its key: an item of a measured kind whose element is no key of its image for that kind, or an item of another kind that states a claim form about a measured element, which code must check."""
    from ui_measure import MEASURED_KINDS

    held = keys.get(item.frame, {})
    if item.kind in MEASURED_KINDS:
        if item.element in held.get(item.kind, ()):
            return None
        if item.kind == "far" and "far" in held:
            return (
                f"not done: `{item.frame}: {item.element} [far]` has {NO_REACH}: {line}"
            )
        return (
            f"not done: `{item.frame}: {item.element} [{item.kind}]` names no key of that image for the kind {item.kind}. "
            f"Copy one key exactly as the measured values list it, with no other word before the tag, "
            f"or tag the item [judgement]: {line}"
        )
    if found := claim_in(f"{item.element} {item.note}", held):
        kind, key, word = found
        return (
            f"not done: `{item.text}` states a claim about a measured element ({word} about {key}). "
            f"Write it as `{item.frame}: {key} [{kind}] <note>`, with the key copied exactly, "
            f"so that code checks the claim against the measured value. {CLAIM_NOTES[kind]}: {line}"
        )
    if item.element in held.get(GROUPED_KIND, ()) and claim_word(
        "far", f"{item.element} {item.note}"
    ):
        return f"not done: `{item.text}` states a far claim, and the control it names has {NO_REACH}: {line}"
    return None


def rule_refusal(
    rule_lines: list[str],
    names: list[str],
    keys: Keys | None = None,
    design: str = "",
) -> str | None:
    """Why a Fail line cannot stand: its form (see `form_refusal`, checked with each verified DESIGN.md quote taken out), or, with the design text and when the form is right, a Design system item that cites no source."""
    checked = (
        [without_cites(line, design) for line in rule_lines] if design else rule_lines
    )
    return form_refusal(checked, names, keys) or (
        cite_problem(rule_lines, design) if design else None
    )


def form_refusal(
    rule_lines: list[str], names: list[str], keys: Keys | None = None
) -> str | None:
    """Why a Fail line cannot stand: see `line_refusal`, or it states a measured fact outside a measured item, or a measured item has no key."""
    return line_refusal(rule_lines, names) or item_problem(rule_lines, keys)


def line_refusal(rule_lines: list[str], names: list[str]) -> str | None:
    """Why a Fail line cannot stand on its own: its own count says 0 removed, or it names no fix or no frame of the run."""
    if empty := [
        line
        for line in rule_lines
        if split_rule_line(line)[:2] == ("No clutter", "Fail") and nothing_removed(line)
    ]:
        return f"not done: No clutter is a Fail, but its own count says 0 removed: {empty[0]}"
    if unfixed := [
        line
        for line in rule_lines
        if split_rule_line(line)[1] == "Fail" and not FIX_PART.search(line)
    ]:
        return f"not done: a Fail line names no `Fix: <the change>`: {unfixed[0]}"
    if unframed := [
        line
        for line in rule_lines
        if split_rule_line(line)[1] == "Fail"
        and not any(name in FRAME.findall(line) for name in names)
    ]:
        return f"not done: a Fail line names no frame (image-N.png) of this run: {unframed[0]}"
    return None


def judged_names(unmeasured: bool = False) -> list[str]:
    """The Usability rules with the judgement kind: the rules that the reviewer decides. An image with no measure record has no owner for a `measured` rule, so then the reviewer decides that rule too."""
    from ui_measure import PROOF_KINDS

    return [
        name
        for name, _ in usability_rules()
        if "judgement" in PROOF_KINDS[name]
        or (unmeasured and "measured" in PROOF_KINDS[name])
    ]


def reviewer_measured_names() -> set[str]:
    """The measured rules that the reviewer judges only on a screen with no measure record; there the reviewer is their one check."""
    return set(judged_names(True)) - set(judged_names(False))


def judged_lines(unmeasured: bool = False) -> list[str]:
    """The rule lines of the rules that the reviewer decides."""
    wanted = set(judged_names(unmeasured))
    return [
        line
        for line, (name, _) in zip(usability_lines(), usability_rules(), strict=True)
        if name in wanted
    ]


def is_same(note: str) -> bool:
    """True when the note of an item is only `same`, whatever its case or spacing, with or without a closing period."""
    return " ".join(note.split()).lower().rstrip(".").rstrip() == "same"


def with_opening(parts: list[str], live: list[str]) -> list[str]:
    """The parts of a Fail line that stay, with the opening words of the line before the first one when the part that held them left; those words are the reason, and often the DESIGN.md source, of every item."""
    opening = part_item(parts[0])[0].strip() if parts else ""
    if not opening or not live or live[0].strip() == parts[0].strip():
        return live
    return [f"{opening} {live[0].strip()}", *live[1:]]


def with_note(part: str, note: str) -> str:
    """The part with the note after its kind tag replaced; its image, tag and element stay."""
    found = ITEM_START.search(part)
    tag = KIND_TAG.search(part, found.end()) if found else None
    return f"{part[: tag.end()]} {note}" if tag else part


def claimed_line(line: str) -> tuple[str, str]:
    """A Fail line in which each part holds its own claim, and the text of the first part that has none. A claim is a note with a letter or digit that is not only `same`. A `same` part takes the claim of the part right before it, whatever its element, and that claim may itself be filled. An empty note of a judgement item takes the claim of the part right after it, only when that part has the same element, and that claim may itself be filled. Any other note, such as `same missing the asterisk`, stays. An empty note that has no match is the claim of its element text. A `same` part that has no claim to take is named, because it points at nothing and cannot be disputed."""
    parts, fix = fail_parts(line)
    items = [part_item(part)[1] for part in parts]

    def own(item: Item | None) -> bool:
        return (
            item is not None
            and WORD.search(item.note) is not None
            and not is_same(item.note)
        )

    def folded(text: str) -> str:
        return " ".join(text.split()).lower()

    claims: list[str | None] = [
        item.note if item is not None and own(item) else None for item in items
    ]
    for _ in items:
        for number, item in enumerate(items):
            if item is None or claims[number] is not None:
                continue
            if is_same(item.note):
                claims[number] = claims[number - 1] if number else None
            elif item.kind == "judgement" and number + 1 < len(items):
                after = items[number + 1]
                if (
                    after is not None
                    and after.kind == "judgement"
                    and folded(after.element) == folded(item.element)
                ):
                    claims[number] = claims[number + 1]
    kept = [
        with_note(part, claim.rstrip(" ."))
        if item is not None and claim is not None and not own(item)
        else part
        for part, item, claim in zip(parts, items, claims, strict=True)
    ]
    missing = next(
        (
            item.text
            for item, claim in zip(items, claims, strict=True)
            if item is not None and claim is None and is_same(item.note)
        ),
        "",
    )
    if kept == parts:
        return line, missing
    label = split_rule_line(line)[0]
    return (
        f"{label}: Fail — {'; '.join(p.strip() for p in kept)} {fix}".rstrip(),
        missing,
    )


def rule_groups(lines: list[str], wanted: list[str]) -> dict[str, list[str]]:
    """The lines of each rule in `wanted`, in answer order."""
    groups: dict[str, list[str]] = {}
    for line in lines:
        if (label := split_rule_line(line)[0]) in wanted:
            groups.setdefault(label, []).append(line)
    return groups


def mixed_rule(groups: dict[str, list[str]]) -> str:
    """The first rule whose lines give different verdicts, or an empty text."""
    return next(
        (
            name
            for name, group in groups.items()
            if len({split_rule_line(line)[1] for line in group}) > 1
        ),
        "",
    )


def own_items(line: str) -> tuple[list[str], str]:
    """The items of a Fail line and the text of its fix. Each item ends with the opening words of its own line in round brackets, so an item needs no other part of the line to be read, checked or disputed. The brackets keep those words from reading as the claim that opens a note, and a square bracket in them becomes a round one, so they hold no kind tag."""
    parts, fix = fail_parts(line)
    opening = part_item(parts[0])[0] if parts else ""
    said = opening.strip().rstrip(" .:").translate(ROUND)
    items = [item.text.rstrip(" .") for part in parts if (item := part_item(part)[1])]
    return (
        [f"{text} ({said})" if said else text for text in items],
        fix.partition(":")[2].strip().rstrip(" ."),
    )


def joined_line(group: list[str]) -> str:
    """One line for the lines of one rule that share a verdict. Pass or N/A texts follow each other. Fail lines give every item of every line joined with `;` (see `own_items`), then one Fix part that holds every fix. No opening words stand before the items, because the words of one line are no reason for the items of another."""
    label, verdict = split_rule_line(group[0])[:2]
    if len(group) == 1:
        return group[0]
    if verdict != "Fail":
        return f"{label}: {verdict} — {' '.join(split_rule_line(line)[2] for line in group)}"
    owned = [own_items(line) for line in group]
    items = "; ".join(item for held, _ in owned for item in held)
    return f"{label}: Fail — {items} Fix: {'; '.join(fix for _, fix in owned)}"


def bare_line(groups: dict[str, list[str]]) -> str:
    """The first Fail line, of a rule with several lines, that has no item before its fix, or an empty text. Such a line names its frame only in its fix, so the join would have nothing of it to keep but the fix."""
    return next(
        (
            line
            for group in groups.values()
            if len(group) > 1
            for line in group
            if split_rule_line(line)[1] == "Fail"
            and not any(part_item(part)[1] for part in fail_parts(line)[0])
        ),
        "",
    )


def lines_of_rules(lines: list[str], wanted: list[str]) -> tuple[str, list[str]]:
    """Why the answer cannot stand, or an empty text, and the lines of the rules in `wanted`, in rule order. It cannot stand when it skips a rule, has a rule line of the wrong form, gives one rule lines with different verdicts, or gives one rule several Fail lines of which one has no item (see `bare_line`)."""
    groups = rule_groups(lines, wanted)
    if missing := [name for name in wanted if name not in groups]:
        return f"not done: the reviewer skipped the rule {missing[0]}", []
    if any(split_rule_line(line)[3] for group in groups.values() for line in group):
        return WRONG_FORM, []
    if mixed := mixed_rule(groups):
        return f"not done: the lines for {mixed} {CONTRADICT}", []
    if bare := bare_line(groups):
        return f"{NO_ITEM}: {bare}", []
    return "", [line for name in wanted for line in groups[name]]


def one_line_each(lines: list[str], wanted: list[str]) -> list[str]:
    """One line for each rule in `wanted`: the lines of one rule join into one line, so no line is lost."""
    return [joined_line(group) for group in rule_groups(lines, wanted).values()]


def judge(
    answer: str,
    names: list[str],
    read: dict[str, bool],
    *,
    design: str = "",
    unmeasured: bool = False,
    rechecks: list[str] | None = None,
    keys: Keys | None = None,
) -> tuple[str, list[str], dict[str, str]]:
    """The outcome, the rule lines and the image details of the reviewer's answer."""
    if unread := [name for name in names if not read[name]]:
        return f"not done: the reviewer did not open {', '.join(unread)}", [], {}
    raw = answer.strip().splitlines()
    if not raw or clean_line(raw[-1]) not in VERDICTS:
        return "not done: the reviewer gave no exact VERDICT line", [], {}
    lines = [*answer_lines(raw[:-1]), clean_line(raw[-1])]
    wanted = judged_names(unmeasured)
    problem, own = lines_of_rules(lines, wanted)
    details = {
        found[1]: found[2].strip()
        for found in (IMAGE_DETAIL.match(line) for line in lines)
        if found
    }
    if problem:
        return problem, [], {}
    if not all(details.get(name) for name in names):
        return WRONG_FORM, [], {}
    if design and ("Design system", "N/A") in {
        split_rule_line(line)[:2] for line in own
    }:
        return (
            "not done: Design system cannot be N/A when DESIGN.md is present",
            [],
            {},
        )
    if refusal := image_problem(own, keys):
        return refusal, [], {}
    claimed = [
        claimed_line(line) if split_rule_line(line)[1] == "Fail" else (line, "")
        for line in own
    ]
    if empty := next((item for _, item in claimed if item), ""):
        return (
            f"not done: `{empty}` says only `same` and the part right before it states no claim; write the claim in its note",
            [],
            {},
        )
    stated = [line for line, _ in claimed]
    if refusal := rule_refusal(stated, names, keys, design):
        return refusal, [], {}
    rule_lines = one_line_each(stated, wanted)
    if refusal := recheck_problem(lines, rule_lines, rechecks or [], names):
        return refusal, [], {}
    failed = any(split_rule_line(line)[1] == "Fail" for line in rule_lines)
    outcome = "findings" if failed or VERDICTS[lines[-1]] == "findings" else "clean"
    return outcome, rule_lines, details


def recheck_lines(answer: str) -> list[str]:
    """The `Recheck R<n>: ...` lines of the reviewer's answer, as `R<n>: ...`."""
    return [
        line.partition(" ")[2]
        for line in (clean_line(raw) for raw in answer.strip().splitlines())
        if RECHECK_LINE.match(line)
    ]


def recheck_problem(
    lines: list[str], rule_lines: list[str], rules: list[str], names: list[str]
) -> str | None:
    """Why the answer to the earlier findings cannot stand: an item with no line, a line with no frame of the run, or `still shown` for a rule with no Fail line."""
    answers: dict[int, tuple[str, str]] = {}
    for line in lines:
        if found := RECHECK_LINE.match(line):
            answers.setdefault(int(found[1]), (found[2].lower(), found[3]))
    failed = {
        split_rule_line(line)[0]
        for line in rule_lines
        if split_rule_line(line)[1] == "Fail"
    }
    for number, rule in enumerate(rules, 1):
        if number not in answers:
            return f"not done: the reviewer skipped Recheck R{number}"
        verdict, text = answers[number]
        if not any(name in FRAME.findall(text) for name in names):
            return (
                f"not done: Recheck R{number} names no frame (image-N.png) of this run"
            )
        if verdict == "still shown" and rule not in failed:
            return f"not done: Recheck R{number} says still shown, but {rule} is not a Fail"
    return None
