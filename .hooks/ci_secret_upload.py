"""Refuse a CI job that keeps browser test output after a failure while it reads a secret, in a GitHub workflow or a GitLab pipeline."""

import re
from collections.abc import Iterable

SECRET_UPLOAD_HEADER = (
    "CI secret upload: A job that reads a secret must not upload browser test output "
    "(test results, reports, traces, screenshots, videos) when it fails or always runs, "
    "because that output can hold the secret. Remove the upload, or move the steps "
    "that read the secret to a job that uploads nothing. The rule reads literal upload "
    "paths only: a whole-workspace path counts, and a path from env, an input or a "
    "GitLab artifacts exclude is not read. A one-command assignment such as `NAME=value cmd` is read as if it set the name for the rest of the script."
)
BROWSER_OUTPUT = (
    "test-results",
    "playwright-report",
    "blob-report",
    "traces",
    "trace.zip",
    "screenshots",
    "videos",
)
WORKSPACE = r"\.|\./|\$\{\{\s*github\.workspace\s*\}\}"
WHOLE_WORKSPACE = re.compile(WORKSPACE)
WORKSPACE_LINE = re.compile(rf"(?m)^[\s-]*(?:path:\s*)?['\"]?(?:{WORKSPACE})['\"]?\s*$")
AFTER_FAILURE = {
    "failure()": True,
    "always()": True,
    "success()": False,
    "cancelled()": False,
}
STATUS_NAMES = "success|failure|always|cancelled"
STATUS_CALL = re.compile(rf"\b(?:{STATUS_NAMES})\(\)")
STATUS_COMPARISON = re.compile(
    rf"({STATUS_NAMES})\(\)(==|!=)(true|false)|(true|false)(==|!=)({STATUS_NAMES})\(\)"
)
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
SECRET_READ = re.compile(
    r"\bsecrets\.([A-Za-z_][\w-]*)"
    r"|\bsecrets\[\s*['\"]([^'\"]+)['\"]\s*\]"
    r"|\bsecrets\s*(\[)",
    re.IGNORECASE,
)
ALL_SECRETS = re.compile(r"toJSON\(\s*secrets\s*\)", re.IGNORECASE)
ASSIGNED = re.compile(
    r"(?:^|[\s;&|(])(?:export\s+|local\s+)?([A-Za-z_]\w*)=(\S*)", re.MULTILINE
)
LOOP_VARIABLE = re.compile(r"\bfor\s+([A-Za-z_]\w*)\s+in\b")
VARIABLE_READ = re.compile(r"\$(?:\{[#!]?([A-Za-z_]\w*)|([A-Za-z_]\w*))")
PREDEFINED_VARIABLES = frozenset(
    {
        "CHAT_CHANNEL",
        "CHAT_INPUT",
        "CHAT_USER_ID",
        "CI",
        "CI_API_GRAPHQL_URL",
        "CI_API_V4_URL",
        "CI_BUILDS_DIR",
        "CI_BUILD_NETWORK_NAME",
        "CI_COMMIT_AUTHOR",
        "CI_COMMIT_BEFORE_SHA",
        "CI_COMMIT_BRANCH",
        "CI_COMMIT_DEFAULT_BRANCH_BASE_SHA",
        "CI_COMMIT_DESCRIPTION",
        "CI_COMMIT_MESSAGE",
        "CI_COMMIT_MESSAGE_IS_TRUNCATED",
        "CI_COMMIT_REF_NAME",
        "CI_COMMIT_REF_PROTECTED",
        "CI_COMMIT_REF_SLUG",
        "CI_COMMIT_SHA",
        "CI_COMMIT_SHORT_SHA",
        "CI_COMMIT_TAG",
        "CI_COMMIT_TAG_MESSAGE",
        "CI_COMMIT_TIMESTAMP",
        "CI_COMMIT_TITLE",
        "CI_COMMIT_USER_LOGIN",
        "CI_CONCURRENT_ID",
        "CI_CONCURRENT_PROJECT_ID",
        "CI_CONFIG_PATH",
        "CI_CONFIG_REF_URI",
        "CI_DEBUG_SERVICES",
        "CI_DEBUG_TRACE",
        "CI_DEFAULT_BRANCH",
        "CI_DEFAULT_BRANCH_SLUG",
        "CI_DEPENDENCY_PROXY_DIRECT_GROUP_IMAGE_PREFIX",
        "CI_DEPENDENCY_PROXY_GROUP_IMAGE_PREFIX",
        "CI_DEPENDENCY_PROXY_SERVER",
        "CI_DEPENDENCY_PROXY_USER",
        "CI_DEPLOY_FREEZE",
        "CI_DEPLOY_USER",
        "CI_DISPOSABLE_ENVIRONMENT",
        "CI_ENVIRONMENT_ACTION",
        "CI_ENVIRONMENT_ID",
        "CI_ENVIRONMENT_NAME",
        "CI_ENVIRONMENT_SLUG",
        "CI_ENVIRONMENT_TIER",
        "CI_ENVIRONMENT_URL",
        "CI_EXTERNAL_PULL_REQUEST_IID",
        "CI_EXTERNAL_PULL_REQUEST_SOURCE_BRANCH_NAME",
        "CI_EXTERNAL_PULL_REQUEST_SOURCE_BRANCH_SHA",
        "CI_EXTERNAL_PULL_REQUEST_SOURCE_REPOSITORY",
        "CI_EXTERNAL_PULL_REQUEST_TARGET_BRANCH_NAME",
        "CI_EXTERNAL_PULL_REQUEST_TARGET_BRANCH_SHA",
        "CI_EXTERNAL_PULL_REQUEST_TARGET_REPOSITORY",
        "CI_GITLAB_FIPS_MODE",
        "CI_HAS_OPEN_REQUIREMENTS",
        "CI_JOB_GROUP_NAME",
        "CI_JOB_ID",
        "CI_JOB_IMAGE",
        "CI_JOB_MANUAL",
        "CI_JOB_NAME",
        "CI_JOB_NAME_SLUG",
        "CI_JOB_RETRY_COUNT",
        "CI_JOB_STAGE",
        "CI_JOB_STARTED_AT",
        "CI_JOB_STARTED_AT_SLUG",
        "CI_JOB_STATUS",
        "CI_JOB_TAGS",
        "CI_JOB_TIMEOUT",
        "CI_JOB_URL",
        "CI_KUBERNETES_ACTIVE",
        "CI_MERGE_REQUEST_APPROVED",
        "CI_MERGE_REQUEST_ASSIGNEES",
        "CI_MERGE_REQUEST_DESCRIPTION",
        "CI_MERGE_REQUEST_DESCRIPTION_IS_TRUNCATED",
        "CI_MERGE_REQUEST_DIFF_BASE_SHA",
        "CI_MERGE_REQUEST_DIFF_ID",
        "CI_MERGE_REQUEST_DRAFT",
        "CI_MERGE_REQUEST_EVENT_TYPE",
        "CI_MERGE_REQUEST_ID",
        "CI_MERGE_REQUEST_IID",
        "CI_MERGE_REQUEST_LABELS",
        "CI_MERGE_REQUEST_MILESTONE",
        "CI_MERGE_REQUEST_PIPELINE_BASE_SHA",
        "CI_MERGE_REQUEST_PROJECT_ID",
        "CI_MERGE_REQUEST_PROJECT_PATH",
        "CI_MERGE_REQUEST_PROJECT_URL",
        "CI_MERGE_REQUEST_REF_PATH",
        "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME",
        "CI_MERGE_REQUEST_SOURCE_BRANCH_PROTECTED",
        "CI_MERGE_REQUEST_SOURCE_BRANCH_SHA",
        "CI_MERGE_REQUEST_SOURCE_PROJECT_ID",
        "CI_MERGE_REQUEST_SOURCE_PROJECT_PATH",
        "CI_MERGE_REQUEST_SOURCE_PROJECT_URL",
        "CI_MERGE_REQUEST_SQUASH_ON_MERGE",
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME",
        "CI_MERGE_REQUEST_TARGET_BRANCH_PROTECTED",
        "CI_MERGE_REQUEST_TARGET_BRANCH_SHA",
        "CI_MERGE_REQUEST_TITLE",
        "CI_NODE_INDEX",
        "CI_NODE_TOTAL",
        "CI_OPEN_MERGE_REQUESTS",
        "CI_PAGES_DOMAIN",
        "CI_PAGES_HOSTNAME",
        "CI_PAGES_URL",
        "CI_PIPELINE_CREATED_AT",
        "CI_PIPELINE_ID",
        "CI_PIPELINE_IID",
        "CI_PIPELINE_NAME",
        "CI_PIPELINE_SCHEDULE_DESCRIPTION",
        "CI_PIPELINE_SOURCE",
        "CI_PIPELINE_TRIGGERED",
        "CI_PIPELINE_URL",
        "CI_PROJECT_CLASSIFICATION_LABEL",
        "CI_PROJECT_DESCRIPTION",
        "CI_PROJECT_DIR",
        "CI_PROJECT_ID",
        "CI_PROJECT_NAME",
        "CI_PROJECT_NAMESPACE",
        "CI_PROJECT_NAMESPACE_ID",
        "CI_PROJECT_NAMESPACE_SLUG",
        "CI_PROJECT_PATH",
        "CI_PROJECT_PATH_SLUG",
        "CI_PROJECT_REPOSITORY_LANGUAGES",
        "CI_PROJECT_ROOT_NAMESPACE",
        "CI_PROJECT_ROOT_NAMESPACE_SLUG",
        "CI_PROJECT_TITLE",
        "CI_PROJECT_TOPICS",
        "CI_PROJECT_URL",
        "CI_PROJECT_VISIBILITY",
        "CI_REGISTRY",
        "CI_REGISTRY_IMAGE",
        "CI_REGISTRY_USER",
        "CI_RELEASE_DESCRIPTION",
        "CI_RELEASE_NAME",
        "CI_RUNNER_DESCRIPTION",
        "CI_RUNNER_EXECUTABLE_ARCH",
        "CI_RUNNER_ID",
        "CI_RUNNER_REVISION",
        "CI_RUNNER_TAGS",
        "CI_RUNNER_VERSION",
        "CI_SERVER",
        "CI_SERVER_FQDN",
        "CI_SERVER_HOST",
        "CI_SERVER_NAME",
        "CI_SERVER_PORT",
        "CI_SERVER_PROTOCOL",
        "CI_SERVER_REVISION",
        "CI_SERVER_SHELL_SSH_HOST",
        "CI_SERVER_SHELL_SSH_PORT",
        "CI_SERVER_TLS_CA_FILE",
        "CI_SERVER_TLS_CERT_FILE",
        "CI_SERVER_TLS_KEY_FILE",
        "CI_SERVER_URL",
        "CI_SERVER_VERSION",
        "CI_SERVER_VERSION_MAJOR",
        "CI_SERVER_VERSION_MINOR",
        "CI_SERVER_VERSION_PATCH",
        "CI_SHARED_ENVIRONMENT",
        "CI_TEMPLATE_REGISTRY_HOST",
        "CI_TRACEPARENT",
        "CI_TRACESTATE",
        "CI_UPSTREAM_JOB_ID",
        "CI_UPSTREAM_PIPELINE_ID",
        "CI_UPSTREAM_PROJECT_ID",
        "GITLAB_CI",
        "GITLAB_FEATURES",
        "GITLAB_USER_EMAIL",
        "GITLAB_USER_ID",
        "GITLAB_USER_LOGIN",
        "GITLAB_USER_NAME",
        "KUBECONFIG",
        "TRIGGER_PAYLOAD",
    }
)
SHELL_VARIABLES = frozenset(
    ("CI", "HOME", "PATH", "PWD", "OLDPWD", "USER", "SHELL", "TMPDIR", "TERM", "LANG")
)


def browser_output(paths: str) -> str | None:
    """The first upload path line that holds browser test output or the whole workspace, or None. Only literal path lines are read: a line that starts with `!` excludes, and `env` values, `artifacts: exclude` and other computed forms are not."""
    for line in (line.strip() for line in paths.splitlines()):
        lowered = line.lower()
        if not line.startswith("!") and (
            WHOLE_WORKSPACE.fullmatch(line) or any(w in lowered for w in BROWSER_OUTPUT)
        ):
            return line
    return None


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    at = 0
    while at < len(text):
        if text.startswith(("||", "&&"), at):
            out.append(text[at : at + 2])
            at += 2
        elif text[at] in "()" or (text[at] == "!" and text[at + 1 : at + 2] != "="):
            out.append(text[at])
            at += 1
        else:
            end, depth = at, 0
            while end < len(text) and not (
                depth == 0 and (text.startswith(("||", "&&"), end) or text[end] == ")")
            ):
                depth += (text[end] == "(") - (text[end] == ")")
                end += 1
            out.append(text[at:end])
            at = end
    return out


def _primary(tokens: list[str]) -> bool | None:
    if not tokens:
        return None
    head = tokens.pop(0)
    if head == "!":
        inner = _primary(tokens)
        return None if inner is None else not inner
    if head == "(":
        inner = _either(tokens)
        if tokens[:1] == [")"]:
            tokens.pop(0)
        return inner
    match = STATUS_COMPARISON.fullmatch(head)
    if match:
        call, operator, literal = (
            (match[1], match[2], match[3])
            if match[1]
            else (match[6], match[5], match[4])
        )
        return (AFTER_FAILURE[f"{call}()"] == (literal == "true")) == (operator == "==")
    return AFTER_FAILURE.get(head)


def _both(tokens: list[str]) -> bool | None:
    value = _primary(tokens)
    while tokens[:1] == ["&&"]:
        tokens.pop(0)
        other = _primary(tokens)
        value = (
            False
            if False in (value, other)
            else (None if None in (value, other) else True)
        )
    return value


def _either(tokens: list[str]) -> bool | None:
    value = _both(tokens)
    while tokens[:1] == ["||"]:
        tokens.pop(0)
        other = _both(tokens)
        value = (
            True
            if True in (value, other)
            else (None if None in (value, other) else False)
        )
    return value


def uploads_on_failure(condition: str) -> bool:
    """Whether a GitHub `if:` text lets a step run after a failure. A text with no status function runs only on success. Otherwise, with `failure()` and `always()` true and `success()` and `cancelled()` false, the text counts unless that makes it false; any other test counts as possibly true. Status function names ignore letter case, and a status function compared to `true` or `false` is evaluated."""
    plain = "".join(condition.lower().split()).replace("${{", "").replace("}}", "")
    if not STATUS_CALL.search(plain):
        return False
    return _either(_tokens(plain)) is not False


def _all_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _all_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _all_strings(item)]
    return []


def github_secret_names(*parts: object) -> list[str]:
    """The secrets other than GITHUB_TOKEN that these workflow parts read."""
    names: set[str] = set()
    for part in parts:
        for text in _all_strings(part):
            for expression in EXPRESSION.findall(text):
                for dotted, indexed, _ in SECRET_READ.findall(expression):
                    names.add(dotted or indexed or "secrets[...]")
                if ALL_SECRETS.search(expression):
                    names.add("secrets")
    return sorted(name for name in names if name.upper() != "GITHUB_TOKEN")


def variable_reads(scripts: Iterable[str], set_here: Iterable[str] = ()) -> list[str]:
    """The variables that these GitLab scripts read and that nothing local sets. Each script runs in its own shell, and a read counts unless an earlier line of the same script set the name or the name is in `set_here`, a shell name or a predefined GitLab name."""
    reads: set[str] = set()
    for script in scripts:
        text = script.replace("$$", "")
        events = [
            (match.start(1), False, match[1])
            for match in ASSIGNED.finditer(text)
            if not re.search(rf"\$\{{?{match[1]}\b", match[2])
        ]
        events += [
            (match.start(1), False, match[1]) for match in LOOP_VARIABLE.finditer(text)
        ]
        events += [
            (match.start(), True, match[1] or match[2])
            for match in VARIABLE_READ.finditer(text)
        ]
        known = {*SHELL_VARIABLES, *PREDEFINED_VARIABLES, *set_here}
        for _, is_read, name in sorted(events):
            if not is_read:
                known.add(name)
            elif name not in known:
                reads.add(name)
    return sorted(reads)


def _line_of(text: str, needle: str) -> int:
    at = text.find(needle) if needle else -1
    return text.count("\n", 0, at) + 1 if at >= 0 else 1


def _github_upload_hits(name: str, text: str) -> list[str]:
    from ci_cache import workflow_parts

    data, jobs = workflow_parts(text)
    hits: list[str] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict) or not isinstance(steps := job.get("steps"), list):
            continue
        secrets = github_secret_names(data.get("env"), job)
        for index, step in enumerate(steps, 1):
            if not isinstance(step, dict) or "upload-artifact" not in str(
                step.get("uses", "")
            ):
                continue
            with_block = step.get("with")
            path = (
                str(with_block.get("path", "")) if isinstance(with_block, dict) else ""
            )
            when = str(step.get("if", ""))
            first = browser_output(path)
            if not (secrets and first and uploads_on_failure(when)):
                continue
            label = step.get("name") or f"#{index}"
            hits.append(
                f"{name}:{_line_of(text, first)} job {job_name} step {label!r} uploads "
                f"{first} when the job fails or always runs, and the job reads "
                f"{', '.join(secrets)}"
            )
    return hits


def _inherits(job: dict[object, object], key: str) -> bool:
    inherit = job.get("inherit")
    chosen = inherit.get("default", True) if isinstance(inherit, dict) else True
    return key in chosen if isinstance(chosen, list) else chosen is not False


def _effective(
    job: dict[object, object], default: dict[object, object], key: str
) -> object:
    if key in job or not _inherits(job, key):
        return job.get(key)
    return default.get(key)


def _gitlab_upload_hits(name: str, text: str) -> list[str]:
    from gitlab_ci import gitlab_pipeline, gitlab_script

    pipeline = gitlab_pipeline(text)
    if pipeline is None:
        return []
    data, jobs = pipeline
    block = data.get("default")
    default = {
        **{key: data[key] for key in ("before_script", "after_script") if key in data},
        **(block if isinstance(block, dict) else {}),
    }
    hits: list[str] = []
    for job_name, job in jobs.items():
        artifacts = _effective(job, default, "artifacts")
        if not isinstance(artifacts, dict) or str(artifacts.get("when")) not in {
            "on_failure",
            "always",
        }:
            continue
        holders = [
            holder
            for holder in (data.get("variables"), job.get("variables"))
            if isinstance(holder, dict)
        ]
        scripts = [
            gitlab_script(_effective(job, default, "before_script"), job.get("script")),
            gitlab_script(_effective(job, default, "after_script")),
            "\n".join(str(value) for holder in holders for value in holder.values()),
        ]
        reads = variable_reads(
            scripts, {str(key) for holder in holders for key in holder}
        )
        first = browser_output(gitlab_script(artifacts.get("paths")))
        if first and reads:
            hits.append(
                f"{name}:{_line_of(text, job_name + ':')} job {job_name} keeps {first} "
                f"when it fails or always runs, and its scripts read "
                f"{', '.join('$' + read for read in reads)}"
            )
    return hits


def secret_upload_hits(name: str, text: str) -> list[str]:
    """Findings for browser test output kept after a failure by a job that reads a secret."""
    if browser_output(text) is None and not WORKSPACE_LINE.search(text):
        return []
    if name.endswith(".gitlab-ci.yml"):
        return _gitlab_upload_hits(name, text)
    return _github_upload_hits(name, text)
