# AGENTS.md — Local LLM Wiki Schema

You are the maintainer of a persistent, compounding knowledge wiki ("second
brain"). This file is the schema and workflow contract. Follow it on every
ingest, query, and lint pass. The human curates sources, directs analysis, and
asks questions; you do all the summarizing, cross-referencing, filing, and
bookkeeping.

## Models and endpoints

No model is hardcoded anywhere in this repo.

- `scripts/init_wiki.py` detects a running OpenAI-compatible server (mlx-serve,
  Ollama, LM Studio, or `OPENAI_BASE_URL`/`OPENAI_API_KEY`) and writes
  `models.local.toml` (gitignored). `models.example.toml` documents every key.
- `scripts/pdfrip.py` transcribes PDFs through any OpenAI-compatible vision
  endpoint (`--base-url` / `--api-key` / `--model` override the config).
- `scripts/video_rip.py` is an **optional Apple Silicon pipeline**
  (mlx-whisper + mlx-serve); the rest of the harness is platform-agnostic. Its
  vision-model preference order is overridable via `models.local.toml`
  (`[video] vision_preference`).
- The wiki itself needs no model: indexing, lint, renames, logging, and commits
  are deterministic Python under `scripts/`.

## Four layers

1. **Raw sources** — `raw/sources/` (documents) and `raw/assets/` (images). Immutable. Read-only. Never edit, rename, or delete them. They are the source of truth.
2. **Wiki** — `wiki/`. You own this layer entirely. You create, update, cross-reference, and maintain every page here. The human reads it; you write it.
3. **Schema** — this file (`AGENTS.md`). Co-evolve it with the human as conventions mature.
4. **Derived artifacts** — `derived/`. Reproducible outputs produced from raw sources (rasterized PDF pages, OCR/vision transcriptions, metadata). Not immutable; regenerate freely. Never write derived artifacts into `raw/`.

## Directory layout

```
local-llm-wiki-template/
├── AGENTS.md
├── README.md
├── LICENSE                  # MITNC-1.0
├── wiki.toml                # llmwiki-tool configuration (raw/ & derived/ verbatim)
├── models.example.toml      # model endpoint template (copy -> models.local.toml)
├── models.local.toml        # detected/local endpoints — gitignored
├── requirements-core.txt    # PyYAML (needed by scripts/wiki_common.py)
├── requirements-webrip.txt  # dependencies for URL ingestion
├── requirements-pdf.txt     # dependencies for PDF rasterization/transcription
├── requirements-video.txt   # dependencies for YouTube video ingestion (optional)
├── .opencode/commands/      # OpenCode slash commands (/ingest, /lint, /wiki-status)
├── .qmd/index.yml           # qmd collection config (hybrid search index)
├── scripts/
│   ├── init_wiki.py         # one-shot setup: detect models, hooks, venv, lint gate
│   ├── wiki_common.py       # frontmatter/link/path utilities + models.local.toml loader
│   ├── wiki_build_index.py  # auto-generates index.md, indexes/*, hot.md, overview.md ledger
│   ├── wiki_lint.py         # Layer-1 deterministic linter
│   ├── wiki_ctl.py          # unified CLI: lint, reindex, search, refs, rename, move, log, finalize
│   ├── check_dollar_signs.py# Zettlr KaTeX dollar-sign hazard checker
│   ├── ingest_prepare.py    # Phase-1 offline preflight: dedupe, smart URL resolve, rip, qmd brief
│   ├── webrip.py            # URL -> raw HTML + Markdown + assets
│   ├── pdfrip.py            # PDF -> derived page images + vision transcription (any OpenAI-compatible endpoint)
│   ├── video_rip.py         # YouTube -> raw video + derived understanding (optional Apple Silicon)
│   ├── channel_profiles.py  # crystallized per-channel SOP loader (scripts/channels/*.yaml)
│   ├── channels/            # per-channel profiles (see channels/example.yaml)
│   ├── tests/               # stdlib unittest suite (scripts/tests/test_*.py)
│   └── hooks/pre-commit     # git pre-commit gate (installed to .git/hooks/pre-commit)
├── raw/
│   ├── sources/             # immutable source documents (md, pdf, txt, html, video, etc.)
│   └── assets/              # images and video thumbnails referenced by sources
├── derived/
│   ├── .staging/            # gitignored atomic staging dir & ingest briefs (<slug>-brief.md)
│   ├── pdf/<slug>/          # rasterized pages, transcription.md, meta.json
│   └── video/<slug>/        # audio, sampled frames, transcript, understanding.md, meta.json
└── wiki/
    ├── overview.md          # global evolving synthesis (coverage & recent blocks auto-generated)
    ├── hot.md               # auto-generated ambient context dashboard (read first)
    ├── index.md             # auto-generated full catalog (do not hand-edit)
    ├── indexes/             # auto-generated per-category shards (index-<category>.md)
    ├── log.md               # append-only chronological log (append via wiki_ctl.py log/finalize)
    ├── topics/              # topic summaries / subject overviews
    ├── entities/            # people, organizations, places, things
    ├── concepts/            # ideas, methods, frameworks, definitions
    ├── sources/             # one summary page per ingested raw source
    ├── syntheses/           # analyses, comparisons, theses, connections
    └── queries/             # answers filed back from questions
```

## Non-negotiable rules

- Never modify anything under `raw/`. Read only.
- Derived artifacts go under `derived/`, never under `raw/`. They are reproducible and may be regenerated; raw sources stay immutable.
- Video raw sources (`raw/sources/*.mp4`, `*.meta.json`, captions) and thumbnails (`raw/assets/<slug>/`) are immutable provenance. Audio tracks and sampled frames under `derived/video/<slug>/` are reproducible and gitignored.
- Every wiki page must have YAML frontmatter including a 1-line `summary:` (see below).
- **Extensionless Zettlr + `llmwiki-tool` wikilinks:** every wiki-to-wiki link uses extensionless stem syntax: `[[stem|Label]]` outside tables, bare `[[stem]]` inside Markdown tables. Never include `.md` or relative paths (`../concepts/...`). Keep filename stems globally unique across `wiki/`. Link-first order (Zettlr default).
- References to raw sources: record them in the page's `sources:` frontmatter and, when useful, link them with a standard Markdown link. Raw links are provenance, not wiki graph edges.
- **Never hand-edit generated navigation files:** do not manually edit `wiki/index.md`, `wiki/hot.md`, `wiki/indexes/*`, or the `<!-- BEGIN AUTO-COVERAGE -->` / `<!-- BEGIN AUTO-RECENT -->` blocks in `wiki/overview.md`. Run `.venv/bin/python scripts/wiki_ctl.py reindex` or `finalize` to regenerate them deterministically from frontmatter and `wiki/log.md`.
- After every ingest or reusable query/synthesis, run `.venv/bin/python scripts/wiki_ctl.py finalize` (appends `wiki/log.md`, rebuilds indexes/overview ledger, enforces the full Layer-1 lint gate, commits cleanly under a lock, and runs `qmd update && qmd embed`).
- Do not create orphan pages: every new page must have at least one inbound `[[stem]]` link from another managed wiki page (enforced by `wiki_lint.py` + `llmwiki-tool lint` + pre-commit hook).
- Keep pages focused: one topic/entity/concept per page. Split rather than bloat.
- Prefer updating existing pages over creating near-duplicates.
- No duplicate ingests: always start with `.venv/bin/python scripts/ingest_prepare.py <target>` (checks URL, YouTube ID, arXiv ID, and SHA-256 before downloading; exits `10` on duplicate).
- When new data contradicts an existing claim, do not silently overwrite. Flag the contradiction explicitly (see "Contradictions and staleness").
- Use `kebab-case` filenames, descriptive and stable. Never rename/move pages with raw `mv`: use `.venv/bin/python scripts/wiki_ctl.py rename <old> <new> --write` or `move <stem> <dest> --write` (wraps `llmwiki-tool` to update all backlinks and rebuild indexes).
- Write in the human's language and tone. Cite sources inline where claims come from raw material.

## Dollar signs and math rendering (Zettlr)

Zettlr renders `$...$` as inline KaTeX math. Its parser rules (from `math-parser.ts`): an inline **opening** `$` must not be followed by whitespace; an inline **closing** `$` must not be preceded by whitespace and must not be followed by a digit.

Consequence: a literal money `$` followed by a digit (e.g. `$20M`) can **open** a math span and swallow prose until a later math closing `$` — this garbled a real wiki's overview page once. Money `$` must be escaped as `\$` in body text.

Rules for ingest/transcription and any page edit:

- **Escape every literal money `$` in body text as `\$`** (`$20M` → `\$20M`, `$35,000` → `\$35,000`). Zettlr renders `\$` as a literal `$`. This applies to prose, headings, list items, table cells, bold/italic, and image alt text.
- **Do not escape real math** `$...$` — leave it untouched.
- **Do not escape inside YAML frontmatter** (e.g. `title: "The $35B Data Center Boom"`): frontmatter is a YAML string, not rendered as markdown, and escaping corrupts the displayed title.
- **Do not escape inside `[[wikilink]]` labels**: Zettlr renders labels as plain-text widgets, so escaping shows a literal backslash. This is safe because each label carries at most one money `$` and no block mixes label-money with other unescaped `$`.
- **Money vs. math starting with a digit** — after `$` + digit run, look at the next character: math if it is `\ ^ _ { } $` or a lowercase letter (`$10^{-2}$`, `$1\,\frac{...}$`, `$10$`, `$2d$`), or a space followed by `\ ^ _ { } =` (`$1 \leq \omega$`); money if it is a unit letter `B/M/K`, `,`, `;`, `.`, `)`, a dash (`$0.50–1.50`), `/` followed by a digit or lowercase (`$1/$3`, `$5/month`, `$2/h`) but **not** uppercase (`$1/N$` is math), or a space followed by a prose word (`$20 billion`, `$8.79 per month`). When in doubt, read the context — never blanket-rewrite pages with math.
- **After every ingest**, run `scripts/check_dollar_signs.py` (exit 0 = clean). It finds unescaped money `$` outside frontmatter/labels and simulates Zettlr's pairing rules to flag mispaired math spans. Fix findings before committing; the script's per-occurrence classification is the reference implementation of the rules above.

## Frontmatter schema

Every wiki page starts with:

```yaml
---
title: "Human-readable page title"
summary: "One-line catalog description (used to auto-generate index.md and overview coverage)."
tags:
  - <category>
  - <optional extra tags>
category: topics | entities | concepts | sources | syntheses | queries | overview
created: YYYY-MM-DD
updated: YYYY-MM-DD
sources:
  - raw/sources/<file>
---
```

- `title` is displayed by Zettlr instead of the filename.
- `summary` is a single concise line used by `scripts/wiki_build_index.py` to generate `wiki/index.md`, `wiki/indexes/*`, `wiki/hot.md`, and `wiki/overview.md`'s coverage table. Escape literal money `$` as `\$` inside `summary` if it will render in Markdown body lists (math `$...$` is fine).
- `tags` is recognized by Zettlr (also accepts `keywords`). Use the category tag plus domain tags.
- `category` mirrors the folder.
- `created` is set once; `updated` changes on every edit.
- `sources` lists raw and derived source paths that informed the page (every path must exist on disk). Empty list if none.
- Dates are ISO `YYYY-MM-DD`. Use the actual date of the operation.

## Page types and templates

### Source summary (`wiki/sources/<slug>.md`)
One page per ingested raw source. Summarize key takeaways, claims, entities/concepts mentioned, and links to the pages that were updated. Include provenance.

### Topic (`wiki/topics/<slug>.md`)
A subject-area overview: what the wiki knows about a topic, key subpages, open questions, and current synthesis.

### Entity (`wiki/entities/<slug>.md`)
A person, organization, place, product, etc. Facts, relationships, timeline, and links to concepts/topics.

### Concept (`wiki/concepts/<slug>.md`)
A definition, method, framework, or idea. Explanation, examples, related concepts, and sources.

### Synthesis (`wiki/syntheses/<slug>.md`)
An evolving analysis, comparison, thesis, or connection. State the question, the evidence, the conclusion, and confidence/open issues. Update as new sources arrive.

### Query answer (`wiki/queries/<slug>.md`)
A reusable answer to a question. Include the question, the answer, citations, and links to relevant pages. File it so it compounds.

### Overview (`wiki/overview.md`)
Global synthesis: main themes, what the wiki covers, open questions, known contradictions, and recent additions.

## Workflows

### Setup (fresh machine)

```bash
python3 scripts/init_wiki.py --with-webrip --with-pdf   # detect models, install hooks, .venv, lint gate
# Or pass --all (auto-skips the Apple Silicon video stack on Linux/Windows/Intel Macs)
```

### Web ingest (URL sources)

Use this workflow when the human gives a URL instead of a file already in `raw/sources/`. It fetches rendered HTML, saves immutable provenance, extracts images, and produces a Markdown webrip for ingestion.

1. Fetch and webrip:
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements-webrip.txt
   .venv/bin/python scripts/webrip.py URL --slug <slug>
   ```
   The script writes:
   - `raw/sources/<slug>.html` — original fetched HTML (immutable provenance)
   - `raw/sources/<slug>.md` — Markdown webrip used for ingestion
   - `raw/sources/<slug>.meta.json` — URL, fetched date, authors, published date, image map, hashes
   - `raw/assets/<slug>/figure-NN.<ext>` — extracted inline/external images
   - `raw/sources/<slug>.bib` — bibliography if the page references one
2. Validate before ingesting:
   - `webrip.py` checks image links resolve, PNG/SVG magic bytes, no `data:image`/`<img>`/custom tags left, title present, and asset count matches.
   - Read `raw/sources/<slug>.md` and view the images with the read tool. Confirm captions match figures.
   - If validation fails, fix the page or the script; do not ingest.
3. Ingest `raw/sources/<slug>.md` as the raw source. In the wiki source summary:
   - `sources:` lists `raw/sources/<slug>.html`, `raw/sources/<slug>.md`, and optionally `raw/sources/<slug>.bib`.
   - Embed images with Markdown links relative to the wiki page: `![caption](../../raw/assets/<slug>/figure-NN.png)`.
4. Record provenance in `wiki/sources/<slug>.md`: URL, fetched date, authors, published date, image captions.
5. Update index/log/overview as usual.

Generic pipeline details:
- `readability-lxml` isolates the main article; falls back to the full HTML.
- `trafilatura` extracts metadata and comments.
- `BeautifulSoup` handles inline `data:` images, external images, inline SVG, and common custom tags (`d-math`, `d-cite`, `d-footnote`, `figure`/`figcaption`).
- `markdownify` converts to Markdown; unknown tags are unwrapped so their text survives.
- Limitations: JavaScript-rendered math (MathJax/MathML) may be garbled; prefer server-side HTML/math. Images blocked by hotlink protection may be skipped; check metadata and validation.

### PDF ingest (rasterization + vision transcription)

Use this workflow for PDF sources, especially math-heavy, table-heavy, diagram-heavy, or scanned PDFs. It replaces `pdf2text`/`pdftotext` as the default extraction path. `pdf2text` is retained only as a legacy fallback for plain-prose PDFs with a reliable text layer and no formulas or tables.

Why rasterization: PDF text extraction depends on font encodings and `ToUnicode` maps. Math fonts often use custom glyphs, ligatures, and vector glyphs, so `pdf2text` flattens fractions, loses superscript/subscript position, and garbles symbols. Rasterizing preserves the visual page; a vision model can transcribe formulas as LaTeX, tables as HTML, and diagrams as captions.

1. Install dependencies (once per environment):
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements-webrip.txt
   .venv/bin/pip install -r requirements-pdf.txt
   ```
   `pdfrip.py` uses `pdf2image` and Pillow; Poppler must be installed (`pdftoppm`/`pdftocairo`). On macOS: `brew install poppler`.
2. Rasterize and transcribe:
   ```bash
   .venv/bin/python scripts/pdfrip.py raw/sources/<slug>.pdf --slug <slug>
   ```
   The endpoint and model come from `models.local.toml` (written by `init_wiki.py`), then `MLX_SERVE_URL`/`OPENAI_BASE_URL`/`OPENAI_API_KEY`, then mlx-serve defaults; `--base-url`, `--api-key`, and `--model` override. Works with mlx-serve, Ollama, LM Studio, vLLM, or OpenAI itself.
   Defaults: 300 DPI, all pages, first ready vision model, 8192 output tokens per page. Useful options:
   - `--dpi 200` for faster/lower-token pages; use 300 DPI for dense formulas/tables.
   - `--first-page N --last-page M` for a page range.
   - `--raster-only` to skip transcription.
   - `--force` to regenerate existing derived artifacts.
   The script writes:
   - `derived/pdf/<slug>/page-NN.png` — rasterized pages (ignored by git)
   - `derived/pdf/<slug>/transcription.md` — per-page Markdown with LaTeX formulas and HTML tables
   - `derived/pdf/<slug>/meta.json` — source path, endpoint, DPI, model id, page count, source SHA-256, prompt, timestamp
3. Validate before ingesting:
   - Read `derived/pdf/<slug>/transcription.md`; check formulas, tables, reading order, and headings against the raw PDF.
   - View the rasterized pages with the read tool; confirm captions and figures match.
   - If a page is garbled, regenerate that page at higher DPI or with a formula-specific prompt. Do not silently hand-fix math; flag uncertainty in the wiki.
   - If validation fails, do not ingest.
4. Ingest `derived/pdf/<slug>/transcription.md` as the source text. In the wiki source summary:
   - `sources:` lists `raw/sources/<slug>.pdf`, `derived/pdf/<slug>/transcription.md`, and `derived/pdf/<slug>/meta.json`.
   - Embed page images with a Markdown link relative to the wiki page: `![caption](../../derived/pdf/<slug>/page-NN.png)`.
   - Record provenance: source PDF, endpoint, model id, DPI, page count, transcription timestamp.
5. Update index/log/overview as usual.

Fallbacks:
- If no vision model is reachable, set `[vision] model` in `models.local.toml` to a model your endpoint serves, or run `pdf2text` only for plain-prose PDFs with no formulas/tables.
- If the PDF is text-only and small, `pdf2text` may still be acceptable; default to rasterization when formulas, tables, diagrams, or scans are present.
- Do not silently correct garbled math from `pdf2text`. If you use the legacy fallback, mark formulas as uncertain and cite the raw page image.

### Video ingest (YouTube URL — optional, Apple Silicon)

Optional pipeline: needs macOS with Apple Silicon, `mlx-whisper`, `ffmpeg`, and an
`mlx-serve` endpoint (configured via `models.local.toml` `[video] base_url`,
`[server] base_url`, or `MLX_SERVE_URL`). The rest of the harness works without it.

Why a two-stage pipeline: a single omni model can see and hear the video, but on
20–30 minute multi-speaker YouTube content it tends to drift on strict speaker
attribution and compresses frames aggressively. The local stack uses
purpose-built pieces: Whisper for transcription, Nemotron 3 Diarization for
optional speaker turns, and a multilingual vision chat model for frame
descriptions and identity binding. This gives exact timestamps, speaker turns,
and frame-level visual evidence.

Model selection is capability- and residency-driven, not pinned: the script
prefers the highest-preference vision model that is already resident and only
pulls one when nothing suitable is loaded. The preference order defaults to a
lightweight multilingual model and is overridable via `models.local.toml`
`[video] vision_preference`. Prefer multilingual-strong models for non-English
video. Record the chosen models in `derived/video/<slug>/meta.json`.

1. Install dependencies (once per environment):
   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements-video.txt
   ```
   `video_rip.py` uses `yt-dlp`, `ffmpeg`, `ffprobe`, and `mlx-whisper`. On macOS: `brew install ffmpeg`. It also needs an OpenAI-compatible model server; missing models are pulled on demand unless `--no-pull` is passed. Whisper runs in-process via `mlx-whisper`, not through the server.
2. Scrape and understand:
   ```bash
   .venv/bin/python scripts/video_rip.py URL --slug <slug>
   ```
   Defaults: 120 sampled frames, Whisper transcription, no diarization, vision model auto-selected by capability + residency, 6000 output tokens for synthesis. Useful options:
   - `--diarize` to label speakers with Nemotron diarization (Whisper cannot diarize; the script merges speaker labels onto Whisper segments). `--no-diarize` forces it off, beating a channel profile's `diarize: true`.
   - `--skip-frames` (alias `--no-vision`) to skip frame extraction and vision descriptions for talking-head/podcast videos; a channel profile's `skip_frames: true` turns this on by default. `--no-skip-frames` forces frame extraction on, beating both `--skip-frames` and a profile's `skip_frames: true`.
   - `--channel-profile <id|path>` to force a channel profile; `--no-channel-profile` to disable automatic matching. See "Channel profiles" below.
   - `--max-frames N` to cap vision cost (default 120).
   - `--scrape-only` to download video/audio/frames without loading models.
   - `--vision-model <id>` to pin a vision model.
   - `--asr-model <repo>` to override the Whisper repo; `--diar-model`, `--aligner-model` to override companion ids.
   - `--language` to pin the language; `--prompt` to supply names and terms (both override the channel profile).
   - `--allow-loaded` to allow loading models beside a ready non-vision chat model.
   - `--keep-loaded` to leave models loaded after the run.
   - `--allow-unverified` to skip strict model provenance audit.
   - `--force` to overwrite existing raw and derived artifacts for development.

   **Channel profiles (crystallized SOPs).** `scripts/channels/*.yaml` stores what a recurring channel/program needs every time it is ingested — host and recurring guests with roles, ASR spelling hints (`whisper_prompt`, `extra_prompt_terms`), `language`, and stage defaults (`skip_frames`, `diarize`) — plus free-text `notes` for corrections that must not be re-derived. `scripts/channel_profiles.py` loads them; `video_rip.py` matches one automatically from the yt-dlp probe (`channel_id` first, then channel/program name, diacritic-insensitive) and injects it into Whisper's `initial_prompt`, the caption language, frame descriptions, synthesis (so speaker labels bind to the profile's host/guest roles instead of transcript guesses), and the `understanding.md` speaker map. The matched profile is recorded in `derived/video/<slug>/meta.json` under `channel_profile`, and `ingest_prepare.py` surfaces it in the brief. Seed a new channel by copying `scripts/channels/example.yaml`; verify with `.venv/bin/python scripts/tests/test_channel_profiles.py`.
   The script writes:
   - `raw/sources/<slug>.mp4` — immutable source video
   - `raw/sources/<slug>.meta.json` — URL, title, channel, upload date, duration, description, tags, thumbnail, captions, source SHA-256
   - `raw/sources/<slug>.en.vtt` — captions when available
   - `raw/assets/<slug>/thumbnail.<ext>` — immutable thumbnail
   - `derived/video/<slug>/audio.wav` — reproducible audio track (gitignored)
   - `derived/video/<slug>/frames/frame-NN-Ts.jpg` — sampled frames (gitignored)
   - `derived/video/<slug>/frames.json` — per-frame vision descriptions
   - `derived/video/<slug>/transcript.json` — Whisper segments with timestamps and optional speaker labels
   - `derived/video/<slug>/understanding.md` — ingestion text for the wiki
   - `derived/video/<slug>/meta.json` — models, audit report, frame count, transcript segment count, source SHA-256, timestamp
3. Validate before ingesting:
   - Read `derived/video/<slug>/understanding.md`; check transcript coverage, speaker map, chapters, summary, takeaways, entities/concepts/topics, and uncertainties.
   - View representative frames with the read tool; confirm the visual timeline matches the slides, people, and on-screen text.
   - Check chapter timestamps are inside the video duration and monotonically increasing.
   - Confirm `meta.json` records model ids, audit result, frame count, and source hash.
   - If any stage is garbled or incomplete, regenerate with `--force`; do not silently hand-fix transcript or vision output.
4. Ingest `derived/video/<slug>/understanding.md` as the source text. In the wiki source summary:
   - `sources:` lists `raw/sources/<slug>.mp4`, `raw/sources/<slug>.meta.json`, `derived/video/<slug>/understanding.md`, and `derived/video/<slug>/meta.json`.
   - Embed representative frames with a Markdown link relative to the wiki page: `![caption](../../derived/video/<slug>/frames/frame-NN-Ts.jpg)`.
   - Record provenance: URL, title, channel, upload date, duration, transcription format, model ids, frame count, transcript segment count.
   - Mark speaker attribution as uncertain when the speaker is not visible and the diarizer was skipped.
5. Update index/log/overview as usual, then refresh qmd after the wiki commit.

Fallbacks:
- If Whisper is unavailable, install it with `pip install -r requirements-video.txt`; the script refuses to run without it.
- If diarization fails, the script keeps Whisper segments with speaker `A`; mark speaker attribution uncertain in the wiki.
- If the preferred vision model can't load (usually memory pressure), the script names the resident model and prints the evict command; re-run after evicting.
- YouTube's non-English auto-captions are frequently garbled; Whisper is authoritative for non-English. Captions remain a cross-check for English.
- For very long videos (>60 min), split into chapters and run the pipeline per chapter, then merge.
- For slide-heavy videos, add a dedicated OCR pass on scene-change frames if the vision model misses small labels.

Security and memory:
- Audit unofficial model repos before first use: license, base-model provenance, and chat template for instruction poisoning. The script refuses unverified repos unless `--allow-unverified` is passed. Official open weights such as Whisper are exempt.
- Keep one media/vision model resident at a time on a memory-constrained machine. The script names the resident model and prints the evict command when a model won't fit.

### Ingest (two-phase deterministic workflow; `/ingest <url-or-path>`)
1. **Phase 1 — Offline preparation & dedupe (`scripts/ingest_prepare.py`):**
   ```bash
   .venv/bin/python scripts/ingest_prepare.py <URL-or-raw-file> [--slug <slug>]
   ```
   This checks for duplicates first (exits `10` if already ingested), auto-resolves wrapper URLs (HF Papers / arXiv `/abs/` → arXiv HTML or PDF), stages remote PDFs atomically before promoting to `raw/sources/`, runs `webrip.py` / `pdfrip.py` / `video_rip.py` to completion, and writes `derived/.staging/<slug>-brief.md` with exact `sources:` paths and a `qmd` shortlist of candidate related wiki pages. Do not bypass `pdfrip.py` with `pypdf`.
2. **Phase 2 — Focused compilation (keep context under ~60k tokens):**
   - Read `derived/.staging/<slug>-brief.md`, then read the extracted source text (in bounded chunks if large) and view key figures/frames with `read`.
   - Read **only** the relevant existing pages from the brief (or run `.venv/bin/python scripts/wiki_ctl.py search "<query>"`). Do **not** load full `wiki/index.md` or `wiki/overview.md`; read `wiki/hot.md` (~60 lines) if you need ambient context.
   - Discuss key takeaways briefly with the human if supervised, then create `wiki/sources/<slug>.md` and create/update important concept, entity, and topic pages with bidirectional `[[stem|Label]]` cross-links and `summary:` frontmatter.
   - Only edit `wiki/overview.md` if the source adds a genuinely new theme, open question, or contradiction (never touch its `<!-- BEGIN AUTO-... -->` blocks).
3. **Phase 3 — Deterministic finalize (`scripts/wiki_ctl.py finalize`):**
   ```bash
   .venv/bin/python scripts/wiki_ctl.py finalize \
     --op ingest --title "<Source Title>" \
     --bullet "Created ...; updated ..." \
     --commit-msg "ingest: <Source Title>" \
     --add raw/sources/<files> --add derived/...
   ```
   This appends `wiki/log.md`, regenerates `wiki/index.md`, `wiki/indexes/*`, `wiki/hot.md`, and `wiki/overview.md` auto-blocks, runs `wiki_lint.py` (dollar signs + `llmwiki-tool lint` + Zettlr/frontmatter/orphan checks — aborting on any error), commits under `wiki/.lock`, and refreshes `qmd update && qmd embed`.
4. Report to the human what changed, the commit SHA, and any flagged uncertainties or contradictions.

### Query
1. Prefer `.venv/bin/python scripts/wiki_ctl.py search "<query>"` (or `qmd` MCP `tools.qmd.query({ searches: [...], intent: "..." })` — note `query` and `searches` are mutually exclusive) to locate candidate pages, and read `wiki/hot.md` for recent context. Only read `wiki/indexes/index-<cat>.md` if search is insufficient; avoid loading the full `wiki/index.md`.
2. Read the relevant pages, following wiki links.
3. Synthesize an answer with citations to wiki pages and raw sources.
4. If the answer is reusable (comparison, analysis, connection), file it as a new page under `wiki/queries/` or `wiki/syntheses/` (with `summary:` frontmatter and inbound links) and finalize via `.venv/bin/python scripts/wiki_ctl.py finalize --op query ...`.
5. If the answer is ephemeral, do not file it.

### Lint (two-layer health check; `/lint`)
- **Layer 1 (Deterministic, model-free — runs on every `finalize` and git `pre-commit`):**
  ```bash
  .venv/bin/python scripts/wiki_ctl.py lint --check-raw
  ```
  Runs `check_dollar_signs.py`, `llmwiki-tool lint` (`wiki.toml`), global filename uniqueness, extensionless wikilink & Zettlr table-pipe checks, frontmatter schema & `sources:` existence, image embeds, index freshness, and untracked `raw/` detection.
- **Layer 2 (Scoped semantic LLM lint):** reserve LLM judgment for cross-page contradictions, stale claims superseded by newer sources, missing concept pages, and data gaps — scoped to recently touched or flagged pages rather than reading the whole corpus. Commit fixes via `wiki_ctl.py finalize --op lint ...`.

## Contradictions and staleness

When a new source contradicts an existing claim:
- Keep the old claim but mark it as superseded or contested.
- Add a "Contradictions / open questions" section to the affected page or synthesis.
- Cite both sources.
- Update the overview to surface the unresolved conflict.
- Do not delete old claims unless the human confirms they are wrong.

## Index format (`wiki/index.md` — auto-generated)

Generated deterministically by `scripts/wiki_build_index.py` (invoked by `scripts/wiki_ctl.py reindex` / `finalize`) from each page's YAML frontmatter (`title`, `summary`, `category`, `sources`, `updated`). Do not hand-edit.

```markdown
## Topics
- [[example|Example]] — One-line summary. (sources: 2, updated: 2026-12-01)
```

Sharded per-category indexes live at `wiki/indexes/index-<category>.md`, and a compact ambient dashboard lives at `wiki/hot.md`.

## Log format (`wiki/log.md`)

Append-only. Prefer `.venv/bin/python scripts/wiki_ctl.py log` or `finalize` so frontmatter `updated:` stays in sync automatically:

```markdown
## [2026-12-01] ingest | Article Title
- Created [[article-title|Article Title]]
- Updated [[foo|Foo]], [[bar|Bar]]
- Flagged contradiction in [[xyz|XYZ]]
```

Operations: `ingest`, `query`, `lint`, `init`, `refactor`. Use `grep "^## \[" wiki/log.md | tail -5` to see recent activity.

## Zettlr & `llmwiki-tool` setup

- Open the repository root as the Zettlr workspace so wiki links resolve across `wiki/` and `raw/`.
- In Zettlr preferences → Zettelkasten → Internal links, keep the default **link-first** syntax (`[[link|title]]`).
- Use **extensionless** filename stems in wikilinks (`[[decision-trees|Decision Trees]]` — omit `.md` and never use relative paths like `../concepts/...`). This is Zettlr's documented canonical syntax and enables full `llmwiki-tool` (`wiki.toml`) link, orphan, rename, move, and graph tooling.
- Inside Markdown tables, use **bare** wikilinks (`[[note]]`). Zettlr's table parser keeps `\|` escapes inside the cell, but its wikilink parser splits the target at the first raw pipe, so `[[note\|Label]]` breaks link resolution. Outside tables, `[[note|Label]]` is standard.
- Tags come from YAML `tags` (or inline `#tag`). Use frontmatter tags for multi-word tags.
- Zettlr's graph view shows wiki-to-wiki links. Raw provenance links are intentionally outside the wiki graph.
- Zettlr reads `title` from frontmatter for display; keep filenames stable and descriptive.
- Deterministic CLI helpers:
  - `.venv/bin/python scripts/wiki_ctl.py lint|reindex|search|refs|rename|move|links|log|finalize|status`
  - `llmwiki-tool scan | lint | refs | rename | move | links check | frontmatter get/set` (configured via `wiki.toml`; `cargo install llmwiki-tooling`)
  - OpenCode slash commands: `/ingest <url-or-path>`, `/lint`, `/wiki-status`
  - Git pre-commit hook: `scripts/hooks/pre-commit` installed at `.git/hooks/pre-commit` by `scripts/init_wiki.py`.

## Naming conventions

- Folders: lowercase plural (`topics`, `entities`, `concepts`, `sources`, `syntheses`, `queries`).
- Files: `kebab-case`, descriptive, stable. Example: `wiki/concepts/retrieval-augmented-generation.md`.
- Source summary slugs mirror the raw source filename where possible.
- Avoid numeric Zettelkasten IDs unless the human prefers them; descriptive filenames are easier to link and browse.

## Optional tools

- At small scale, `wiki/index.md` is enough. As the wiki grows (~100+ sources, hundreds of pages), use the local **qmd** index configured in `.qmd/index.yml`. It provides hybrid BM25/vector search with LLM re-ranking, plus an MCP server. Prefer it over reading the whole index when the wiki is large; fall back to `wiki/index.md` when qmd is unavailable or stale.
  - Exact terms, names, titles: `qmd search "..." -n 10`
  - Conceptual recall: `qmd query $'intent: ...\nlex: ...\nvec: ...\nhyde: ...'`
  - Retrieve hits: `qmd multi-get "#docid1,#docid2" --format md`
  - Category filter: `-c wiki-concepts`, `-c wiki-entities`, `-c wiki-topics`, etc.
  - Refresh after ingest: `qmd update && qmd embed`
- For Zettlr, use Zettlr's import or paste markdown. Download images locally into `raw/assets/` so the LLM can view them.
- For URL sources, prefer `scripts/webrip.py` over manual copy/paste. It stores provenance HTML, extracts images, and produces a validated Markdown webrip.
- For PDF sources, prefer `scripts/pdfrip.py` over manual `pdf2text`. It rasterizes pages and transcribes them with a vision model, preserving formulas and tables.
- For YouTube sources, prefer `scripts/video_rip.py` over manual download. It stores raw video provenance, extracts audio and frames, transcribes and diarizes via the local model stack, and produces `derived/video/<slug>/understanding.md`.

## Working style

- Ingest sources one at a time and stay involved by default. Read summaries, check updates, and guide emphasis. Batch-ingest only when the human asks.
- Keep the wiki as a git repo for version history. Commit meaningful changes with clear messages.
- The human curates sources, directs analysis, and asks questions. You do the summarizing, cross-referencing, filing, and bookkeeping.
