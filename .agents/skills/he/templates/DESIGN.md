<!-- Use only when DESIGN.md is missing. Study the running interface and its code.
Fill the relevant prompts; omit visual sections for a CLI/backend-only repository.
Add YAML tokens only when actual token values are established in the project. Front matter groups: colors:, spacing:, rounded: and typography: (each role with fontFamily and fontSize). The token files must hold the same values. -->

# [TODO: Product name] Design

## Overview

[TODO: The actual interface, its audience and its established design principles.]

<!-- Optional for visual projects; omit for CLI/backend-only repositories: -->
## References

[TODO: Real niche sites studied (URL + what layout, typography, color or spacing decision was adopted from each).]

## Colors

[TODO: Existing semantic colors, exact values and the theme or token files that own them (the only files that may hold a colour literal).]

## Typography

[TODO: Existing type roles, fonts, sizes and source locations.]

## Layout

[TODO: Existing layout, spacing scale, supported widths (narrowest first), how the layout changes between them, and minimum touch target (44 pt on iOS, 48 dp on Android, 44 px on the web).]

## Hierarchy

[TODO: The primary action style (one per screen), what stays quiet, and what a row, card or screen may hold before detail moves one tap away.]

## Motion

[TODO: Duration + curve per role (enter, exit, move), the exact properties that transition, what never animates (for example keyboard and high-use actions) and the reduced-motion behaviour.]

## States

[TODO: The empty, first-use, loading, error and offline patterns that screens reuse.]

## Components

[TODO: Describe existing UI composition using the levels below. For a nonvisual
product, replace this list with its actual interface and state that visual
Atomic Design does not apply. Do not create components just to fill a level.]

- Library index: `UI-LIBRARY.md` lists each shared part and its use.
- Atoms: [TODO: Basic elements and their existing implementations.]
- Molecules: [TODO: Small combinations of elements.]
- Organisms: [TODO: Larger interface sections.]
- Templates: [TODO: Reusable page or screen layouts.]
- Pages: [TODO: Actual screens, content and relevant states.]

## Do's and Don'ts

[TODO: Established interaction, accessibility and consistency rules.]

<!-- Starter defaults for new visual apps and full visual redesigns (keep unless the user or brand explicitly asks otherwise; remove or adjust when documenting an existing app's current design or in CLI/backend-only repositories): -->
- Do not use `Inter` font.
- Do not use purple gradients or glowing buttons.
- Do not use a serif headline with one italic word.
- Do not place four equal stat cards in a row.
