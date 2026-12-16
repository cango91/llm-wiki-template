#!/usr/bin/env python3
"""Deterministic index, shard, hot-dashboard, and overview-ledger generator.

Eliminates manual LLM edits to wiki/index.md and the 37 KB coverage paragraph
in wiki/overview.md. Frontmatter (`title`, `summary`, `category`, `updated`,
`sources`) is the single source of truth.

Usage:
  .venv/bin/python scripts/wiki_build_index.py                  # rebuild all generated files
  .venv/bin/python scripts/wiki_build_index.py --check          # exit 1 if any generated file is stale
  .venv/bin/python scripts/wiki_build_index.py --backfill-summaries  # one-time: copy index summaries into frontmatter
  .venv/bin/python scripts/wiki_build_index.py --migrate-stems  # one-time: convert [[foo.md|Label]] -> [[foo|Label]]
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from wiki_common import (
    CATEGORY_ORDER,
    FRONTMATTER_RE,
    WIKI_DIR,
    WIKILINK_RE,
    count_unique_sources,
    extract_wikilinks,
    first_body_sentence,
    iter_managed_pages,
    normalize_link_stem,
    set_frontmatter_field,
    split_frontmatter,
    yaml_quote,
)

INDEX_ENTRY_RE = re.compile(
    r"^- \[\[([^\[\]|\n]+?)(?:\|(.+?))?\]\]\s+[—-]\s+(.*?)"
    r"(?:\s+\((?:sources:\s*(\d+),\s*)?updated:\s*([0-9-]+)\))?\s*$"
)

AUTO_COVERAGE_BEGIN = "<!-- BEGIN AUTO-COVERAGE -->"
AUTO_COVERAGE_END = "<!-- END AUTO-COVERAGE -->"
AUTO_RECENT_BEGIN = "<!-- BEGIN AUTO-RECENT -->"
AUTO_RECENT_END = "<!-- END AUTO-RECENT -->"

LOG_HEADING_RE = re.compile(r"^## \[(\d{4}-\d{2}-\d{2})\]\s+(\w+)\s*\|\s*(.+)$")


def parse_existing_index_summaries(index_path: Path) -> dict[str, str]:
    """Extract stem -> summary from the existing wiki/index.md."""
    if not index_path.exists():
        return {}
    out: dict[str, str] = {}
    for line in index_path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("- [["):
            continue
        m = INDEX_ENTRY_RE.match(line)
        if not m:
            continue
        stem = normalize_link_stem(m.group(1))
        summary = m.group(3).strip()
        if stem and summary:
            out[stem] = summary
    return out


def backfill_summaries(wiki_dir: Path = WIKI_DIR) -> tuple[int, int]:
    """Write `summary:` into frontmatter of managed pages that lack it."""
    existing = parse_existing_index_summaries(wiki_dir / "index.md")
    updated = 0
    skipped = 0
    for p in iter_managed_pages(wiki_dir, include_overview=True):
        text = p.read_text(encoding="utf-8")
        fm, _, body = split_frontmatter(text)
        if fm is None:
            continue
        if fm.get("summary"):
            skipped += 1
            continue
        summary = existing.get(p.stem) or first_body_sentence(body)
        # Convert any [[foo.md|Label]] inside the summary to extensionless [[foo|Label]]
        summary = convert_wikilinks_in_text(summary)
        new_text = set_frontmatter_field(text, "summary", yaml_quote(summary), after="title")
        if new_text != text:
            p.write_text(new_text, encoding="utf-8")
            updated += 1
    return updated, skipped


def convert_wikilinks_in_text(text: str) -> str:
    """Convert [[stem.md|Label]] / [[stem.md]] / [[stem.md#h]] to extensionless [[stem...]] outside code blocks."""
    # Split on fenced code blocks and inline code so code examples stay untouched
    token_re = re.compile(r"(```.*?```|~~~.*?~~~|`[^`\n]+`)", re.S)
    parts = token_re.split(text)

    def _replace_link(m: re.Match[str]) -> str:
        target = m.group(1).strip()
        label = m.group(2)
        if "#" in target:
            base, anchor = target.split("#", 1)
            if base.endswith(".md"):
                base = base[:-3]
            new_target = f"{base}#{anchor}"
        else:
            new_target = target[:-3] if target.endswith(".md") else target
        if label is not None:
            return f"[[{new_target}|{label}]]"
        return f"[[{new_target}]]"

    for i in range(0, len(parts), 2):
        parts[i] = WIKILINK_RE.sub(_replace_link, parts[i])
    return "".join(parts)


def migrate_stems(wiki_dir: Path = WIKI_DIR) -> int:
    """Convert .md wikilinks to extensionless stems across all managed wiki pages and log.md."""
    changed = 0
    targets = iter_managed_pages(wiki_dir, include_overview=True)
    log_path = wiki_dir / "log.md"
    if log_path.exists():
        targets.append(log_path)

    for p in targets:
        text = p.read_text(encoding="utf-8")
        fm_match = FRONTMATTER_RE.match(text)
        if fm_match:
            fm_part = text[: fm_match.end()]
            body_part = text[fm_match.end() :]
            # Also convert any wikilinks inside summary: frontmatter lines only
            fm_lines = fm_part.splitlines(keepends=True)
            for idx, ln in enumerate(fm_lines):
                if ln.startswith("summary:"):
                    fm_lines[idx] = convert_wikilinks_in_text(ln)
            new_text = "".join(fm_lines) + convert_wikilinks_in_text(body_part)
        else:
            new_text = convert_wikilinks_in_text(text)
        if new_text != text:
            p.write_text(new_text, encoding="utf-8")
            changed += 1
    return changed


def collect_page_records(wiki_dir: Path = WIKI_DIR) -> list[dict]:
    """Load metadata + inbound link counts for all managed pages."""
    pages = iter_managed_pages(wiki_dir, include_overview=True)
    records: list[dict] = []
    known_stems = {p.stem for p in pages}
    inbound: Counter[str] = Counter()

    for p in pages:
        text = p.read_text(encoding="utf-8")
        fm, _, body = split_frontmatter(text)
        fm = fm or {}
        cat = str(fm.get("category") or ("overview" if p.parent == wiki_dir else p.parent.name))
        title = str(fm.get("title") or p.stem)
        summary = str(fm.get("summary") or first_body_sentence(body)).strip()
        created = str(fm.get("created") or "")
        updated = str(fm.get("updated") or created or "")
        sources = fm.get("sources") or []
        src_count = count_unique_sources(sources)

        for target, _, _ in extract_wikilinks(body):
            stem = normalize_link_stem(target)
            if stem in known_stems and stem != p.stem:
                inbound[stem] += 1

        records.append(
            {
                "path": p,
                "stem": p.stem,
                "category": cat,
                "title": title,
                "summary": summary,
                "created": created,
                "updated": updated,
                "sources": sources,
                "source_count": src_count,
            }
        )

    for rec in records:
        rec["inbound"] = inbound[rec["stem"]]
    return records


def format_index_entry(rec: dict) -> str:
    meta_bits = []
    if rec["category"] != "overview":
        meta_bits.append(f"sources: {rec['source_count']}")
    if rec["updated"]:
        meta_bits.append(f"updated: {rec['updated']}")
    meta = f" ({', '.join(meta_bits)})" if meta_bits else ""
    return f"- [[{rec['stem']}|{rec['title']}]] — {rec['summary']}{meta}"


def render_main_index(records: list[dict], created: str, updated: str) -> str:
    by_cat: dict[str, list[dict]] = {cat: [] for cat, _ in CATEGORY_ORDER}
    for rec in records:
        by_cat.setdefault(rec["category"], []).append(rec)

    lines = [
        "---",
        'title: "Wiki Index"',
        "tags:",
        "  - overview",
        "  - index",
        "category: overview",
        f"created: {created}",
        f"updated: {updated}",
        "sources: []",
        "---",
        "",
        "<!-- AUTO-GENERATED by scripts/wiki_build_index.py — do not hand-edit. -->",
        "",
        "# Wiki Index",
        "",
        f"Catalog of all {len(records)} wiki pages, generated deterministically from YAML frontmatter.",
        "For fast agent orientation, prefer `qmd` search or `wiki/hot.md` (~50 lines) instead of loading this full file.",
        "",
    ]

    for cat, heading in CATEGORY_ORDER:
        items = sorted(by_cat.get(cat, []), key=lambda r: (r["stem"].lower()))
        lines.append(f"## {heading}")
        for rec in items:
            lines.append(format_index_entry(rec))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_category_shard(cat: str, heading: str, items: list[dict], created: str, updated: str) -> str:
    items_sorted = sorted(items, key=lambda r: r["stem"].lower())
    lines = [
        "---",
        f'title: "Index — {heading}"',
        "tags:",
        "  - overview",
        "  - index",
        "category: overview",
        f"created: {created}",
        f"updated: {updated}",
        "sources: []",
        "---",
        "",
        "<!-- AUTO-GENERATED by scripts/wiki_build_index.py — do not hand-edit. -->",
        "",
        f"# Index: {heading} ({len(items_sorted)})",
        "",
    ]
    for rec in items_sorted:
        lines.append(format_index_entry(rec))
    lines.append("")
    return "\n".join(lines)


def parse_log_entries(log_path: Path) -> list[tuple[str, str, str]]:
    if not log_path.exists():
        return []
    entries: list[tuple[str, str, str]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        m = LOG_HEADING_RE.match(line)
        if m:
            entries.append((m.group(1), m.group(2), m.group(3).strip()))
    return entries


def render_hot_dashboard(
    records: list[dict], log_entries: list[tuple[str, str, str]], created: str, updated: str
) -> str:
    by_cat = Counter(r["category"] for r in records)
    recent_pages = sorted(
        [r for r in records if r["category"] != "overview"],
        key=lambda r: (r["updated"], r["created"], r["stem"]),
        reverse=True,
    )[:15]
    top_hubs = sorted(
        [r for r in records if r["category"] != "overview"],
        key=lambda r: (-r["inbound"], -r["source_count"], r["stem"]),
    )[:15]

    counts_str = ", ".join(
        f"{heading}: {by_cat.get(cat, 0)}" for cat, heading in CATEGORY_ORDER if cat != "overview"
    )
    lines = [
        "---",
        'title: "Wiki Hot Context"',
        "tags:",
        "  - overview",
        "  - hot",
        "category: overview",
        f"created: {created}",
        f"updated: {updated}",
        "sources: []",
        "---",
        "",
        "<!-- AUTO-GENERATED by scripts/wiki_build_index.py — do not hand-edit. -->",
        "",
        "# Wiki Hot Context",
        "",
        f"**Total managed pages:** {len(records)} ({counts_str})",
        "",
        "## Recent log operations (last 10)",
    ]
    for dt, op, title in log_entries[-10:][::-1]:
        lines.append(f"- `{dt}` `{op}` — {title}")
    lines += ["", "## Most recently updated pages (top 15)"]
    for rec in recent_pages:
        lines.append(
            f"- [[{rec['stem']}|{rec['title']}]] (`{rec['category']}`, {rec['updated']}) — {rec['summary'][:140]}"
        )
    lines += ["", "## Top hub pages by inbound links (top 15)"]
    for rec in top_hubs:
        lines.append(
            f"- [[{rec['stem']}|{rec['title']}]] (`{rec['category']}`, {rec['inbound']} inbound, {rec['source_count']} sources)"
        )
    lines.append("")
    return "\n".join(lines)


def render_overview_coverage(records: list[dict]) -> str:
    sources = sorted(
        [r for r in records if r["category"] == "sources"],
        key=lambda r: (r["created"], r["stem"]),
    )
    lines = [
        AUTO_COVERAGE_BEGIN,
        f"**{len(sources)} source summaries** ingested across **{len(records)} managed wiki pages** "
        f"(table auto-generated from `wiki/sources/*.md` frontmatter; do not hand-edit).",
        "",
        "| # | Date | Source Summary | Notes |",
        "|---:|---|---|---|",
    ]
    for idx, rec in enumerate(sources, start=1):
        # Zettlr table rule: bare [[stem]] wikilinks inside table cells; escape any pipe in summary.
        safe_summary = rec["summary"].replace("|", "\\|")
        lines.append(f"| {idx} | {rec['created'] or rec['updated']} | [[{rec['stem']}]] | {safe_summary} |")
    lines.append(AUTO_COVERAGE_END)
    return "\n".join(lines)


def render_overview_recent(log_entries: list[tuple[str, str, str]]) -> str:
    lines = [
        AUTO_RECENT_BEGIN,
        "Last 15 wiki operations (auto-generated from `wiki/log.md`; see `wiki/log.md` for full history):",
        "",
    ]
    for dt, op, title in log_entries[-15:][::-1]:
        lines.append(f"- `{dt}` **{op}** — {title}")
    lines.append(AUTO_RECENT_END)
    return "\n".join(lines)


def update_overview_blocks(overview_path: Path, records: list[dict], log_entries: list[tuple[str, str, str]]) -> str:
    text = overview_path.read_text(encoding="utf-8")
    cov_block = render_overview_coverage(records)
    rec_block = render_overview_recent(log_entries)

    if AUTO_COVERAGE_BEGIN in text and AUTO_COVERAGE_END in text:
        text = re.sub(
            re.escape(AUTO_COVERAGE_BEGIN) + r".*?" + re.escape(AUTO_COVERAGE_END),
            lambda _: cov_block,
            text,
            flags=re.S,
        )
    else:
        # Replace body of ## Current coverage up to ## Main themes
        text = re.sub(
            r"(## Current coverage\n\n).*?(\n\n## Main themes)",
            lambda m: m.group(1) + cov_block + m.group(2),
            text,
            count=1,
            flags=re.S,
        )

    if AUTO_RECENT_BEGIN in text and AUTO_RECENT_END in text:
        text = re.sub(
            re.escape(AUTO_RECENT_BEGIN) + r".*?" + re.escape(AUTO_RECENT_END),
            lambda _: rec_block,
            text,
            flags=re.S,
        )
    else:
        # Replace body of ## Recent additions to EOF
        text = re.sub(
            r"(## Recent additions\n\n).*\Z",
            lambda m: m.group(1) + rec_block + "\n",
            text,
            count=1,
            flags=re.S,
        )

    # Keep overview updated date in sync with latest managed page update
    latest = max((r["updated"] for r in records if r["updated"]), default=date.today().isoformat())
    text = set_frontmatter_field(text, "updated", latest, after="created")
    return text


def build_all(wiki_dir: Path = WIKI_DIR, check_only: bool = False) -> tuple[bool, list[str]]:
    records = collect_page_records(wiki_dir)
    log_entries = parse_log_entries(wiki_dir / "log.md")
    today = date.today().isoformat()
    # Stable dates: the earliest page creation and latest page update. Using
    # `today` here would make generated files go stale on every new day.
    earliest = min((r["created"] for r in records if r["created"]), default=today)
    latest = max((r["updated"] for r in records if r["updated"]), default=today)

    outputs: dict[Path, str] = {}
    outputs[wiki_dir / "index.md"] = render_main_index(records, earliest, latest)
    outputs[wiki_dir / "hot.md"] = render_hot_dashboard(records, log_entries, earliest, latest)

    indexes_dir = wiki_dir / "indexes"
    by_cat: dict[str, list[dict]] = {}
    for rec in records:
        by_cat.setdefault(rec["category"], []).append(rec)
    for cat, heading in CATEGORY_ORDER:
        if cat == "overview":
            continue
        outputs[indexes_dir / f"index-{cat}.md"] = render_category_shard(
            cat, heading, by_cat.get(cat, []), earliest, latest
        )

    overview_path = wiki_dir / "overview.md"
    if overview_path.exists():
        outputs[overview_path] = update_overview_blocks(overview_path, records, log_entries)

    changed: list[str] = []
    for path, content in outputs.items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != content:
            changed.append(str(path.relative_to(wiki_dir.parent)))
            if not check_only:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

    return len(changed) == 0, changed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build deterministic wiki indexes, hot dashboard, and overview ledger.")
    ap.add_argument("--check", action="store_true", help="Exit 1 if generated files are out of date.")
    ap.add_argument("--backfill-summaries", action="store_true", help="Backfill summary: frontmatter from wiki/index.md.")
    ap.add_argument("--migrate-stems", action="store_true", help="Convert [[file.md|Label]] to extensionless [[file|Label]].")
    args = ap.parse_args(argv)

    if args.backfill_summaries:
        updated, skipped = backfill_summaries()
        print(f"backfill-summaries: updated={updated}, already_present={skipped}")

    if args.migrate_stems:
        changed = migrate_stems()
        print(f"migrate-stems: updated {changed} file(s)")

    clean, changed = build_all(check_only=args.check)
    if args.check:
        if clean:
            print("wiki_build_index: all generated files are up to date")
            return 0
        print("wiki_build_index: stale generated files:", file=sys.stderr)
        for c in changed:
            print(f"  - {c}", file=sys.stderr)
        print("Run `.venv/bin/python scripts/wiki_ctl.py reindex` to regenerate.", file=sys.stderr)
        return 1

    if changed:
        print(f"wiki_build_index: wrote {len(changed)} file(s): {', '.join(changed)}")
    else:
        print("wiki_build_index: already up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
