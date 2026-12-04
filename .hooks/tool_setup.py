"""Provision current native tools before concurrent gate execution."""

import fcntl
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from bun_reach import bun_node, link_bun_outside_mise
from fallow_report import native_scanner_command
from gate_config import Gate, Group
from project_setup import package_script_invocation

RELEASE_AGE_SECONDS = 2 * 24 * 60 * 60
DIGIT_RUN = re.compile(r"\d+")
TOOL_VERSION = re.compile(r"\d[\w.+-]*")
VERSION_NUMBER = re.compile(r"\d+(?:\.\d+)+")
UV_LOST_SCANNER = " was not found in the cache and you require "
TOOL_BRACKETS_OR_LATEST = re.compile(r"\[[^\]]*\]|@latest$")
MISSING_MODULE_NAME = re.compile(r"Cannot find module '([^']+)'")
NPM_LATEST_PACKAGE = re.compile(r"^(npm:[^\[]+?)(@latest)$")
# mise names each tool that no config file lists; Hard Eng runs it with no config on purpose.
ACTIVATION_NOTE = re.compile(
    r"(?m)^mise WARN .* installed but not activated .*\n"
    r"(?:To install and activate, run:\n(?: +mise use .*\n)*)?"
)

NATIVE_SCANNERS = {"dart-decimate": "dart-decimate", "react-doctor": "React Doctor"}
PACKAGES = {
    "uv": "uv",
    "gitleaks": "aqua:gitleaks/gitleaks",
    "osv-scanner": "aqua:google/osv-scanner",
    "actionlint": "aqua:rhysd/actionlint",
    "shellcheck": "aqua:koalaman/shellcheck",
    "trivy": "aqua:aquasecurity/trivy",
    "biome": "npm:@biomejs/biome",
    "tsc": "npm:typescript",
    "tsgo": "npm:@typescript/native-preview",
    "fallow": "npm:fallow",
    "dart-decimate": "npm:dart-decimate",
    "react-doctor": "npm:react-doctor",
    "jscpd": "npm:jscpd",
    "lhci": "npm:@lhci/cli",
    "k6": "aqua:grafana/k6",
    "agent-browser": "npm:agent-browser",
    "deno": "deno",
}
MANAGED_PYTHON_SCANNERS = {"ruff", "pyrefly", "vulture", "semgrep", "zizmor", "poetry"}
ROLE_TOOLS: dict[str, dict[str, tuple[str, ...]]] = {
    "python": {
        "format": ("ruff", "format"),
        "lint": ("ruff", "check"),
        "complexity": ("ruff", "check"),
        "annotations": ("ruff", "check"),
        "types": ("pyrefly", "check"),
        "dead-code": ("vulture",),
    },
    "javascript": {
        "format-lint": ("biome", "ci"),
        "focused-tests": ("biome", "lint"),
        "typing-style": ("biome", "lint"),
        "types": ("tsc",),
        "dead-code-duplicates": ("fallow",),
    },
    "dart": {"format": ("dart", "format"), "types": ("dart", "analyze")},
    "swift": {"format-lint": ("swift", "format", "lint")},
    "deno": {
        "lockfiles": ("deno", "install"),
        "format": ("deno", "fmt"),
        "lint": ("deno", "lint"),
        "types": ("deno", "check"),
        "typing-style": ("biome", "lint"),
        "vulnerabilities": ("deno", "audit"),
    },
    "shared": {
        "workflows": ("actionlint",),
        "ci-security": ("zizmor",),
        "shell": ("shellcheck",),
    },
}
# Vulture cannot see a route or a model field that a framework calls; uvx installs this scanner, which fails on a finding only with its flag.
OTHER_ROLE_TOOLS: dict[tuple[str, str], tuple[tuple[str, ...], str]] = {
    ("python", "dead-code"): (("uvx", "skylos"), "--strict"),
    ("javascript", "types"): (("tsgo",), ""),
}
SCANNER_VERSIONS: dict[str, str] = {}
# The platform package installs without the npm-only preinstall of @jdxcode/mise.
MISE_PACKAGE = "@jdxcode/mise-{}-{}".format(
    {"darwin": "darwin", "linux": "linux"}[sys.platform],
    {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}[
        platform.machine().lower()
    ],
)
MISE_LATEST = MISE_PACKAGE + "@latest"
MISE_BINARY = Path("node_modules", MISE_PACKAGE, "bin/mise")
CHECKOUT = Path(__file__).resolve().parents[1]
TOOL_OWNER = "HARD_ENG_TOOL_OWNER"
DART_CACHE = "HARD_ENG_DART_CACHE"
RESTARTED = "HARD_ENG_RESTARTED"
VISIBLE_TEMP = Path("/tmp")
HELD: list[IO[str]] = []
NOT_INSTALLED = (
    "Tools are not installed yet and cannot be fetched now: {error}. "
    "Connect once or run the full check (`python3 .hooks/hard-eng.py check`; during a build, `python3 .hooks/hard-eng.py check --plan-stage Ready`) to install them."
)


def quick_mode() -> bool:
    return "--quick" in sys.argv


def yaml_python(*arguments: str) -> list[str]:
    return [
        "uv",
        "run",
        "--no-project",
        "--with",
        "pyyaml",
        "--python",
        sys.executable,
        "python",
        *arguments,
    ]


def ensure_python_runtime() -> None:
    """Run the installed CLI with its YAML dependency without changing host Python."""
    if os.environ.pop(RESTARTED, None):
        # uv run set VIRTUAL_ENV to its throwaway; Poetry would sync and run gates there.
        os.environ.pop("VIRTUAL_ENV", None)
    if importlib.util.find_spec("yaml") is None:
        os.environ[RESTARTED] = "1"
        try:
            os.execvp("uv", yaml_python(*sys.argv))
        except FileNotFoundError as error:
            raise FileNotFoundError(
                "uv is not on PATH; Hard Eng needs it. Install uv, then run again."
            ) from error


def require_role_tool(language: str, gate: Gate, command: list[str]) -> None:
    """A required check that writes no report proves itself only by the tool it names."""
    role = str(gate.get("role"))
    tool = ROLE_TOOLS.get(language, {}).get(role)
    if tool is None:
        return
    words = [
        Path(word.strip("'\"();")).name.split("@", 1)[0]
        for word in " ".join(command).split()
    ]
    other, flag = OTHER_ROLE_TOOLS.get((language, role), (tool, ""))
    if not any(
        tuple(words[at : at + len(accepted)]) == accepted
        for accepted in (tool, *([other] if not flag or flag in words else []))
        for at in range(len(words))
    ):
        raise ValueError(
            f"{gate['name']}: the {gate['role']} check must run `{' '.join(tool)}`; "
            f"this command does not name it: {' '.join(gate['command'])}"
        )
    if (language, role) == ("javascript", "dead-code-duplicates") and "audit" in words:
        raise ValueError(
            f"{gate['name']}: the {role} check must run the combined scan, not `fallow audit`, "
            "which finds its own base and judges only the changed files"
        )


def uvx_scanner(command: list[str]) -> list[str]:
    """A configured `uvx ruff@latest …` gate runs like `ruff …`, so it is pinned too."""
    tool = command[1] if len(command) > 1 and command[0] == "uvx" else ""
    name = tool.removesuffix("@latest")
    if tool.endswith("@latest") and name in MANAGED_PYTHON_SCANNERS:
        return [name, *command[2:]]
    return command


def release_cutoff(now: datetime | None = None) -> str:
    """Newest release time uvx may use, floored to the UTC day so uv's cache stays warm."""
    moment = (now or datetime.now(UTC)) - timedelta(seconds=RELEASE_AGE_SECONDS)
    return moment.replace(hour=0, minute=0, second=0, microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def scanner_uv_cache() -> Path:
    """Dedicated uv cache for Hard Eng's managed uvx scanners."""
    return shared_tool_folder() / "uv-cache"


def scanner_uv_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Point managed uvx scanners at Hard Eng's prunable cache outside CI."""
    environment = dict(os.environ if base is None else base)
    if "CI" not in environment and "UV_CACHE_DIR" not in environment:
        environment["UV_CACHE_DIR"] = str(scanner_uv_cache())
    return environment


def command_uv_env(
    command: list[str], base: Mapping[str, str] | None = None
) -> dict[str, str] | None:
    """Use Hard Eng's scanner uv cache when a managed command invokes uvx."""
    if command[:1] == ["uvx"]:
        return scanner_uv_env(base)
    return None if base is None else dict(base)


def managed_command(
    command: list[str], directory: Path | None = None, now: datetime | None = None
) -> list[str]:
    command = uvx_scanner(command)
    if directory is not None:
        from python_setup import with_entry_points

        command = with_entry_points(
            managed_scanner_command(command, directory), directory
        )
    if command[0] in MANAGED_PYTHON_SCANNERS:
        offline = ["--offline"] if quick_mode() else []
        version = SCANNER_VERSIONS.get(command[0])
        tool = f"{command[0]}@{version or 'latest'}"
        wait = ["--exclude-newer", release_cutoff(now)]
        return ["uvx", *offline, *wait, tool, *command[1:]]
    if command[:2] == ["dart", "analyze"] and not any(
        argument == "--cache" or argument.startswith("--cache=")
        for argument in command[2:]
    ):
        cache = os.environ.get(DART_CACHE)
        if cache:
            return ["dart", "analyze", f"--cache={cache}", *command[2:]]
    return command


def managed_scanner_command(command: list[str], directory: Path) -> list[str]:
    """Keep supported scanner arguments without a stale package-local binary."""
    arguments, resolved = package_script_invocation(command, directory)
    invocation = native_scanner_command(arguments)
    if invocation is not None:
        scanner = (
            "Fallow" if invocation[0] == "fallow" else NATIVE_SCANNERS[invocation[0]]
        )
        if resolved.resolve() != directory.resolve():
            raise ValueError(
                f"Configure the {scanner} gate in its explicit package directory"
            )
        if any(value in arguments for value in ("&&", "||", ";", "|", ">", "2>")):
            label = "Fallow audit" if scanner == "Fallow" else scanner
            raise ValueError(
                f"{label} must be one native invocation with its arguments"
            )
        return invocation
    return command


def gate_scanner(group: Group, gate: Gate, scanner: str | None) -> str | None:
    scanner = {
        "secrets-files": "gitleaks",
        "secrets-history": "gitleaks",
        "security": "semgrep",
        "vulnerabilities": "osv",
        "freshness": "freshness",
        "container-vulnerabilities": "osv-image",
        "react": "react-doctor",
        "deployment": "trivy",
    }.get(gate.get("role", ""), scanner)
    if (
        gate.get("role") == "vulnerabilities"
        and gate.get("command")
        and Path(gate["command"][0]).name == "deno"
        and "audit" in gate["command"][1:]
    ):
        return "deno-audit"
    return {
        ("python", "imports"): "import-linter",
        ("python", "dependencies"): "deptry",
        ("python", "duplicates"): "jscpd",
        ("swift", "duplicates"): "jscpd",
        ("deno", "duplicates"): "jscpd",
        ("deno", "vulnerabilities"): "deno-audit",
        ("dart", "dead-code-duplicates"): "dart-decimate",
        ("javascript", "dead-code-duplicates"): "fallow",
    }.get((group.get("language", ""), gate.get("role", "")), scanner)


def _uv_from_mise() -> bool:
    mise_data = os.environ.get("MISE_DATA_DIR")
    if not mise_data or not (
        "__MISE_DIFF" in os.environ or os.environ.get("CI") == "true"
    ):
        return False
    uv = shutil.which("uv")
    return uv is not None and Path(uv).resolve().is_relative_to(
        Path(mise_data).resolve()
    )


def provision_tools(
    root: Path,
    groups: list[Group],
    timeout: float,
    *,
    offline: bool | None = None,
) -> None:
    commands = [
        uvx_scanner(
            package_script_invocation(
                managed_scanner_command(gate["command"], root / group["path"]),
                root / group["path"],
            )[0]
        )
        for group in groups
        for gate in group["checks"]
    ]
    executables = {command[0] for command in commands}
    if executables & MANAGED_PYTHON_SCANNERS:
        executables.add("uv")
    executables.update(
        argument
        for command in commands
        for argument in command[1:]
        if argument in PACKAGES
    )
    if "uv" in executables and _uv_from_mise():
        executables.discard("uv")
    selected = sorted(
        PACKAGES[name] + "@latest" for name in executables & PACKAGES.keys()
    )
    if selected:
        if offline is None:
            provision_batch(selected, timeout)
        else:
            provision_batch(selected, timeout, offline=offline)
    pin_python_scanners(sorted(executables & MANAGED_PYTHON_SCANNERS), timeout)


def scanner_version(
    name: str, offline: bool, timeout: float, now: datetime | None = None
) -> str | None:
    """The scanner's latest version, or None when it cannot run."""
    flags = ["--offline"] if offline else []
    command = [
        "uvx",
        *flags,
        "--exclude-newer",
        release_cutoff(now),
        f"{name}@latest",
        "--version",
    ]
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
            env=scanner_uv_env(),
        )
    except (subprocess.SubprocessError, OSError):
        return None
    found = VERSION_NUMBER.search(done.stdout)
    return found[0] if found else ""


def shared_tool_folder() -> Path:
    """The tool folder that every checkout on this machine shares."""
    return Path(os.environ.get("RUNNER_TEMP") or temporary_root()) / "hard-eng-tools"


def persistent_tool_folder() -> Path:
    """Tool folder that survives across CI jobs when the runner exports persistent dirs."""
    if custom := os.environ.get("HARD_ENG_TOOLS_DIR"):
        return Path(custom)
    if runner_temp := os.environ.get("RUNNER_TEMP"):
        temp = Path(runner_temp).resolve()
        for key in ("MISE_STATE_DIR", "MISE_DATA_DIR", "MISE_CACHE_DIR"):
            if (val := os.environ.get(key)) and not Path(val).resolve().is_relative_to(
                temp
            ):
                return Path(val) / "hard-eng"
    return shared_tool_folder()


def scanner_store() -> Path:
    """The file, shared by every checkout, that holds the versions of one cutoff day."""
    return persistent_tool_folder() / "scanner-versions.json"


def stored_scanner_versions(cutoff: str) -> dict[str, str]:
    """The versions stored for this cutoff day; none when the file is missing or old."""
    try:
        stored = json.loads(scanner_store().read_text())
        versions: object = stored["versions"] if stored["cutoff"] == cutoff else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(versions, dict):
        return {}
    return {
        name: version
        for name, version in versions.items()
        if isinstance(name, str)
        and isinstance(version, str)
        and VERSION_NUMBER.fullmatch(version)
    }


def lost_scanner_note(output: str) -> str:
    """The step for a failed quick gate whose stored scanner version left uv's cache."""
    before, lost, _ = output.partition(UV_LOST_SCANNER)
    if not (lost and before.split() and quick_mode()):
        return ""
    return NOT_INSTALLED.format(error=f"{before.split()[-1]} is not in uv's cache")


def _resolve_scanner(name: str, quick: bool, timeout: float) -> str | None:
    version = scanner_version(name, quick, timeout)
    if version is None and quick:
        version = scanner_version(name, False, timeout)
        if version is None:
            raise ValueError(NOT_INSTALLED.format(error=f"{name} could not be run"))
    return version


def pin_python_scanners(names: list[str], timeout: float) -> None:
    """Resolve each scanner's latest version once before parallel gates run it pinned.
    A quick check reuses the versions that a lookup of the same cutoff day stored."""
    cutoff, quick = release_cutoff(), quick_mode()
    stored = stored_scanner_versions(cutoff)
    pending: list[str] = []
    for name in names:
        if quick and name in stored:
            SCANNER_VERSIONS[name] = stored[name]
        else:
            pending.append(name)

    def resolve(name: str) -> str | None:
        return _resolve_scanner(name, quick, timeout)

    if len(pending) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(len(pending), 4)) as pool:
            resolved = list(pool.map(resolve, pending))
    else:
        resolved = [resolve(name) for name in pending]
    found = False
    for name, version in zip(pending, resolved, strict=True):
        if version:
            SCANNER_VERSIONS[name] = stored[name] = version
            found = True
    if found:
        try:
            path = scanner_store()
            path.parent.mkdir(parents=True, exist_ok=True)
            replace_file(path, json.dumps({"cutoff": cutoff, "versions": stored}))
        except OSError:
            pass


def bun_age(tool: str, seconds: int) -> str:
    """Bun ignores MISE_MINIMUM_RELEASE_AGE, so an npm tool also passes its own."""
    return NPM_LATEST_PACKAGE.sub(
        rf'\1[bun_args="--minimum-release-age={seconds}"]\2', tool
    )


def tool_name(tool: str) -> str:
    """The tool without its install options or version, as mise names it."""
    return TOOL_BRACKETS_OR_LATEST.sub("", tool)


def provision_batch(
    batch: list[str], timeout: float, offline: bool | None = None
) -> None:
    # Two days avoids newly broken releases.
    batch = [bun_age(tool, RELEASE_AGE_SECONDS) for tool in batch]
    shared = shared_tool_folder()
    persistent = persistent_tool_folder()
    # Checkouts on other Hard Eng revisions rewrite these files while this one runs.
    storage = shared if "RUNNER_TEMP" in os.environ else checkout_storage(shared)
    launchers = (persistent if persistent != shared else storage) / "mise-launcher"
    environment = os.environ.copy()
    for name, directory in {
        "MISE_DATA_DIR": storage / "mise/data",
        "MISE_CACHE_DIR": storage / "mise/cache",
        "MISE_STATE_DIR": storage / "mise/state",
        "BUN_INSTALL_CACHE_DIR": shared / "bun/cache",
    }.items():
        environment.setdefault(name, str(directory))
    bun_node(storage, environment)
    if shutil.which("gh"):
        environment.setdefault(
            "MISE_GITHUB_CREDENTIAL_COMMAND",
            'gh auth token --hostname "$MISE_CREDENTIAL_HOST"',
        )
    if quick_mode() if offline is None else offline:
        try:
            if use_installed_tools(batch, storage, environment, timeout, launchers):
                return
            print("Install missing native tools: " + ", ".join(batch), flush=True)
            provision_latest(batch, storage, environment, timeout, launchers)
        except (subprocess.SubprocessError, OSError, ValueError) as error:
            raise ValueError(NOT_INSTALLED.format(error=error)) from error
        return
    print("Prepare latest native tools: " + ", ".join(batch), flush=True)
    provision_latest(batch, storage, environment, timeout, launchers)


def temporary_root() -> Path:
    """Biome skips its React rules for files below a hidden folder, so avoid one."""
    root = Path(tempfile.gettempdir())
    hidden = any(part.startswith(".") for part in root.resolve().parts)
    return VISIBLE_TEMP if hidden else root


def checkout_storage(shared: Path) -> Path:
    """One shared local tool store held until exit; legacy per-checkout copies are pruned."""
    snapshot, _, owner = os.environ.get(TOOL_OWNER, "").partition(os.pathsep)
    checkout = Path(owner) if snapshot == str(CHECKOUT) else CHECKOUT
    storage = shared / "shared"
    if not HELD:
        storage.mkdir(parents=True, exist_ok=True)
        prune_tool_versions(storage)
        lock = (storage / "use.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_SH)
        HELD.append(lock)
        prune_checkouts(shared / "checkouts", checkout)
    return storage


def prune_tool_versions(storage: Path) -> None:
    """Drop older installed tool versions when no check holds the shared store."""
    installs = storage / "mise/data/installs"
    if not installs.is_dir():
        return
    with (storage / "use.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        for tool in installs.iterdir():
            latest = tool / "latest"
            if not latest.is_symlink() or not latest.exists():
                continue
            keep = latest.resolve()
            for entry in tool.iterdir():
                if (
                    entry != latest
                    and entry.is_dir()
                    and not entry.is_symlink()
                    and entry.resolve() != keep
                ):
                    shutil.rmtree(entry, ignore_errors=True)


def prune_checkouts(checkouts: Path, current: Path | None = None) -> None:
    """Drop legacy per-checkout tool folders of deleted or migrated checkouts that no running check holds."""
    if not checkouts.is_dir():
        return
    migrated = current.resolve() if current is not None else None
    for path in checkouts.iterdir():
        try:
            owner = Path((path / "checkout").read_text())
            keep = owner.exists() and (migrated is None or owner.resolve() != migrated)
        except OSError:
            continue
        if keep:
            continue
        try:
            lock = (path / "lock").open("a")
        except FileNotFoundError:
            continue
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(path, ignore_errors=True)


def newest_launcher(launchers: Path) -> Path | None:
    found = [
        path for path in launchers.glob("[0-9]*/") if (path / MISE_BINARY).is_file()
    ]
    return max(
        found,
        key=lambda path: [int(part) for part in DIGIT_RUN.findall(path.name)],
        default=None,
    )


@contextmanager
def held_launcher(launchers: Path) -> Generator[Path | None]:
    """Hold LOCK_SH on the newest installed mise launcher so pruning cannot drop it."""
    for _ in range(2):
        launcher = newest_launcher(launchers)
        if launcher is None:
            yield None
            return
        launchers.mkdir(parents=True, exist_ok=True)
        with (launchers / f"{launcher.name}.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            if (launcher / MISE_BINARY).is_file():
                yield launcher
                return
    yield None


def use_installed_tools(
    batch: list[str],
    storage: Path,
    environment: dict[str, str],
    timeout: float,
    launchers: Path | None = None,
) -> bool:
    """Resolve already-installed tool versions without any network request."""
    with held_launcher(launchers or storage / "mise-launcher") as launcher:
        if launcher is None:
            return False
        storage.mkdir(parents=True, exist_ok=True)
        with (storage / "install.lock").open("a") as install:
            fcntl.flock(install, fcntl.LOCK_SH)
            result = subprocess.run(
                [str(launcher / MISE_BINARY), "--no-config", "env", "--json", *batch],
                cwd=storage,
                text=True,
                timeout=timeout,
                capture_output=True,
                check=False,
                env={
                    **environment,
                    "MISE_OFFLINE": "1",
                    "MISE_NPM_PACKAGE_MANAGER": "bun",
                },
            )
            if (
                result.returncode != 0
                or "Failed to resolve tool version" in result.stderr
            ):
                return False
            data_directory = Path(environment["MISE_DATA_DIR"])
            export_tool_paths(result.stdout, data_directory)
            return not broken_tools(batch, data_directory, timeout)


def broken_tools(
    batch: list[str], data_directory: Path, timeout: float
) -> dict[str, tuple[str, str]]:
    """Each installed npm tool that fails `--version`, mapped to `(version, reason)`."""
    names = {spec: name for name, spec in PACKAGES.items() if spec.startswith("npm:")}
    probes = {}
    for tool in batch:
        name = names.get(tool_name(tool))
        executable = shutil.which(name) if name else None
        if executable and Path(executable).resolve().is_relative_to(
            data_directory.resolve()
        ):
            probes[tool] = (
                name,
                executable,
                subprocess.Popen(
                    [executable, "--version"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                ),
            )
    broken = {}
    for tool, (name, executable, probe) in probes.items():
        try:
            _, error = probe.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            probe.kill()
            error = probe.communicate()[1] + "\nno answer to --version"
        if probe.returncode == 0:
            continue
        missing = MISSING_MODULE_NAME.search(error)
        reason = (
            "missing " + missing[1]
            if missing
            else (error.strip().splitlines() or [f"exit code {probe.returncode}"])[-1]
        )
        # The executable sits in <installs>/<tool>/<version link>/bin.
        version = Path(executable).parents[1].resolve().name
        broken[tool] = (version, f"tool install broken: {name} {version} {reason}")
    return broken


GITHUB_DENIED = "403 Forbidden) for url (https://api.github.com/repos/"


def run_mise(
    command: list[str],
    arguments: list[str],
    storage: Path,
    environment: dict[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [*command, *arguments],
        # The project's packageManager pin would otherwise pick the Bun mise drives.
        cwd=storage,
        text=True,
        timeout=timeout,
        capture_output=True,
        check=False,
        env={
            **environment,
            "MISE_FETCH_REMOTE_VERSIONS_CACHE": "0s"
            if arguments[0] == "install"
            else "1h",
        },
    )
    result.stderr = ACTIVATION_NOTE.sub("", result.stderr)
    return result


def provision_latest(
    batch: list[str],
    storage: Path,
    environment: dict[str, str],
    timeout: float,
    launchers: Path | None = None,
) -> None:
    with mise_launcher(
        launchers or storage / "mise-launcher", environment, timeout
    ) as mise:
        storage.mkdir(parents=True, exist_ok=True)
        with (storage / "install.lock").open("a") as install:
            fcntl.flock(install, fcntl.LOCK_EX)
            _install_and_export(batch, storage, environment, mise, timeout)


def _install_and_export(
    batch: list[str],
    storage: Path,
    environment: dict[str, str],
    mise: Path,
    timeout: float,
) -> None:
    environment["PATH"] = os.pathsep.join(
        [str(mise.parent), environment.get("PATH", os.defpath)]
    )
    link_bun_outside_mise(storage, environment)
    command = [
        "env",
        "MISE_NPM_PACKAGE_MANAGER=bun",
        "MISE_PREFER_OFFLINE=false",
        "MISE_USE_VERSIONS_HOST=false",
        f"MISE_MINIMUM_RELEASE_AGE={RELEASE_AGE_SECONDS // 86400}d",
        "mise",
        "--no-config",
    ]
    for arguments in (["install", *batch], ["env", "--json", *batch]):
        result = run_mise(command, arguments, storage, environment, timeout)
        if arguments[0] == "install" and GITHUB_DENIED in result.stderr:
            # A cloud GitHub proxy refuses other repositories' release lists; mise's host mirrors them.
            command[3] = "MISE_USE_VERSIONS_HOST=true"
            result = run_mise(command, arguments, storage, environment, timeout)
        print(result.stderr, file=sys.stderr, end="")
        result.check_returncode()
        if "Failed to resolve tool version" in result.stderr:
            raise ValueError(
                "Latest tool versions could not be resolved; retry provisioning"
            )
    data_directory = Path(environment["MISE_DATA_DIR"])
    export_tool_paths(result.stdout, data_directory)
    broken = broken_tools(batch, data_directory, timeout)
    if not broken:
        return
    # An age-allowed release can lack its platform binary while a newer one fixes it.
    print(
        "Reinstall at the newest release: "
        + "; ".join(reason for _, reason in broken.values()),
        file=sys.stderr,
        flush=True,
    )
    remove = [f"{tool_name(tool)}@{version}" for tool, (version, _) in broken.items()]
    retry = [bun_age(tool_name(tool) + "@latest", 0) for tool in broken]
    command[4] = "MISE_MINIMUM_RELEASE_AGE=0"
    for arguments in (
        ["uninstall", *remove],
        ["install", *retry],
        ["env", "--json", *retry],
    ):
        result = run_mise(command, arguments, storage, environment, timeout)
        print(result.stderr, file=sys.stderr, end="")
        result.check_returncode()
    export_tool_paths(result.stdout, data_directory)
    broken = broken_tools(retry, data_directory, timeout)
    if broken:
        raise ValueError("; ".join(reason for _, reason in broken.values()))


def replace_file(
    target: Path,
    content: bytes | str,
    mode: int | None = None,
    *,
    follow_symlink: bool = False,
) -> None:
    """Swap in the whole file atomically via mkstemp so readers never see partial writes."""
    data = content.encode() if isinstance(content, str) else content
    target.parent.mkdir(parents=True, exist_ok=True)
    if follow_symlink and target.is_symlink():
        target.write_bytes(data)
        return
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}-", dir=target.parent
    )
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
        if mode is not None:
            os.chmod(temporary, mode)
        elif target.exists() and not target.is_symlink():
            shutil.copymode(target, temporary)
        else:
            os.chmod(temporary, 0o644)
        Path(temporary).replace(target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def export_tool_paths(output: str, data_directory: Path) -> None:
    environment = json.loads(output)
    if not isinstance(environment, dict) or not isinstance(
        environment.get("PATH"), str
    ):
        raise TypeError("Native tool setup did not return an executable PATH")
    resolved_data = data_directory.resolve()
    tool_paths = [
        str(resolved)
        for path in environment["PATH"].split(os.pathsep)
        if (resolved := Path(path).resolve()).is_relative_to(resolved_data)
        and resolved.parts[-2:] != ("node_modules", ".bin")
    ]
    os.environ["PATH"] = os.pathsep.join([*tool_paths, os.environ["PATH"]])


@contextmanager
def mise_launcher(
    launchers: Path, environment: dict[str, str], timeout: float
) -> Generator[Path]:
    """Yield the newest published mise, installed once per version and held while used."""
    if shutil.which("bun", path=environment.get("PATH")) is None:
        raise ValueError(
            "Hard Eng installs its tools with Bun: install Bun, or in CI add an "
            "oven-sh/setup-bun step before the check"
        )
    launchers.mkdir(parents=True, exist_ok=True)
    if not (launchers / "package.json").is_file():
        replace_file(launchers / "package.json", '{"private": true}\n')
    version = json.loads(
        subprocess.run(
            ["bun", "pm", "view", MISE_LATEST, "version", "--json"],
            cwd=launchers,
            env=environment,
            text=True,
            timeout=timeout,
            capture_output=True,
            check=True,
        ).stdout
    )
    if not isinstance(version, str) or not TOOL_VERSION.fullmatch(version):
        raise TypeError("Bun did not return a usable latest mise version")
    installation = launchers / version
    with (launchers / f"{version}.lock").open("a") as use:
        fcntl.flock(use, fcntl.LOCK_SH)
        with (launchers / "install.lock").open("a") as install:
            try:
                fcntl.flock(
                    install,
                    fcntl.LOCK_EX
                    | (fcntl.LOCK_NB if (installation / MISE_BINARY).is_file() else 0),
                )
            except BlockingIOError:
                pass
            else:
                if not (installation / MISE_BINARY).is_file():
                    shutil.rmtree(installation, ignore_errors=True)
                    install_launcher(installation, environment, timeout)
                prune_launchers(launchers, version)
        yield installation / MISE_BINARY


def install_launcher(
    installation: Path, environment: dict[str, str], timeout: float
) -> None:
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=installation.parent))
    try:
        (staging / "package.json").write_text('{"private": true}\n')
        package = f"{MISE_PACKAGE}@{installation.name}"
        result = subprocess.run(
            ["bun", "add", "--minimum-release-age=0", package],
            cwd=staging,
            env=environment,
            text=True,
            timeout=timeout,
            capture_output=True,
            check=False,
        )
        print(result.stderr, file=sys.stderr, end="")
        result.check_returncode()
        reported = subprocess.run(
            [str(staging / MISE_BINARY), "--version"],
            text=True,
            timeout=timeout,
            capture_output=True,
            check=False,
        ).stdout.split()
        if reported[:1] != [installation.name]:
            raise ValueError(f"mise {installation.name} failed its installation check")
        staging.rename(installation)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def prune_launchers(launchers: Path, current: str) -> None:
    """Under the install lock, drop interrupted installs and unheld older versions."""
    for path in launchers.iterdir():
        if path.name.startswith(".staging-"):
            shutil.rmtree(path, ignore_errors=True)
        elif path.is_dir() and path.name != current:
            with (launchers / f"{path.name}.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                shutil.rmtree(path, ignore_errors=True)
