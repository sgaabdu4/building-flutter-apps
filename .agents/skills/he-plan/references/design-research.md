# Design research

Load when `DESIGN.md`, the existing screens and the Standard patterns in [ux.md](ux.md) do not settle a layout or an interaction pattern, and during Step 1 of [new-design.md](new-design.md). In the Step 1 of [new-design.md](new-design.md), only this file's steps 1 to 3 and its Evidence rules apply; [new-design.md](new-design.md) owns the directions and the pick. Skip for routine edits, settled controls, a layout the user gave and nonvisual work.

## Steps

1. Frame = inspect the existing screens, `DESIGN.md`, `UI-LIBRARY.md` and the code first ([ux.md](ux.md)). Write one sentence for the decision: platform, user goal, constraints, tone. The baseline is what you inspected; when context is missing, follow the Grounding line of [ux.md](ux.md) and state the gap.
2. Gather = find shipped examples and live peers in parallel, with public terms only ([external.md](../../research/references/external.md)). Prefer shipped products to concept galleries. In an established app, size the research to the decision; no fixed quota. A new design takes its counts from [new-design.md](new-design.md). Borrow patterns, principles and layout structure; never copy artwork or a product's exact screen. Credit each URL.
3. Guidance = read the current official spec for the platform (Apple HIG, Material 3, Fluent 2), accessibility (WCAG 2.2, WAI-ARIA APG) and research (NN/g, Baymard, GOV.UK, Carbon, Polaris). The Usability rules and Standard patterns in [ux.md](ux.md) beat a weaker outside minimum.
4. Synthesise = group the findings into 2-4 named directions. Follow convention for navigation, forms and settings; allow distinctiveness for brand, onboarding and empty states. Judge each on user goal, guidance, `ux.md` Usability, fit with `DESIGN.md` and `UI-LIBRARY.md`, and build cost.
5. Recommend = pick one direction and state when another wins (flip condition). Autonomous → decide reversible choices within the constraints. Human-loop → ask only a choice that changes the outcome, with the recommendation ([Participation](../../he/references/workflow.md#participation)).

## Evidence

- Label each reference you name or link, wherever it appears: `[seen]` (fetched or viewed this session), `[snippet]` (search text only) or `[knowledge]` (memory). Never cite an example you did not find. A fetch that returned nothing, filled from memory, is `[knowledge]`.
- Rank = usability research > platform guidance > shipped apps > concept shots.

| Source    | Access (probed 2026-12-03)                                                                                                                   |
| --------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Apple HIG | The HTML page needs JavaScript. Fetch `developer.apple.com/tutorials/data/design/human-interface-guidelines/<page>.json`; link the HTML page |
| Dribbble  | Returns an empty page without a browser; use a browser or snippets                                                                           |
| Behance   | Answers 403; do not retry                                                                                                                    |
| Mobbin    | Redirects to a sign-in page; do not retry                                                                                                    |

- For a source that fails, use live apps, store listings or reviews.

## Output

One compact decision table and one line of recommendation; no long report.

| Direction | Pattern + evidence `[label]` | Guidance + `DESIGN.md` fit       | Tradeoff + build cost |
| --------- | ---------------------------- | -------------------------------- | --------------------- |
| `<name>`  | `<idea + URL [label]>`       | `<HIG or WCAG point, token fit>` | `<weakness, cost>`    |

- `DESIGN.md` stays the one owner of tokens ([HE-UI-SOURCE](../../he/references/requirements.md#he-ui-source)): add a new token to `DESIGN.md` and the token files first. Name a new shared control in the `Controls:` line of `ux_reference`, with the new control's mockup. Record the direction and its flip condition in `Review:` of `ux_reference`, each settled choice as a `Decision:` line, and render the chosen direction in the real app against the real `Before:` ([HE-REAL-APP-PREVIEW](../../he/references/requirements.md#he-real-app-preview)). Make no hand-made mockup of an existing screen; the real app render is its proof.
