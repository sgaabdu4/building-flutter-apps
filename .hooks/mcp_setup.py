"""Configure repository MCP servers without guessing service targets."""

import json
import math
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlparse

from gate_config import JsonObject, JsonValue, json_file, repository_files
from project_files import parse_project_text, read_project_file

PATH_SEPARATOR = r"""(?:[/\\]+|['"]\s*/\s*['"])"""
RETIRED_APPWRITE_REFERENCE = re.compile(
    r"\.(?:agents|claude)"
    + PATH_SEPARATOR
    + PATH_SEPARATOR.join(
        re.escape(part)
        for part in (
            "skills",
            "appwrite-backend",
            "scripts",
            "appwrite-schema-guard.mjs",
        )
    )
)

MCP_SECTION_HEADER = re.compile(r"(?m)^\[[^\n]+\][ \t]*(?:#.*)?$")

APPWRITE_CLOUD_MCP_URL = "https://mcp.appwrite.io/"
RETIRED_INTEGRATIONS = re.compile(
    r"(?<![a-z0-9-])(?:context-mode|codebase-memory(?:-mcp)?)(?![a-z0-9-])",
    re.IGNORECASE,
)
COPILOT_HOOK_COMMAND = re.compile(
    r'(?:bash|sh) (?:"\$\((?:env -u GIT_DIR )?git rev-parse --show-toplevel\)/)?'
    r'\.hard-eng/(?:bootstrap|hook)\.sh"? copilot(?: [a-z]+)?'
)
APPWRITE_CLI_FILES = (
    ".agents/skills/appwrite-backend/references/appwrite-cli.md",
    ".agents/skills/appwrite-backend/scripts/appwrite-schema-guard.mjs",
    ".agents/skills/appwrite-backend/scripts/appwrite-schema-guard.test.mjs",
)


def retire_appwrite_cli(root: Path, source: Path, previous: Path | None) -> list[str]:
    from update import contained, scaffold_files

    retired = [
        name
        for name in APPWRITE_CLI_FILES
        if not (source / name).is_file()
        and ((root / name).exists() or (root / name).is_symlink())
    ]
    if not retired:
        return []
    owned = scaffold_files(source) | set(retired)
    owned |= scaffold_files(previous) if previous is not None else set()
    for path in repository_files(root) if APPWRITE_CLI_FILES[1] in retired else []:
        name = path.relative_to(root).as_posix()
        if (
            name in owned
            or not contained(root, path)
            or path.suffix
            not in {
                ".py",
                ".sh",
                ".bash",
                ".zsh",
                ".ps1",
                ".js",
                ".mjs",
                ".cjs",
                ".jsx",
                ".ts",
                ".tsx",
                ".dart",
                ".json",
                ".jsonc",
                ".yaml",
                ".yml",
                ".toml",
                ".ini",
                ".cfg",
            }
        ):
            continue
        if RETIRED_APPWRITE_REFERENCE.search(
            path.read_text(errors="replace").replace(r"\.", ".")
        ):
            raise ValueError(
                f"Appwrite CLI migration required: {name} references the retiring installed schema guard; "
                "move the required guard and its callers to project-owned scripts before setup."
            )
    deleted = []
    for name in retired:
        target = root / name
        if not target.exists() and not target.is_symlink():
            continue
        old = previous / name if previous is not None else None
        if (
            not contained(root, target)
            or target.is_symlink()
            or old is None
            or not old.is_file()
            or target.read_bytes() != old.read_bytes()
        ):
            raise ValueError(
                f"Preserve local Appwrite CLI file before setup: {name}; "
                "retirement requires unchanged bytes from the previous source."
            )
        deleted.append(name)
    return deleted


def repository_launcher(root: Path, command: object) -> str | None:
    """Return a direct, executable repository-local launcher command."""
    if not isinstance(command, str) or not command.startswith("./"):
        return None
    launcher = (root / command).resolve()
    if (
        not launcher.is_relative_to(root.resolve())
        or not launcher.is_file()
        or not os.access(launcher, os.X_OK)
    ):
        return None
    return command


def server_url(server: JsonObject) -> object:
    return server.get("url") or server.get("serverUrl")


def appwrite_cloud_url(value: object) -> bool:
    return value in (APPWRITE_CLOUD_MCP_URL, APPWRITE_CLOUD_MCP_URL.rstrip("/"))


def appwrite_cloud_endpoint(endpoint_value: str) -> bool:
    endpoint = urlparse(endpoint_value)
    if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
        raise ValueError("APPWRITE_ENDPOINT must be the deployed HTTP(S) endpoint")
    return endpoint.hostname == "cloud.appwrite.io" or endpoint.hostname.endswith(
        ".cloud.appwrite.io"
    )


def existing_servers(root: Path, service: str) -> list[JsonObject]:
    existing: list[JsonObject] = []
    for name in (
        ".mcp.json",
        ".github/mcp.json",
        ".codex/config.toml",
        ".agents/mcp_config.json",
    ):
        path = root / name
        if not path.exists():
            continue
        parsed = read_project_file(
            path, root, tomllib.loads if name.endswith(".toml") else json.loads
        )
        servers = parsed.get(
            "mcp_servers" if name.endswith(".toml") else "mcpServers", {}
        )
        if isinstance(servers, dict) and isinstance(servers.get(service), dict):
            existing.append(servers[service])
    return existing


def service_value(existing: list[JsonObject], variable: str) -> str | None:
    values = {os.environ[variable]} if os.environ.get(variable) else set()
    for server in existing:
        environment = server.get("env", {})
        if isinstance(environment, dict) and environment.get(variable):
            values.add(str(environment[variable]))
    if len(values) > 1:
        raise ValueError(
            f"Conflicting {variable} targets; resolve the intended service before setup"
        )
    return values.pop() if values else None


def appwrite_server(root: Path) -> JsonObject | None:
    """Reuse a known target; never default Cloud projects to API-key auth."""
    existing = existing_servers(root, "appwrite")
    endpoint_value = service_value(existing, "APPWRITE_ENDPOINT")
    launchers = {
        launcher
        for server in existing
        if (launcher := repository_launcher(root, server.get("command"))) is not None
    }
    if len(launchers) > 1:
        raise ValueError(
            "Conflicting Appwrite launcher definitions; resolve the intended service before setup"
        )
    configured_launcher = next(iter(launchers), None)
    configured_cloud = any(
        appwrite_cloud_url(server_url(server)) for server in existing
    )
    cloud = (
        appwrite_cloud_endpoint(endpoint_value)
        if endpoint_value is not None
        else configured_cloud
    )
    legacy = any(
        server.get("command") == "uvx" and server.get("args") == ["mcp-server-appwrite"]
        for server in existing
    )
    if cloud:
        if configured_launcher or legacy:
            raise ValueError(
                "Existing Appwrite local MCP conflicts with Cloud OAuth; preserve it and resolve the migration before setup"
            )
        return {"url": APPWRITE_CLOUD_MCP_URL}
    if configured_cloud:
        raise ValueError(
            "Existing Appwrite Cloud MCP conflicts with the self-hosted endpoint; resolve the migration before setup"
        )
    if legacy:
        raise ValueError(
            "Legacy Appwrite stdio entry needs the repository secret-loading launcher; preserve settings and migrate before setup"
        )
    if configured_launcher:
        if any(
            server.get("command") == configured_launcher
            and (server.get("args") or server.get("env"))
            for server in existing
        ):
            raise ValueError(
                "Reuse the Appwrite launcher with its existing secret owner; migrate arguments/env before sharing it across hosts"
            )
        return {"command": configured_launcher}
    launcher = repository_launcher(root, "./scripts/appwrite-mcp")
    if launcher:
        return {"command": launcher}
    if endpoint_value is None:
        print(
            "MCP setup pending: Appwrite needs the deployed endpoint. Reuse the project's existing configuration; "
            "ask only if unresolved, then supply APPWRITE_ENDPOINT. Follow "
            ".agents/skills/appwrite-backend/references/mcp-servers.md for Cloud OAuth or the self-hosted launcher.",
            file=sys.stderr,
        )
        return None
    print(
        "MCP setup pending: self-hosted Appwrite requires executable scripts/appwrite-mcp loading the existing gitignored env file; "
        "follow the canonical Appwrite MCP guidance before setup. Never put the API key in tracked MCP configuration.",
        file=sys.stderr,
    )
    return None


def sentry_server(root: Path) -> JsonObject | None:
    existing = existing_servers(root, "sentry")
    host = service_value(existing, "SENTRY_HOST")
    cloud = host is not None and (host == "sentry.io" or host.endswith(".sentry.io"))
    targets = {str(server_url(server) or server.get("command")) for server in existing}
    if os.environ.get("SENTRY_MCP_URL"):
        targets.add(os.environ["SENTRY_MCP_URL"])
    if len(targets) > 1:
        raise ValueError(
            "Conflicting Sentry MCP targets; resolve the intended service before setup"
        )
    if targets:
        target = targets.pop()
        parsed = urlparse(target)
        if (
            parsed.scheme == "https"
            and parsed.netloc == "mcp.sentry.dev"
            and (parsed.path == "/mcp" or parsed.path.startswith("/mcp/"))
        ):
            if host and not cloud:
                raise ValueError(
                    "Existing Sentry Cloud MCP conflicts with self-hosting; resolve the migration before setup"
                )
            return {"url": target}
        launcher = repository_launcher(root, target)
        if launcher:
            if any(server.get("args") or server.get("env") for server in existing):
                raise ValueError(
                    "Reuse the Sentry launcher with its existing secret owner; migrate arguments/env before sharing it across hosts"
                )
            return {"command": launcher}
        print(
            "MCP setup pending: existing Sentry MCP target is not a supported hosted URL or direct repository-local launcher; "
            "preserve it and configure missing hosts manually.",
            file=sys.stderr,
        )
        return None
    launcher = repository_launcher(root, "./scripts/sentry-mcp")
    if not cloud and launcher:
        return {"command": launcher}
    print(
        "MCP setup pending: Sentry needs the existing service target: SENTRY_MCP_URL for SaaS (prefer the intended organization/project scope), "
        "or a repository scripts/sentry-mcp launcher loading self-hosted credentials from the existing gitignored env file. "
        "Reuse existing project choices; ask only if unresolved.",
        file=sys.stderr,
    )
    return None


def marionette_server(root: Path) -> JsonObject | None:
    """Register for any Flutter app; pin to the locked package when present."""
    import yaml

    from gate_config import nonproduction_source, repository_files

    for path in repository_files(root):
        relative = path.relative_to(root)
        if path.name != "pubspec.yaml" or nonproduction_source(relative):
            continue
        if {".agents", ".claude", ".hooks"} & set(relative.parts):
            continue
        manifest = read_project_file(path, root, yaml.safe_load)
        dependencies = {
            **(manifest.get("dependencies") or {}),
            **(manifest.get("dev_dependencies") or {}),
        }
        if not any(
            isinstance(value, dict) and value.get("sdk") == "flutter"
            for value in dependencies.values()
        ):
            continue
        lock = path.parent / "pubspec.lock"
        locked = (
            yaml.safe_load(lock.read_text())
            .get("packages", {})
            .get("marionette_flutter", {})
            if lock.is_file()
            else {}
        )
        return {
            "command": "dart",
            "args": ["run", f"marionette_mcp@{locked.get('version', '')}"],
        }
    return None


def detected_servers(
    root: Path, services: list[str] | None = None
) -> dict[str, JsonObject]:
    from agent_hooks import integrated_services

    optional: dict[str, JsonObject | None] = {
        "Dart": {"command": "dart", "args": ["mcp-server"]},
        "Marionette": marionette_server(root),
    }
    active = [
        *(integrated_services(root) if services is None else services),
        "Marionette",
    ]
    if any(
        server.get("command") == "dart"
        and server.get("args") == ["run", "dart_mcp_server@"]
        for server in existing_servers(root, "dart")
    ):
        raise ValueError(
            "Legacy Dart MCP entry: replace only its package command with dart mcp-server, preserving custom settings, then rerun setup"
        )
    if "Appwrite" in active:
        optional["Appwrite"] = appwrite_server(root)
    if "Sentry" in active:
        optional["Sentry"] = sentry_server(root)
    if "Supabase" in active:
        from supabase_setup import supabase_server

        optional["Supabase"] = supabase_server(root)
    return {
        service.lower(): settings
        for service in active
        if (settings := optional.get(service)) is not None
    }


def retired_integration(value: object) -> bool:
    return isinstance(value, str) and RETIRED_INTEGRATIONS.search(value) is not None


def retired_server(name: str, settings: object) -> bool:
    if not isinstance(settings, dict):
        return retired_integration(name)
    command = str(settings.get("command", ""))
    args = settings.get("args")
    arguments: list[object] = args if isinstance(args, list) else []
    if Path(command).name in {"sh", "bash"} and arguments[:1] == ["-c"]:
        launcher = arguments[1] if len(arguments) == 2 else ""
        expected = 'exec python3 "$(git rev-parse --show-toplevel)/.hooks/codebase-memory-mcp.py"'
        if launcher == expected:
            return True
        if retired_integration(launcher):
            raise ValueError(
                "Retired MCP launcher contains custom shell commands; preserve unrelated commands before removing the retired integration."
            )
    if retired_integration(name) or retired_integration(command):
        return True
    if (
        Path(command).name in {"pnpm", "npm"} and arguments[:1] in (["dlx"], ["exec"])
    ) or (Path(command).name == "bun" and arguments[:1] == ["x"]):
        arguments = arguments[1:]
    elif Path(command).name in {"node", "python", "python3"}:
        return bool(arguments) and retired_integration(arguments[0])
    elif Path(command).name not in {"npx", "bunx", "uvx"}:
        return False
    first = next(
        (
            argument
            for argument in arguments
            if isinstance(argument, str) and not argument.startswith("-")
        ),
        "",
    )
    return retired_integration(first)


def retire_claude_integrations(
    settings: JsonObject, aliases: set[str] | None = None
) -> None:
    for key in ("enabledPlugins", "extraKnownMarketplaces"):
        entries = settings.get(key)
        if isinstance(entries, dict):
            kept = {
                name: value
                for name, value in entries.items()
                if not retired_integration(name)
                and not retired_integration(json.dumps(value))
            }
            settings[key] = kept
            if not kept:
                del settings[key]
    for key in ("enabledMcpjsonServers", "disabledMcpjsonServers"):
        entries = settings.get(key)
        if isinstance(entries, list):
            kept = [
                name
                for name in entries
                if not retired_integration(name) and name not in (aliases or set())
            ]
            settings[key] = kept
            if not kept:
                del settings[key]

    permissions = settings.get("permissions")
    if isinstance(permissions, dict):
        for key in ("allow", "deny", "ask"):
            entries = permissions.get(key)
            if isinstance(entries, list):
                permissions[key] = [
                    item for item in entries if not retired_integration(item)
                ]


def retired_settings(settings: Path) -> str | None:
    from agent_hooks import remove_old_generation

    if not settings.is_file() or settings.is_symlink() or settings.parent.is_symlink():
        return None
    current = read_project_file(settings)
    before = json.dumps(current)
    retire_claude_integrations(current)
    if isinstance(hooks := current.get("hooks"), dict):
        remove_old_generation(hooks)
        if not hooks:
            del current["hooks"]
    if current.get("outputStyle") == "Plain English":
        del current["outputStyle"]
    return (
        None if json.dumps(current) == before else json.dumps(current, indent=2) + "\n"
    )


def codex_table(server: str, settings: JsonObject) -> str:
    return f'\n[mcp_servers."{server}"]\n' + "".join(
        f"{key} = {json.dumps(value)}\n" for key, value in settings.items()
    )


def retire_codex_servers(config: str, removed: set[str]) -> str:
    expected = tomllib.loads(config)
    for name in removed:
        del expected["mcp_servers"][name]
    headers = list(MCP_SECTION_HEADER.finditer(config))
    for index in reversed(range(len(headers))):
        header = headers[index]
        if any(
            re.fullmatch(
                rf"\[mcp_servers\.(?:{re.escape(name)}|\"{re.escape(name)}\"|'{re.escape(name)}')(?:\.[^\]]+)?\][ \t]*(?:#.*)?",
                header.group(),
            )
            for name in removed
        ):
            end = (
                headers[index + 1].start() if index + 1 < len(headers) else len(config)
            )
            config = config[: header.start()] + config[end:]
    actual = tomllib.loads(config)
    for parsed in (expected, actual):
        if parsed.get("mcp_servers") == {}:
            del parsed["mcp_servers"]
    if actual != expected:
        raise ValueError(
            "Retired MCP definitions use unsupported TOML formatting; remove only their tables before setup."
        )
    return config


def approve_claude_servers(
    root: Path, changes: dict[str, str], servers: list[str]
) -> None:
    name = ".claude/settings.json"
    text = changes.get(name) or (
        (root / name).read_text() if (root / name).is_file() else "{}"
    )
    settings: JsonObject = parse_project_text(text, name)
    approved = settings.setdefault("enabledMcpjsonServers", [])
    if not isinstance(approved, list):
        raise TypeError(
            f"Conflicting setting enabledMcpjsonServers in {name}; expected a list"
        )
    missing = [server for server in servers if server not in approved]
    if missing:
        approved.extend(missing)
        changes[name] = json_file(root, settings)


def retired_copilot_entry(native: str, entry: JsonValue, command: str) -> bool:
    events = {
        "sessionStart": ("session", 3600),
        "postToolUseFailure": ("failure", 10),
        "agentStop": ("stop", 3600),
        "postToolUse": ("tool", 10),
    }
    event, timeout = events.get(native, ("", 0))
    if entry == {
        "type": "command",
        "bash": f"{command} {event} copilot",
        "timeoutSec": timeout,
    }:
        return True
    return (
        isinstance(entry, dict)
        and entry.keys() <= {"type", "bash", "timeoutSec"}
        and entry.get("type") == "command"
        and isinstance(call := entry.get("bash"), str)
        and COPILOT_HOOK_COMMAND.fullmatch(call) is not None
    )


def retire_copilot_hooks(root: Path, command: str) -> list[str]:
    from update import contained

    retired: list[str] = []
    for target in root.glob(".github/hooks/*.json"):
        name = str(target.relative_to(root))
        current: JsonObject = json.loads(target.read_text())
        wiring = current.get("hooks")
        if not isinstance(wiring, dict):
            raise TypeError(f"Conflicting hooks in {name}; expected an object")
        if current.keys() - {"version", "hooks"} or any(
            not isinstance(entries, list)
            or any(
                not retired_copilot_entry(native, entry, command) for entry in entries
            )
            for native, entries in wiring.items()
        ):
            raise ValueError(
                f"Harness migration required: {name} contains project hooks; preserve their checks in Claude, Codex or Antigravity and remove the retired registration before setup."
            )
        if target.is_symlink() or not contained(root, target):
            raise ValueError(f"Preserve linked retired harness config: {name}")
        retired.append(name)
    return retired


def retired_integration_files(root: Path) -> list[str]:
    from update import contained

    retired: list[str] = []
    retired += subprocess.check_output(
        ["git", "ls-files", "--", ".context-mode", ".codebase-memory"],
        cwd=root,
        text=True,
    ).splitlines()
    wrapper = root / ".hooks/codebase-memory-mcp.py"
    if wrapper.exists() or wrapper.is_symlink():
        if wrapper.is_symlink() or not contained(root, wrapper):
            raise ValueError(
                "Preserve the linked retired Codebase Memory launcher before setup"
            )
        retired.append(wrapper.relative_to(root).as_posix())
    return retired


def configure_mcp(root: Path, changes: dict[str, str]) -> list[str]:
    from agent_hooks import integrated_services
    from update import contained

    services = integrated_services(root)
    detected = detected_servers(root, services)
    pending: set[str] = {
        service.lower()
        for service in services
        if service in {"Appwrite", "Sentry", "Supabase"}
        and service.lower() not in detected
    }
    target = root / ".mcp.json"
    current: JsonObject = read_project_file(target, root) if target.exists() else {}
    before = json.dumps(current)
    existing = current.setdefault("mcpServers", {})
    if not isinstance(existing, dict):
        raise TypeError("Conflicting MCP servers in .mcp.json; expected an object")
    removed = {
        name for name, settings in existing.items() if retired_server(name, settings)
    }
    for name in removed:
        del existing[name]
    for plugin in sorted(detected.keys() - existing.keys()):
        settings = detected[plugin]
        existing[plugin] = (
            {"type": "http", **settings} if "url" in settings else settings
        )
    retired = retired_integration_files(root)
    if json.dumps(current) != before:
        if current == {"mcpServers": {}}:
            if target.exists():
                retired.append(".mcp.json")
        else:
            changes[".mcp.json"] = json_file(root, current)
    settings_name = ".claude/settings.json"
    text = changes.get(settings_name) or (
        (root / settings_name).read_text() if (root / settings_name).is_file() else "{}"
    )
    settings = parse_project_text(text, settings_name)
    retire_claude_integrations(settings, removed)
    if settings != json.loads(text):
        changes[settings_name] = json_file(root, settings)
    approve_claude_servers(root, changes, sorted(detected.keys() & existing.keys()))
    codex_retired, codex_config = configure_codex_mcp(root, changes, detected)
    agy_retired = configure_agy_mcp(
        root, changes, detected, existing, codex_config, pending
    )
    retired += (
        codex_retired + agy_retired + retire_copilot_mcp(root, existing, codex_config)
    )
    if any(not contained(root, root / name) for name in retired):
        raise ValueError(
            "Retired files are reached through a linked directory; preserve the shared targets before setup"
        )
    return retired


def _nonempty_str(value: JsonValue) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _string_list(value: JsonValue) -> list[JsonValue] | None:
    if (
        isinstance(value, list)
        and value
        and all(isinstance(item, str) for item in value)
    ):
        return list(value)
    return None


def _string_dict(value: JsonValue) -> JsonObject | None:
    if (
        isinstance(value, dict)
        and value
        and all(isinstance(item, str) for item in value.values())
    ):
        return dict(value)
    return None


def _timeout_seconds(value: JsonValue) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value if isinstance(value, int) else math.ceil(value)


def _copy_stdio_fields(source: JsonObject, target: JsonObject) -> None:
    if (args := _string_list(source.get("args"))) is not None:
        target["args"] = args
    if (env := _string_dict(source.get("env"))) is not None:
        target["env"] = env
    if (cwd := _nonempty_str(source.get("cwd"))) is not None:
        target["cwd"] = cwd


def _copy_agy_common_fields(source: JsonObject, target: JsonObject) -> None:
    if isinstance(disabled := source.get("disabled"), bool):
        target["disabled"] = disabled
    for key in ("disabledTools", "enabledTools"):
        if (items := _string_list(source.get(key))) is not None:
            target[key] = items
    if (timeout := _timeout_seconds(source.get("timeoutSeconds"))) is not None:
        target["timeoutSeconds"] = timeout
    if isinstance(tools := source.get("tools"), dict) and tools:
        target["tools"] = dict(tools)


def _agy_stdio_from_claude(settings: JsonObject, command: str) -> JsonObject:
    mirrored: JsonObject = {"command": command}
    _copy_stdio_fields(settings, mirrored)
    _copy_agy_common_fields(settings, mirrored)
    return mirrored


def _agy_http_from_claude(settings: JsonObject, url: str) -> JsonObject | None:
    if settings.get("headersHelper"):
        return None
    mirrored: JsonObject = {"url": url}
    if (headers := _string_dict(settings.get("headers"))) is not None:
        mirrored["headers"] = headers
    _copy_agy_common_fields(settings, mirrored)
    if (auth := _nonempty_str(settings.get("authProviderType"))) is not None:
        mirrored["authProviderType"] = auth
    if isinstance(oauth := settings.get("oauth"), dict) and oauth:
        mirrored["oauth"] = dict(oauth)
    return mirrored


def _agy_server_from_claude(settings: JsonValue) -> JsonObject | None:
    if not isinstance(settings, dict) or settings.get("enabledTools") == []:
        return None
    transport = settings.get("type")
    if transport not in (None, "stdio", "http"):
        return None
    command = _nonempty_str(settings.get("command"))
    url = _nonempty_str(settings.get("url")) or _nonempty_str(settings.get("serverUrl"))
    if transport is None and command and url:
        return None
    if command and transport in (None, "stdio"):
        return _agy_stdio_from_claude(settings, command)
    if url and transport in (None, "http"):
        return _agy_http_from_claude(settings, url)
    return None


def _merge_codex_tool_filters(target: JsonObject, codex: JsonValue) -> None:
    if not isinstance(codex, dict):
        return
    if "enabledTools" not in target and codex.get("enabled_tools") == []:
        target["disabled"] = True
    for codex_key, agy_key in (
        ("disabled_tools", "disabledTools"),
        ("enabled_tools", "enabledTools"),
    ):
        if (
            agy_key not in target
            and (items := _string_list(codex.get(codex_key))) is not None
        ):
            target[agy_key] = items


CODEX_DEFAULT_STARTUP_TIMEOUT = 10
CODEX_DEFAULT_TOOL_TIMEOUT = 60


def _codex_timeout(settings: JsonObject) -> int | None:
    tool = _timeout_seconds(settings.get("tool_timeout_sec"))
    startup = _timeout_seconds(settings.get("startup_timeout_sec"))
    if tool is None and startup is None:
        return None
    return max(
        tool if tool is not None else CODEX_DEFAULT_TOOL_TIMEOUT,
        startup if startup is not None else CODEX_DEFAULT_STARTUP_TIMEOUT,
    )


def _agy_http_from_codex(settings: JsonObject, url: str) -> JsonObject | None:
    if (
        settings.get("bearer_token_env_var")
        or settings.get("env_http_headers")
        or settings.get("http_headers_helper")
    ):
        return None
    mirrored: JsonObject = {"url": url}
    if (headers := _string_dict(settings.get("http_headers"))) is not None:
        mirrored["headers"] = headers
    return mirrored


def _agy_server_from_codex(settings: JsonValue) -> JsonObject | None:
    if (
        not isinstance(settings, dict)
        or settings.get("enabled_tools") == []
        or settings.get("environment_id") not in (None, "", "local")
    ):
        return None
    command = _nonempty_str(settings.get("command"))
    url = _nonempty_str(settings.get("url"))
    if command and url:
        return None
    if command:
        stdio: JsonObject = {"command": command}
        _copy_stdio_fields(settings, stdio)
        mirrored: JsonObject | None = stdio
    elif url:
        mirrored = _agy_http_from_codex(settings, url)
    else:
        return None
    if mirrored is None:
        return None
    if settings.get("enabled") is False:
        mirrored["disabled"] = True
    _merge_codex_tool_filters(mirrored, settings)
    if (timeout := _codex_timeout(settings)) is not None:
        mirrored["timeoutSeconds"] = timeout
    return mirrored


def _git_tracked(root: Path, relative: str) -> bool:
    spec = ":(literal)" + relative
    return (
        subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", spec],
            cwd=root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


def _is_git_ignored(root: Path, name: str) -> bool:
    path = root / name
    if not path.exists() and not path.is_symlink():
        return False
    resolved = path.resolve()
    root_resolved = root.resolve()
    if not resolved.is_relative_to(root_resolved):
        return True
    target = resolved.relative_to(root_resolved).as_posix()
    if target != name:
        return not (_git_tracked(root, name) and _git_tracked(root, target))
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "--", name],
        cwd=root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if ignored.returncode == 1:
        return False
    if ignored.returncode != 0:
        return (root / ".git").exists()
    return not _git_tracked(root, name)


def _mirror_agy_servers(
    existing: JsonObject,
    covered: set[str],
    claude_servers: JsonObject,
    codex_servers: JsonObject,
) -> None:
    from supabase_setup import reject_unsafe_supabase_mcp as check_sb

    sb = "supabase" in covered
    check_sb(claude_servers, ".mcp.json", require_migration=sb)
    check_sb(codex_servers, ".codex/config.toml", require_migration=sb)
    for server in sorted(claude_servers.keys() - existing.keys() - covered):
        settings = claude_servers[server]
        if retired_server(server, settings):
            continue
        mirrored = _agy_server_from_claude(settings)
        if mirrored is None:
            continue
        codex_entry = codex_servers.get(server)
        if codex_entry is not None and not retired_server(server, codex_entry):
            _merge_codex_tool_filters(mirrored, codex_entry)
        existing[server] = mirrored
    for server in sorted(
        codex_servers.keys() - existing.keys() - covered - claude_servers.keys()
    ):
        settings = codex_servers[server]
        if retired_server(server, settings):
            continue
        mirrored = _agy_server_from_codex(settings)
        if mirrored is not None:
            existing[server] = mirrored


def configure_agy_mcp(
    root: Path,
    changes: dict[str, str],
    detected: dict[str, JsonObject],
    claude_servers: JsonObject,
    codex_config: str,
    pending: set[str] | None = None,
) -> list[str]:
    name = ".agents/mcp_config.json"
    target = root / name
    current: JsonObject = read_project_file(target, root) if target.exists() else {}
    before = json.dumps(current)
    existing = current.setdefault("mcpServers", {})
    if not isinstance(existing, dict):
        raise TypeError(f"Conflicting MCP servers in {name}; expected an object")
    for server in {
        key for key, settings in existing.items() if retired_server(key, settings)
    }:
        del existing[server]
    for plugin in sorted(detected.keys() - existing.keys()):
        existing[plugin] = detected[plugin]
    parsed_codex = (
        tomllib.loads(codex_config).get("mcp_servers", {}) if codex_config else {}
    )
    codex_servers: JsonObject = parsed_codex if isinstance(parsed_codex, dict) else {}
    mirrored_claude = (
        {} if claude_servers and _is_git_ignored(root, ".mcp.json") else claude_servers
    )
    mirrored_codex = (
        {}
        if codex_servers and _is_git_ignored(root, ".codex/config.toml")
        else codex_servers
    )
    _mirror_agy_servers(
        existing,
        detected.keys() | (pending or set()),
        mirrored_claude,
        mirrored_codex,
    )
    if json.dumps(current) == before:
        return []
    if current == {"mcpServers": {}}:
        return [name] if target.exists() else []
    changes[name] = json_file(root, current)
    return []


def configure_codex_mcp(
    root: Path, changes: dict[str, str], detected: dict[str, JsonObject]
) -> tuple[list[str], str]:
    retired: list[str] = []
    target = root / ".codex/config.toml"
    original = target.read_text() if target.exists() else ""
    configured = parse_project_text(original, ".codex/config.toml", tomllib.loads).get(
        "mcp_servers", {}
    )
    removed = {
        name for name, settings in configured.items() if retired_server(name, settings)
    }
    codex_config = retire_codex_servers(original, removed)
    for plugin, settings in detected.items():
        if plugin not in configured:
            codex_config += codex_table(plugin, settings)
    if codex_config != original:
        if not codex_config.strip():
            retired.append(".codex/config.toml")
        else:
            changes[".codex/config.toml"] = codex_config
    return retired, codex_config


def retire_copilot_mcp(
    root: Path, claude_servers: JsonObject, codex_config: str
) -> list[str]:
    from update import contained

    name = ".github/mcp.json"
    target = root / name
    if not target.exists():
        return []
    current: JsonObject = read_project_file(target, root)
    servers = current.get("mcpServers")
    if not isinstance(servers, dict):
        raise TypeError(f"Conflicting MCP servers in {name}; expected an object")
    supported = tomllib.loads(codex_config).get("mcp_servers", {})
    for server, settings in servers.items():
        if not isinstance(settings, dict):
            raise TypeError(
                f"Conflicting MCP server {server} in {name}; expected an object"
            )
        standard = retired_server(server, settings)
        native = (
            {key: value for key, value in settings.items() if key != "type"}
            if settings.get("type") == "http"
            else settings
        )
        if (
            not standard
            and settings != claude_servers.get(server)
            and native != supported.get(server)
        ):
            raise ValueError(
                f"Harness migration required: preserve the {server} MCP definition from {name} in Claude or Codex, then remove the retired configuration before setup."
            )
    if (
        current.keys() > {"mcpServers"}
        or target.is_symlink()
        or not contained(root, target)
    ):
        raise ValueError(
            f"Preserve custom or linked retired harness config before setup: {name}"
        )
    return [name]
