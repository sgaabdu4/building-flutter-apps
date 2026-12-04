"""HE-ENV-CONFIG: tracked dotenv hygiene and .gitignore coverage."""

from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath

from comments import UNOWNED
from env_config_values import ENV_DIR, has_symlink_component

DOTENV_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")
DOTENV_BASE_VARIANTS = frozenset(
    {
        ".env.development",
        ".env.dev",
        ".env.staging",
        ".env.stage",
        ".env.preview",
        ".env.production",
        ".env.prod",
    }
)
GITIGNORE_SAMPLE_PATHS = (
    ".env.local",
    ".env.staging.local",
    ".env.production.local",
    "apps/web/.env.local",
    "apps/web/.env.staging.local",
    "apps/web/.env.production.local",
)


def is_forbidden_local_dotenv(base: str) -> bool:
    """True for local secret env files (case-insensitive) that must stay untracked."""
    low = base.lower()
    if low.endswith(DOTENV_EXAMPLE_SUFFIXES):
        return False
    return low in {".env", ".env.local"} or (
        low.startswith(".env.") and low.endswith(".local")
    )


def is_dotenv_variant(base: str, extra_envs: list[str] | None = None) -> bool:
    """True for tracked `.env.<env>` files duplicating `environments/<env>.json`."""
    low = base.lower()
    if low.endswith(DOTENV_EXAMPLE_SUFFIXES):
        return False
    variants = set(DOTENV_BASE_VARIANTS)
    if extra_envs:
        variants.update(f".env.{env.lower()}" for env in extra_envs if env != "local")
    return low in variants


def _is_repo_gitignore_source(root: Path, source: str) -> bool:
    if not source:
        return False
    src_path = Path(source)
    if src_path.is_absolute():
        try:
            rel = src_path.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return False
    else:
        rel = PurePosixPath(source).as_posix().removeprefix("./")
    if rel.startswith(".git/"):
        return False
    return PurePosixPath(rel).name == ".gitignore" and not has_symlink_component(
        root, rel
    )


def gitignore_covers_local_env(root: Path) -> bool:
    """Verify repository `.gitignore` ignores root and nested `.env.local` and `.env.*.local` via one git call."""
    gi = root / ".gitignore"
    if has_symlink_component(root, ".gitignore") or not gi.is_file():
        return False
    if not (root / ".git").exists():
        lines = {
            line.strip()
            for line in gi.read_text(errors="replace").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        return ".env.local" in lines and ".env.*.local" in lines
    stdin_payload = "\0".join(GITIGNORE_SAMPLE_PATHS) + "\0"
    result = subprocess.run(
        [
            "git",
            "-c",
            "core.fsmonitor=",
            "check-ignore",
            "--no-index",
            "-v",
            "-z",
            "--stdin",
        ],
        cwd=root,
        input=stdin_payload,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if result.returncode not in {0, 1}:
        return False
    fields = result.stdout.split("\0")
    covered: set[str] = set()
    for idx in range(0, len(fields) - 3, 4):
        source, _, pattern, pathname = fields[idx : idx + 4]
        if (
            pathname in GITIGNORE_SAMPLE_PATHS
            and pattern
            and not pattern.startswith("!")
            and _is_repo_gitignore_source(root, source)
        ):
            covered.add(pathname)
    return len(covered) == len(GITIGNORE_SAMPLE_PATHS)


def tracked_git_paths(root: Path) -> set[str] | None:
    if not (root / ".git").exists():
        return None
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        return None
    return {item for item in result.stdout.split("\0") if item}


def _collect_dotenv_entries(
    root: Path,
    names: list[str],
    active_envs: list[str] | None,
    tracked: set[str] | None,
) -> tuple[list[str], list[str]]:
    findings: list[str] = []
    tracked_variants: list[str] = []
    for name in sorted(set(names) | (tracked or set())):
        if name.startswith(UNOWNED) or (tracked is not None and name not in tracked):
            continue
        is_link = has_symlink_component(root, name)
        if not (
            (tracked is not None and name in tracked)
            or is_link
            or (root / name).exists()
        ):
            continue
        base = PurePosixPath(name).name
        low_base = base.lower()
        if is_forbidden_local_dotenv(base):
            findings.append(
                f"{name}:1 must stay untracked and gitignored; never commit local env files"
            )
        elif is_link and (low_base == ".env" or low_base.startswith(".env.")):
            findings.append(
                f"{name}:1 is a symlink; remove tracked environment files outside {ENV_DIR}/"
            )
        elif is_dotenv_variant(base, active_envs):
            tracked_variants.append(name)
    return findings, tracked_variants


def dotenv_findings(
    root: Path,
    names: list[str],
    active_envs: list[str] | None = None,
    tracked_paths: set[str] | None = None,
) -> list[str]:
    """Check tracked `.env*` hygiene (including symlinks) and `.gitignore` coverage."""
    tracked = tracked_git_paths(root) if tracked_paths is None else tracked_paths
    findings, tracked_variants = _collect_dotenv_entries(
        root, names, active_envs, tracked
    )
    for name in tracked_variants:
        if not has_symlink_component(root, name):
            findings.append(
                f"{name}:1 stores environment config outside {ENV_DIR}/; "
                f"move non-secret values into {ENV_DIR}/<name>.json and secrets into .env.local or CI"
            )
    if not gitignore_covers_local_env(root):
        findings.append(
            ".gitignore:1 does not ignore .env.local and .env.*.local (root and nested); "
            "add `.env.local` and `.env.*.local` to .gitignore"
        )
    return findings
