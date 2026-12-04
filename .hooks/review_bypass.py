"""Admin merge past a required review that nobody but the PR's author could give."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import cast
from urllib.parse import quote

import shipping
from gate_config import JsonValue
from shipping import (
    _PR_URL,
    _THREADS_QUERY,
    ShippingError,
    ShippingPolicy,
    _api_items,
    _complete_nodes,
    _graphql_pull,
    _json,
    _object,
    _text,
    newest_run,
)

_REVIEW_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){viewer{login} "
    "repository(owner:$owner,name:$name){pullRequest(number:$number){"
    "viewerDidAuthor viewerCanMergeAsAdmin reviewDecision isMergeQueueEnabled baseRefName "
    "baseRef{branchProtectionRule{"
    "requiresCommitSignatures requiresDeployments lockBranch requiresStrictStatusChecks "
    "requiredStatusCheckContexts} rules(first:100){totalCount nodes{type parameters{"
    "...on RequiredStatusChecksParameters{strictRequiredStatusChecksPolicy "
    "requiredStatusChecks{context}} "
    "...on PullRequestParameters{requireCodeOwnerReview}}}}} "
    "commits(last:1){nodes{commit{oid statusCheckRollup{contexts(first:100){"
    "totalCount nodes{...on CheckRun{name databaseId status conclusion "
    "checkSuite{databaseId app{databaseId} workflowRun{workflow{databaseId}}}} ...on StatusContext{context state}}"
    "}}}}}}}}"
)
_RULE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){"
    "repository(owner:$owner,name:$name){viewerCanAdminister "
    "pullRequest(number:$number){baseRef{branchProtectionRule{"
    "requiredStatusCheckContexts} refUpdateRule{requiredStatusCheckContexts} "
    "rules(first:100){totalCount nodes{type parameters{"
    "...on RequiredStatusChecksParameters{requiredStatusChecks{context}}}}}}}}}"
)
_PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_CODEOWNERS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
_BYPASSABLE_RULES = {
    "PULL_REQUEST",
    "REQUIRED_STATUS_CHECKS",
    "REQUIRED_LINEAR_HISTORY",
    "NON_FAST_FORWARD",
    "DELETION",
    "CREATION",
}


def _required_checks(
    protection: dict[str, JsonValue], rules: list[dict[str, JsonValue]]
) -> set[str]:
    contexts = protection.get("requiredStatusCheckContexts")
    names: list[JsonValue] = list(contexts) if isinstance(contexts, list) else []
    for rule in rules:
        parameters = rule.get("parameters")
        checks = (
            parameters.get("requiredStatusChecks")
            if isinstance(parameters, dict)
            else None
        )
        if isinstance(checks, list):
            names += [
                check.get("context") for check in checks if isinstance(check, dict)
            ]
    return {name for name in names if isinstance(name, str)}


class Noted:
    """Add a note line to any shipping refusal raised inside the block."""

    def __init__(self, note: str | None) -> None:
        self.note = note

    def __enter__(self) -> None:
        return None

    def __exit__(
        self, kind: object, error: BaseException | None, trace: object
    ) -> None:
        if isinstance(error, ShippingError) and self.note:
            error.args = (f"{error}\n{self.note}",)


def _dict(value: JsonValue) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _visible_rules(ref: dict[str, JsonValue]) -> tuple[set[str], bool, bool]:
    """Checks the visible rules require, if the rule list is whole, if a workflow rule applies."""
    listed = _dict(ref.get("rules"))
    nodes = listed.get("nodes")
    seen = [n for n in nodes if isinstance(n, dict)] if isinstance(nodes, list) else []
    required = _required_checks(_dict(ref.get("branchProtectionRule")), seen)
    required |= _required_checks(_dict(ref.get("refUpdateRule")), [])
    workflows = any(rule.get("type") == "WORKFLOWS" for rule in seen)
    return required, _complete_nodes(listed) is not None, workflows


def branch_rule_note(
    root: Path, policy: ShippingPolicy, identity: tuple[str, str, int], base: str
) -> str | None:
    """A line when the rules of the PR's base branch cannot be read; a refusal when they are readable and do not require every shipping check."""
    owner, name, number = identity
    checks = policy["checks"]
    try:
        data, pull = _graphql_pull(root, owner, name, number, _RULE_QUERY)
        ref = _dict(pull.get("baseRef"))
        required, complete, workflows = _visible_rules(ref)
        admin = _object(data.get("repository"), "repository").get("viewerCanAdminister")
    except ShippingError as error:
        return f"Not checked: whether {base} requires {', '.join(checks)} ({error})."
    missing = ", ".join(sorted(set(checks) - required))
    if not missing:
        return None
    unknown = f"Not checked: whether {base} requires {missing}"
    if workflows:
        return f"{unknown} (a required workflow rule may enforce it)."
    readable = admin is True or isinstance(ref.get("refUpdateRule"), dict)
    if not complete or not readable:
        return f"{unknown} (the base branch rules are unreadable or incomplete)."
    who = (
        "A repository admin runs" if admin is True else "Ask a repository admin to run"
    )
    raise ShippingError(
        f"{base} does not require {missing}, so a PR can merge while that check is "
        "missing or failed. This refusal is intended and has no waiver; fix the "
        f"project's rules for {base}, never skip it. {who} this command, which "
        f"requires {', '.join(checks)}, then runs this stage again: "
        f"{_ruleset_command(owner, name, base, checks)}"
    )


def _ruleset_command(owner: str, name: str, base: str, checks: list[str]) -> str:
    """The `gh api` command that adds a branch ruleset requiring the given checks."""
    skipped: list[str] = []
    ruleset = {
        "name": f"Require checks on {base}",
        "target": "branch",
        "enforcement": "active",
        "conditions": {
            "ref_name": {"include": [f"refs/heads/{base}"], "exclude": skipped}
        },
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "required_status_checks": [{"context": check} for check in checks],
                },
            }
        ],
    }
    return (
        f"printf '%s' {shlex.quote(json.dumps(ruleset))} | "
        f"gh api --method POST repos/{owner}/{name}/rulesets --input -"
    )


def _other_merge_requirement(
    pull: dict[str, JsonValue], rollup: dict[str, JsonValue]
) -> str | None:
    """Why something besides the review may block; admin merge would bypass it too."""
    if pull.get("isMergeQueueEnabled") is not False:
        return "the base branch may require a merge queue"
    base = pull.get("baseRef")
    rules = _complete_nodes(base.get("rules") if isinstance(base, dict) else None)
    if not isinstance(base, dict) or rules is None:
        return "the base branch rules are unreadable"
    protection = base.get("branchProtectionRule") or {}
    if not isinstance(protection, dict) or any(
        value is not False
        for key, value in protection.items()
        if key != "requiredStatusCheckContexts"
    ):
        return "branch protection has another merge requirement"
    other = {str(node.get("type")) for node in rules} - _BYPASSABLE_RULES
    if other:
        return "a ruleset has another merge requirement: " + ", ".join(sorted(other))
    if any(
        rule.get("type") == "REQUIRED_STATUS_CHECKS"
        and not (
            isinstance(rule.get("parameters"), dict)
            and cast(dict[str, JsonValue], rule["parameters"]).get(
                "strictRequiredStatusChecksPolicy"
            )
            is False
        )
        for rule in rules
    ):
        return "a ruleset needs the branch up to date, which admin merge would skip"
    contexts = _complete_nodes(rollup.get("contexts"))
    passed = {
        str(node.get("name") or node.get("context"))
        for node in contexts or []
        if node.get("conclusion") in _PASSED or node.get("state") == "SUCCESS"
    }
    missing = _required_checks(protection, rules) - passed
    if contexts is None or missing:
        return "a required check has not passed: " + ", ".join(sorted(missing))
    return None


def _producer(node: dict[str, JsonValue]) -> tuple[int, JsonValue] | None:
    """The app id and workflow id of a check run; None when the app is unknown."""
    suite = _dict(node.get("checkSuite"))
    app = _dict(suite.get("app")).get("databaseId")
    if isinstance(app, bool) or not isinstance(app, int) or app <= 0:
        return None
    workflow = _dict(_dict(suite.get("workflowRun")).get("workflow"))
    return app, workflow.get("databaseId")


def _suite_id(node: dict[str, JsonValue]) -> JsonValue:
    return _dict(node.get("checkSuite")).get("databaseId")


def _newest_suite_passed(group: list[dict[str, JsonValue]]) -> bool:
    """Every run of the check in the suite of its newest run passed."""
    try:
        suite = _suite_id(newest_run(group, "databaseId"))
    except ShippingError:
        return False
    if isinstance(suite, bool) or not isinstance(suite, int) or suite <= 0:
        return False
    return all(
        node.get("status") == "COMPLETED" and node.get("conclusion") in _PASSED
        for node in group
        if _suite_id(node) == suite
    )


def _unpassed_check(contexts: list[dict[str, JsonValue]]) -> str | None:
    """The first check whose newest run did not pass; "" when it has no name."""
    runs: dict[tuple[int, JsonValue, JsonValue], list[dict[str, JsonValue]]] = {}
    for node in contexts:
        if "context" in node:
            if node.get("state") != "SUCCESS":
                return str(node["context"])
            continue
        producer = _producer(node)
        if producer is None:
            return str(node.get("name") or "")
        runs.setdefault((*producer, node.get("name")), []).append(node)
    for (_, _, name), group in runs.items():
        if not _newest_suite_passed(group):
            return str(name or "")
    return None


def _head_check_problem(
    commit: dict[str, JsonValue], head_sha: str
) -> tuple[str | None, dict[str, JsonValue]]:
    rollup = commit.get("statusCheckRollup")
    contexts = _complete_nodes(_dict(rollup).get("contexts"))
    refusal = "not every head check succeeded"
    if commit.get("oid") != head_sha or not isinstance(rollup, dict) or not contexts:
        return refusal, {}
    unpassed = _unpassed_check(contexts)
    return (
        None if unpassed is None else f"{refusal}: {unpassed}".removesuffix(": ")
    ), rollup


def _running_check(commit: dict[str, JsonValue], head_sha: str) -> str | None:
    """The name of a head check that has not finished while the head checks do not all pass."""
    contexts = _complete_nodes(_dict(commit.get("statusCheckRollup")).get("contexts"))
    if (
        commit.get("oid") != head_sha
        or not contexts
        or _unpassed_check(contexts) is None
    ):
        return None
    for node in contexts:
        if "context" in node:
            if node.get("state") in {"PENDING", "EXPECTED"}:
                return str(node["context"])
        elif node.get("status") != "COMPLETED":
            return str(node.get("name") or "")
    return None


def bypass_problem(
    root: Path, owner: str, name: str, number: int, head_sha: str
) -> str | None:
    """Why a blocked PR is not blocked solely by a review only its author could give."""
    data, pull = _graphql_pull(root, owner, name, number, _REVIEW_QUERY)
    viewer = _text(_object(data.get("viewer"), "viewer"), "login", "viewer")
    nodes = _object(pull.get("commits"), "review commits").get("nodes")
    commit = (
        _object(_object(nodes[0], "review commit").get("commit"), "review commit")
        if isinstance(nodes, list) and len(nodes) == 1
        else {}
    )
    if pull.get("viewerDidAuthor") is not True:
        return "the viewer did not author the PR"
    if (running := _running_check(commit, head_sha)) is not None:
        return f"a head check still runs: {running}; wait for it, then run this stage again"
    if pull.get("viewerCanMergeAsAdmin") is not True:
        return "the author cannot bypass the review requirement"
    if pull.get("reviewDecision") != "REVIEW_REQUIRED":
        return "the block is not an outstanding required review"
    refusal, rollup = _head_check_problem(commit, head_sha)
    if refusal:
        return refusal
    if problem := _other_merge_requirement(pull, rollup):
        return problem
    collaborators = _api_items(
        root,
        f"repos/{owner}/{name}/collaborators?per_page=100",
        "collaborators",
        "collaborators query",
    )
    pushers = {
        item.get("login")
        for item in collaborators
        if isinstance(item.get("permissions"), dict)
        and cast(dict[str, JsonValue], item["permissions"]).get("push") is True
    }
    if pushers != {viewer} and not _sole_code_owner(root, owner, name, pull, viewer):
        return "another collaborator can give the review"
    return None


def _sole_code_owner(
    root: Path, owner: str, name: str, pull: dict[str, JsonValue], viewer: str
) -> bool:
    """A required code-owner review where CODEOWNERS gives every file to the author alone."""
    base = pull.get("baseRef")
    rules = _complete_nodes(base.get("rules") if isinstance(base, dict) else None)
    if not any(
        rule.get("type") == "PULL_REQUEST"
        and isinstance(rule.get("parameters"), dict)
        and cast(dict[str, JsonValue], rule["parameters"]).get("requireCodeOwnerReview")
        is True
        for rule in rules or []
    ):
        return False
    branch = quote(_text(pull, "baseRefName", "review PR"), safe="")
    for path in _CODEOWNERS:
        try:
            text = shipping.gh(
                root,
                "api",
                "-H",
                "Accept: application/vnd.github.raw+json",
                f"repos/{owner}/{name}/contents/{path}?ref={branch}",
            )
        except ShippingError:
            continue
        entries = [
            line.split("#", 1)[0].split()
            for line in text.splitlines()
            if line.split("#", 1)[0].strip()
        ]
        return any(entry[0] == "*" for entry in entries) and all(
            [who.lower() for who in entry[1:]] == [f"@{viewer.lower()}"]
            for entry in entries
        )
    return False


def author_only_review_block(root: Path, url: str, head_sha: str) -> str | None:
    """None when the open PR waits only on a review nobody but its author could give."""
    match = _PR_URL.fullmatch(url)
    if match is None:
        return "the PR address is not a GitHub pull request"
    owner, name, number = match[1], match[2], int(match[3])
    pull = _object(
        _json(shipping.gh(root, "api", f"repos/{owner}/{name}/pulls/{number}"), "PR"),
        "PR",
    )
    if pull.get("mergeable") is not True or pull.get("mergeable_state") != "blocked":
        return "the PR is not blocked by a review"
    threads = _complete_nodes(
        _graphql_pull(root, owner, name, number, _THREADS_QUERY)[1].get("reviewThreads")
    )
    if threads is None or any(node.get("isResolved") is not True for node in threads):
        return "a review conversation is unresolved or uncounted"
    return bypass_problem(root, owner, name, number, head_sha)
