"""Adapt existing CI and generate only explicitly configured new workflows."""

import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import forge
import gitlab_ci
from ci_cache import TOOL_DIRECTORIES, report_cache_problems
from ci_jobs import migrate_bun_version, migrate_runner_variable, migrate_swift_runner
from gate_config import GateConfig, Group, json_file
from project_files import read_project_file
from project_setup import dependency_command
from tool_setup import RELEASE_AGE_SECONDS

MISE_INSTALL_EXEC_LINE = re.compile(
    r"(?m)^(?P<indent> +)(?P<launcher>bun x (?:\S+ )+?mise --no-config) "
    r"install (?P<tools>[^&\n]+) &&\n"
    r"(?P=indent)MISE_FETCH_REMOTE_VERSIONS_CACHE=1h (?P=launcher) exec (?P=tools) -- "
)
MISE_CHECK_STEP = re.compile(
    r"(?m)^          (?P<launcher>bun x (?:\S+ )+?mise --no-config) "
    r"install (?P<tools>[\w@.+ -]+) &&\n"
    r"          MISE_FETCH_REMOTE_VERSIONS_CACHE=1h (?P=launcher) exec (?P=tools) -- "
    r'uv run --no-project --with pyyaml python \.hooks/hard-eng\.py check --base "\$BASE_SHA"\n'
)

TOOL_NAME_BEFORE_AT = re.compile(r"\b([a-z]+)@")
BUN_X_MISE_LAUNCHER = re.compile(r"bun x \S+ mise")
BASE_ARGUMENT = re.compile(r"--base(?:\s|=)\S+")
PNPM_SETUP_USES = re.compile(r"\buses: pnpm/setup@")
TOOL_SPECIFICATION = re.compile(r"[a-z]+@[\w.+-]+")
JOB_BOUNDARY = re.compile(r"(?m)^(?=  [A-Za-z0-9_-]+:\n)")
BUN_CACHE_ENV_LINE = re.compile(r'(?m)^( *)echo "BUN_INSTALL_CACHE_DIR=[^\n]*\n')
BUN_RUNNER_USAGE = re.compile(r"setup-bun|\bbunx\b|\bbun (?:x|install|run)\b")
FLUTTER_COMMAND = re.compile(r"\bflutter\s+(?:pub|test|analyze|build)\b")
DART_COMMAND = re.compile(r"\bdart\s+(?:pub|test|analyze|compile|run|format)\b")
BUN_TOOL_SPECIFICATION = re.compile(
    r"bun@(?:latest|\d+(?:\.\d+){0,2}(?:-[\w.-]+)?)(?:\+[\w.-]+)?"
)
HARD_ENG_CHECK_COMMAND = re.compile(r"\.hooks/hard-eng\.py\s+check(?=\s|$)[^\n;|&]*")
PNPM_STEP_BLOCK = re.compile(r"(?m)^      - [^\n]*\n(?:        [^\n]*\n)*")
PNPM_ENV_LINES = re.compile(
    r'(?m)^( +)echo "PNPM_CONFIG_STORE_DIR=[^\n]*\n +echo "PNPM_CONFIG_CACHE_DIR=[^\n]*\n'
)
SDK_TOOLS_ENV_EXPRESSION = re.compile(
    r"SDK_TOOLS: \$\{\{ steps\.impact\.outputs\.tools \|\| '[^']*' \}\}"
)
PNPM_MISE_LAUNCHER = re.compile(
    r"pnpm dlx (?:--config\.ignore-scripts=false )?--allow-build=@jdxcode/mise "
    r"--package=@jdxcode/mise@latest mise"
)
PNPM_MISE_CHECK_STEP = re.compile(
    r"(?m)^        run: >-\n"
    r"          pnpm dlx --allow-build=@jdxcode/mise\n"
    r"          --package=@jdxcode/mise@latest mise --no-config exec\n"
    r"          (?P<tools>[^\n]+)\n"
    r"          -- (?P<check>uv run --no-project --with pyyaml python "
    r'\.hooks/hard-eng\.py check --base "\$BASE_SHA")\n'
)
JOB_TIMEOUTS = {
    jobs: re.compile(
        rf"(?ms)(^  (?:{jobs}):\n(?:(?!^  \S).)*?^    timeout-minutes: )\d+$"
    )
    for jobs in ("linux|apple", "hard-eng")
}

MAINTENANCE_EVENTS = {"schedule", "workflow_dispatch"}
OLD_TRIGGERS = (
    "on:\n  push:\n    branches-ignore:\n      - 'feature/**'\n  pull_request:\n"
)
OLD_BASE = "${{ github.event.pull_request.base.sha || github.event.before }}"
NEW_BASE = "${{ inputs.base_sha || github.event.pull_request.base.sha || github.event.before }}"
TEMPLATE = ".github/hard-eng.yml"
TEMPLATE_BEFORE_MOVE = ".github/workflows/hard-eng.yml"
BOOTSTRAP_TOOLS = ["uv@latest", "python@3.12"]


def bun_specification(root: Path, package: Group, groups: list[Group]) -> str:
    """Reuse the pin of an established workspace dependency-install owner."""
    directory = root / package["path"]
    manifest = read_project_file(directory / "package.json", root)
    if (
        "packageManager" not in manifest
        and not (directory / "bun.lock").exists()
        and not any(gate.get("role") == "lockfiles" for gate in package["checks"])
    ):
        owners = sorted(
            (
                root / group["path"]
                for group in groups
                if root / group["path"] in directory.parents
                and any(
                    gate.get("role") == "lockfiles"
                    and gate["command"] == ["bun", "install", "--frozen-lockfile"]
                    for gate in group["checks"]
                )
            ),
            key=lambda path: len(path.parts),
            reverse=True,
        )
        if owners and (owners[0] / "package.json").is_file():
            manifest = read_project_file(owners[0] / "package.json", root)
    declared = manifest.get("packageManager", "bun@latest")
    if isinstance(declared, str) and not declared.startswith("bun@"):
        declared = "bun@latest"
    if (
        not isinstance(declared, str)
        or BUN_TOOL_SPECIFICATION.fullmatch(declared) is None
    ):
        raise ValueError("CI requires a valid bun packageManager version")
    return declared.split("+", 1)[0]


def impact_tools(
    root: Path, groups: list[Group], every: list[Group] | None = None
) -> list[str]:
    """Read selected SDK requirements before third-party Python packages exist."""
    tools = list(BOOTSTRAP_TOOLS)
    has_dart_lock = (root / ".hooks/dart_declarations.pubspec.lock").is_file()
    for group in groups:
        directory = root / group["path"]
        language = group.get("language")
        commands = " ".join(" ".join(gate["command"]) for gate in group["checks"])
        executables = {Path(gate["command"][0]).name for gate in group["checks"]}
        flutter = "flutter" in executables or FLUTTER_COMMAND.search(commands)
        dart = "dart" in executables or DART_COMMAND.search(commands)
        if language == "dart" or flutter or dart:
            tools.append("flutter@latest" if flutter else "dart@latest")
        if language == "python" and (directory / "poetry.lock").exists():
            tools.append("poetry@latest")
        if (
            language == "python"
            and has_dart_lock
            and "flutter@latest" not in tools
            and "dart@latest" not in tools
            and any(
                gate.get("role") == "tests" and "pytest" in gate["command"]
                for gate in group["checks"]
            )
        ):
            from shards import shard_needs_dart

            if any(
                shard_needs_dart(root, group, gate, every or groups)
                for gate in group["checks"]
            ):
                tools.append("dart@latest")
        if language == "javascript":
            tools.append(bun_specification(root, group, groups))
        if language == "deno" or "deno" in executables:
            tools.append("deno@latest")
    if "flutter@latest" in tools:
        tools = [tool for tool in tools if tool != "dart@latest"]
    return list(dict.fromkeys(tools))


def template_text(source: Path) -> str:
    """The template of a release tree; a tree from before the move holds it as the workflow."""
    path = source / TEMPLATE
    return (path if path.is_file() else source / TEMPLATE_BEFORE_MOVE).read_text()


def workflow_triggers(source: Path, base: str) -> tuple[str, str]:
    """The template trigger block and its copy for the project's base branch."""
    template = template_text(source)
    block = template[template.index("on:\n") : template.index("\n\npermissions:") + 1]
    # Only this source repository releases from develop.
    project = block.replace("      - develop\n", "", 1)
    return block, project.replace("      - main\n", f"      - {base}\n", 1)


def migrate_workflow_triggers(root: Path, source: Path, content: str) -> str:
    """Move generated push/PR triggers to default-branch pushes plus workflow_call."""
    from shipping import load_policy

    policy = load_policy(root, required=False)
    if policy is None or OLD_TRIGGERS not in content:
        return content
    _, triggers = workflow_triggers(source, policy["base"])
    return content.replace(OLD_TRIGGERS, triggers, 1).replace(OLD_BASE, NEW_BASE, 1)


def workflow_budget(root: Path, content: str) -> str:
    from shipping import load_policy

    policy = load_policy(root, required=False)
    if policy is None:
        return content
    jobs = "linux|apple" if "\n  apple:\n" in content else "hard-eng"
    return JOB_TIMEOUTS[jobs].sub(
        lambda match: match[1] + str(math.ceil(policy["ci_seconds"] / 60)), content
    )


def migrate_workflow_pins(content: str) -> str:
    for action, old, new, before, after in (
        (
            "actions/checkout",
            "fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09",
            "3d3c42e5aac5ba805825da76410c181273ba90b1",
            "v5",
            "v7.0.1",
        ),
    ):
        content = re.sub(
            rf"(?m)^([ \t]*(?:-[ \t]+)?uses:[ \t]+){re.escape(action)}@{old}([ \t]*(?:#.*)?)$",
            lambda match, action=action, new=new, before=before, after=after: (
                match[1]
                + action
                + "@"
                + new
                + match[2].replace(f"# {before}", f"# {after}", 1)
            ),
            content,
        )
    return content


def migrate_bun(source: Path, content: str) -> str:
    """Replace the generated pnpm bootstrap with the template's Bun steps."""
    template = template_text(source)
    start = template.index("      - uses: oven-sh/setup-bun@")
    setup = template[start : template.index("      - name: ", start)]
    launcher = BUN_X_MISE_LAUNCHER.search(template)
    if launcher is None:
        raise ValueError("Hard Eng workflow template has no Bun mise launcher")
    content = PNPM_STEP_BLOCK.sub(
        lambda step: setup if PNPM_SETUP_USES.search(step[0]) else step[0], content
    )
    content = PNPM_MISE_LAUNCHER.sub(lambda _: launcher[0], content)
    content = PNPM_ENV_LINES.sub(
        r'\1echo "BUN_INSTALL_CACHE_DIR=$RUNNER_TEMP/hard-eng-tools/bun/cache"\n',
        content,
    )
    tool = r"(?:node@latest|pnpm@[\w.+-]+)"
    return "".join(
        re.sub(rf"(?<=['\"]){tool} ?| {tool}(?=[ '\"\n])", "", line)
        if "mise --no-config" in line or "SDK_TOOLS" in line
        else line
        for line in content.splitlines(keepends=True)
    )


LEGACY_PACKAGE = '--package="@jdxcode/mise-linux-${RUNNER_ARCH,,}@latest"'
MISE_PACKAGE = '--package="$MISE_PACKAGE"'


def migrate_launcher(source: Path, content: str) -> str:
    """Bash 3.2 on macOS runners cannot lowercase with ${var,,}; compute the package once per job."""
    if LEGACY_PACKAGE not in content and MISE_PACKAGE not in content:
        return content
    template = template_text(source)
    echo = next(line for line in template.splitlines() if "MISE_PACKAGE=" in line)
    # Each job runs on its own runner, so every job that launches mise sets the package.
    jobs = JOB_BOUNDARY.split(content)
    for index, job in enumerate(jobs):
        if (
            LEGACY_PACKAGE in job or MISE_PACKAGE in job
        ) and 'echo "MISE_PACKAGE=' not in job:
            anchor = BUN_CACHE_ENV_LINE.search(job)
            if anchor is None:
                name = job.split(":", 1)[0].strip()
                print(
                    f"CI launcher not updated in job {name}: add the MISE_PACKAGE line "
                    "from the Hard Eng template to its first step so mise installs on "
                    "every runner.",
                    file=sys.stderr,
                )
                continue
            line = anchor[1] + echo.strip() + "\n"
            jobs[index] = job[: anchor.end()] + line + job[anchor.end() :]
    return "".join(jobs).replace(LEGACY_PACKAGE, MISE_PACKAGE)


def migrate_tool_environment(content: str) -> str:
    """A runner that already exports a tool or cache directory keeps it; the temp path fills only a missing one."""
    content = re.sub(
        rf'(?m)^( *echo ")({"|".join(TOOL_DIRECTORIES)})=(\$RUNNER_TEMP/hard-eng-tools/[^"\n]*)"$',
        r'\1\2=${\2:-\3}"',
        content,
    )
    for name in TOOL_DIRECTORIES:
        if f'echo "{name}=${{{name}:-' in content:
            # A step env mapping beats the value exported to GITHUB_ENV, so it would undo the runner's.
            content = re.sub(
                rf"(?m)^ +{name}: \$\{{\{{ runner\.temp \}}\}}/hard-eng-tools/[^\n]*\n",
                "",
                content,
            )
    return content


OLD_PERMISSIONS = (
    "  checks: read # Verify the upstream release for scaffold-only updates.\n"
)
PERMISSIONS = "  pull-requests: read # Find the merged PR whose passed checks cover a base-branch push.\n"
OLD_LAUNCHER = "pnpm dlx --allow-build=@jdxcode/mise"
LAUNCHER = "pnpm dlx --config.ignore-scripts=false --allow-build=@jdxcode/mise"


def migrate_workflow_tools(content: str) -> str:
    launcher = f"{LAUNCHER} --package=@jdxcode/mise@latest mise --no-config"
    return PNPM_MISE_CHECK_STEP.sub(
        lambda match: (
            "        run: |\n"
            f"          {launcher} install {match['tools']} &&\n"
            f"          MISE_FETCH_REMOTE_VERSIONS_CACHE=1h {launcher} exec {match['tools']} -- {match['check']}\n"
        ),
        content,
    ).replace(f"{OLD_LAUNCHER} ", f"{LAUNCHER} ")


def migrate_docs_path(source: Path, content: str) -> str:
    """Add the template's docs-only steps to a generated workflow without them."""
    template = template_text(source)
    setup = "      - uses: oven-sh/setup-bun@"
    checks = "      - name: Run required checks\n"
    if "id: impact" in content:
        return content
    if any(content.count(step) != 1 for step in (setup, checks)) or (
        checks + "        if:" in content
    ):
        print(
            "Docs-only CI steps not added: .github/workflows/hard-eng.yml is customised. "
            "Copy the `impact` and docs-only secret scan steps from the Hard Eng template "
            "to skip tool setup when only docs change.",
            file=sys.stderr,
        )
        return content
    impact = template[
        template.index("      - name: Find whether") : template.index(setup)
    ]
    scan = template[
        template.index("      - name: Run the secret") : template.index(checks)
    ]
    condition = "        if: steps.impact.outputs.proven != 'true' && steps.impact.outputs.docs_only != 'true'\n"
    content = content.replace(setup, impact + setup)
    return content.replace(checks, scan + checks + condition)


SETUP_BUN_UNCONDITIONAL = re.compile(
    r"(?m)^(      - uses: oven-sh/setup-bun@[^\n]*\n)(        with:\n)"
)


def migrate_proven_fast_path(content: str) -> str:
    """Short-circuit setup-bun and Hard Eng check steps when impact already proved the tree."""
    jobs = JOB_BOUNDARY.split(content)
    updated: list[str] = []
    for job in jobs:
        if "        id: impact\n" in job:
            job = SETUP_BUN_UNCONDITIONAL.sub(
                r"\1        if: steps.impact.outputs.proven != 'true'\n\2", job
            )
            for heading, op in (
                ("      - name: Run the secret scan for docs-only changes\n", "=="),
                ("      - name: Run required checks\n", "!="),
            ):
                job = job.replace(
                    f"{heading}        if: steps.impact.outputs.docs_only {op} 'true'\n",
                    f"{heading}        if: steps.impact.outputs.proven != 'true' && steps.impact.outputs.docs_only {op} 'true'\n",
                )
        updated.append(job)
    return "".join(updated)


def workflow_tools(root: Path, config: GateConfig) -> list[str]:
    tools = list(BOOTSTRAP_TOOLS)
    groups: list[Group] = [
        *config["packages"],
        {"path": ".", "checks": config["shared"]},
    ]
    for package in config["packages"]:
        directory = root / package["path"]
        language = package.get("language")
        if language not in {"python", "javascript", "dart", "deno"}:
            continue
        try:
            manager = dependency_command(directory, language)[0]
        except ValueError:
            if language != "javascript":
                raise
            manager = "bun"
        if manager in {"dart", "flutter", "bun", "poetry", "deno"}:
            specification = (
                bun_specification(root, package, groups)
                if language == "javascript"
                else manager + "@latest"
            )
            if TOOL_SPECIFICATION.fullmatch(specification) is None:
                raise ValueError(
                    "CI SDK specifications must contain a tool and version"
                )
            if specification not in tools:
                tools.append(specification)
    if "flutter@latest" in tools and "dart@latest" in tools:
        tools.remove("dart@latest")
    return tools


def workflow_extra_tools(root: Path, config: GateConfig) -> list[str]:
    """Keep manifest SDKs hidden behind custom command wrappers available."""
    extras: list[str] = []
    for package in config["packages"]:
        inferred = impact_tools(root, [package])
        required = workflow_tools(root, {"packages": [package], "shared": []})
        extras.extend(tool for tool in required if tool not in inferred)
    return list(dict.fromkeys(extras))


def migrate_workflow_sdks(root: Path, config: GateConfig, content: str) -> str:
    """Add SDKs that packages added after CI generation need; keep project tools."""
    required = workflow_tools(root, config)[len(BOOTSTRAP_TOOLS) :]
    if "SDK_TOOLS: ${{ steps.impact.outputs.tools" in content:
        import yaml

        extras = workflow_extra_tools(root, config)
        extra_pattern = r"(?m)^      EXTRA_SDK_TOOLS: (?P<tools>[^\n]+)$"
        match = re.search(extra_pattern, content)
        if extras and match:
            old = yaml.safe_load(match["tools"])
            if isinstance(old, str) and not old.startswith("${{"):
                names = {tool.split("@", 1)[0] for tool in old.split()}
                missing = [
                    tool for tool in extras if tool.split("@", 1)[0] not in names
                ]
                if missing:
                    content = re.sub(
                        extra_pattern,
                        "      EXTRA_SDK_TOOLS: "
                        + json.dumps(" ".join([*old.split(), *missing])),
                        content,
                    )
        fallback = " ".join([*BOOTSTRAP_TOOLS, *required])
        return SDK_TOOLS_ENV_EXPRESSION.sub(
            "SDK_TOOLS: ${{ steps.impact.outputs.tools || '" + fallback + "' }}",
            content,
        )
    match = MISE_INSTALL_EXEC_LINE.search(content)
    if match is None:
        names = set(TOOL_NAME_BEFORE_AT.findall(content))
        missing = [tool for tool in required if tool.split("@")[0] not in names]
        if missing:
            print(
                "CI tools not added: .github/workflows/hard-eng.yml is customised. "
                f"Add {' '.join(missing)} to its mise install and exec tool lists.",
                file=sys.stderr,
            )
        return content
    tools = match["tools"].split()
    names = {tool.split("@")[0] for tool in tools}
    tools += [tool for tool in required if tool.split("@")[0] not in names]
    if any(tool.startswith("flutter@") for tool in tools):
        tools = [tool for tool in tools if not tool.startswith("dart@")]
    if tools == match["tools"].split():
        return content
    updated = match.group(0).replace(match["tools"], " ".join(tools))
    return content.replace(match.group(0), updated, 1)


def _replace_extra_sdk_tools(text: str, extras: list[str]) -> str:
    replacement = "EXTRA_SDK_TOOLS: " + json.dumps(" ".join(extras))
    for placeholder in ('EXTRA_SDK_TOOLS: ""', "EXTRA_SDK_TOOLS: dart@latest"):
        if placeholder in text:
            return text.replace(placeholder, replacement, 1)
    return text


def migrate_affected_tools(
    root: Path, source: Path, config: GateConfig, content: str
) -> str:
    """Replace only the generated SDK/cache blocks; retain declared extra tools."""
    import yaml

    if "SDK_TOOLS: ${{ steps.impact.outputs.tools" in content:
        return content
    try:
        jobs = yaml.safe_load(content).get("jobs", {})
    except (yaml.YAMLError, AttributeError):
        return content
    if (
        not isinstance(jobs, dict)
        or list(jobs) != ["hard-eng"]
        or not isinstance(jobs["hard-eng"], dict)
        or "env" in jobs["hard-eng"]
    ):
        return content
    match = MISE_CHECK_STEP.search(content)
    marker = "      - name: Run required checks\n"
    if match is None or "id: impact" not in content or content.count(marker) != 1:
        return content
    if "        env:\n" not in content.split(marker, 1)[1].split("\n      - ", 1)[0]:
        return content
    template = template_text(source)
    required = workflow_tools(root, config)
    known = {tool.split("@", 1)[0] for tool in required}
    redundant_latest = "bun@latest" not in required and any(
        tool.startswith("bun@") and tool in required for tool in match["tools"].split()
    )
    if any(
        tool.split("@", 1)[0] in known
        and tool not in required
        and not (tool == "bun@latest" and redundant_latest)
        for tool in match["tools"].split()
    ):
        print(
            "Affected SDK setup pending: preserve and review the workflow's custom SDK versions before using dynamic provisioning.",
            file=sys.stderr,
        )
        return content
    extras = [
        tool for tool in match["tools"].split() if tool.split("@", 1)[0] not in known
    ]
    extras = list(dict.fromkeys([*extras, *workflow_extra_tools(root, config)]))
    environment = _replace_extra_sdk_tools(
        template[template.index("    env:\n") : template.index("    steps:\n")],
        extras,
    )
    content = content.replace("    steps:\n", environment + "    steps:\n", 1)
    run = template[template.index("          read -r -a tools") :]
    content = content.replace(match.group(0), run, 1)
    before, checks = content.split(marker, 1)
    sdk = (
        "          SDK_TOOLS: ${{ steps.impact.outputs.tools || '"
        + " ".join(required)
        + "' }}\n"
    )
    checks = checks.replace("        env:\n", "        env:\n" + sdk, 1)
    return migrate_tool_cache(source, before + marker + checks)


def migrate_tool_cache(source: Path, content: str) -> str:
    """Keep installed tools and store data in the template's runner storage."""
    template = template_text(source)
    old = '        run: python3 .hooks/hard-eng.py impact --base "$BASE_SHA" >> "$GITHUB_OUTPUT" || echo docs_only=false >> "$GITHUB_OUTPUT"\n'
    start = template.index("        run: |\n", template.index("id: impact"))
    end = template.index("      - uses: oven-sh/setup-bun@", start)
    return content.replace(old, template[start:end], 1)


IMPACT_BASE = "          BASE_SHA: ${{ inputs.base_sha || github.event.pull_request.base.sha || github.event.before }}\n"
IMPACT_TOKEN = "          GH_TOKEN: ${{ github.token }}\n"


def migrate_impact_token(content: str) -> str:
    """Give the impact step the token it needs to find an already-proven change."""
    start = content.find("        id: impact\n")
    if start < 0:
        return content
    end = content.find("      - ", start)
    end = len(content) if end < 0 else end
    step = content[start:end]
    if IMPACT_TOKEN in step or IMPACT_BASE not in step:
        return content
    step = step.replace(IMPACT_BASE, IMPACT_BASE + IMPACT_TOKEN, 1)
    return content[:start] + step + content[end:]


DOCS_SCAN = "      - name: Run the secret scan for docs-only changes\n"
MISE_TOKEN = "          GITHUB_TOKEN: ${{ github.token }}\n"


def migrate_docs_token(content: str) -> str:
    """mise reads GITHUB_TOKEN, not GH_TOKEN; without it runners hit the anonymous limit."""
    start = content.find(DOCS_SCAN)
    end = content.find("      - ", start + 1)
    step = content[start:end]
    if start < 0 or end < 0 or "GITHUB_TOKEN:" in step or IMPACT_TOKEN not in step:
        return content
    step = step.replace(IMPACT_TOKEN, IMPACT_TOKEN + MISE_TOKEN, 1)
    return content[:start] + step + content[end:]


def drop_tool_cache(content: str) -> str:
    """Remove the generated tool cache; measured restores were no faster than installs."""
    start = content.find("      - name: Cache native tool downloads\n")
    if start < 0:
        return content
    end = content.find("\n      - ", start + 1) + 1 or len(content)
    step = content[start:end]
    if "uses: actions/cache@" not in step or "hard-eng-tools" not in step:
        return content
    return content[:start] + content[end:]


def maintenance_workflows_only(workflows: list[Path]) -> bool:
    """Allow a generated quality owner beside scheduled/manual maintenance jobs."""
    import yaml

    if not workflows:
        return False
    for path in workflows:
        try:
            workflow = yaml.safe_load(path.read_text())
        except yaml.YAMLError:
            return False
        if not isinstance(workflow, dict):
            return False
        triggers = workflow.get("on", workflow.get(True))
        events = (
            {triggers}
            if isinstance(triggers, str)
            else set(triggers)
            if isinstance(triggers, (list, dict))
            and all(isinstance(event, str) for event in triggers)
            else set()
        )
        if not events or not events <= MAINTENANCE_EVENTS:
            return False
        if runs_hard_eng_check(workflow):
            return False
    return True


def runs_hard_eng_check(workflow: object, *, require_base: bool = False) -> bool:
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    if not isinstance(jobs, dict):
        return False
    commands = [
        match[0]
        for job in jobs.values()
        if isinstance(job, dict) and isinstance(job.get("steps"), list)
        for step in job["steps"]
        if isinstance(step, dict) and isinstance(step.get("run"), str)
        for match in HARD_ENG_CHECK_COMMAND.finditer(step["run"].replace("\\\n", " "))
    ]
    return bool(commands) and (
        not require_base or all(BASE_ARGUMENT.search(command) for command in commands)
    )


def report_missing_bun(path: Path) -> None:
    if not BUN_RUNNER_USAGE.search(path.read_text()):
        print(
            f"CI adaptation pending: {path.name} runs Hard Eng without setting up Bun; "
            "add an oven-sh/setup-bun step before the check.",
            file=sys.stderr,
        )


def report_branch_filter(path: Path, triggers: object) -> None:
    """Say when a pull_request branch filter leaves out PRs into other branches."""
    event = triggers.get("pull_request") if isinstance(triggers, dict) else None
    branches = event.get("branches") if isinstance(event, dict) else None
    names = [branches] if isinstance(branches, str) else branches
    if isinstance(names, list) and names and "**" not in names:
        print(
            f"CI adaptation pending: {path.name} runs Hard Eng only for PRs into "
            f"{', '.join(map(str, names))}; a stacked PR into another branch skips "
            "the check. Add '**' to its pull_request branches.",
            file=sys.stderr,
        )


def integrated(workflows: list[Path]) -> bool:
    """Existing CI that already runs the check needs no integration reminder."""
    import yaml

    found, complete = False, True
    for path in workflows:
        try:
            workflow = yaml.safe_load(path.read_text())
            if runs_hard_eng_check(workflow):
                found = True
                report_missing_bun(path)
                triggers = workflow.get("on", workflow.get(True))
                report_branch_filter(path, triggers)
                if (isinstance(triggers, str) and triggers in MAINTENANCE_EVENTS) or (
                    isinstance(triggers, (list, dict))
                    and triggers
                    and set(triggers) <= MAINTENANCE_EVENTS
                ):
                    continue
                if runs_hard_eng_check(workflow, require_base=True):
                    continue
                complete = False
                print(
                    f"CI adaptation pending: {path.name} runs Hard Eng without --base; "
                    "pass the PR/push comparison commit to enable affected checks.",
                    file=sys.stderr,
                )
        except yaml.YAMLError:
            continue
    return found and complete


def setup_installed(
    root: Path, base: str, names: set[str], sources: tuple[Path, Path]
) -> bool:
    """Whether changed setup-owned files are what the release's setup writes from the base."""
    from agent_hooks import HOOK_FILES

    owned = names & {
        ".github/workflows/hard-eng.yml",
        ".gitlab-ci.yml",
        *HOOK_FILES.values(),
    }
    return not owned or setup_written(root, base, owned, sources) == owned


def setup_written(
    root: Path, base: str, names: set[str], sources: tuple[Path, Path]
) -> set[str]:
    """The changed paths the release's setup writes exactly when it updates the base tree."""
    from project_files import keep

    key = ("base_plan", str(root), base, *map(str, sources))
    planned = keep("references", key, lambda: base_plan(root, base, sources))
    return {
        name
        for name in names
        if name in planned
        and (
            not (root / name).exists()
            if planned[name] is None
            else (root / name).is_file() and planned[name] == (root / name).read_text()
        )
    }


def base_plan(
    root: Path, base: str, sources: tuple[Path, Path]
) -> dict[str, str | None]:
    """What the release's setup writes when it updates the tree of the base commit."""
    from hook_chain import own_hooks_env
    from update import update_plan

    with tempfile.TemporaryDirectory(prefix="hard-eng-workflow-check-") as temporary:
        tree = Path(temporary) / "base"
        git = ["git", "-c", "core.hooksPath=/dev/null", "worktree"]
        subprocess.run(
            [*git, "add", "--quiet", "--detach", str(tree), base],
            cwd=root,
            stdout=sys.stderr,
            check=True,
            timeout=120,
        )
        try:
            return update_plan(tree, *sources, own_hooks_env(tree), replace=True)[0]
        finally:
            subprocess.run(
                [*git, "remove", "--force", str(tree)],
                cwd=root,
                check=False,
                timeout=60,
            )


def migrate_project_workflows(
    root: Path, workflows: list[Path], changes: dict[str, str]
) -> None:
    """Project-owned workflows carry copies of the generated tool-directory lines."""
    for path in workflows:
        relative = path.relative_to(root).as_posix()
        if relative != ".github/workflows/hard-eng.yml":
            original = path.read_text()
            moved = migrate_tool_environment(original)
            if moved != original:
                changes[relative] = moved


def configure_ci(
    root: Path, source: Path, config: GateConfig, changes: dict[str, str]
) -> None:
    adapt_ci(root, source, config, changes)
    report_cache_problems(root, changes)


def project_workflows(root: Path) -> list[Path]:
    return [
        path
        for path in (root / ".github/workflows").glob("*")
        if path.is_file()
        and path.suffix in {".yml", ".yaml"}
        and path != root / PR_TEXT
    ]


def adapt_ci(
    root: Path, source: Path, config: GateConfig, changes: dict[str, str]
) -> None:
    from shards import add_fallow_report, split_test_shards

    name = ".github/workflows/hard-eng.yml"
    workflows = project_workflows(root)
    migrate_project_workflows(root, workflows, changes)
    if (root / name).exists():
        original = (root / name).read_text()
        migrated = migrate_bun(
            source,
            migrate_workflow_tools(migrate_workflow_pins(drop_tool_cache(original))),
        )
        migrated = migrate_workflow_sdks(root, config, migrated)
        migrated = migrate_workflow_triggers(
            root, source, migrate_docs_path(source, migrated)
        )
        migrated = migrate_affected_tools(root, source, config, migrated)
        migrated = migrate_docs_token(migrate_impact_token(migrated))
        template = source / TEMPLATE
        migrated = add_fallow_report(
            template.read_text() if template.is_file() else "", migrated
        )
        migrated = migrate_swift_runner(
            config, migrate_runner_variable(migrate_launcher(source, migrated))
        )
        migrated = migrate_tool_environment(
            migrate_bun_version(migrate_proven_fast_path(migrated))
        )
        migrated = split_test_shards(config, migrated)
        if "\n  pull-requests:" not in migrated:
            migrated = migrated.replace(
                OLD_PERMISSIONS, OLD_PERMISSIONS + PERMISSIONS, 1
            )
        migrated = migrated.replace(
            "MISE_MINIMUM_RELEASE_AGE: 0s\n",
            f"MISE_MINIMUM_RELEASE_AGE: {RELEASE_AGE_SECONDS // 86400}d\n",
        )
        for switch in ("MISE_PREFER_OFFLINE", "MISE_USE_VERSIONS_HOST"):
            migrated = migrated.replace(f"{switch}: 'false'\n", f'{switch}: "false"\n')
        if migrated != original:
            changes[name] = migrated
        integrated(workflows)
        return
    if workflows and not maintenance_workflows_only(workflows):
        if integrated(workflows):
            return
        print(
            "Existing CI retained: integrate missing Hard Eng checks into their current jobs and require those results in shipping.checks; do not add a duplicate full pipeline.",
            file=sys.stderr,
        )
        return
    from shipping import load_policy

    policy = load_policy(root, required=False)
    if policy is None:
        print(
            "CI setup pending: add a `shipping` block with the project's checks and a measured ci_seconds budget to hard-eng.gates.json. After it is on the base branch, rerun setup; the update then adds the workflow. The source repository's timeout is not a project budget.",
            file=sys.stderr,
        )
        return
    shipping = config.get("shipping")
    checks = shipping.get("checks") if isinstance(shipping, dict) else None
    if not isinstance(checks, list) or not all(
        isinstance(check, str) for check in checks
    ):
        raise ValueError("Generated CI requires shipping checks in gate configuration")
    if "hard-eng" not in checks:
        checks.append("hard-eng")
    tools = workflow_tools(root, config)
    block, triggers = workflow_triggers(source, policy["base"])
    rendered = _replace_extra_sdk_tools(
        template_text(source), workflow_extra_tools(root, config)
    )
    changes[name] = rendered.replace(
        " || '" + " ".join(BOOTSTRAP_TOOLS) + "'",
        " || '" + " ".join(tools) + "'",
        1,
    ).replace(block, triggers, 1)
    changes[name] = split_test_shards(
        config, workflow_budget(root, migrate_swift_runner(config, changes[name]))
    )


def without_workflow_gates(root: Path, changes: dict[str, str | None]) -> str | None:
    """The planned gates file without the workflow gates the project lacks, while no workflow file exists."""
    planned = changes.get(GATES_FILE)
    workflows = root / ".github/workflows"
    if (
        planned is None
        or not any(name.startswith(".github/workflows/") for name in changes)
        or any(path.is_file() for path in workflows.rglob("*"))
    ):
        return None
    config = json.loads(planned)
    held = {
        gate["name"] for gate in json.loads((root / GATES_FILE).read_text())["shared"]
    }
    config["shared"] = [
        gate
        for gate in config["shared"]
        if gate.get("role") not in {"workflows", "ci-security"} or gate["name"] in held
    ]
    return json_file(root, config)


def add_workflow_checks(config: GateConfig) -> None:
    for role, command in (
        ("workflows", ["actionlint", "-no-color"]),
        (
            "ci-security",
            [
                "zizmor",
                "--strict-collection",
                "--persona=auditor",
                "--format=plain",
                ".",
            ],
        ),
    ):
        if any(
            gate.get("role") == role
            or (gate.get("command") and Path(gate["command"][0]).name == command[0])
            for gate in config["shared"]
        ):
            continue
        config["shared"].append(
            {
                "name": command[0],
                "role": role,
                "parallel": True,
                "command": command,
            }
        )


def require_ci_base(base: str | None, root: Path) -> None:
    if forge.is_gitlab_only():
        return gitlab_ci.require_gitlab_ci_base(base, root)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        gitlab_ci.require_ci_checkout(
            root,
            "GITHUB_SHA",
            "GITHUB_WORKSPACE",
            "GITHUB_REPOSITORY",
            "remove `ref:` from the checkout step and any step that moves HEAD before the check",
        )
    if (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("GITHUB_EVENT_NAME")
        in {"push", "pull_request", "pull_request_target"}
        and (base is None or not base.strip())
    ):
        raise ValueError(
            "GitHub push/PR checks require --base with the comparison commit; "
            "pass github.event.pull_request.base.sha || github.event.before. "
            "Manual full checks may omit --base."
        )


def push_base(root: Path, base: str | None) -> str | None:
    """A force push names a base outside the new history; compare with HEAD's parent."""
    if forge.is_gitlab_only():
        return gitlab_ci.gitlab_push_base(root, base)
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_EVENT_NAME") != "push"
    ):
        return base
    return gitlab_ci.resolve_push_base(root, base)


PR_TEXT = ".github/workflows/pr-text.yml"
GATES_FILE = "hard-eng.gates.json"


def configure_github_ci(
    root: Path, source: Path, config: GateConfig, changes: dict[str, str]
) -> None:
    if forge.detect_forge(root) == "gitlab":
        gitlab_ci.configure_gitlab_ci(root, config, changes)
        return
    workflow = ".github/workflows/hard-eng.yml"
    configure_ci(root, source, config, changes)
    if workflow in changes:
        add_workflow_checks(config)
    if (
        workflow not in changes
        and not (root / workflow).is_file()
        and not project_workflows(root)
    ):
        return
    # This workflow removes the Claude footer that the cloud GitHub proxy adds to PR bodies, and checks the PR text.
    content = (source / PR_TEXT).read_text()
    if not (root / PR_TEXT).is_file() or (root / PR_TEXT).read_text() != content:
        changes[PR_TEXT] = content
