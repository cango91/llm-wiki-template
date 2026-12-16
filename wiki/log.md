---
title: "Wiki Log"
tags:
  - overview
  - log
category: overview
created: 2026-12-16
updated: 2026-12-16
sources: []
---

# Wiki Log

Append-only chronological record of ingests, queries, lint passes, and refactors. Each entry starts with a consistent prefix so it is grep-able:

```bash
grep "^## \[" wiki/log.md | tail -5
```

## [2026-12-16] init | Template scaffold created
- Created the four-layer scaffold: `raw/`, `wiki/` (a topic, a concept, an entity, and a query page), `derived/`, and `AGENTS.md`.
- Created the deterministic harness: `scripts/wiki_ctl.py`, `wiki_build_index.py`, `wiki_lint.py`, and `check_dollar_signs.py`.
