import subprocess
import tempfile
from pathlib import Path, PurePosixPath

MERGED_SKILL = ".agents/skills/trello-coordinator/"
SHOWN_LINES = 40
CONFLICT_HEADING = "has local edits on the same lines as this update."


def conflict_blocks(merged: str) -> str:
    """The conflict blocks of a merge, local lines first, cut after a fixed number of lines."""
    shown: list[str] = []
    inside = False
    for line in merged.splitlines():
        inside = inside or line.startswith("<<<<<<< ")
        if inside:
            shown.append(line)
        inside = inside and not line.startswith(">>>>>>> ")
    if len(shown) > SHOWN_LINES:
        shown = [*shown[:SHOWN_LINES], "..."]
    return "\n".join(shown)


def refusal_reason(stderr: str) -> str:
    """The last lines of a refusal; a conflict message keeps its blocks, one per line."""
    lines = stderr.strip().splitlines()
    heading = next(
        (n for n, line in enumerate(lines) if CONFLICT_HEADING in line), None
    )
    if heading is None:
        return " | ".join(lines[-5:])
    return "\n".join(lines[heading:])


def merge_local_edits(name: str, target: Path, old: Path, content: str) -> str:
    with tempfile.TemporaryDirectory(prefix="hard-eng-merge-") as folder:
        new = Path(folder) / "new"
        new.write_text(content)
        merged = subprocess.run(
            [
                "git",
                *("-c", "merge.conflictStyle=merge"),
                "merge-file",
                "-p",
                *("-L", "local lines", "-L", "installed lines", "-L", "update lines"),
                str(target),
                str(old),
                str(new),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    if merged.returncode != 0:
        raise ValueError(
            f"{name} {CONFLICT_HEADING}\n"
            "Each block below shows the local lines, then the update's lines:\n"
            f"{conflict_blocks(merged.stdout)}\n"
            f"In {name}, put the update's lines in place of those local lines. "
            "To keep your own change, add it again after this update is in, on "
            "lines that it does not change"
        )
    if name.endswith(".py"):
        try:
            compile(merged.stdout, name, "exec")
        except SyntaxError as error:
            raise ValueError(
                f"{name} does not compile after adding the update to local edits: "
                f"{error.msg}"
            ) from error
    return merged.stdout


SETUP_WRITABLE_NAMES = frozenset(
    {
        "hard-eng.gates.json",
        "biome.json",
        "biome.jsonc",
        "pyproject.toml",
        "package.json",
        "analysis_options.yaml",
        "pubspec.yaml",
        "deno.json",
        "deno.jsonc",
        "setup.cfg",
        "fallow.json",
        "fallow.jsonc",
        ".fallowrc.json",
        ".fallowrc.jsonc",
        "fallow.toml",
        ".fallow.toml",
        "knip.json",
        "knip.jsonc",
        "tsconfig.json",
        ".semgrepignore",
        "pre-push",
    }
)
SETUP_ROOT_FILES = frozenset(
    {
        ".gitignore",
        ".gitattributes",
        ".gitleaks.toml",
        ".mcp.json",
        ".importlinter",
        ".pre-commit-config.yaml",
        ".github/hard-eng.yml",
        ".github/mcp.json",
        ".agents/mcp_config.json",
        ".codex/config.toml",
    }
)


DART_PLUGIN_KEY_RE = (
    r"(^[[:space:]]+|plugins:[[:space:]]*\{[^}]*)"
    r"(flutter_skill_lints|riverpod_lint)[[:space:]]*:"
)
WORKFLOW_MIGRATION_RE = r"hard-eng-tools/"


def _grep_revision(
    root: Path, revision: str, pattern: str, paths: list[str]
) -> set[str]:
    if not paths:
        return set()
    specs = [f":(literal){name}" for name in paths]
    command = ["git", "grep", "-l", "-z", "-E", pattern, revision, "--", *specs]
    try:
        listed = subprocess.run(
            command, cwd=root, capture_output=True, text=True, check=False
        )
    except OSError:
        return set(paths)
    if listed.returncode == 1:
        return set()
    if listed.returncode != 0:
        return set(paths)
    prefix = f"{revision}:"
    return {entry.removeprefix(prefix) for entry in listed.stdout.split("\0") if entry}


def matched_setup_yaml(
    root: Path, point: str, revision: str, paths: list[str]
) -> set[str]:
    """Subset of modified YAML `paths` carrying setup-migrated markers (base `point` for workflows, `revision` for Dart)."""
    workflows = [
        name
        for name in paths
        if PurePosixPath(name).parent == PurePosixPath(".github/workflows")
    ]
    dart_yaml = [name for name in paths if name not in set(workflows)]
    return _grep_revision(
        root, point, WORKFLOW_MIGRATION_RE, workflows
    ) | _grep_revision(root, revision, DART_PLUGIN_KEY_RE, dart_yaml)


def _exact_setup_written(name: str) -> bool:
    from update import maybe_installed

    path = PurePosixPath(name)
    return (
        maybe_installed(name)
        or name in SETUP_ROOT_FILES
        or name.startswith(
            (".codex/", ".cursor/", ".husky/", ".context-mode/", ".codebase-memory/")
        )
        or path.name in SETUP_WRITABLE_NAMES
        or path.name.endswith(".hard-eng-project")
        or (path.name.startswith("tsconfig.") and path.suffix in {".json", ".jsonc"})
    )


def is_ambiguous_setup_yaml(name: str, kind: str, *, has_dart: bool = False) -> bool:
    """Modified YAML/workflow path that setup only edits when it carries migration markers."""
    if kind[:1] != "M" or _exact_setup_written(name):
        return False
    path = PurePosixPath(name)
    if path.suffix not in {".yml", ".yaml"}:
        return False
    if path.parent == PurePosixPath(".github/workflows"):
        return True
    return has_dart and path.parts[0] not in {".github", ".gitlab"}


def maybe_setup_written(name: str, kind: str = "", *, has_dart: bool = False) -> bool:
    """Whether `name` is a path Hard Eng's update or setup can write."""
    return _exact_setup_written(name) or is_ambiguous_setup_yaml(
        name, kind, has_dart=has_dart
    )
