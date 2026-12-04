"""HE-LIVING-DOCS: a core doc links only files that exist and names no file that the branch removed."""

import os
import posixpath
import re
import subprocess
from bisect import bisect_left
from pathlib import Path
from urllib.parse import unquote

from project_files import GIT_LISTING
from rule_files import (
    ELSEWHERE,
    dead_links,
    destination_path,
    is_rule_file,
    link_targets,
    prose_lines,
)

DOC_HEADER = (
    "HE-LIVING-DOCS: A core doc links only files that exist, names no file that this branch "
    "removed and keeps no starter README text: fix the doc at the cause, so repair the link, "
    "name or text, or delete the line; never suppress it."
)
CORE_NAMES = frozenset(
    {
        "readme.md",
        "agents.md",
        "claude.md",
        "product.md",
        "design.md",
        "ui-library.md",
        "contributing.md",
        "architecture.md",
    }
)
COPILOT_RULES = ".github/copilot-instructions.md"
STARTERS = Path(__file__).with_name("doc_starters.txt")
MANIFESTS = frozenset(
    {"package.json", "pubspec.yaml", "Cargo.toml", "pyproject.toml", "go.mod"}
)
PLAN_FOLDERS = ("features/", "docs/plans/", "docs/planning/")
HISTORY_FOLDERS = frozenset(
    {"adr", "adrs", "handover", "handovers", "changelog", "changelogs"}
)
PATH_TOKEN = re.compile(r"(?:[\w./-]|\([\w.-]+\)|\[{1,2}[\w.-]+\]{1,2})+")
BACKTICKED = re.compile(r"`([^`\s]+)`")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
MODULE_PATH = re.compile(r"^\s*path\s*=(.*)$", re.MULTILINE)


def living_path(name: str) -> bool:
    """Whether the path lies outside the plan folders at the repository root and outside dot-folders."""
    folders = name.split("/")[:-1]
    return not (
        any(folder.startswith(".") for folder in folders)
        or name.startswith(PLAN_FOLDERS)
    )


def is_core(name: str) -> bool:
    """A core doc: a named doc outside plan folders, history folders and dot-folders, and the Copilot rule file."""
    if name == COPILOT_RULES:
        return True
    folders = name.split("/")[:-1]
    return (
        name.rsplit("/", 1)[-1].lower() in CORE_NAMES
        and living_path(name)
        and HISTORY_FOLDERS.isdisjoint(folders)
    )


def local_path(doc: str, target: str) -> str | None:
    """The project path a link of the doc leads to, None for a link to a page, a mail address or the same file."""
    if ELSEWHERE.match(target) or target.lower().startswith(("file:", "//")):
        return None
    raw = unquote(destination_path(target))
    if not raw:
        return None
    folder = "" if raw.startswith("/") else posixpath.dirname(doc)
    joined = posixpath.normpath(posixpath.join(folder, raw.lstrip("/")))
    return f"{joined}/" if raw.endswith("/") and joined != "." else joined


def listed_below(root: Path, names: list[str], path: str) -> bool:
    """Whether a listed file that still exists lies below the folder `path`, at any depth; `names` is sorted."""
    if path == ".":
        return True
    prefix = f"{path}/"
    for index in range(bisect_left(names, prefix), len(names)):
        if not names[index].startswith(prefix):
            return False
        if os.path.lexists(root / names[index]):
            return True
    return False


def opens_inside(root: Path, path: str) -> bool:
    """Whether the path leads to something that exists inside the repository once symbolic links are followed; a target outside it is absent from a fresh checkout."""
    target = (root / path).resolve()
    return target.exists() and target.is_relative_to(root.resolve())


def submodule_paths(root: Path) -> frozenset[str]:
    """The submodule paths that `.gitmodules` names, read without Git."""
    try:
        text = (root / ".gitmodules").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return frozenset()
    return frozenset(value.strip().strip('"') for value in MODULE_PATH.findall(text))


def behind_a_link(
    root: Path, known: set[str], modules: frozenset[str], path: str
) -> bool:
    """Whether a folder on the path is a submodule, which holds files that this listing does not, or a tracked symbolic link whose target opens the path."""
    parts = path.split("/")
    for end in range(1, len(parts) + 1):
        name = "/".join(parts[:end])
        if name in known:
            if (root / name).is_symlink():
                return opens_inside(root, path)
            if name in modules and (root / name).is_dir():
                return True
    return False


def opens(
    root: Path,
    names: list[str],
    known: set[str],
    modules: frozenset[str],
    path: str,
) -> bool:
    """Whether the path leads to a listed file that still exists, a listed symbolic link whose target exists, a folder with a listed file that still exists, a submodule, or a file behind a symbolic link."""
    if path in known:
        if (root / path).is_symlink():
            return opens_inside(root, path)
        return (root / path).exists()
    return listed_below(root, names, path) or behind_a_link(root, known, modules, path)


def leaves_project(path: str) -> bool:
    return path == ".." or path.startswith("../")


def ignored_paths(root: Path, paths: list[str], folders: bool = True) -> set[str]:
    """The paths that Git ignores, from one call; an ignored folder is absent from a fresh checkout. With `folders`, a path that may name a folder is asked about with and without its slash. Paths outside the repository are not asked about. A match by a blank or a negated rule is no ignore: Git matches a whitespace-only line against any path written as a folder."""
    inside = [path for path in paths if not leaves_project(path)]
    if not inside:
        return set()
    asked = dict.fromkeys(
        asking
        for path in inside
        for asking in (
            (path.rstrip("/"), f"{path.rstrip('/')}/") if folders else (path,)
        )
    )
    listing = "".join(f"{path}\0" for path in asked)
    found = subprocess.run(
        [*GIT_LISTING, "check-ignore", "--no-index", "-v", "-z", "--stdin"],
        cwd=root,
        input=listing,
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode > 1:
        raise subprocess.SubprocessError(
            f"Git cannot read the ignore rules: {found.stderr.strip()}"
        )
    fields = found.stdout.split("\0")
    return {
        fields[end].rstrip("/")
        for end in range(3, len(fields), 4)
        if fields[end - 1].strip() and not fields[end - 1].startswith("!")
    }


def beyond_a_symlink(root: Path, path: str) -> bool:
    """Whether a folder on the path is a symbolic link; Git refuses to look up a path beyond one."""
    parts = path.rstrip("/").split("/")
    return any(
        (root / "/".join(parts[:end])).is_symlink() for end in range(1, len(parts) + 1)
    )


def dead_link_hits(
    root: Path, names: list[str], texts: dict[str, str], docs: list[str]
) -> list[str]:
    """The links of core docs that lead to no listed file, folder of listed files, submodule, symbolic link or ignored path; a path beyond a symbolic link passes when it opens; rule files have their own link check, which the Copilot rule file gets too."""
    known = set(names)
    modules = submodule_paths(root)
    missing: list[tuple[str, int, str]] = []
    refused: list[str] = []
    for doc in docs:
        if is_rule_file(doc):
            continue
        if doc == COPILOT_RULES:
            refused += dead_links(root, doc, texts[doc], known)
            continue
        shown = HTML_COMMENT.sub(
            lambda hidden: "\n" * hidden.group().count("\n"), texts[doc]
        )
        for number, line in prose_lines(shown):
            for target in link_targets(line):
                if target.lower().startswith("file:"):
                    refused.append(
                        f"{doc}:{number} links {target}, a path that opens on one machine only"
                    )
                path = local_path(doc, target)
                if path and not opens(
                    root, names, known, modules, path.rstrip("/") or "."
                ):
                    missing.append((doc, number, path))
    if not missing:
        return refused
    linked = {path for _, _, path in missing if beyond_a_symlink(root, path)}
    try:
        ignored = ignored_paths(
            root, [path for _, _, path in missing if path not in linked]
        )
    except subprocess.SubprocessError as error:
        return [f"dead-link check cannot run: {' '.join(str(error).split())}"]
    ignored |= {path.rstrip("/") for path in linked if opens_inside(root, path)}
    return refused + [
        f"{doc}:{number} links {path}, which is no file of the project"
        for doc, number, path in missing
        if path.rstrip("/") not in ignored
    ]


def removed_paths(root: Path, changed: set[str]) -> set[str]:
    """The changed paths that are gone from the project: not a markdown file and not in a plan or dot-folder."""
    return {
        path
        for path in changed
        if not os.path.lexists(root / path)
        and not path.endswith(".md")
        and living_path(path)
    }


def removed_reading(
    doc: str, name: str, gone: set[str], listed: set[str]
) -> str | None:
    """The removed path that a name in the doc means: the one beside the doc, or the one from the repository root when no tracked file sits beside the doc."""
    near = posixpath.normpath(posixpath.join(posixpath.dirname(doc), name))
    if near in gone:
        return near
    return name if name in gone and near not in listed else None


def removed_name_hits(
    root: Path,
    texts: dict[str, str],
    docs: list[str],
    gone: set[str],
    listed: set[str],
) -> list[str]:
    """The lines of core docs that name a removed path: a path with a folder, or any name in backticks, read from the doc's folder and then from the root; a link names the path its destination leads to from the doc. A bare name in backticks is no hit for a root file that another folder still holds under that name; a written path such as `./name` is. A path that Git ignores is no hit, since it is absent from a fresh checkout on purpose; that one Git call happens only when a doc names a removed path."""
    hits: list[tuple[str, int, str]] = []
    bare = {path for path in gone if "/" not in path}
    shared = bare & {name.rsplit("/", 1)[-1] for name in listed} if bare else set[str]()
    for doc in docs:
        for number, line in enumerate(texts[doc].splitlines(), 1):
            targets = link_targets(line)
            linked = {
                path.rstrip("/")
                for target in targets
                if (path := local_path(doc, target))
            }
            written = {target.partition("#")[0].partition("?")[0] for target in targets}
            tokens = {token.rstrip(".") for token in PATH_TOKEN.findall(line)}
            candidates = {token for token in tokens - written if "/" in token}
            candidates |= {*BACKTICKED.findall(line)}
            named = {
                path
                for name in candidates
                if (path := removed_reading(doc, name, gone, listed))
                and not ("/" not in name and path in shared)
            }
            named |= linked & gone
            hits += [(doc, number, path) for path in sorted(named)]
    if not hits:
        return []
    try:
        ignored = ignored_paths(
            root,
            sorted({path for _, _, path in hits if not beyond_a_symlink(root, path)}),
            folders=False,
        )
    except subprocess.SubprocessError as error:
        return [f"removed-name check cannot run: {' '.join(str(error).split())}"]
    return [
        f"{doc}:{number} names {path}, which this branch removed"
        for doc, number, path in hits
        if path not in ignored
    ]


def starter_data() -> tuple[dict[str, str], frozenset[str]]:
    """Each line of the starter READMEs in `doc_starters.txt` with the starter that holds it first, and the generic lines: those after a `generic:` line, which any project may write."""
    lines: dict[str, str] = {}
    generic: set[str] = set()
    for block in STARTERS.read_text(encoding="utf-8").split("\n\n"):
        header, *kept = block.strip().splitlines()
        name = header.partition(" | ")[0]
        plain = True
        for line in kept:
            if line == "generic:":
                plain = False
                continue
            lines.setdefault(line, name)
            if not plain:
                generic.add(line)
    return lines, frozenset(generic)


def starter_match(
    data: tuple[dict[str, str], frozenset[str]], text: str
) -> tuple[int, list[str]]:
    """How many different lines of the text belong to starter READMEs (`data`, from `starter_data`) that hold two or more of them, and which starters those are. A starter counts only its own lines, and its generic lines only beside a line of it that is no generic one."""
    known, generic = data
    counts: dict[str, list[int]] = {}
    for line in {raw.strip() for raw in text.splitlines()} & known.keys():
        counts.setdefault(known[line], [0, 0])[line in generic] += 1
    total = {name: plain + extra for name, (plain, extra) in counts.items() if plain}
    starters = sorted(name for name, count in total.items() if count >= 2)
    return sum(total[name] for name in starters), starters


def starter_hits(names: list[str], texts: dict[str, str], docs: list[str]) -> list[str]:
    """The READMEs at the root or beside a package manifest that still hold starter text."""
    listed = set(names)
    data = starter_data()
    hits = []
    for doc in docs:
        folder, _, base = doc.rpartition("/")
        if base.lower() != "readme.md":
            continue
        if folder and not any(f"{folder}/{name}" in listed for name in MANIFESTS):
            continue
        count, starters = starter_match(data, texts[doc])
        if count:
            hits.append(
                f"{doc}:1 keeps {count} lines of a starter README ({', '.join(starters)}); "
                "write the project's own"
            )
    return hits


def doc_hits(
    root: Path, names: list[str], texts: dict[str, str], changed: set[str] | None
) -> list[str]:
    docs = sorted(name for name in texts if is_core(name))
    gone = removed_paths(root, changed) if changed else set()
    return [
        *dead_link_hits(root, names, texts, docs),
        *(removed_name_hits(root, texts, docs, gone, set(names)) if gone else []),
        *starter_hits(names, texts, docs),
    ]
