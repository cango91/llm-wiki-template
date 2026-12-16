---
description: Prepare, compile, lint, commit, and index a new source into the wiki
---

Ingest the following source into the local LLM wiki using the two-phase deterministic workflow:

Target: $ARGUMENTS

Follow these exact steps to stay fast, accurate, and well within context budget:

1. **Phase 1 — Offline preparation & dedupe (run first):**
   Run `.venv/bin/python scripts/ingest_prepare.py "$ARGUMENTS"` via `shell` (wait for it to finish; do not bypass PDF transcription with `pypdf`).
   - If exit code is `10`, the source is already ingested — report the existing page and stop.
   - Otherwise, read the generated brief at `derived/.staging/<slug>-brief.md`.

2. **Phase 2 — Focused wiki compilation (keep context lean):**
   - Read the extracted source text listed in the brief (in bounded chunks if large) and inspect key figures/frames with `read`.
   - Read **only** the relevant candidate existing pages listed in the brief (or query targeted terms via `.venv/bin/python scripts/wiki_ctl.py search "<query>"`). Do **not** read the full `wiki/index.md` or full `wiki/overview.md`.
   - Create `wiki/sources/<slug>.md` and create/update important concept, entity, and topic pages with bidirectional cross-links.
   - Every page MUST include `summary: "..."` (one concise line) in YAML frontmatter, use extensionless `[[stem|Label]]` wikilinks (`[[stem]]` inside Markdown tables), and escape literal money `$` as `\$` in body text (never in frontmatter or wikilink labels).
   - If the source introduces a major new theme, contradiction, or open question, make a surgical edit to `## Main themes`, `## Open questions`, or `## Known contradictions` in `wiki/overview.md` ONLY.
   - **Never hand-edit** `wiki/index.md`, `wiki/hot.md`, `wiki/indexes/*`, `wiki/log.md`, or the `<!-- BEGIN AUTO-... -->` blocks in `wiki/overview.md`.

3. **Phase 3 — Deterministic finalize (one command):**
   Run `.venv/bin/python scripts/wiki_ctl.py finalize` with `--op ingest`, `--title`, `--bullet` entries, `--commit-msg`, and `--add` for the raw/derived provenance paths listed in the brief.
   - If `finalize` reports any lint errors, fix them immediately and re-run `finalize`.
   - Report what was created/updated, the commit SHA, and any flagged uncertainties or contradictions.
