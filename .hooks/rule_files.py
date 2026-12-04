"""HE-LEAN-RULE-FILES: a rule file loads whole into every session, so its own text stays small, the files Codex loads together fit what Codex reads, and its links open."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import unquote

from comments import UNOWNED
from whole_project import linked_folder_files

RULE_FILE_NAMES = ("AGENTS.md", "AGENTS.override.md", "CLAUDE.md")
INSTALLED_NAMES = ("AGENTS.md", "AGENTS.override.md")
OWN_BYTES = 8000
# Codex reads 32 KiB of instruction files (project_doc_max_bytes) and drops the rest without a message.
CODEX_BYTES = 32768
INSTALLED = re.compile(
    rb"<!-- hard-eng:start -->\r?\n.*?\r?\n<!-- hard-eng:end -->(?:\r?\n|\Z)", re.DOTALL
)
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")
FENCE_OPEN = re.compile(r" *(`{3,}|~{3,})(.*)")
LINK_START = re.compile(r"\[(?:[^\[\]\n]|\[[^\]\n]*\])*\]\(\s*")
LINK_END = re.compile(r"""\s*(?:"[^"]*"|'[^']*'|\([^)]*\))?\s*\)""")
DEFINITION = re.compile(r" {0,3}\[(?!\^)[^\]\n]+\]:\s*")
DEFINITION_END = re.compile(r"""(?:[ \t]+(?:"[^"]*"|'[^']*'|\([^)]*\)))?[ \t]*""")
ESCAPED = re.compile(r"\\([!-/:-@\[-`{-~])")
ELSEWHERE = re.compile(r"(?!file:)[a-z][a-z0-9+.-]*:|#", re.IGNORECASE)
RULE_FILES_HEADER = (
    "HE-LEAN-RULE-FILES: A rule file loads whole into every session: keep the rules for every "
    "task, give each topic one route (`<when to read it> → [topic](path)`) and move its detail "
    "to the file that the route links; never suppress it."
)


def codex_file(folder: str, sizes: dict[str, int]) -> str | None:
    """The one rule file of a folder that Codex loads: the override when there is one."""
    for name in ("AGENTS.override.md", "AGENTS.md"):
        path = posixpath.join(folder, name)
        if path in sizes:
            return path
    return None


def loaded_together(name: str, sizes: dict[str, int]) -> int:
    """The bytes that Codex loads for the folder of `name`: its rule file and the one of each folder above it."""
    folders = ["", *reversed([str(parent) for parent in PurePosixPath(name).parents])]
    folders = [folder for folder in dict.fromkeys(folders) if folder != "."]
    picked = [codex_file(folder, sizes) for folder in folders]
    return sum(sizes[path] for path in picked if path)


def in_project(root: Path, path: str, names: set[str]) -> bool:
    """Whether the real path of the path lies in the repository, exists, and is a listed file or a folder of one."""
    home = root.resolve()
    real = (home / path).resolve()
    if not (real.is_relative_to(home) and real.exists()):
        return False
    led = real.relative_to(home).as_posix()
    return (
        led == "." or led in names or any(name.startswith(led + "/") for name in names)
    )


def prose_lines(text: str) -> Iterator[tuple[int, str]]:
    """The numbered lines outside code fences; a fence ends with its own character, at least as long as its start."""
    fence = ""
    for number, line in enumerate(text.splitlines(), 1):
        mark = FENCE_OPEN.fullmatch(line)
        if fence:
            if (
                mark
                and mark.group(1)[0] == fence[0]
                and len(mark.group(1)) >= len(fence)
                and not mark.group(2).strip()
            ):
                fence = ""
        elif mark and not (mark.group(1)[0] == "`" and "`" in mark.group(2)):
            fence = mark.group(1)
        else:
            yield number, line


def destination(line: str, start: int) -> tuple[str, int] | None:
    """The link destination that begins at `start` and the place where it ends: `<...>`, or a path with balanced parentheses."""
    if line.startswith("<", start):
        close = line.find(">", start)
        return (line[start + 1 : close], close + 1) if close > 0 else None
    depth, end = 0, start
    while end < len(line) and not line[end].isspace():
        depth += {"(": 1, ")": -1}.get(line[end], 0)
        if depth < 0:
            break
        end += 1
    return line[start:end], end


def link_targets(line: str) -> list[str]:
    """The destinations of the links of a line outside its code spans, also of an image in a label, and of a reference definition; a link title may follow a destination. A reference definition is read from the whole line, since its label may hold a code span, and it ends with its destination or a title, so a `[Note]: ...` sentence is none."""
    shown = CODE_SPAN.sub("", line)
    starts = (
        LINK_START.match(shown, at) for at, mark in enumerate(shown) if mark == "["
    )
    found = [destination(shown, start.end()) for start in starts if start]
    targets = [
        target
        for target, end in filter(None, found)
        if target and LINK_END.match(shown, end)
    ]
    definition = DEFINITION.match(line)
    target = destination(line, definition.end()) if definition else None
    if target and DEFINITION_END.fullmatch(line, target[1]):
        targets.append(target[0])
    return [target for target in targets if target]


def destination_path(target: str) -> str:
    """The path of a link destination as written: backslash escapes removed, query and fragment cut off, still percent-encoded."""
    return ESCAPED.sub(r"\1", target).partition("#")[0].partition("?")[0]


def link_problem(root: Path, name: str, target: str, names: set[str]) -> str | None:
    """Why the link of the rule file `name` fails, or None when it opens."""
    plain = destination_path(target)
    decoded = unquote(plain)
    if decoded.startswith("/") or decoded.lower().startswith("file:"):
        return f"{target}, an absolute path that opens on one machine only"
    if ELSEWHERE.match(target):
        return None
    folder = posixpath.dirname(name)
    paths = [
        posixpath.normpath(posixpath.join(folder, raw))
        for raw in dict.fromkeys((plain, decoded))
    ]
    if any(in_project(root, path, names) for path in paths):
        return None
    return f"{paths[0]}, which is no file of the project"


def dead_links(root: Path, name: str, text: str, names: set[str]) -> list[str]:
    """The links of the project's own text that do not open."""
    hits: list[str] = []
    for number, line in prose_lines(text):
        for target in link_targets(line):
            problem = link_problem(root, name, target, names)
            if problem:
                hits.append(f"{name}:{number} links {problem}")
    return hits


class Rule(NamedTuple):
    size: int
    block: int
    own: int
    text: str


def read_rule(root: Path, name: str, listed: set[str]) -> Rule | str | None:
    """The rule file measured by the bytes on disk of the file it leads to, the finding when it is a link to no listed file of the project, or None when it is gone."""
    path = root / name
    if not (path.is_file() or path.is_symlink()):
        return None
    home = root.resolve()
    real = path.resolve()
    led = real.relative_to(home).as_posix() if real.is_relative_to(home) else None
    if not (real.is_file() and led in listed):
        return f"{name}:1 is a link that leads to no file of the project"
    data = real.read_bytes()
    found = (
        INSTALLED.match(data)
        if real.parent == home and real.name in INSTALLED_NAMES
        else None
    )
    block = found.end() if found else 0
    text = "\n" * data[:block].count(b"\n") + data[block:].decode(errors="replace")
    return Rule(len(data), block, len(data) - block, text)


def size_hits(name: str, rule: Rule, sizes: dict[str, int]) -> list[str]:
    hits: list[str] = []
    if rule.block > OWN_BYTES:
        hits.append(
            f"{name}:1 holds a Hard Eng block of {rule.block} bytes; the Hard Eng update "
            "writes that block, so project rules do not belong in it"
        )
    if rule.own > OWN_BYTES:
        hits.append(
            f"{name}:1 holds {rule.own} bytes of its own rules; the limit is {OWN_BYTES}"
        )
    total = loaded_together(name, sizes)
    if codex_file(posixpath.dirname(name), sizes) == name and total > CODEX_BYTES:
        hits.append(
            f"{name}:1 loads with the rule files above it as {total} bytes; "
            f"Codex drops what comes after {CODEX_BYTES}"
        )
    return hits


def is_rule_file(name: str) -> bool:
    return PurePosixPath(name).name in RULE_FILE_NAMES and not name.startswith(UNOWNED)


def folder_link_hits(root: Path, names: list[str]) -> list[str]:
    """A link to a folder of the repository that holds a rule file: the file loads through the link, where nothing measures it."""
    hits: list[str] = []
    for name in filter(lambda name: is_linked(root, name), names):
        files = linked_folder_files(root, name, names) or []
        held = [other for other in files if is_rule_file(other)]
        if held:
            hits.append(
                f"{name}:1 is a link to a folder that holds {held[0]}, so that rule file "
                "loads through the link and is not measured there; make it a real folder"
            )
    return hits


def is_linked(root: Path, name: str) -> bool:
    return (root / name).is_symlink() and not name.startswith(UNOWNED)


def rule_file_hits(root: Path, names: list[str]) -> list[str]:
    listed = set(names)
    hits = folder_link_hits(root, names)
    rules: dict[str, Rule] = {}
    for name in sorted(names):
        if is_rule_file(name):
            rule = read_rule(root, name, listed)
            if isinstance(rule, str):
                hits.append(rule)
            elif rule:
                rules[name] = rule
    sizes = {name: rule.size for name, rule in rules.items()}
    for name, rule in rules.items():
        hits += size_hits(name, rule, sizes)
        hits += dead_links(root, name, rule.text, listed)
    return hits
