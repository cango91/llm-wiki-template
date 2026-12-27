# Local LLM Wiki Template

An LLM agent maintains your personal knowledge wiki. Python scripts keep it honest.

The wiki is plain Markdown in a git repo. The agent writes pages, cross-references them, and files answers. Everything mechanical — indexes, lint, renames, logging, commits — lives in deterministic scripts, so the model never hand-edits generated files and every commit passes the same gate.

It works with Zettlr or Obsidian, any OpenAI-compatible model server (mlx-serve, Ollama, LM Studio, or OpenAI itself), and no cloud.

## Why this harness exists (before vs. after)

This scaffold came out of running a 707-page local Markdown wiki on an M3 Max (128 GB) with `mlx-serve` and a local `Qwen4-35B-A3B` 8-bit model. Around page 700, letting the model maintain `index.md`, `overview.md`, and `log.md` by hand started breaking sessions: a 27-page PDF ingest took 108 messages, 42.7 minutes, 203k peak context, 66 shell calls, and 38.4k reasoning tokens (forgetting a tool schema past 202k tokens), and a YouTube ingest hit 132 messages, 426k peak context, and 290k reasoning tokens.

After moving to extensionless `[[stem|Label]]` links, auto-generated indexes from YAML `summary:` frontmatter, a ~0.9s Layer-1 pre-commit lint gate, offline `ingest_prepare.py`, and `wiki_ctl.py finalize`, the same local 35B model ingested a 67-minute Turkish YouTube episode in 35 messages, 153k peak context, 17.2k reasoning tokens, and 15 shell calls, with zero manual catalog edits. Full session numbers, failure modes, and notes on the converging 2026 LLM-wiki papers are in the lab write-up: [Scaling a Local LLM-Wiki Past 700 Pages](https://can.xn--glolu-jua30a.com/notes/scaling-local-llm-wiki/).

## What the harness does

- **Two-layer lint.** Layer 1 is deterministic and model-free: dollar-sign/KaTeX hazards, wikilink hygiene, frontmatter schema, orphan pages, index freshness, and untracked raw files. It runs in under a second on 700+ pages and gates every commit through the pre-commit hook. Layer 2 is an optional semantic pass by the agent, scoped to recently touched pages.
- **Deterministic finalize.** One command (`wiki_ctl.py finalize`) appends the log, rebuilds `index.md`, `hot.md`, the category shards, and the overview's auto-blocks, runs the lint gate, commits under a file lock, and refreshes the qmd search index. Every session ends on verified state.
- **Zettlr/KaTeX-safe money.** Zettlr renders `$...$` as math, so a literal `$20M` can open a math span and swallow prose up to the next `$`. `check_dollar_signs.py` classifies every `$` as money or math and fails the build on unescaped money.
- **Ingest with dedupe and provenance.** `ingest_prepare.py` checks URL, YouTube ID, arXiv ID, and SHA-256 before downloading (exit `10` on duplicate), resolves HF Papers and arXiv wrapper URLs, stages PDFs atomically, and writes an ingest brief with exact `sources:` paths and a qmd shortlist of related pages. The agent only reads the brief and shortlisted pages.
- **Model-agnostic.** `init_wiki.py` detects a running server and writes `models.local.toml` (gitignored). PDF transcription runs against any OpenAI-compatible vision endpoint. The YouTube pipeline (`video_rip.py`) is optional and Apple Silicon-only (mlx-whisper + mlx-serve).

## Quickstart

```bash
git clone https://github.com/cango91/llm-wiki-template.git
cd llm-wiki-template
python3 scripts/init_wiki.py --with-webrip --with-pdf   # detect models, install hooks, create .venv, run the lint gate
```

On Apple Silicon, add `--with-video` (or run `--all`, which installs webrip + pdf everywhere and adds the optional Apple Silicon video stack only on macOS arm64).

Open the repo root in Zettlr (or Obsidian) so wikilinks resolve, then ingest something:

```
/ingest https://example.com/some-article
```

The scaffold ships with a four-page sample wiki (a topic, a concept, an entity, and a filed query answer) that passes the full lint gate out of the box — it doubles as a worked example of the frontmatter, wikilink, table, and `\$` conventions. `AGENTS.md` is the full workflow contract the agent follows.

Requirements: Python 3.11+, [llmwiki-tool](https://github.com/ilya-epifanov/llmwiki-tooling) (`cargo install llmwiki-tooling`), [qmd](https://github.com/tobi/qmd) (`npm install -g @tobilu/qmd`), Poppler (`brew install poppler`) for PDFs, and Zettlr for browsing.

## Layout

```
├── AGENTS.md            schema + workflow contract the agent follows
├── wiki.toml            llmwiki-tool config (raw/ and derived/ kept verbatim)
├── models.example.toml  model endpoint template -> models.local.toml (gitignored)
├── scripts/             init_wiki, wiki_ctl, lint, index builder, ingest, webrip, pdfrip, video_rip
├── raw/sources/         immutable source documents (never edited after ingest)
├── raw/assets/          images extracted from sources
├── derived/             rasterized pages, transcriptions, ingest briefs (regenerable)
└── wiki/
    ├── topics/ entities/ concepts/ sources/ syntheses/ queries/
    ├── index.md, hot.md, indexes/    auto-generated catalogs
    ├── overview.md                   global synthesis (curated prose + auto-blocks)
    └── log.md                        append-only operation log
```

## How it works

1. You point the agent at a source (URL, PDF, YouTube). `ingest_prepare.py` dedupes, fetches, and extracts it: immutable files land in `raw/`, reproducible ones in `derived/`, and a brief in `derived/.staging/`.
2. The agent reads the brief, writes a source summary, and updates concept, entity, and topic pages with extensionless `[[stem|Label]]` wikilinks.
3. `wiki_ctl.py finalize` does the rest: log, reindex, lint, commit under a lock, qmd refresh.

The agent never hand-edits `index.md`, `hot.md`, `indexes/`, or the overview's auto-blocks. Those render from YAML frontmatter via `wiki_build_index.py`, and the linter fails if they drift.

## Design notes

- **Why deterministic finalize.** An agent session ends with whatever it remembers to do. A finalize step that logs, reindexes, lints, and commits under a lock means the repo state after every session is checkable: `wiki_ctl.py status` reports lint health, page counts, and git changes in one screen.
- **Why extensionless wikilinks.** Zettlr resolves links by filename stem, and `llmwiki-tool` needs the same convention to rebase backlinks on rename and move. `[[stem|Label]]` outside tables, bare `[[stem]]` inside them — Zettlr's table parser splits a wikilink target at the first raw pipe, so `[[note\|Label]]` breaks resolution.
- **Why `\$` escaping.** Zettlr's KaTeX parser treats `$20M ... $` as one math span when a later `$` closes it. The linter simulates those pairing rules and flags mispaired spans before they garble a page.
- **Why four layers.** Raw sources are immutable provenance, the wiki is the mutable synthesis, `AGENTS.md` is the contract, and `derived/` is reproducible output. Keeping them apart means any layer can be rebuilt from the one below it, and the agent can never quietly rewrite history.

## Credits

- [llmwiki-tooling](https://github.com/ilya-epifanov/llmwiki-tooling) — the Rust wikilink graph engine (lint, refs, rename, move, frontmatter).
- [qmd](https://github.com/tobi/qmd) — local hybrid BM25/vector search with LLM reranking, and the MCP server agents query.
- [Zettlr](https://www.zettlr.com) — the Markdown workspace the wiki is designed for.

## License

MITNC-1.1 (MIT + No Capture) — see [LICENSE](LICENSE).
