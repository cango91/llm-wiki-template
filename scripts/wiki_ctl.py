#!/usr/bin/env python3
"""wiki_ctl.py — Unified deterministic CLI for local LLM wiki agents & humans.

Offloads all mechanical bookkeeping, indexing, linting, renaming, searching,
logging, and git/qmd finalization from the LLM to deterministic code.

Commands:
  lint      Run full Layer-1 linter (dollar signs + llmwiki-tool + Zettlr rules + index sync)
  reindex   Regenerate wiki/index.md, wiki/indexes/*, wiki/hot.md, and wiki/overview.md ledger
  search    Search the wiki via local `qmd` CLI (no MCP schema guesswork)
  refs      Show inbound/outbound wikilinks for a page (via llmwiki-tool)
  rename    Safely rename a wiki page + update all links + rebuild indexes
  move      Safely move a page across category dirs + update category frontmatter + rebuild indexes
  links     Find bare mentions that should be wikilinks (via llmwiki-tool)
  log       Append a chronological entry to wiki/log.md and bump its updated date
  finalize  One-command post-ingest finisher: log -> reindex -> lint gate -> locked git commit -> qmd refresh
  status    Compact health summary of the wiki, git tree, and qmd index
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from wiki_build_index import build_all
from wiki_common import (
    REPO_ROOT,
    WIKI_DIR,
    iter_managed_pages,
    set_frontmatter_field,
)
from wiki_lint import find_llmwiki_tool, run_lint

LOCK_FILE = WIKI_DIR / ".lock"


@contextmanager
def repo_lock():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def run_cmd(cmd: list[str], check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        check=check,
        capture_output=capture,
        text=True,
    )


def require_llmwiki_tool() -> str:
    exe = find_llmwiki_tool()
    if not exe:
        print("error: llmwiki-tool not found on PATH or ~/.cargo/bin", file=sys.stderr)
        raise SystemExit(2)
    return exe


def append_log_entry(op: str, title: str, bullets: list[str], entry_date: str | None = None) -> None:
    log_path = WIKI_DIR / "log.md"
    today = entry_date or date.today().isoformat()
    text = log_path.read_text(encoding="utf-8")
    text = set_frontmatter_field(text, "updated", today, after="created")
    block_lines = [f"## [{today}] {op} | {title}"]
    for b in bullets:
        b = b.strip()
        if not b:
            continue
        block_lines.append(b if b.startswith("- ") else f"- {b}")
    new_text = text.rstrip() + "\n\n" + "\n".join(block_lines) + "\n"
    log_path.write_text(new_text, encoding="utf-8")


def cmd_lint(args: argparse.Namespace) -> int:
    from wiki_lint import main as lint_main

    argv = []
    if args.json:
        argv.append("--json")
    if args.staged:
        argv.append("--staged")
    if args.skip_index_check:
        argv.append("--skip-index-check")
    if args.check_raw:
        argv.append("--check-raw")
    if args.strict:
        argv.append("--strict")
    return lint_main(argv)


def cmd_reindex(args: argparse.Namespace) -> int:
    clean, changed = build_all(check_only=args.check)
    if args.check:
        if clean:
            print("reindex: up to date")
            return 0
        print("reindex: stale -> " + ", ".join(changed), file=sys.stderr)
        return 1
    if changed:
        print(f"reindex: updated {len(changed)} file(s): {', '.join(changed)}")
    else:
        print("reindex: already up to date")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    qmd = shutil.which("qmd")
    if not qmd:
        print("error: qmd binary not found on PATH", file=sys.stderr)
        return 2
    if args.mode == "lex":
        cmd = [qmd, "search", args.query, "-n", str(args.limit)]
    elif args.mode == "vec":
        cmd = [qmd, "vsearch", args.query, "-n", str(args.limit)]
    else:
        cmd = [qmd, "query", args.query, "-n", str(args.limit)]
    if args.collection:
        cmd += ["-c", args.collection]
    proc = run_cmd(cmd, check=False)
    return proc.returncode


def cmd_refs(args: argparse.Namespace) -> int:
    exe = require_llmwiki_tool()
    stem = args.stem[:-3] if args.stem.endswith(".md") else args.stem
    print(f"=== Inbound links to [[{stem}]] ===", flush=True)
    r1 = run_cmd([exe, "--root", str(REPO_ROOT), "refs", "to", stem], check=False)
    print(f"\n=== Outbound links from [[{stem}]] ===", flush=True)
    r2 = run_cmd([exe, "--root", str(REPO_ROOT), "refs", "from", stem], check=False)
    return r1.returncode or r2.returncode


def cmd_rename(args: argparse.Namespace) -> int:
    exe = require_llmwiki_tool()
    old = args.old[:-3] if args.old.endswith(".md") else args.old
    new = args.new[:-3] if args.new.endswith(".md") else args.new
    cmd = [exe, "--root", str(REPO_ROOT), "rename", old, new]
    if args.write:
        cmd.append("--write")
    proc = run_cmd(cmd, check=False)
    if proc.returncode != 0:
        return proc.returncode
    if args.write:
        build_all(check_only=False)
        print("reindex: regenerated index, shards, hot dashboard, and overview ledger")
    return 0


def cmd_move(args: argparse.Namespace) -> int:
    exe = require_llmwiki_tool()
    stem = args.stem[:-3] if args.stem.endswith(".md") else args.stem
    dest = args.dest.rstrip("/")
    cmd = [exe, "--root", str(REPO_ROOT), "move", stem, dest]
    if args.write:
        cmd.append("--write")
    proc = run_cmd(cmd, check=False)
    if proc.returncode != 0:
        return proc.returncode
    if args.write:
        moved = REPO_ROOT / dest / f"{stem}.md"
        if moved.exists():
            new_cat = Path(dest).name
            if new_cat in {"topics", "entities", "concepts", "sources", "syntheses", "queries"}:
                txt = moved.read_text(encoding="utf-8")
                txt = set_frontmatter_field(txt, "category", new_cat, after="tags")
                txt = set_frontmatter_field(txt, "updated", date.today().isoformat(), after="created")
                moved.write_text(txt, encoding="utf-8")
        build_all(check_only=False)
        print("reindex: regenerated index, shards, hot dashboard, and overview ledger")
    return 0


def cmd_links(args: argparse.Namespace) -> int:
    exe = require_llmwiki_tool()
    cmd = [exe, "--root", str(REPO_ROOT), "links", args.action]
    if args.write and args.action == "fix":
        cmd.append("--write")
    return run_cmd(cmd, check=False).returncode


def cmd_log(args: argparse.Namespace) -> int:
    append_log_entry(args.op, args.title, args.bullet or [], args.date)
    build_all(check_only=False)
    print(f"log: appended [{args.date or date.today().isoformat()}] {args.op} | {args.title}")
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    with repo_lock():
        # 1. Append log entry if provided
        if args.title:
            append_log_entry(args.op, args.title, args.bullet or [], args.date)
            print(f"1/5 log: appended [{args.date or date.today().isoformat()}] {args.op} | {args.title}")
        else:
            print("1/5 log: skipped (no --title provided)")

        # 2. Rebuild deterministic indexes, hot dashboard, and overview ledger
        _, changed = build_all(check_only=False)
        print(f"2/5 reindex: updated {len(changed)} generated file(s)")

        # 3. Run full Layer-1 deterministic lint gate
        issues = run_lint(skip_index_check=False, check_raw=True)
        errors = [i for i in issues if i["severity"] == "error"]
        warns = [i for i in issues if i["severity"] == "warn"]
        for item in issues:
            loc = item["file"] + (f":{item['line']}" if item.get("line") else "")
            print(f"  [{item['severity'].upper():5s}] {item['rule']} {loc}: {item['message']}")
        if errors:
            print(f"3/5 lint: FAILED with {len(errors)} error(s) — aborting commit.", file=sys.stderr)
            return 1
        print(f"3/5 lint: PASS (0 errors, {len(warns)} warning(s))")

        # 4. Stage explicit paths and commit
        if args.no_commit:
            print("4/5 git: skipped (--no-commit)")
        else:
            stage_paths = ["wiki/"]
            if (REPO_ROOT / "wiki.toml").exists():
                stage_paths.append("wiki.toml")
            for extra in args.add or []:
                stage_paths.append(extra)
            run_cmd(["git", "add", "--", *stage_paths])
            diff_check = run_cmd(["git", "diff", "--cached", "--quiet"], check=False)
            if diff_check.returncode == 0:
                print("4/5 git: nothing staged to commit")
            else:
                msg = args.commit_msg or f"{args.op}: {args.title or 'wiki update'}"
                run_cmd(["git", "commit", "-m", msg])
                sha = run_cmd(["git", "rev-parse", "--short", "HEAD"], capture=True).stdout.strip()
                print(f"4/5 git: committed {sha} ({msg.splitlines()[0]})")

        # 5. Refresh qmd index
        if args.no_qmd:
            print("5/5 qmd: skipped (--no-qmd)")
        else:
            qmd = shutil.which("qmd")
            if not qmd:
                print("5/5 qmd: skipped (qmd not on PATH)")
            else:
                r1 = run_cmd([qmd, "update"], check=False)
                r2 = run_cmd([qmd, "embed"], check=False) if r1.returncode == 0 else r1
                if r2.returncode != 0:
                    print("5/5 qmd: refresh failed (commit succeeded)", file=sys.stderr)
                    return r2.returncode
                print("5/5 qmd: updated and embedded")

    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    pages = iter_managed_pages(WIKI_DIR, include_overview=True)
    git_st = run_cmd(["git", "status", "--short"], capture=True, check=False).stdout.splitlines()
    last_commit = run_cmd(["git", "log", "-1", "--oneline"], capture=True, check=False).stdout.strip()
    issues = run_lint(skip_index_check=False, check_raw=True)
    errors = sum(1 for i in issues if i["severity"] == "error")
    warns = sum(1 for i in issues if i["severity"] == "warn")
    print(f"HEAD:          {last_commit}")
    print(f"Managed pages: {len(pages)}")
    print(f"Git changes:   {len(git_st)} path(s)")
    print(f"Lint health:   {errors} error(s), {warns} warning(s)")
    if shutil.which("qmd"):
        q = run_cmd(["qmd", "status"], capture=True, check=False)
        for ln in q.stdout.splitlines()[:8]:
            if ln.strip():
                print(f"qmd:           {ln.strip()}")
    return 0 if errors == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Unified CLI for local LLM wiki maintenance.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_lint = sub.add_parser("lint", help="Run full Layer-1 deterministic lint.")
    p_lint.add_argument("--json", action="store_true")
    p_lint.add_argument("--staged", action="store_true")
    p_lint.add_argument("--skip-index-check", action="store_true")
    p_lint.add_argument("--check-raw", action="store_true")
    p_lint.add_argument("--strict", action="store_true")
    p_lint.set_defaults(func=cmd_lint)

    p_reidx = sub.add_parser("reindex", help="Regenerate index.md, shards, hot.md, and overview ledger.")
    p_reidx.add_argument("--check", action="store_true", help="Exit 1 if generated files are stale.")
    p_reidx.set_defaults(func=cmd_reindex)

    p_search = sub.add_parser("search", help="Search the wiki via local qmd CLI.")
    p_search.add_argument("query")
    p_search.add_argument("-c", "--collection", help="Optional qmd collection filter (e.g. wiki-concepts).")
    p_search.add_argument("-n", "--limit", type=int, default=10)
    p_search.add_argument("--mode", choices=("lex", "vec", "hybrid"), default="hybrid")
    p_search.set_defaults(func=cmd_search)

    p_refs = sub.add_parser("refs", help="Inspect inbound/outbound links for a page stem.")
    p_refs.add_argument("stem")
    p_refs.set_defaults(func=cmd_refs)

    p_ren = sub.add_parser("rename", help="Rename a page + update all wikilinks across the wiki.")
    p_ren.add_argument("old")
    p_ren.add_argument("new")
    p_ren.add_argument("--write", action="store_true")
    p_ren.set_defaults(func=cmd_rename)

    p_mov = sub.add_parser("move", help="Move a page across folders + rebase links + update category.")
    p_mov.add_argument("stem")
    p_mov.add_argument("dest")
    p_mov.add_argument("--write", action="store_true")
    p_mov.set_defaults(func=cmd_move)

    p_lnk = sub.add_parser("links", help="Check/fix bare mentions via llmwiki-tool.")
    p_lnk.add_argument("action", choices=("check", "fix", "broken", "orphans"))
    p_lnk.add_argument("--write", action="store_true")
    p_lnk.set_defaults(func=cmd_links)

    p_log = sub.add_parser("log", help="Append a formatted entry to wiki/log.md.")
    p_log.add_argument("--op", required=True, choices=("ingest", "query", "lint", "refactor", "init"))
    p_log.add_argument("--title", required=True)
    p_log.add_argument("--bullet", action="append", default=[])
    p_log.add_argument("--date", help="Override YYYY-MM-DD (default: today)")
    p_log.set_defaults(func=cmd_log)

    p_fin = sub.add_parser("finalize", help="Log + reindex + lint gate + locked git commit + qmd refresh.")
    p_fin.add_argument("--op", default="ingest", choices=("ingest", "query", "lint", "refactor"))
    p_fin.add_argument("--title", help="Log entry title (optional; if omitted, log append is skipped).")
    p_fin.add_argument("--bullet", action="append", default=[])
    p_fin.add_argument("--date", help="Override YYYY-MM-DD")
    p_fin.add_argument("--commit-msg", help="Git commit message")
    p_fin.add_argument("--add", action="append", default=[], help="Extra paths to stage (e.g. raw/sources/foo.pdf)")
    p_fin.add_argument("--no-commit", action="store_true")
    p_fin.add_argument("--no-qmd", action="store_true")
    p_fin.set_defaults(func=cmd_finalize)

    p_st = sub.add_parser("status", help="Quick health summary of wiki, git, lint, and qmd.")
    p_st.set_defaults(func=cmd_status)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
