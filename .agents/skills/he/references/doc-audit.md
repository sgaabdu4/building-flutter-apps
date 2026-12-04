# Doc audit

On request only ("audit the docs", "remove stale docs"). No command, no hook. Edit nothing until each finding has evidence; no installs, builds or tests.

## Scope

| Pass        | Reads                                                                                                                                                                                                                   | Never reads                                                                                                                           |
| ----------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| Stale lines | Core docs: each `README.md`, `AGENTS.md`, `CLAUDE.md`, `PRODUCT.md`, `DESIGN.md`, `UI-LIBRARY.md`, `CONTRIBUTING.md`, `ARCHITECTURE.md`, `.github/copilot-instructions.md`, and each doc they link or name by path      | Plans, ADRs, changelogs, handovers, todo lists, generated files, dot-folders (the one exception is `.github/copilot-instructions.md`) |
| Delete      | Handoff notes, session notes, issue logs, e2e evidence, research notes, finished plans of the project (such as `docs/plans/`); core docs only to find and fix each mention of a candidate (a core doc is never deleted) | Hard Eng plans (`features/`, `PLAN.md`), ADRs, dot-folders (except `.github/copilot-instructions.md`, read for mentions only)         |

## Stale lines

- Claim = a doc line that states a fact: path, command, script, env var, flag, port, token value, version, runtime, scope, count, screen, route, role or behavior.
- Check each claim against the code that owns it:

| Claim                   | Check                                                              |
| ----------------------- | ------------------------------------------------------------------ |
| Path, file name         | File exists (`git ls-files`)                                       |
| Command, script         | Manifest scripts, Makefile, CI files                               |
| Env var, flag, port     | Code that reads it, config files                                   |
| Version, runtime, scope | Manifest, lockfile, CI, config                                     |
| Token value, count      | Token files; count the items                                       |
| Behavior                | Read the code that does it; a path or config check alone misses it |

- Finding = doc `file:line` + the evidence of the truth: a code `file:line` or a commit. For a thing that is gone, the evidence is the commands you ran that show it is gone, with their results. No evidence → no finding.
- One empty search does not prove that a thing is gone. Before any finding, run a second search that can find what the first could miss, such as another spelling, a file listing (`git ls-tree`) or the history (`git log -S`, `git log --all -- <path>`).
- Confidence high or medium; drop the rest.
- Fix each finding at the cause: write the current truth in the line, or delete the line when nothing true remains. Never fix from memory or from another doc.
- Prose wall = a section of 8+ lines of running prose that a table or short list says shorter. The audit lists a prose wall that already exists as a style note with its line range and rewrites it per [Writing Great Skills](../../writing-great-skills/SKILL.md); such a wall is not a finding. A change that adds one is a review finding.

Report one table per project, then counts and the docs found clean:

| Kind | Doc:line | Claim (≤15 words) | Truth in code | Confidence |
| ---- | -------- | ----------------- | ------------- | ---------- |

## Delete

A doc is a delete candidate only with all three, each with evidence:

| Part       | Evidence                                                                                                                                                           |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Finished   | The work is done, removed or replaced: commit, code `file:line` or a newer doc that supersedes it                                                                  |
| Facts kept | Each still-true fact lives elsewhere (name where), or nobody needs it                                                                                              |
| Mentions   | Each link and path mention of the doc is found and fixed in the same change: `git grep -n` by file name and by path; a mention in another deleted doc needs no fix |

- A part missing → unsure: list it, never delete it. Old run folders with no retention rule are unsure.
- A finished project plan is a candidate on the same evidence. A Hard Eng plan or an ADR never is.
- A doc that holds personal data (names, emails, phone numbers) → mark `privacy`; never quote the data.
- Report delete and unsure rows only, with the count of docs kept. Use the column names below unchanged; in each Mentions cell, name the searches you ran:

| Doc | Verdict | Finished | Facts kept: each true fact → where | Mentions: search run → hits fixed | Privacy |
| --- | ------- | -------- | ---------------------------------- | --------------------------------- | ------- |

- Delete only the rows with all three parts, fix every mention in the same change, and list each deletion in the reply.
