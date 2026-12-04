"""The checks the tidy runs before it removes anything, and the commands they use."""

import fcntl
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path


def idle(stamp: float) -> bool:
    """Nothing touched the thing for a day."""
    return time.time() - stamp > 24 * 3600


CARGO_SIGNATURE = "Signature: 8a477f597d28d172789f06886806bc55"
REFLOG_SELECTOR = re.compile(r"@\{(\d+)\}$")
PAUSED_BRANCH_FILES = (
    "rebase-merge/head-name",
    "rebase-apply/head-name",
    "BISECT_START",
)


class TidyStop(Exception):
    pass


ITEM_ERRORS = (TidyStop, ValueError, OSError, subprocess.SubprocessError)


def note(text: str) -> None:
    print(f"Tidy {text}", file=sys.stderr, flush=True)


def tidy_run(
    cwd: Path,
    limit: float,
    *command: str,
    env: dict[str, str] | None = None,
    lines: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if command[0] == "git":
        env = {
            **(os.environ if env is None else env),
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=limit,
            check=False,
            input=lines,
            stdin=None if lines is not None else subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise TidyStop(f"`{' '.join(command[:3])}` did not run: {error}") from error


def tidy_git(cwd: Path, *arguments: str) -> str:
    done = tidy_run(cwd, 120, "git", *arguments)
    if done.returncode:
        raise TidyStop(f"`git {' '.join(arguments[:3])}` exited {done.returncode}")
    return done.stdout


def reflog_time(cwd: Path, ref: str) -> float | None:
    """When the ref last moved; None when it has no log."""
    selector = tidy_git(
        cwd, "log", "-g", "-1", "--date=unix", "--format=%gd", ref
    ).strip()
    found = REFLOG_SELECTOR.search(selector)
    return float(found[1]) if found else None


def foreign_user(process: Path) -> bool:
    """A person's account other than ours owns the process; system accounts cannot sit in a worktree."""
    try:
        owner = process.stat().st_uid
    except OSError:
        return False
    return owner != os.getuid() and owner >= 1000


def process_links(process: Path) -> set[str] | None:
    """Where one process stands; None when a foreign user's process cannot be read."""
    found: set[str] = set()
    try:
        names = [process / "cwd"]
        with suppress(FileNotFoundError):
            names += [Path(entry.path) for entry in os.scandir(process / "fd")]
    except PermissionError:
        return None if foreign_user(process) else found
    for link in names:
        try:
            found.add(os.readlink(link))
        except PermissionError:
            if foreign_user(process):
                return None
        except OSError:
            continue
    return found


def mine(process: Path) -> bool:
    try:
        return process.stat().st_uid == os.getuid()
    except OSError:
        return False


def proc_files(
    proc: Path = Path("/proc"), own: bool = False
) -> list[tuple[int, str]] | None:
    found: list[tuple[int, str]] = []
    for process in proc.iterdir():
        if process.name.isdigit() and int(process.name) != os.getpid():
            if own and not mine(process):
                continue
            links = process_links(process)
            if links is None:
                return None
            found += [(int(process.name), name) for name in sorted(links)]
    return found


def open_files(own: bool = False) -> list[tuple[int, str]] | None:
    """Each process (not this one) with a path as its folder or open file, as (process, path), or only those of our account with `own`; None when the host cannot say."""
    if os.name != "posix":
        return None
    if Path("/proc/self/cwd").exists():
        return proc_files(own=own)
    if shutil.which("lsof") is None:
        return None
    account = ["-u", str(os.getuid())] if own else []
    done = tidy_run(Path("/"), 60, "lsof", "-n", "-P", "-w", *account, "-F", "pn")
    if done.returncode not in {0, 1}:
        raise TidyStop(f"`lsof` exited {done.returncode}")
    found: list[tuple[int, str]] = []
    process = os.getpid()
    for line in done.stdout.splitlines():
        if line.startswith("p"):
            process = int(line[1:])
        elif line.startswith("n/") and process != os.getpid():
            found.append((process, line[1:]))
    return found or None


def open_paths() -> set[str] | None:
    """Every path a process has as its folder or open file; None when the host cannot say."""
    files = open_files()
    return None if files is None else {name for _, name in files}


def stop_inside(path: Path, seconds: float = 3) -> None:
    """Stop every process of our account that has the folder as its working folder or holds a file in it, so nothing writes there while it is removed. A host that cannot list them stops none; each pass also signals a child that a stopped process forked meanwhile."""
    left: set[int] = set()
    where = {fold(path), fold(path.resolve())}

    def holders() -> set[int]:
        try:
            files = open_files(own=True) or []
        except TidyStop:
            return set()
        return {process for process, name in files if under(where, name)} - left

    for signum in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + seconds
        while found := holders():
            for process in found:
                try:
                    os.kill(process, signum)
                except PermissionError:
                    left.add(process)
                except ProcessLookupError:
                    continue
            time.sleep(0.1)
            if time.monotonic() >= deadline:
                break
        else:
            return


def fold(path: str | Path) -> str:
    """A path as text that ignores letter case and Unicode form, as macOS volumes do."""
    return unicodedata.normalize("NFC", str(path)).casefold()


def same_place(first: Path, second: Path) -> bool:
    return fold(first) == fold(second)


def under(prefixes: set[str], name: str) -> bool:
    folded = fold(name)
    return any(
        folded == prefix or folded.startswith(prefix + os.sep) for prefix in prefixes
    )


def inside(path: Path, names: set[str]) -> bool:
    prefixes = {fold(path), fold(path.resolve())}
    return any(under(prefixes, name) for name in names)


def foreign_folder(worktree: Path, target: Path) -> bool:
    """The folder is a link, a mount point or on another device than its worktree, so removing it reaches something else."""
    return (
        target.is_symlink()
        or os.path.ismount(target)
        or target.stat().st_dev != worktree.stat().st_dev
    )


def holds_repository(folder: Path) -> bool:
    """A nested repository, with a `.git` entry or bare, is below the folder; the walk stops at the first one, follows no link, and counts an unreadable folder as one."""
    pending = [folder]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                found = list(entries)
            names = {entry.name for entry in found}
            if ".git" in names or {"HEAD", "objects", "refs"} <= names:
                return True
            pending += [
                Path(entry.path)
                for entry in found
                if entry.is_dir(follow_symlinks=False)
            ]
    except OSError:
        return True
    return False


def cargo_target(worktree: Path) -> bool:
    tag = worktree / "target/CACHEDIR.TAG"
    with suppress(OSError):
        return tag.read_text().startswith(CARGO_SIGNATURE)
    return False


def flutter_build_cache(worktree: Path) -> bool:
    return (worktree / "pubspec.yaml").is_file() and (
        worktree / ".dart_tool/flutter_build"
    ).is_dir()


def next_build_cache(worktree: Path) -> bool:
    return (worktree / "package.json").is_file() and (worktree / ".next/cache").is_dir()


DART_PLUGIN_DAYS = 7
CACHE_PRUNE_STAMP = "cache-pruned"


def _prune_uv_dir(cache_dir: Path, explicit: bool) -> None:
    if not cache_dir.is_dir() or shutil.which("uv") is None:
        return
    with (cache_dir / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            note(f"skipped uv cache prune ({cache_dir}): cache in use")
            return
    arguments = ("--cache-dir", str(cache_dir)) if explicit else ()
    done = tidy_run(cache_dir, 120, "uv", "cache", "prune", *arguments)
    if done.returncode == 0:
        note(f"pruned uv cache {cache_dir}")


def _entry_stale(entry: Path, cutoff: float) -> bool:
    try:
        if entry.stat().st_mtime > cutoff:
            return False
        with os.scandir(entry) as children:
            for child in children:
                if child.stat(follow_symlinks=False).st_mtime > cutoff:
                    return False
                if child.is_dir(follow_symlinks=False):
                    with os.scandir(child.path) as nested:
                        if any(
                            item.stat(follow_symlinks=False).st_mtime > cutoff
                            for item in nested
                        ):
                            return False
        return True
    except OSError:
        return False


def _prune_dart_plugins(home: Path, opened: set[str] | None, now: float) -> None:
    plugins = home / ".dartServer/.plugin_manager"
    if opened is None or plugins.is_symlink() or not plugins.is_dir():
        return
    cutoff = now - DART_PLUGIN_DAYS * 86400
    for entry in plugins.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        if inside(entry, opened) or not _entry_stale(entry, cutoff):
            continue
        shutil.rmtree(entry, ignore_errors=True)
        note(f"removed stale dart plugin cache {entry}")


def prune_shared_caches(
    shared: Path | None = None,
    home: Path | None = None,
    opened: set[str] | None = None,
) -> None:
    """At most once a day, prune unlocked uv caches and stale Dart analyzer plugin caches."""
    from tool_setup import shared_tool_folder

    root = shared_tool_folder() if shared is None else shared
    user_home = Path.home() if home is None else home
    stamp = root / CACHE_PRUNE_STAMP
    with suppress(OSError):
        if stamp.is_file() and not idle(stamp.stat().st_mtime):
            return
    with suppress(OSError):
        root.mkdir(parents=True, exist_ok=True)
        stamp.write_text(f"{time.time()}\n")
    with suppress(*ITEM_ERRORS):
        _prune_uv_dir(root / "uv-cache", True)
    with suppress(*ITEM_ERRORS):
        if shutil.which("uv") is not None:
            found = tidy_run(user_home, 30, "uv", "cache", "dir")
            default = Path(found.stdout.strip()) if found.returncode == 0 else None
            if default is not None and not same_place(default, root / "uv-cache"):
                _prune_uv_dir(default, False)
    with suppress(*ITEM_ERRORS):
        _prune_dart_plugins(
            user_home, open_paths() if opened is None else opened, time.time()
        )


def quiet_folders(target: Path) -> bool:
    """No folder in the top two levels of a build folder changed within a day."""
    try:
        level, seen = [target], [target]
        for _ in range(2):
            level = [
                Path(entry.path)
                for folder in level
                for entry in os.scandir(folder)
                if entry.is_dir(follow_symlinks=False)
            ]
            seen += level
        return all(idle(folder.stat().st_mtime) for folder in seen)
    except OSError:
        return False


def idle_worktree(path: Path) -> bool:
    """The HEAD log, the top level and every tracked file, submodules too, are a day old; status, fetch and this tidy touch none of them."""
    logged = reflog_time(path, "HEAD")
    listing = tidy_git(path, "ls-files", "-z", "-v", "--recurse-submodules")
    entries = [(r[0], path / r[2:]) for r in listing.split("\0") if r]
    entries += [("H", path / e.name) for e in os.scandir(path) if e.name != ".git"]
    times = []
    for tag, name in entries:
        try:
            times.append(os.lstat(name).st_mtime)
        except FileNotFoundError:
            if tag not in "Ss":
                return False
    return logged is not None and idle(max(times, default=0)) and idle(logged)


OBJECT_ID = re.compile(rb"[0-9a-f]{40}|[0-9a-f]{64}")


def logged_ids(log: Path) -> set[str]:
    """Both commit ids of every line of a log file; a line ends only at a newline, and a field that is no full lowercase id stops the check."""
    found: set[str] = set()
    with suppress(FileNotFoundError):
        for line in log.read_bytes().split(b"\n"):
            if line:
                for field in line.split(b" ", 2)[:2]:
                    if OBJECT_ID.fullmatch(field) is None:
                        raise TidyStop(
                            f"{log.name} has a line that starts with no commit ids"
                        )
                    found.add(field.decode())
    return found


def paused_branches(common: Path) -> set[str]:
    """Branches that a rebase or bisect in any worktree will return to, though HEAD is detached now."""
    folders = [common, *sorted((common / "worktrees").glob("*"))]
    found: set[str] = set()
    for folder in folders:
        for name in PAUSED_BRANCH_FILES:
            with suppress(FileNotFoundError, NotADirectoryError):
                found.add(
                    (folder / name).read_text().strip().removeprefix("refs/heads/")
                )
        with suppress(FileNotFoundError, NotADirectoryError):
            for line in (folder / "rebase-merge/update-refs").read_text().splitlines():
                if line.startswith("refs/heads/"):
                    found.add(line.removeprefix("refs/heads/"))
    return found


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
RESCUE = "refs/hard-eng/tidy"
RESCUE_DAYS = 30


def rescue_stamp(now: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))


def save_commits(root: Path, commits: list[str], now: float) -> None:
    """One ref for each commit that a removal would leave unnamed, written together or not at all."""
    stamp = rescue_stamp(now)
    lines = "".join(
        f"update {RESCUE}/{stamp}/{commit} {commit}\n" for commit in commits
    )
    if lines:
        done = tidy_run(root, 120, "git", "update-ref", "--stdin", lines=lines)
        if done.returncode:
            raise TidyStop("the rescue refs could not be written")


def expire_rescues(root: Path, now: float) -> None:
    """Rescue refs go after the same days as the removal record."""
    listing = tidy_git(root, "for-each-ref", "--format=%(refname)", RESCUE)
    limit = rescue_stamp(now - RESCUE_DAYS * 86400)
    old = [
        name
        for name in listing.split()
        if name.removeprefix(f"{RESCUE}/").partition("/")[0] < limit
    ]
    if old:
        done = tidy_run(
            root,
            120,
            "git",
            "update-ref",
            "--stdin",
            lines="".join(f"delete {n}\n" for n in old),
        )
        if done.returncode:
            raise TidyStop("old rescue refs could not be removed")


def scratch_git(
    scratch: Path, *arguments: str, repository: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Every Git command of the scratch repository: nothing from the user's environment, settings, templates or attributes."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
    }
    if repository is not None:
        env["GIT_DIR"] = str(repository)
    return tidy_run(
        scratch,
        120,
        "git",
        f"--attr-source={EMPTY_TREE}",
        "-c",
        f"core.attributesFile={os.devnull}",
        *arguments,
        env=env,
    )


OWNER_LOCK = "owner.lock"


def ended(copy: Path) -> bool:
    """A copy with no lock file is still starting, so only a free lock means the owner ended."""
    try:
        descriptor = os.open(copy / OWNER_LOCK, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(descriptor)
    return True


def locked(copy: Path) -> bool:
    """A new-format copy whose owner still holds its lock; a copy with no lock file is legacy or starting."""
    return (copy / OWNER_LOCK).exists() and not ended(copy)


def push_copies(root: Path) -> Path:
    """One push-copy folder for each account, because a shared temp root lets the first account's folder lock out the rest."""
    return root / f"hard-eng-pushes-{os.getuid()}"


def copies_folder(root: Path, environment: dict[str, str]) -> Path:
    """The folder for a new copy, after removing the copies whose owner ended."""
    from tool_setup import temporary_root

    folder = push_copies(temporary_root())
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    gone = [copy for copy in folder.iterdir() if ended(copy)]
    for copy in gone:
        shutil.rmtree(copy, ignore_errors=True)
    if gone:
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=root,
            env=environment,
            capture_output=True,
            check=False,
        )
    return folder


@contextmanager
def owned(copy: Path) -> Generator[None]:
    with (copy / OWNER_LOCK).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
