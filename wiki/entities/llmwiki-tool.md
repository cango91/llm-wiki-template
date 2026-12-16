---
title: "llmwiki-tool"
summary: "Rust CLI (crate llmwiki-tooling) that owns the wikilink graph: lint, refs, rename, move, frontmatter."
tags:
  - entities
  - tooling
category: entities
created: 2026-12-16
updated: 2026-12-16
sources: []
---

# llmwiki-tool

`llmwiki-tool` is the Rust engine behind the wiki's structural checks. It reads
`wiki.toml` and provides broken-link and orphan detection, global
filename-uniqueness checks, index coverage, safe `rename`/`move` with full
backlink rebasing, and frontmatter get/set. `wiki_ctl.py` shells out to it for
the [[deterministic-finalize|finalize]] gate and for renames; the pre-commit
hook runs the same checks over staged files. Install with
`cargo install llmwiki-tooling` (the binary it provides is named
`llmwiki-tool`).

Context: [[local-llm-wiki|Local LLM Wiki]].
