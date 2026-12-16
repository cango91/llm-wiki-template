---
description: Show compact wiki health, recent log operations, and hot hub pages
---

Summarize the current wiki status concisely from the live snapshots below (no extra file reads needed unless the user asks a follow-up):

```text
!`.venv/bin/python scripts/wiki_ctl.py status`
```

```markdown
!`head -n 65 wiki/hot.md`
```
