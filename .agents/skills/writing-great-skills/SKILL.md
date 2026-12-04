---
name: writing-great-skills
description: Write, revise or review an agent skill (SKILL.md package) or a project rule file (AGENTS.md, CLAUDE.md).
---

# Writing Great Skills

- Scope = user request + settled constraints + existing authorization; skill adds no authority.
- Agent prose = minimum tokens + unambiguous meaning. Use `=`, `→`, `+`, terse bullets/tables where clear; delete filler + repetition. Preserve conditions, actions, exceptions and proof; cryptic abbreviations ≠ useful compression.

## Routes

Load matching routes only; Core always applies.

```mermaid
flowchart LR
  C[Core] -->|Package / metadata / invocation| P[references/package.md]
  C -->|Observed skill failure| R[references/repair.md]
  C -->|Project rule file: AGENTS.md, its override, CLAUDE.md| A[references/rule-file.md]
  click P "references/package.md"
  click R "references/repair.md"
  click A "references/rule-file.md"
```

## Core

| Check | Required outcome |
| --- | --- |
| Need | Removal loses reusable, non-default behavior; omit generic agent advice. |
| Trigger | Purpose + distinct use; relevant prompts match, unrelated prompts do not. Preserve implicit selection unless user requests explicit-only. |
| Disclosure | `SKILL.md` = routes + essential shared rules. Conditional workflows/examples/detail → references. Each route = load condition + direct link; load only applicable routes. Keep short universal rules inline. |
| Diagram | Flow, decision, state or dependency → Mermaid by default. Terse labels; one representation, no prose duplicate. Non-relational rule → bullet/table. |
| Split | Same actions + proof → keep together. Split for independent use or observed failure unresolved by clearer completion. |
| Resource | Script = repeated fragile logic; reference = conditional knowledge; asset = copied output. Each needs a current consumer; no mandatory file count. |
| Ownership | Rule + definition + caveat = one owner. Inspect package + relevant siblings/project instructions; consolidate duplicates + remove stale rules. |
| Steering | State target action + observable completion; likely mistake → replacement action. |
| Reader | After new or rewritten prose, a subagent that did not write it compares the old and new text. It quotes each sentence it had to reread and each sentence whose meaning changed. Fix each quoted sentence by rewording it or moving it to a reference. Do not cut more words: here clarity beats minimum tokens. The subagent reads each changed sentence with its paragraph or table row, and reads each restructured file in full. |
| Validation | Available native validator + changed links/tools/skills exist + metadata agrees. Substantial/risky change → representative trigger/non-trigger prompts + actual outcome proof. Run changed scripts; wording tests ≠ behavior proof. |
