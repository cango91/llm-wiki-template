---
title: "Local LLM Wiki"
summary: "Topic hub: the four-layer architecture, the deterministic harness, and where each piece lives."
tags:
  - topics
  - local-llm-wiki
category: topics
created: 2026-12-16
updated: 2026-12-16
sources: []
---

# Local LLM Wiki

A personal knowledge base that an LLM agent maintains and a human curates. The
wiki is plain Markdown in a git repo; the harness around it is deterministic
Python, so the agent never hand-edits generated files and every commit passes
the same lint gate.

## Layers

| Layer | Directory | Owner | Rules |
|---|---|---|---|
| Raw sources | `raw/` | you | immutable; never edited after ingest |
| Wiki | `wiki/` | the LLM | frontmatter, extensionless wikilinks, `\$`-escaped money |
| Schema | `AGENTS.md` | you + the LLM | the co-evolved contract |
| Derived | `derived/` | scripts | reproducible; regenerate freely |

Index rebuilds scale as $O(n)$ in page count and cost \$0 per token, because no
model is involved: [[deterministic-finalize|Deterministic Finalize]] runs the
index builder, the linter, and git under one lock, and the graph checks come
from [[llmwiki-tool|llmwiki-tool]] (bare `[[llmwiki-tool]]` links work inside
table cells too).

## Pages in this scaffold

- [[deterministic-finalize|Deterministic Finalize]] — the one-command ingest finisher.
- [[llmwiki-tool|llmwiki-tool]] — the Rust graph/lint engine behind the gate.
- [[where-do-generated-files-come-from|Where Do Generated Files Come From]] — a filed query answer.
