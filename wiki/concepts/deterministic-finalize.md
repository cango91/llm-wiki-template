---
title: "Deterministic Finalize"
summary: "The one-command post-ingest finisher: log, reindex, lint gate, locked commit, qmd refresh."
tags:
  - concepts
  - pipeline
category: concepts
created: 2026-12-16
updated: 2026-12-16
sources: []
---

# Deterministic Finalize

`wiki_ctl.py finalize` closes every ingest or reusable query with five
mechanical steps, so the session ends on verified state instead of memory:

1. append a `wiki/log.md` entry (the frontmatter `updated:` date stays in sync),
2. regenerate `wiki/index.md`, `wiki/indexes/*`, `wiki/hot.md`, and the
   `wiki/overview.md` auto-blocks,
3. run the Layer-1 lint gate (`check_dollar_signs.py`, `llmwiki-tool lint`,
   frontmatter, orphan, and index-freshness checks) and abort on any error,
4. commit under a `wiki/.lock` file lock,
5. refresh the `qmd` search index (`qmd update && qmd embed`).

Only the log title and bullets are authored; everything else is derived. See
[[local-llm-wiki|Local LLM Wiki]] for the layer model and
[[where-do-generated-files-come-from|Where Do Generated Files Come From]] for
which files the reindex step owns. The structural checks themselves are
implemented by [[llmwiki-tool|llmwiki-tool]].
