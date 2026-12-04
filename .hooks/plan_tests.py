"""Whether a test that a plan names as `path::name` exists: one definition form per file kind."""

import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath

from plans import (
    CHECKBOX_REST,
    TEST_REFERENCE,
    _is_test,
    is_plan_path,
    line_references,
    plan_status,
)
from source_scan import code_without_comments

ACCEPTANCE_HEADING = re.compile(r"(?m)^## Acceptance \+ steps\s*$")
NEXT_HEADING = re.compile(r"(?m)^## ")


def acceptance_span(content: str) -> tuple[int, int] | None:
    """Where `## Acceptance + steps` holds its lines; None when the plan has no such heading."""
    heading = ACCEPTANCE_HEADING.search(content)
    if heading is None:
        return None
    end = NEXT_HEADING.search(content, heading.end())
    return heading.end(), end.start() if end else len(content)


def acceptance_rows(content: str) -> list[tuple[int, list[tuple[str, str]]]]:
    """Each acceptance checkbox of a plan as its line number and its `path::test` names, read without the section and N/A rules that `plan_sections` holds, so an old plan of any form has its rows."""
    span = acceptance_span(content)
    if span is None:
        return []
    first = content.count("\n", 0, span[0]) + 1
    return [
        (first + offset, line_references(found[1]))
        for offset, line in enumerate(content[span[0] : span[1]].splitlines())
        if (found := CHECKBOX_REST.match(line))
    ]


def repo_paths(root: Path, text: str) -> set[str]:
    """The names a plan's path can match in a list of changed files: its normal form, each parent folder, and the real path beneath the root."""
    rel = PurePosixPath(text)
    paths = {
        rel.as_posix(),
        *(parent.as_posix() for parent in rel.parents if parent != PurePosixPath(".")),
    }
    try:
        paths.add((root / text).resolve().relative_to(root.resolve()).as_posix())
    except ValueError:
        pass
    return paths


HASH_COMMENT_SUFFIXES = {".py", ".rb", ".sh", ".bash", ".zsh", ".pl", ".ex", ".exs"}


def uncommented(file: Path) -> str:
    """The file's text without comments, which cannot define a test; Rust strings hold no interpolation, so every Rust comment is found."""
    text = file.read_text()
    if file.suffix == ".rs":
        return code_without_comments(text, ".rs")
    marker = "#" if file.suffix in HASH_COMMENT_SUFFIXES else "//"
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith(marker)
    )


RUST_TEST_ATTRIBUTES = (
    "test",
    "rstest",
    "test_case",
    "test_matrix",
    "wasm_bindgen_test",
    "quickcheck",
    "proptest",
    "gtest",
)
RUST_CHAR = r"'(?:\\.|[^'\\])'"
RUST_ATOM = rf'"(?:\\.|[^"\\])*"|{RUST_CHAR}|\'(?!(?:\\.|[^\'\\])\')|[^\]\["\']'
RUST_NESTED = rf"(?:{RUST_ATOM}|\[(?:{RUST_ATOM})*\])*"
RUST_ATTRIBUTE_BODY = rf"(?:{RUST_ATOM}|\[{RUST_NESTED}\])*"
RUST_TEST_NAME = rf"\s*(?:\w+::)*(?:{'|'.join(RUST_TEST_ATTRIBUTES)})\s*"
# The match starts only where an item can start and takes the first test attribute, so a stack is read once.
RUST_TEST = (
    rf"(?:\A|[;{{}}])\s*(?:#!\[{RUST_ATTRIBUTE_BODY}\]\s*)*"
    rf"(?:#\[(?!{RUST_TEST_NAME}[\](]){RUST_ATTRIBUTE_BODY}\]\s*)*"
    rf"#\[{RUST_TEST_NAME}(?:\({RUST_ATTRIBUTE_BODY}\))?\s*\]\s*"
    rf"(?:#\[{RUST_ATTRIBUTE_BODY}\]\s*)*"
    r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+"
)


def names_tests(path: PurePosixPath) -> bool:
    """Whether a plan's `path::name` can name a test there; Rust unit tests live in src/."""
    return _is_test(path) or path.suffix == ".rs"


def missing_tests(root: Path, references: list[tuple[str, str]]) -> list[str]:
    missing = []
    texts: dict[Path, str] = {}
    for path, name in references:
        file = (root / path).resolve()
        quoted = rf"[\"'`]{re.escape(name)}[\"'`]"
        definition = {
            ".py": rf"\bdef\s+{re.escape(name)}\s*\(",
            ".swift": rf"\bfunc\s+{re.escape(name)}\s*\(|{quoted}",
            ".rs": rf"{RUST_TEST}{re.escape(name)}\s*[<(]",
        }.get(file.suffix, quoted)
        if not (
            file.is_relative_to(root.resolve())
            and names_tests(PurePosixPath(path))
            and file.is_file()
            and re.search(
                definition,
                texts[file]
                if file in texts
                else texts.setdefault(file, uncommented(file)),
            )
        ):
            missing.append(f"{path}::{name}")
    return missing


def unchanged_plan_test_problem(
    root: Path, paths: list[Path], judged: list[Path], changed: set[str]
) -> None:
    """A change to a test file also judges every other Complete plan that names a test in it."""
    tests = [name for name in changed if names_tests(PurePosixPath(name))]
    for path in paths:
        if path in judged:
            continue
        content = path.read_text()
        if not tests or not any(name in content for name in tests):
            continue
        if plan_status(content) != "Complete":
            continue
        named = [
            (number, reference)
            for number, references in acceptance_rows(content)
            for reference in references
            if repo_paths(root, reference[0]) & changed
        ]
        if missing := missing_tests(root, [reference for _, reference in named]):
            lines = {
                f"{path}::{name}": number for number, (path, name) in reversed(named)
            }
            raise ValueError(
                f"{path.relative_to(root)}: acceptance names tests that do not exist: "
                + ", ".join(f"{found} (line {lines[found]})" for found in missing)
                + ". Update that plan to the replacement test"
            )


ACCEPTANCE_ARROW = re.compile(r"(?:→|->)")
REF_CONNECTORS = re.compile(
    r"^[\s,.;:()+/&-]*(?:(?:and|or)[\s,.;:()+/&-]*)*$", re.IGNORECASE
)
LEADING_PROOF_PREFIX = re.compile(r"\s*(?:new\s+)?", re.IGNORECASE)
COLON_PROOF_PREFIX = re.compile(r":\s*(?:new\s+)?$", re.IGNORECASE)
LEADING_BULLET = re.compile(r"^\s*[-*+]\s+")
LEADING_NUMBER = re.compile(r"^\s*(\d+)[.)]\s+")
THEMATIC_BREAK = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
TABLE_RULE = re.compile(r"^:?-+:?$")
ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|])")


def _words(text: str) -> list[str]:
    """The words of one run of text without the backslashes, and without the `*` and `_` that a formatter moves round a word."""
    found = []
    for word in text.split():
        word = ESCAPED.sub(r"\1", word)
        if "`" not in word:
            word = word.strip("*_") or word.strip()
        if word:
            found.append(word)
    return found


def _line_words(line: str) -> list[str]:
    if THEMATIC_BREAK.match(line):
        return ["---"]
    if line.lstrip().startswith("|"):
        found = ["|"]
        for cell in line.strip().strip("|").split("|"):
            found += ["---"] if TABLE_RULE.match(cell.strip()) else _words(cell)
            found.append("|")
        return found
    if LEADING_BULLET.match(line):
        return ["-", *_words(LEADING_BULLET.sub("", line, 1))]
    if numbered := LEADING_NUMBER.match(line):
        return [f"{numbered[1]}.", *_words(LEADING_NUMBER.sub("", line, 1))]
    return _words(line)


def plan_words(text: str) -> list[str]:
    """The words of a plan, the same after a formatter rewraps lines, moves list markers, emphasis marks and escapes, pads a table or redraws its rules."""
    return [word for line in text.splitlines() for word in _line_words(line)]


def _leading_proof_span(text: str) -> tuple[int, int] | None:
    start = end = -1
    for match in TEST_REFERENCE.finditer(text):
        if start < 0:
            if not LEADING_PROOF_PREFIX.fullmatch(text[: match.start()]):
                return None
            start, end = match.start(), match.end()
        else:
            gap = text[end : match.start()]
            if ";" not in gap and REF_CONNECTORS.fullmatch(gap):
                end = match.end()
            else:
                break
    return (start, end) if start >= 0 else None


def _normalize_final_tail(tail: str) -> str:
    if not TEST_REFERENCE.search(tail):
        return tail
    if REF_CONNECTORS.fullmatch(TEST_REFERENCE.sub("", tail)):
        return " <TEST_REFS>"
    return TEST_REFERENCE.sub("<TEST_REF>", tail)


def _normalize_colon_row(line: str) -> str:
    for match in TEST_REFERENCE.finditer(line):
        head, rest = line[: match.start()], line[match.start() :]
        if COLON_PROOF_PREFIX.search(head) and (span := _leading_proof_span(rest)):
            return f"{head}<TEST_REFS>{rest[span[1] :]}"
    return line


def normalize_acceptance_line(line: str) -> str:
    """Normalize proof test references on a checkbox row: after `→`, contiguous non-semicolon proof runs between arrows and test references after the final arrow; on a row with no `→`, the first contiguous non-semicolon run that a colon introduces. Prose before an arrow or a colon, prose after a colon run and unmatched inter-arrow prose stay strict."""
    if not CHECKBOX_REST.match(line) or not TEST_REFERENCE.search(line):
        return line
    arrows = list(ACCEPTANCE_ARROW.finditer(line))
    if not arrows:
        return _normalize_colon_row(line)
    parts = [line[: arrows[0].end()]]
    for index, arrow in enumerate(arrows):
        if index + 1 < len(arrows):
            between = line[arrow.end() : arrows[index + 1].start()]
            if span := _leading_proof_span(between):
                between = f"{between[: span[0]]}<TEST_REFS>{between[span[1] :]}"
            parts.append(between + arrows[index + 1].group())
        else:
            parts.append(_normalize_final_tail(line[arrow.end() :]))
    return "".join(parts)


def words_without_acceptance_refs(text: str) -> list[str] | None:
    """Words of a Complete plan with acceptance test references normalized so test-ref-only repairs match."""
    if plan_status(text) != "Complete":
        return None
    span = acceptance_span(text)
    if span is None:
        return None
    start, end = span
    body = "\n".join(
        normalize_acceptance_line(line) for line in text[start:end].splitlines()
    )
    return plan_words(f"{text[:start]}\n{body}\n{text[end:]}")


def plan_text_unchanged(before: str | None, after: str) -> bool:
    """The same words, or a Complete plan whose only change is the proof targets on its checkboxes."""
    if before is None:
        return False
    if plan_words(before) == plan_words(after):
        return True
    kept = words_without_acceptance_refs(after)
    return kept is not None and kept == words_without_acceptance_refs(before)


def plan_item_unchanged(
    item: Mapping[str, object],
    after: str,
    read_before: Callable[[str], Sequence[str | None] | str | None] | None,
    *,
    complete_only: bool = False,
) -> bool:
    """Whether a PR or diff plan item is an existing plan whose text is unchanged (same words, or Complete with only acceptance test refs repointed)."""
    if read_before is None or item.get("status") in {"added", "copied", "removed"}:
        return False
    if complete_only and plan_status(after) != "Complete":
        return False
    if item.get("status") == "renamed":
        previous = item.get("previous_filename")
        if not isinstance(previous, str) or not previous:
            return False
        old_name = previous
    else:
        old_name = str(item["filename"])
    if not is_plan_path(Path(old_name)):
        return False
    before = read_before(old_name)
    texts = (before,) if before is None or isinstance(before, str) else tuple(before)
    if not texts:
        return False
    return all(
        plan_text_unchanged(text, after)
        and (
            not complete_only or (text is not None and plan_status(text) == "Complete")
        )
        for text in texts
    )
