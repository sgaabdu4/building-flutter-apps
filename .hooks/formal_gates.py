"""Auto-detect tracked formal proofs and specs and require matching gates in hard-eng.gates.json."""

import json
import re
import tomllib
from pathlib import Path, PurePosixPath

from generated_marks import generated_sources
from source_scan import code_without_comments, without_literals

UNOWNED = (".hooks/", ".agents/", ".claude/")
FORMAL_HEADER = (
    "Formal prover gate required: tracked formal proofs or specifications must have a "
    "matching gate command in hard-eng.gates.json."
)
KANI_PROOF = re.compile(r"#\s*\[\s*kani\s*::\s*proof\s*\]")
CROSSHAIR_DEP = re.compile(r"^\s*crosshair[-_]tool\b", re.IGNORECASE)
TLC_CFG_DIRECTIVE = re.compile(
    r"(?m)^\s*(?:SPECIFICATION|INIT|NEXT|INVARIANT|INVARIANTS|PROPERTY|PROPERTIES|CONSTANTS?)\b"
)
TLA_GATE_CMD = re.compile(
    r"(?:\btlc2\.tlc\b|\bapalache-mc\s+check\b|(?:^|[;&|(\s])(?:\S*/)?tlc(?:\s|$)|-jar\s+\S*tla2tools\S*)",
    re.IGNORECASE,
)
NON_TLA_CFG_NAMES = frozenset(
    {
        "setup.cfg",
        "tox.cfg",
        "mypy.cfg",
        "pytest.cfg",
        "flake8.cfg",
        "pylint.cfg",
        "coverage.cfg",
    }
)


def _iter_dep_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for sub in value for item in _iter_dep_strings(sub)]
    if isinstance(value, dict):
        keys = [key for key in value if isinstance(key, str)]
        nested = [item for sub in value.values() for item in _iter_dep_strings(sub)]
        return keys + nested
    return []


def _pyproject_uses_crosshair(text: str) -> bool:
    if "crosshair" not in text.lower():
        return False
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return False
    tool = parsed.get("tool")
    if isinstance(tool, dict) and "crosshair" in tool:
        return True
    project = parsed.get("project")
    dep_sources: list[object] = [parsed.get("dependency-groups")]
    if isinstance(project, dict):
        dep_sources.extend(
            [project.get("dependencies"), project.get("optional-dependencies")]
        )
    if isinstance(tool, dict) and isinstance(poetry := tool.get("poetry"), dict):
        dep_sources.extend([poetry.get("dependencies"), poetry.get("group")])
    return any(CROSSHAIR_DEP.match(dep) for dep in _iter_dep_strings(dep_sources))


def _gate_commands(texts: dict[str, str]) -> list[list[str]]:
    raw = texts.get("hard-eng.gates.json")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    commands: list[list[str]] = []
    for gate in parsed.get("shared", []):
        if isinstance(gate, dict) and isinstance(cmd := gate.get("command"), list):
            commands.append([str(part) for part in cmd])
    for group in parsed.get("packages", []):
        if not isinstance(group, dict):
            continue
        for gate in group.get("checks", []):
            if isinstance(gate, dict) and isinstance(cmd := gate.get("command"), list):
                commands.append([str(part) for part in cmd])
    return commands


def _has_kani_gate(commands: list[list[str]]) -> bool:
    return any(
        "cargo kani" in " ".join(cmd)
        or any(
            PurePosixPath(part).name == "cargo" and "kani" in cmd[i + 1 : i + 3]
            for i, part in enumerate(cmd)
        )
        for cmd in commands
    )


def _has_crosshair_gate(commands: list[list[str]]) -> bool:
    return any(
        "crosshair check" in " ".join(cmd)
        or (
            "check" in cmd
            and any(
                PurePosixPath(p).name.split("@", 1)[0]
                in {"crosshair", "crosshair-tool"}
                for p in cmd
            )
        )
        for cmd in commands
    )


def _has_quint_gate(commands: list[list[str]]) -> bool:
    return any(
        "quint verify" in (joined := " ".join(cmd))
        or "quint run" in joined
        or (
            any("quint" in PurePosixPath(p).name for p in cmd)
            and any(a in cmd for a in ("verify", "run"))
        )
        for cmd in commands
    )


def _has_tla_gate(commands: list[list[str]]) -> bool:
    return any(TLA_GATE_CMD.search(" ".join(cmd)) for cmd in commands)


def _is_formal_candidate(name: str) -> bool:
    return not name.startswith((*UNOWNED, "tests/fixtures/"))


def _matching_tla_pair(
    tla_files: list[str], cfg_files: list[str], texts: dict[str, str]
) -> tuple[str, str] | None:
    if not tla_files:
        return None
    same_dir = {
        (PurePosixPath(tla).parent, PurePosixPath(tla).stem): tla for tla in tla_files
    }
    tla_stems = {PurePosixPath(tla).stem: tla for tla in tla_files}
    for cfg in cfg_files:
        cfg_path = PurePosixPath(cfg)
        if cfg_path.name.lower() in NON_TLA_CFG_NAMES:
            continue
        if (same := same_dir.get((cfg_path.parent, cfg_path.stem))) is not None:
            return same, cfg
        if TLC_CFG_DIRECTIVE.search(texts[cfg]):
            return tla_stems.get(cfg_path.stem, tla_files[0]), cfg
    return None


def _detect_formal_triggers(
    root: Path, texts: dict[str, str]
) -> tuple[str | None, str | None, str | None, tuple[str, str] | None]:
    owned = [name for name in sorted(texts) if _is_formal_candidate(name)]
    kani_cands = [n for n in owned if n.endswith(".rs") and "kani" in texts[n]]
    crosshair_cands = [
        n
        for n in owned
        if PurePosixPath(n).name == "pyproject.toml" and "crosshair" in texts[n].lower()
    ]
    qnt_cands = [n for n in owned if n.endswith(".qnt")]
    tla_cands = [n for n in owned if n.endswith(".tla")]
    cfg_cands = [n for n in owned if n.endswith(".cfg")] if tla_cands else []
    relevant = [*kani_cands, *crosshair_cands, *qnt_cands, *tla_cands, *cfg_cands]
    if not relevant:
        return None, None, None, None
    skipped = generated_sources(root, relevant)
    kani_file = next(
        (
            n
            for n in kani_cands
            if n not in skipped
            and KANI_PROOF.search(
                without_literals(n, code_without_comments(texts[n], ".rs"))
            )
        ),
        None,
    )
    crosshair_file = next(
        (
            n
            for n in crosshair_cands
            if n not in skipped and _pyproject_uses_crosshair(texts[n])
        ),
        None,
    )
    qnt_file = next((n for n in qnt_cands if n not in skipped), None)
    tla_pair = _matching_tla_pair(
        [n for n in tla_cands if n not in skipped],
        [n for n in cfg_cands if n not in skipped],
        texts,
    )
    return kani_file, crosshair_file, qnt_file, tla_pair


def formal_prover_gate_hits(root: Path, texts: dict[str, str]) -> list[str]:
    """Require matching hard-eng.gates.json gates when formal proofs or specs are tracked."""
    kani_file, crosshair_file, qnt_file, tla_pair = _detect_formal_triggers(root, texts)
    if not any((kani_file, crosshair_file, qnt_file, tla_pair)):
        return []
    commands = _gate_commands(texts)
    found: list[str] = []
    if kani_file and not _has_kani_gate(commands):
        found.append(
            f"{kani_file}:1 defines #[kani::proof] without a `cargo kani` gate in hard-eng.gates.json"
        )
    if crosshair_file and not _has_crosshair_gate(commands):
        found.append(
            f"{crosshair_file}:1 configures CrossHair without a `crosshair check` gate in hard-eng.gates.json"
        )
    if qnt_file and not _has_quint_gate(commands):
        found.append(
            f"{qnt_file}:1 is a Quint spec without a `quint verify` or `quint run` gate in hard-eng.gates.json"
        )
    if tla_pair and not _has_tla_gate(commands):
        tla_file, cfg_file = tla_pair
        found.append(
            f"{tla_file}:1 with {cfg_file} is a TLA+ spec without a `tlc` or `tlc2.TLC` gate in hard-eng.gates.json"
        )
    return found
