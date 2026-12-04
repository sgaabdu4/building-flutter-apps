---
name: visual-artifact
description: Draw an SVG diagram, flowchart, or map. HTML or PDF explainer, infographic, or printable guide explaining how it works.
---

# Visual Artifact

Output = one standalone HTML explainer, custom visual diagram, or general printable PDF that reads cleanly at a glance. Skip all client change reports (one-off or recurring; use [client-report](../client-report/SKILL.md)) and product app screens (use [he-plan](../he-plan/SKILL.md) + [ux.md](../he-plan/references/ux.md)).

## Flow

```mermaid
flowchart LR
  A[Craft + real materials] -->|HTML| H[Capture desktop + mobile]
  A -->|PDF| P[Print PDF + render pages]
  H --> V[Inspect images + fix defects]
  P --> V
```

## Craft rules

- **Light text:** Follow [HE-OUTPUT-PLAIN](../he/references/requirements.md#he-output-plain), with scannable headings and no walls of text.
- **Purpose-built custom diagrams:** Draw inline SVG or bespoke visual layouts tailored to the content (flows, timelines, comparisons, architecture maps). Never pad a page with generic text-in-cards.
- **Progressive disclosure:** Keep top-level copy concise; put secondary detail in tooltips or `<details>` toggles. For PDF output, add print-safe CSS (`@media print`) so tooltips or collapsed details do not drop required context on paper.
- **Chunking:** Group information into 3–5 items per group, row, or section to keep cognitive load low.

## Real materials + verified data

- When the artifact references real people, live products, or real-world metrics, fetch real photos (circular-cropped avatars for people), real annotated screenshots with callout marks and labels captured via `python3 .hooks/hard-eng.py browser`, and real figures from primary sources with clickable links. Do not substitute generic placeholder shapes and invented text where real media or primary evidence exists.
- **Data integrity:** Verify every number against a primary source before placing it in the main body. Any number that cannot be verified stays out of the main body and is marked `"unverified"` in a note.
- Apply [publication privacy](../he-ship/references/checks.md#publication-privacy) before committing files or sharing externally.

## Rendered verification before delivery

- **HTML:** Capture desktop (`1280px`) and mobile (`390px`) screenshots with `python3 .hooks/hard-eng.py browser capture <url> --session <name>`, then open and inspect the actual rendered images. Fix broken images, horizontal overflow, cut-off diagrams, or cramped/unreadable text, and re-verify before sharing.
- **PDF:**
  - Write the PDF and page renders to a temporary directory outside the repo (`OUT=$(mktemp -d)`).
  - Print the HTML via headless Chrome (use the installed Chrome binary, for example `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` on macOS):
    `"<chrome>" --headless --no-pdf-header-footer --print-to-pdf="$OUT/artifact.pdf" "file://$ABS_HTML"`
  - Render every page to PNG (`pdftoppm -r 90 -png "$OUT/artifact.pdf" "$OUT/page"` or `uv run --no-project --with pymupdf python -I -c "import sys,pymupdf; [p.get_pixmap(dpi=90).save(f'{sys.argv[2]}-{i+1}.png') for i,p in enumerate(pymupdf.open(sys.argv[1]))]" "$OUT/artifact.pdf" "$OUT/page"`), then open every page image.
  - Fix blank gaps, clipped content, orphan headings, or unreadable text, reprint, and re-inspect before delivering. Copy only the verified PDF to the user-requested destination path (keep temp renders outside the repo). A page not inspected = a document not ready to send.
