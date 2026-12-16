---
description: Run deterministic wiki lint and fix or report structural/semantic issues
---

Here is the current deterministic Layer-1 lint report for the wiki:

```text
!`.venv/bin/python scripts/wiki_ctl.py lint --check-raw`
```

1. If there are **errors**, fix every error cleanly (use `.venv/bin/python scripts/wiki_ctl.py rename` / `move` / `reindex` rather than manual global edits).
2. If there are **warnings** (such as untracked files under `raw/` or missing derived frames), inspect and advise or clean up if clearly safe.
3. Re-run `.venv/bin/python scripts/wiki_ctl.py lint --check-raw` until errors are 0.
4. If you made fixes, commit and refresh `qmd` via `.venv/bin/python scripts/wiki_ctl.py finalize --op lint --title "Wiki lint sweep" --bullet "..." --commit-msg "lint: ..."`.
5. If everything is already clean (0 errors and nothing actionable), report clean status and make no changes.
