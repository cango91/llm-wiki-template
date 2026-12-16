#!/usr/bin/env python3
r"""Check wiki pages for dollar-sign hazards in math-enabled renderers (Zettlr).

Zettlr renders `$...$` as inline KaTeX math. Its parser rules (source/common/
modules/markdown-editor/parser/math-parser.ts):
  - an inline OPENING `$` must not be followed by whitespace
  - an inline CLOSING `$` must not be preceded by whitespace AND must not be
    followed by a digit

Consequence: a literal money `$` (e.g. `$20M`) can OPEN a math span and swallow
prose until a later math closing `$` — this garbled a real wiki's overview page.
Money `$` must be escaped as `\$` in body text.

This script reports:
  1. UNESCAPED MONEY `$` outside YAML frontmatter and [[wikilink]] labels
     (these should be escaped; frontmatter and labels are intentionally left
     alone — see AGENTS.md "Dollar signs and math rendering").
  2. DANGEROUS MATH SPANS: `$...$` spans that pair per Zettlr's rules but
     contain prose or a literal `$`, i.e. mispairings that render garbled.

Exit code 1 if any findings, 0 if clean. Usage:
    .venv/bin/python3 scripts/check_dollar_signs.py [wiki-dir]
"""
import re
import sys
from pathlib import Path

NUMRUN = re.compile(r"[0-9]+(?:[.,][0-9]+)*")

# Words that indicate swallowed prose inside a "math" span.
STOP = {
    "and", "the", "is", "are", "was", "were", "at", "to", "of", "in", "on",
    "for", "with", "per", "month", "year", "from", "that", "this", "it", "be",
    "as", "or", "an", "by", "its", "costs", "cost", "goes", "over", "under",
    "about", "only", "handful", "games", "launch", "now", "well", "reaches",
    "amid", "global", "memory", "shortage", "raised", "price", "launched",
    "just", "storage", "sponsor", "code", "gives", "discount", "person",
    "paid", "dictation", "then", "instead", "maintain", "own", "server",
    "specialized", "clone", "few", "hours", "weekend", "projects", "figure",
    "title", "claims", "video", "frames", "transcript", "summary", "source",
    "pages", "updated", "sources", "units", "tokens", "million", "billion",
    "revenue", "users", "agreement", "written", "business", "exceeds",
    "threshold", "license", "licensing", "hosting", "bedrock", "runs",
    "output", "input", "cached", "offer", "offers", "free", "credits",
    "badge", "build", "successful", "later", "result", "interactive",
    "anatomy", "separate", "physics", "card", "costing", "limited", "support",
    "bought", "learned", "cells", "computer", "neurons", "kits", "set",
}


def classify_dollar(text: str, i: int):
    """True if the unescaped $ at i is money, False if math, None if unsure."""
    nxt = text[i + 1:i + 2]
    if not nxt.isdigit():
        return None  # not a money candidate
    j = NUMRUN.match(text, i + 1).end()
    c1 = text[j:j + 1]
    if not c1:
        return None
    if c1 in "\\^_{}$" or c1.islower():
        return False  # math: $10^{-2}$, $1\,\frac$, $10$, $2d$, $4d$
    if c1 in "BMK":
        return True  # money: $1B, $8B, $20M
    if c1 in ",;.)":
        return True  # money: $35,000 / $385; / $120. / ~$35,000)
    if c1 in "\u2013-":
        return True  # money: $0.50–1.50, $250–$300
    if c1 == "/":
        # money: $1/$3, $2/h, $5/month; math: $1/N$
        return not text[j + 1:j + 2].isupper()
    if c1.isspace():
        k = j
        while k < len(text) and text[k].isspace():
            k += 1
        c2 = text[k:k + 1]
        if c2 in "\\^_{}=":
            return False  # math: $1 \leq$, $32768 = 64...$
        if c2 and c2.isalpha():
            return True  # money: $20 billion, $8.79 per month
        if c2 in "/(":
            return True  # money: $20,000,000 / twelve, $400 (the
        return None  # conservative: leave alone, review manually
    return None


def file_context(text: str):
    """Return (fm_end, wikilink_spans, code_spans)."""
    fm = re.match(r"^---\n.*?\n---\n", text, flags=re.S)
    fm_end = fm.end() if fm else 0
    wl = [(m.start(), m.end()) for m in re.finditer(r"\[\[[^\]]*\]\]", text)]
    code = [(m.start(), m.end()) for m in re.finditer(r"```.*?```", text, flags=re.S)]
    code += [(m.start(), m.end()) for m in re.finditer(r"`[^`\n]*`", text)]
    return fm_end, wl, code


def blocks_of(text: str):
    """Yield (start, end) inline blocks: paragraphs, headings, list items."""
    lines = text.split("\n")
    offs = []
    o = 0
    for ln in lines:
        offs.append((o, o + len(ln)))
        o += len(ln) + 1
    blocks = []
    cur = None
    prev_kind = None
    for idx, (s, _e) in enumerate(offs):
        ln = lines[idx]
        st = ln.strip()
        if st == "":
            if cur is not None:
                blocks.append((cur, s))
                cur = None
            prev_kind = None
            continue
        kind = ("heading" if st.startswith("#")
                else "list" if re.match(r"^(\s*)([-*+]|\d+\.)\s", ln)
                else "text")
        if cur is None:
            cur = s
        elif kind != prev_kind or (kind == "list" and prev_kind == "list"
                                   and re.match(r"^(\s*)([-*+]|\d+\.)\s", ln)):
            blocks.append((cur, s))
            cur = s
        prev_kind = kind
    if cur is not None:
        blocks.append((cur, len(text)))
    return blocks


def simulate_block(text, s, e, mask, fm_end, wl_spans):
    """Yield (start, end, content) for valid inline-math spans per Zettlr rules."""
    i = s
    opener = None
    while i < e:
        ch = text[i]
        if ch == "\n":
            i += 1
            continue
        if ch == "\\" and i + 1 < e and text[i + 1] == "$":
            i += 2  # escaped dollar
            continue
        if ch == "$" and not mask[i] and i >= fm_end and not any(a <= i < b for a, b in wl_spans):
            nxt = text[i + 1:i + 2]
            prv = text[i - 1:i]
            if opener is None:
                if nxt and not nxt.isspace():
                    opener = i
            else:
                if prv and not prv.isspace() and not nxt.isdigit():
                    yield (opener, i + 1, text[opener + 1:i])
                    opener = None
                else:
                    opener = i if (nxt and not nxt.isspace()) else None
        i += 1


def suspicious(content: str) -> bool:
    if "$" in content:
        return True
    words = re.findall(r"[A-Za-z]{3,}", content)
    hits = [w for w in words if w.lower() in STOP]
    return "\\" not in content and len(hits) >= 3


def main():
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "wiki")
    money_re = re.compile(r"(?<!\\)\$[0-9]")
    findings = 0
    n_escaped = n_label = n_fm = 0

    for p in sorted(root.rglob("*.md")):
        text = p.read_text()
        fm_end, wl, code = file_context(text)

        # 1. unescaped money $ outside frontmatter / wikilinks / code
        def skipped(i):
            return (i < fm_end
                    or any(a <= i < b for a, b in wl)
                    or any(a <= i < b for a, b in code))

        for m in re.finditer(r"(?<!\\)\$", text):
            i = m.start()
            if skipped(i):
                continue
            if classify_dollar(text, i) is True:
                line = text[:i].count("\n") + 1
                ctx = text[max(0, i - 40):i + 40].replace("\n", "\\n")
                print(f"MONEY  {p}:{line}: ...{ctx}...")
                findings += 1

        n_escaped += len(re.findall(r"\\\$[0-9]", text))
        if fm_end:
            n_fm += len(money_re.findall(text[:fm_end]))
        for wm in re.finditer(r"\[\[[^\]]*\]\]", text[fm_end:]):
            n_label += len(money_re.findall(wm.group(0)))

        # 2. dangerous math spans (mispairings)
        mask = [False] * len(text)
        for m in re.finditer(r"```.*?```", text, flags=re.S):
            for i in range(m.start(), m.end()):
                mask[i] = True
        for m in re.finditer(r"`[^`\n]*`", text):
            for i in range(m.start(), m.end()):
                mask[i] = True
        for (s, e) in blocks_of(text):
            for (a, b, c) in simulate_block(text, s, e, mask, fm_end, wl):
                if suspicious(c):
                    line = text[:a].count("\n") + 1
                    print(f"DANGER {p}:{line}: span={c[:100]!r}")
                    findings += 1

    print()
    print(f"clean: {findings == 0}")
    print(f"escaped money \\$ : {n_escaped}")
    print(f"money $ in frontmatter (intentional): {n_fm}")
    print(f"money $ in wikilink labels (intentional): {n_label}")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
