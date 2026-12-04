"""A step plan names its parent plan; the parent closes only after every step."""

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath

GATES_FILE = "hard-eng.gates.json"
PARENT_LINE = re.compile(r"(?m)^Parent:[ \t]*(.*?)[ \t]*$")


def header(path: Path) -> str:
    return path.read_text().split("\n## ", 1)[0]


def parent_name(path: Path) -> str | None:
    found = PARENT_LINE.findall(header(path))
    if len(found) > 1:
        raise ValueError("plan needs one 'Parent:' line at most")
    if found and not found[0]:
        raise ValueError("'Parent:' needs the parent plan's path")
    return found[0] if found else None


def find_plan(root: Path, name: str) -> Path | None:
    from plans import plan_files

    wanted = PurePosixPath(name).as_posix().lower()
    return next(
        (
            path
            for path in plan_files(root)
            if path.relative_to(root).as_posix().lower() == wanted
        ),
        None,
    )


def parent_problem(root: Path, path: Path, changed: set[str], base: str) -> None:
    """Raise when the plan's Parent line is wrong, or when a parent closes before its steps. `changed` holds the files that differ from `base`."""
    from plans import header_status

    name = parent_name(path)
    if name is None:
        return close_problem(root, path)
    parent = find_plan(root, name)
    if parent is None or parent == path:
        raise ValueError(f"Parent {name} is not a plan; name an existing plan")
    if not path.parent.is_relative_to(parent.parent) or path.parent == parent.parent:
        raise ValueError(f"Parent {name} must sit above this plan's folder")
    if parent_name(parent) is not None:
        raise ValueError(f"Parent {name} has its own Parent; steps have one level")
    if not no_screen_step(root, name, (parent, path), (changed, base)):
        status_problem(
            name, header_status(parent.read_text()), header_status(path.read_text())
        )


def waits_on_design_only(root: Path, parent: Path) -> bool:
    """A Draft plan that would be Ready but for its design proof: judged as a Ready plan, its every fault is a `ux_reference` fault."""
    from plan_runs import active_plan_errors
    from plans import _parse_sections, _validate_shipping, header_status

    content = parent.read_text()
    try:
        if header_status(content) != "Draft":
            return False
        sections, errors = _parse_sections(content)
        errors += active_plan_errors(parent, content, sections, "Ready", changed=True)
        _validate_shipping(root, parent, "Ready")
    except (ValueError, KeyError):
        return False
    return bool(errors) and all(error.startswith("ux_reference:") for error in errors)


def screen_patterns(root: Path, scope: tuple[set[str], str], waits: str) -> list[str]:
    """The patterns that name the screen files, now and at the base when the change edits them: a change cannot take a screen file out of the list that judges it."""
    from capture_fresh import ui_patterns
    from shipping import ShippingError, git

    patterns = ui_patterns(root)
    if not patterns:
        raise ValueError(
            f"{waits}; a step may go ahead of that proof only when shipping.ui_paths "
            "in hard-eng.gates.json names the screen files, so the check can see "
            "that the step shows no screen"
        )
    changed, base = scope
    if GATES_FILE not in changed:
        return patterns
    try:
        earlier = git(root, "show", f"{base}:{GATES_FILE}")
    except ShippingError:
        return patterns
    try:
        shipping = json.loads(earlier).get("shipping", {})
        return patterns + [str(item) for item in shipping.get("ui_paths", [])]
    except (ValueError, AttributeError, TypeError):
        raise ValueError(
            f"{waits}; the list of screen files at the base cannot be read, "
            "so the check cannot see that the step shows no screen"
        ) from None


def no_screen_step(
    root: Path, name: str, plans: tuple[Path, Path], scope: tuple[set[str], str]
) -> bool:
    """Whether the step may go ahead of its parent's design proof: the step claims no screen and the change touches no screen file. A change that touches one, and a project that names no screen files, are refused here."""
    from plans import NOT_APPLICABLE_WITH_REASON, plan_sections
    from ui_proof import matches

    parent, step = plans
    try:
        claim = plan_sections(step.read_text(), allow_placeholders=True)["ux_reference"]
    except (ValueError, KeyError):
        return False
    if not NOT_APPLICABLE_WITH_REASON.fullmatch(
        claim.strip()
    ) or not waits_on_design_only(root, parent):
        return False
    waits = f"Parent {name} is Draft and waits on its design proof"
    patterns = screen_patterns(root, scope, waits)
    shown = sorted(
        item
        for item in scope[0]
        if matches(item, patterns)
        or PurePosixPath(item).name.startswith("tailwind.config.")
    )
    if shown:
        raise ValueError(
            f"{waits}; this change changes what users see ({shown[0]}), so it "
            "waits for that proof too"
        )
    return True


def rides_on_steps(root: Path, path: Path) -> bool:
    """A Draft plan that waits only on its design proof while one of its steps is Ready or Complete: the steps carry the work, so the plan holds no turn and no build."""
    from plans import header_status

    try:
        return waits_on_design_only(root, path) and any(
            header_status(step.read_text()) in {"Ready", "Complete"}
            for step in steps(root, path)
        )
    except ValueError:
        return False


def carried_by_steps(
    root: Path, paths: list[Path], building: Callable[[str], bool]
) -> list[str]:
    """The plan texts that stand for the work in hand: a Draft parent that rides on its steps gives way to those of them that are in the middle of their build."""
    carried: dict[Path, str] = {}
    for path in paths:
        if not rides_on_steps(root, path):
            carried[path] = path.read_text()
            continue
        for step in steps(root, path):
            if building(text := step.read_text()):
                carried[step] = text
    return list(carried.values())


def design_notice(
    root: Path, path: Path, errors: list[str], stuck: bool
) -> tuple[str, bool]:
    """The notice of a Draft plan, and whether it holds the turn. A plan whose only fault is its design proof says what need not wait."""
    notice = "; ".join(errors)
    only_design = all(error.startswith("ux_reference:") for error in errors)
    if not stuck or not only_design or not waits_on_design_only(root, path):
        return notice, stuck
    if rides_on_steps(root, path):
        return f"{notice} (its steps that show no screen go on)", False
    hint = (
        "steps that show no screen need not wait: give each a step plan "
        "with a `Parent:` line and `ux_reference: N/A — <reason>`"
    )
    return f"{notice} ({hint})", True


def status_problem(name: str, parent: str, step: str) -> None:
    if parent not in {"Ready", "Complete"}:
        raise ValueError(f"Parent {name} is {parent}; it must be Ready or Complete")
    if parent == "Complete" and step != "Complete":
        raise ValueError(
            f"Parent {name} is Complete; this step is {step} and must not be open"
        )


def steps(root: Path, parent: Path) -> list[Path]:
    """The plans below the parent's folder whose Parent line names it."""
    from plans import plan_files

    return [
        step
        for step in plan_files(root)
        if step.is_relative_to(parent.parent)
        and step.parent != parent.parent
        and (named := parent_name(step))
        and find_plan(root, named) == parent
    ]


def may_ride_along(
    root: Path, path: Path, status: str, judged: Mapping[Path, str], stage: str
) -> bool:
    """A Draft claims no implementation; a Ready parent holds the open steps."""
    from plans import STAGES

    return status == "Draft" or (
        status == "Ready"
        and any(
            STAGES.index(judged[step]) >= STAGES.index(stage)
            for step in steps(root, path)
            if step in judged
        )
    )


def named_parents(texts: Mapping[str, str]) -> set[str]:
    """The plans among the texts that another plan below their folder names as its parent."""
    from plans import is_plan_path

    held = {PurePosixPath(name).as_posix().lower(): name for name in texts}
    found: set[str] = set()
    for name, text in texts.items():
        if not is_plan_path(Path(name)):
            continue
        for line in PARENT_LINE.findall(text.split("\n## ", 1)[0]):
            parent = held.get(PurePosixPath(line).as_posix().lower())
            if (
                parent
                and parent != name
                and PurePosixPath(name).parent.is_relative_to(
                    PurePosixPath(parent).parent
                )
            ):
                found.add(parent)
    return found


def close_problem(root: Path, path: Path) -> None:
    from plans import header_status

    if header_status(path.read_text()) != "Complete":
        return
    for step in steps(root, path):
        status = header_status(step.read_text())
        if status != "Complete":
            raise ValueError(
                f"step {step.relative_to(root)} is {status}; "
                "a parent closes after every step is Complete"
            )
