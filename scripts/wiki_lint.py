#!/usr/bin/env python3
"""Layer-1 deterministic wiki linter for the local LLM wiki (Zettlr + llmwiki-tool + qmd).

Runs zero-LLM structural checks in <1 second and exits non-zero on errors:
  1. Dollar-sign KaTeX hazards (scripts/check_dollar_signs.py)
  2. llmwiki-tool lint (broken wikilinks, orphans, index coverage, wiki.toml rules)
  3. Global filename uniqueness across wiki/ (Zettlr resolves by filename only)
  4. Wikilink hygiene (no .md suffix, no relative paths, no escaped \\| in Markdown tables)
  5. YAML frontmatter schema (required fields, ISO dates, category==folder, sources exist)
  6. Local image embeds (raw/assets must exist; gitignored derived frames warn if absent)
  7. Generated index freshness (wiki_build_index.py --check)
  8. Optional untracked-file hygiene in raw/ (--check-raw)

Usage:
  .venv/bin/python scripts/wiki_lint.py
  .venv/bin/python scripts/wiki_lint.py --json
  .venv/bin/python scripts/wiki_lint.py --staged
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

from wiki_build_index import build_all
from wiki_common import (
    REPO_ROOT,
    WIKI_DIR,
    extract_wikilinks,
    iter_managed_pages,
    normalize_link_stem,
    split_frontmatter,
    strip_code,
)

ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
TABLE_ESCAPED_PIPE_RE = re.compile(r"\[\[[^\]\n]*\\\|")


def find_llmwiki_tool() -> str | None:
    found = shutil.which("llmwiki-tool")
    if found:
        return found
    cargo_bin = Path.home() / ".cargo" / "bin" / "llmwiki-tool"
    if cargo_bin.exists():
        return str(cargo_bin)
    return None


def valid_iso_date(val: object) -> bool:
    if isinstance(val, date):
        return True
    s = str(val or "").strip()
    if not ISO_DATE_RE.match(s):
        return False
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


def check_dollar_signs(wiki_dir: Path) -> list[dict]:
    """Invoke scripts/check_dollar_signs.py and convert findings into structured issues."""
    script = REPO_ROOT / "scripts" / "check_dollar_signs.py"
    if not script.exists():
        return []
    proc = subprocess.run(
        [sys.executable, str(script), str(wiki_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return []
    issues: list[dict] = []
    for line in (proc.stdout + "\n" + proc.stderr).splitlines():
        st = line.strip()
        if st.startswith(("MONEY ", "MATH  ", "DANGER")):
            issues.append(
                {
                    "severity": "error",
                    "rule": "dollar-sign-hazard",
                    "file": str(wiki_dir),
                    "message": st,
                }
            )
    if not issues:
        issues.append(
            {
                "severity": "error",
                "rule": "dollar-sign-hazard",
                "file": str(wiki_dir),
                "message": (proc.stdout or proc.stderr).strip()[:400],
            }
        )
    return issues


def check_llmwiki_tool() -> list[dict]:
    exe = find_llmwiki_tool()
    if not exe or not (REPO_ROOT / "wiki.toml").exists():
        return [
            {
                "severity": "warn",
                "rule": "llmwiki-tool-missing",
                "file": "wiki.toml",
                "message": "llmwiki-tool or wiki.toml not available; skipped Rust link/orphan/schema check",
            }
        ]
    proc = subprocess.run(
        [exe, "--root", str(REPO_ROOT), "lint"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        return []
    issues: list[dict] = []
    combined = (proc.stdout + "\n" + proc.stderr).splitlines()
    for line in combined:
        st = line.strip()
        if st.startswith("error["):
            issues.append(
                {
                    "severity": "error",
                    "rule": "llmwiki-tool",
                    "file": "wiki",
                    "message": st,
                }
            )
        elif st.startswith("warning[") or st.startswith("warn["):
            issues.append(
                {
                    "severity": "warn",
                    "rule": "llmwiki-tool",
                    "file": "wiki",
                    "message": st,
                }
            )
    if not issues:
        issues.append(
            {
                "severity": "error",
                "rule": "llmwiki-tool",
                "file": "wiki",
                "message": "\n".join(combined[:10]).strip(),
            }
        )
    return issues


def check_untracked_raw() -> list[dict]:
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all", "--", "raw/"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return []
    issues: list[dict] = []
    for line in proc.stdout.splitlines():
        if line.startswith("?? "):
            path = line[3:].strip()
            issues.append(
                {
                    "severity": "warn",
                    "rule": "untracked-raw",
                    "file": path,
                    "message": f"Untracked file under raw/ (possible aborted scrape): {path}",
                }
            )
    return issues


def run_lint(
    wiki_dir: Path = WIKI_DIR,
    skip_index_check: bool = False,
    check_raw: bool = False,
    staged_only: bool = False,
) -> list[dict]:
    issues: list[dict] = []
    pages = iter_managed_pages(wiki_dir, include_overview=True)
    known_stems = {p.stem for p in pages}

    # 1. Global filename uniqueness (Zettlr requirement)
    by_stem: dict[str, list[Path]] = defaultdict(list)
    for p in pages:
        by_stem[p.stem.lower()].append(p)
    for stem, paths in sorted(by_stem.items()):
        if len(paths) > 1:
            rel_list = ", ".join(str(x.relative_to(REPO_ROOT)) for x in paths)
            issues.append(
                {
                    "severity": "error",
                    "rule": "duplicate-filename",
                    "file": str(paths[0].relative_to(REPO_ROOT)),
                    "message": f"Duplicate wiki filename stem '{stem}' across folders: {rel_list}",
                }
            )

    # Optionally scope per-file checks to staged markdown files if --staged is passed,
    # while still running global graph checks via llmwiki-tool and duplicate check.
    target_pages = pages
    if staged_only:
        proc = subprocess.run(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            staged = {REPO_ROOT / ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
            filtered = [p for p in pages if p in staged]
            if filtered:
                target_pages = filtered

    # 2. Per-page frontmatter, wikilink hygiene, and asset checks
    for p in target_pages:
        rel = str(p.relative_to(REPO_ROOT))
        text = p.read_text(encoding="utf-8")
        fm, _, body = split_frontmatter(text)
        if fm is None:
            issues.append(
                {
                    "severity": "error",
                    "rule": "frontmatter-invalid",
                    "file": rel,
                    "message": "Missing or invalid YAML frontmatter block",
                }
            )
            continue

        required = ("title", "summary", "tags", "category", "created", "updated", "sources")
        for key in required:
            if key not in fm or fm[key] is None:
                issues.append(
                    {
                        "severity": "error",
                        "rule": "frontmatter-missing-field",
                        "file": rel,
                        "message": f"Missing required frontmatter field '{key}'",
                    }
                )

        if fm.get("summary") is not None and not str(fm["summary"]).strip():
            issues.append(
                {
                    "severity": "error",
                    "rule": "frontmatter-empty-summary",
                    "file": rel,
                    "message": "Frontmatter 'summary' must be a non-empty one-line description",
                }
            )

        expected_cat = "overview" if p.parent == wiki_dir else p.parent.name
        if fm.get("category") and str(fm["category"]) != expected_cat:
            issues.append(
                {
                    "severity": "error",
                    "rule": "category-mismatch",
                    "file": rel,
                    "message": f"Frontmatter category '{fm['category']}' does not match folder '{expected_cat}'",
                }
            )

        if "tags" in fm and (not isinstance(fm["tags"], list) or len(fm["tags"]) == 0):
            issues.append(
                {
                    "severity": "error",
                    "rule": "frontmatter-tags",
                    "file": rel,
                    "message": "Frontmatter 'tags' must be a non-empty YAML list",
                }
            )

        for dk in ("created", "updated"):
            if dk in fm and not valid_iso_date(fm[dk]):
                issues.append(
                    {
                        "severity": "error",
                        "rule": "frontmatter-date",
                        "file": rel,
                        "message": f"Frontmatter '{dk}' is not a valid YYYY-MM-DD date: {fm[dk]!r}",
                    }
                )

        sources = fm.get("sources")
        if sources is not None:
            if not isinstance(sources, list):
                issues.append(
                    {
                        "severity": "error",
                        "rule": "frontmatter-sources",
                        "file": rel,
                        "message": "Frontmatter 'sources' must be a YAML list",
                    }
                )
            else:
                for src in sources:
                    src_str = str(src).strip()
                    if not src_str:
                        continue
                    if not (REPO_ROOT / src_str).exists():
                        issues.append(
                            {
                                "severity": "error",
                                "rule": "missing-source-file",
                                "file": rel,
                                "message": f"Frontmatter source path does not exist: {src_str}",
                            }
                        )

        # Wikilink hygiene
        cleaned_body = strip_code(body)
        for line_no, line in enumerate(cleaned_body.splitlines(), start=1):
            if line.lstrip().startswith("|") and TABLE_ESCAPED_PIPE_RE.search(line):
                issues.append(
                    {
                        "severity": "error",
                        "rule": "zettlr-table-escaped-pipe",
                        "file": rel,
                        "line": line_no,
                        "message": "Use bare [[stem]] inside Markdown tables (escaped \\| breaks Zettlr wikilink resolution)",
                    }
                )

        for raw_target, _, line_no in extract_wikilinks(body):
            base = raw_target.split("#", 1)[0].strip()
            if "/" in base or "\\" in base:
                issues.append(
                    {
                        "severity": "error",
                        "rule": "wikilink-relative-path",
                        "file": rel,
                        "line": line_no,
                        "message": f"Wikilink must use bare filename stem without path: [[{raw_target}]]",
                    }
                )
            if base.endswith(".md"):
                issues.append(
                    {
                        "severity": "error",
                        "rule": "wikilink-md-extension",
                        "file": rel,
                        "line": line_no,
                        "message": f"Omit '.md' in wikilink for Zettlr + llmwiki-tool compatibility: [[{raw_target}]]",
                    }
                )
            stem = normalize_link_stem(raw_target)
            if stem and stem != "index" and stem not in known_stems:
                issues.append(
                    {
                        "severity": "error",
                        "rule": "broken-wikilink",
                        "file": rel,
                        "line": line_no,
                        "message": f"Broken wikilink target: [[{raw_target}]]",
                    }
                )

        # Local image embeds
        for line_no, line in enumerate(cleaned_body.splitlines(), start=1):
            for im in IMG_RE.findall(line):
                if im.startswith(("http://", "https://", "data:")):
                    continue
                resolved = (p.parent / im).resolve()
                if not resolved.exists():
                    is_derived = "derived/" in im
                    issues.append(
                        {
                            "severity": "warn" if is_derived else "error",
                            "rule": "missing-image",
                            "file": rel,
                            "line": line_no,
                            "message": f"Embedded image not found on disk: {im}",
                        }
                    )

    # 3. Dollar-sign KaTeX hazards
    issues.extend(check_dollar_signs(wiki_dir))

    # 4. llmwiki-tool lint (broken links, orphans, index coverage, wiki.toml schema)
    issues.extend(check_llmwiki_tool())

    # 5. Generated index/overview freshness
    if not skip_index_check:
        clean, stale_files = build_all(wiki_dir, check_only=True)
        if not clean:
            issues.append(
                {
                    "severity": "error",
                    "rule": "stale-generated-index",
                    "file": ", ".join(stale_files),
                    "message": (
                        f"Generated file(s) out of date ({', '.join(stale_files)}). "
                        "Run `.venv/bin/python scripts/wiki_ctl.py reindex`."
                    ),
                }
            )

    # 6. Optional raw/ workspace hygiene
    if check_raw:
        issues.extend(check_untracked_raw())

    return issues


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic structural linter for the local LLM wiki.")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    ap.add_argument("--staged", action="store_true", help="Scope per-file checks to staged wiki files.")
    ap.add_argument("--skip-index-check", action="store_true", help="Skip generated index staleness check.")
    ap.add_argument("--check-raw", action="store_true", help="Warn on untracked files under raw/.")
    ap.add_argument("--strict", action="store_true", help="Treat warnings as errors.")
    args = ap.parse_args(argv)

    issues = run_lint(
        skip_index_check=args.skip_index_check,
        check_raw=args.check_raw,
        staged_only=args.staged,
    )
    errors = [i for i in issues if i["severity"] == "error"]
    warns = [i for i in issues if i["severity"] == "warn"]

    if args.json:
        print(
            json.dumps(
                {
                    "ok": len(errors) == 0 and (not args.strict or len(warns) == 0),
                    "errors": len(errors),
                    "warnings": len(warns),
                    "issues": issues,
                },
                indent=2,
            )
        )
    else:
        for item in issues:
            loc = item["file"] + (f":{item['line']}" if item.get("line") else "")
            print(f"[{item['severity'].upper():5s}] {item['rule']} {loc}: {item['message']}")
        print(f"wiki_lint: {len(errors)} error(s), {len(warns)} warning(s)")

    if errors or (args.strict and warns):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
