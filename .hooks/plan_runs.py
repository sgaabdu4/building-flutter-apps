"""The E2E and Real service lines of a plan's Verification section; the form proves no truth."""

import re
from collections.abc import Callable
from pathlib import Path

import plans

RUN_LINE = re.compile(r"(Required|Passed|Delivery|N/A) — (\S.*)")
NO_EVIDENCE = re.compile(r"(?i)^(pending|none|blocked|n/a)\b")
DEPLOY_TARGET = re.compile(r"(?im)^\s*(?:[-*+]\s+)?Delivery target:\s*Deploy\s*$")
SERVICE_FIRST = re.compile(r"[^:]*\S: \S")
USER_SKIP = re.compile(r"(?i)user, (?:[^:]|:(?=\S))*?\S: \S")
ONLY_PLACEHOLDER = re.compile(r"(?i)(?:pending|none|blocked|n/a)\W*")
NOT_REAL = re.compile(
    r"(?i)\b(?:fakes?|faked|mocks?|mocked|stubs?|stubbed|test doubles?|in-memory)\b"
)
E2E = "E2E"
REAL = "Real service"
REAL_HELP = (
    "write one line under Verification: `Real service: Required — <service>: <the "
    "calls that will run>`, `Real service: Passed — <service>: <what ran and what "
    "the service returned>` or `Real service: N/A — <reason that the change calls "
    "no outside service>`. With no approved test account, keep Required, set the "
    "plan to Draft and ask the user. If the user decides to skip the run, write "
    "`Real service: N/A — user, <place of the decision>: <reason>`"
)
FORMS = {
    E2E: (
        ("Required", "Passed", "Delivery", "N/A"),
        "concrete journey/evidence or reason",
        "run the journey and record Passed evidence",
        "actual runtime evidence",
    ),
    REAL: (
        ("Required", "Passed", "N/A"),
        "the real run, or the reason that the change calls no outside service",
        "run the changed calls one time against the real service and record Passed evidence",
        "what ran against the real service and what it returned",
    ),
}


def run_line(verification: str, name: str, status: str) -> tuple[str, str]:
    kinds, needs, run, evidence = FORMS[name]
    match = RUN_LINE.fullmatch(plans.field(verification, name))
    if match is None or match[1] not in kinds:
        raise ValueError(
            f"plan {name} needs {', '.join(kinds[:-1])} or {kinds[-1]} — {needs}"
        )
    if status == "Complete" and match[1] == "Required":
        raise ValueError(f"complete plan {name} is still Required; {run}")
    if match[1] == "Passed" and NO_EVIDENCE.match(match[2]):
        raise ValueError(f"plan {name} Passed needs {evidence}")
    if match[1] == "Delivery" and not DEPLOY_TARGET.search(verification):
        raise ValueError(
            f"delivery {name} requires Delivery target: Deploy and configured delivery checks"
        )
    return match[1], match[2]


def real_service(verification: str, status: str) -> None:
    kind, text = run_line(verification, REAL, status)
    reason = kind == "N/A" and not USER_SKIP.match(text)
    if reason and (word := NOT_REAL.search(text)):
        raise ValueError(
            f"plan {REAL} gives '{word[0]}' as the reason, and a fake is not the real "
            "service; a change that calls an outside service needs the real run"
        )
    if kind != "N/A" and not SERVICE_FIRST.match(text):
        raise ValueError(f"plan {REAL} {kind} needs the name of the service first")
    if kind == "Passed" and ONLY_PLACEHOLDER.fullmatch(text.partition(": ")[2]):
        raise ValueError(f"plan {REAL} Passed needs {FORMS[REAL][3]}")


def run_errors(
    verification: str, status: str, legacy: bool, age: Callable[[], bool] | None
) -> list[str]:
    """A Complete plan from before the Real service rule stays valid: an unchanged one, and one last edited before the installed update."""
    errors = []
    try:
        run_line(verification, E2E, status)
    except ValueError as error:
        errors.append(f"Verification: {error}")
    try:
        if not legacy:
            real_service(verification, status)
    except ValueError as error:
        if age is None or age():
            errors.append(f"Verification: {error}; {REAL_HELP} (HE-REAL-SERVICE-RUN)")
    return errors


UX_IMAGE = re.compile(r"!\[[^\]\n]*\]\((\S[^)\n]*)\)")


def _try_field(content: str, name: str, errors: list[str]) -> str | None:
    try:
        return plans.field(content, name)
    except ValueError as error:
        errors.append(str(error))
        return None


def ux_proof_errors(
    content: str,
    *,
    legacy: bool = False,
    age: Callable[[], bool] | None = None,
    plan: Path | None = None,
) -> list[str]:
    if plans.NOT_APPLICABLE_WITH_REASON.fullmatch(content.strip()):
        return []
    errors: list[str] = []
    plans._collect(errors, lambda: plans.proof(content, {"Passed"}))
    if not UX_IMAGE.search(content):
        errors.append(
            "UX evidence needs a Markdown image reference to the rendered proposal"
        )
    if legacy and not plans.SURFACE_FIELD.search(content):
        return errors
    surface = _try_field(content, "Surface", errors)
    if surface is not None and not plans.SURFACE_VALUE.fullmatch(surface):
        errors.append(
            "UX Surface needs Existing, New or Mock — actual screen or design-system owner"
        )
    before = _try_field(content, "Before", errors)
    baseline = UX_IMAGE.fullmatch(before) if before is not None else None
    if (
        before is not None
        and baseline is None
        and not (
            (surface or "").startswith(("New — ", "Mock — "))
            and plans.NOT_APPLICABLE_WITH_TEXT.fullmatch(before)
        )
    ):
        errors.append(
            "UX Before needs the actual baseline image; only a new app or design-system mock may explain its absence"
        )
    proposed_raw = _try_field(content, "Proposed", errors)
    proposed = UX_IMAGE.fullmatch(proposed_raw) if proposed_raw is not None else None
    if proposed_raw is not None and proposed is None:
        errors.append("UX Proposed needs a Markdown image of the rendered proposal")
    if baseline and proposed and baseline[1] == proposed[1]:
        errors.append(
            "A visible UX change needs distinct before and proposed image references"
        )
    for name in ("Capture", "Review"):
        plans._collect(errors, lambda n=name: plans.evidence_field(content, n))
    if not legacy:
        plans._collect(errors, lambda: plans.judged_plan_controls(content, plan, age))
        plans._collect(errors, lambda: plans.judged_rules(content, age))
    return errors


def active_plan_errors(
    path: Path,
    content: str,
    sections: dict[str, str],
    status: str,
    *,
    changed: bool,
) -> list[str]:
    errors: list[str] = []
    if decisions := sections.get("Decisions + authorization", "").strip():
        try:
            if not plans.no_blockers(plans.field(decisions, "Blockers")):
                errors.append("ready/complete plan has unresolved Blockers")
        except ValueError as error:
            errors.append(str(error))
    legacy = status == "Complete" and not changed
    asked: list[bool] = []

    def age() -> bool:
        asked[:] = asked or [plans.touched_since_update(path)]
        return asked[0]

    soft = age if status == "Complete" else None
    errors.extend(
        plans.readiness_errors(sections, status, legacy=legacy, age=soft, plan=path)
    )
    errors.extend(
        plans.newer_fields(sections, status, legacy=legacy, changed=changed, age=soft)
    )
    if status == "Complete":
        if any(
            marker.lower() != "x" for marker in plans.CHECKBOX_LABEL.findall(content)
        ):
            errors.append("complete plan has unchecked requirements")
        if verification := sections.get("Verification", "").strip():
            plans._collect(
                errors, lambda: plans.proof(verification, {"Passed"}), "Verification: "
            )
    return errors
