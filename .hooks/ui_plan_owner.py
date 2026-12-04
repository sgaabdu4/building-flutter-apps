"""Which changed plan answers for the screen files of a change: the plan whose text names them."""

import fnmatch
import re
from collections.abc import Mapping

from ui_proof import reference_problem

PLAN_PATH_TOKEN = re.compile(
    r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.*-]+)+/?|[A-Za-z0-9_.-]+/"
)


def plan_owns_visible(text: str, visible: list[str]) -> list[str]:
    """The visible files that the plan names, by path, by folder or by glob."""
    tokens = set(PLAN_PATH_TOKEN.findall(text))
    owned: list[str] = []
    for name in visible:
        if name in text or any(
            (token.endswith("/") and name.startswith(token))
            or fnmatch.fnmatchcase(name, token)
            for token in tokens
        ):
            owned.append(name)
    return owned


ONE_PLAN = "the one plan that this change judges, so it answers for every changed file of the branch"
OWNER_PLAN = "which is judged on these files because its text names them"
NO_OWNER = (
    "(no plan of this change names these files, and each other plan fails on them too)"
)


def plans_reference_problem(
    plans: Mapping[str, str],
    visible: list[str],
    body: str = "",
    unchanged_note: bool = False,
) -> str | None:
    """The reference problem of the changed plans (path to text) on a visible change: with several plans, each plan that names a visible file is judged on those files, and otherwise one plan that fits all of them is enough. The problem names the plan that it judged and says why that plan answers for the files."""
    for plan, text in plans.items():
        owned = plan_owns_visible(text, visible)
        why = f" in {plan}, {ONE_PLAN if len(plans) == 1 else OWNER_PLAN}"
        if (len(plans) == 1 or owned) and (
            problem := reference_problem(
                text, owned or visible, body, unchanged_note, why
            )
        ):
            return problem
    problems = [
        reference_problem(text, visible, body, unchanged_note, f" in {plan} {NO_OWNER}")
        for plan, text in plans.items()
    ]
    return None if None in problems or not problems else problems[0]
