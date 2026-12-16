---
title: "Where Do Generated Files Come From?"
summary: "Query answer: index.md, hot.md, indexes/*, and the overview auto-blocks are deterministic outputs of wiki_build_index.py."
tags:
  - queries
  - tooling
category: queries
created: 2026-12-16
updated: 2026-12-16
sources: []
---

# Where Do Generated Files Come From?

**Question.** Which files under `wiki/` are generated, and what regenerates them?

**Answer.** `wiki/index.md`, `wiki/hot.md`, and `wiki/indexes/index-*.md` are
rendered from every page's YAML frontmatter by `scripts/wiki_build_index.py`;
the `<!-- BEGIN AUTO-COVERAGE -->` and `<!-- BEGIN AUTO-RECENT -->` blocks in
`wiki/overview.md` are rewritten by the same script, from `wiki/sources/*.md`
frontmatter and `wiki/log.md`. Never hand-edit them: run
`.venv/bin/python scripts/wiki_ctl.py reindex`, or let
[[deterministic-finalize|Deterministic Finalize]] do it under the commit lock.
The catalog itself starts at [[local-llm-wiki|Local LLM Wiki]].
