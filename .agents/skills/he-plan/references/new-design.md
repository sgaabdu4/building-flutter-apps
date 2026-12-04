# New visual design workflow

Load for a new visual app with no established visual `DESIGN.md`, or an explicit full visual redesign. For routine edits or new screens in an established app, skip this file and use [ux.md](ux.md). Complete Steps 1–3 before `Handoff: Approval`. When building web production UI, start from an established accessible UI kit inside `ui_library` per [ui.md](../../codebase-design/references/ui.md), then run Steps 4–5 before calling the UI done.

## 1. Reference Hunter

- Before designing, use [Research](../../research/SKILL.md) + `python3 .hooks/hard-eng.py browser capture <url> --session <name> --name <slug>` to find and screenshot 10 real websites in the niche (or every strong real peer when fewer than 10 live public sites exist; for native mobile/desktop apps, capture real product screenshots or reference galleries). Follow [design-research.md](design-research.md) for evidence labels, source ranking, platform guidance and source access.
- Inspect what makes each site work: layout structure, typography, color roles, spacing rhythm, and visual hierarchy.
- Record the admired sites and what each contributed under `## References` in root `DESIGN.md` ([template](../../he/templates/DESIGN.md)), plus candidate design patterns; finalize the chosen direction's tokens and visual system in `DESIGN.md` after the Step 2 pick.
- Save 3 of the most admired reference screenshots (1–3 when fewer than 3 strong peers exist) in `.hard-eng/refs/` (ignored storage) for Steps 2 and 4.

## 2. Three Mockups

- Build 3 distinct visual directions on one local comparison page (or one per available Step 1 reference when fewer than 3 strong peers exist), each grounded in a different Step 1 reference (never minor color swaps).
- Inspect all directions with `python3 .hooks/hard-eng.py browser` on desktop and mobile, and judge each against the Usability rules in [ux.md](ux.md). Compare them on the criteria of [design-research.md](design-research.md) step 4 (the `DESIGN.md` and `UI-LIBRARY.md` fit only where those files already hold tokens and controls); name the recommended direction and its flip condition.
- For a full redesign of an existing app, the comparison page settles visual direction only: show it first so the user picks a direction (in Autonomous mode, document the chosen direction and why per [Participation](../../he/references/workflow.md#participation)), then render that chosen direction inside the running app in an isolated checkout alongside the unmodified app's real Before baseline for `Handoff: Approval`, per `HE-REAL-APP-PREVIEW` ([ux.md](ux.md)).
- Standalone comparison mockups satisfy the planning preview only when the app has no prior UI; show the rendered comparison page in the conversation and get the user's pick at `Handoff: Approval` before building production UI (in Autonomous mode, document the chosen direction and why per [Participation](../../he/references/workflow.md#participation)).

## 3. AI-Look Ban

Unless the user or brand explicitly asks otherwise, keep the AI-Look Ban starter defaults from [DESIGN.md template](../../he/templates/DESIGN.md) in `## Do's and Don'ts`: no `Inter` font, no purple gradients, no glowing buttons, no serif headline with one italic word, and no four equal stat cards in a row.

If a mockup or page still looks like a generic AI template, discard it and restart from a stronger Step 1 reference.

## 4. Stranger Judge

- Run a fresh-context critique comparing your rendered screenshots against the 1–3 admired Step 1 references:
  `python3 .hooks/hard-eng.py look <page screenshots> --critique --refs <ref1> [<ref2> <ref3>]`
- The fresh reviewer scores the design 1–10 against the references, lists every AI-made tell worst first, and names the top 3 changes needed to reach a 9/10.
- Apply those changes and rerun `--critique` until the score reaches at least 9/10 or the user explicitly accepts the result. Keep the normal PR gate (`python3 .hooks/hard-eng.py look <after images>`) separate for shipping.

## 5. Polish Pass

- Verify UI-kit components inside `ui_library` ([ui.md](../../codebase-design/references/ui.md)) and any tasteful animated accents (such as Magic UI) follow the web motion and `prefers-reduced-motion` rules in [ux.md](ux.md) (`Design system`).
- Inspect every page at the standard capture widths (`390px`, `768px`, `1280px` via `browser capture`). Because `browser capture` closes its session when done, run the explicit `375px` narrow-phone check by opening the URL in a new session (`python3 .hooks/hard-eng.py browser --session <name> open <url>`), setting the viewport (`python3 .hooks/hard-eng.py browser --session <name> set viewport 375 900`), and taking a screenshot or running `browser measure` to catch tight phone overflow. For protected routes, pass `--state <file>` from `browser signin` to `browser capture` and to that initial `open <url>` step (`python3 .hooks/hard-eng.py browser --session <name> --state <file> open <url>`, per [browser.md](../../e2e/references/browser.md#sign-in)) so you inspect the target screen instead of a login page.
- Fix spacing, alignment, overflow, and `:hover`, `:focus-visible`, and `:active` states before calling the UI done.
