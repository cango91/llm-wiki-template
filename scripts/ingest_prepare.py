#!/usr/bin/env python3
"""ingest_prepare.py — Phase-1 offline source preparation & context-brief builder.

Decouples mechanical downloading, deduplication, and heavy PDF/video extraction
from the Phase-2 LLM wiki-compilation session so local agents stay under ~60k
tokens and never pollute raw/ with aborted scrapes.

Features:
  1. Deterministic duplicate check BEFORE downloading (URL, YouTube ID, arXiv ID, SHA-256).
     Exits with code 10 if already ingested.
  2. Smart URL resolution:
       - huggingface.co/papers/<id> -> arxiv.org/html/<id> (or /pdf/<id>.pdf)
       - arxiv.org/abs/<id>         -> arxiv.org/html/<id> (or /pdf/<id>.pdf)
  3. Atomic staging for remote PDFs under derived/.staging/ before promoting to raw/sources/.
  4. Runs webrip.py, pdfrip.py, or video_rip.py to completion.
  5. Queries local `qmd` CLI and writes `derived/.staging/<slug>-brief.md` with
     the exact frontmatter `sources:` paths and top candidate related wiki pages.

Usage:
  .venv/bin/python scripts/ingest_prepare.py <URL-or-file> [--slug <slug>] [--check-duplicate-only]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from wiki_common import (
    DERIVED_DIR,
    RAW_ASSETS_DIR,
    RAW_SOURCES_DIR,
    REPO_ROOT,
    WIKI_DIR,
    split_frontmatter,
)

STAGING_DIR = DERIVED_DIR / ".staging"

YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*?v=|shorts/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
ARXIV_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
HF_PAPER_RE = re.compile(r"^https?://huggingface\.co/papers/(\d{4}\.\d{4,5})(?:v\d+)?/?$")
ARXIV_ABS_RE = re.compile(r"^https?://arxiv\.org/abs/(\d{4}\.\d{4,5}(?:v\d+)?)/?$")


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:80] or "source"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower() or "https"
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    query = parsed.query
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def extract_youtube_id(text: str) -> str | None:
    m = YOUTUBE_ID_RE.search(text)
    return m.group(1) if m else None


def extract_arxiv_id(text: str) -> str | None:
    m = ARXIV_ID_RE.search(text)
    return m.group(1) if m else None


def find_existing_duplicate(
    target: str,
    file_hash: str | None = None,
) -> list[dict]:
    """Scan raw/sources/*.meta.json, derived/pdf/*/meta.json, and wiki/sources/*.md for duplicates."""
    hits: list[dict] = []
    norm_target = normalize_url(target) if target.startswith(("http://", "https://")) else ""
    yt_id = extract_youtube_id(target)
    arxiv_id = extract_arxiv_id(target)

    # 1. raw/sources/*.meta.json
    if RAW_SOURCES_DIR.exists():
        for meta_file in sorted(RAW_SOURCES_DIR.glob("*.meta.json")):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            urls = [str(data.get(k) or "") for k in ("url", "final_url", "webpage_url", "original_url")]
            meta_str = " ".join(urls) + " " + str(data.get("id") or "")
            if norm_target and any(normalize_url(u) == norm_target for u in urls if u):
                hits.append({"kind": "raw-meta-url", "path": str(meta_file.relative_to(REPO_ROOT)), "title": data.get("title")})
            elif yt_id and (data.get("id") == yt_id or extract_youtube_id(meta_str) == yt_id):
                hits.append({"kind": "raw-meta-youtube-id", "path": str(meta_file.relative_to(REPO_ROOT)), "title": data.get("title")})
            elif arxiv_id and extract_arxiv_id(meta_str) == arxiv_id:
                hits.append({"kind": "raw-meta-arxiv-id", "path": str(meta_file.relative_to(REPO_ROOT)), "title": data.get("title")})
            elif file_hash and data.get("source_sha256") == file_hash:
                hits.append({"kind": "raw-meta-sha256", "path": str(meta_file.relative_to(REPO_ROOT)), "title": data.get("title")})

    # 2. derived/pdf/*/meta.json (for SHA-256)
    if file_hash and (DERIVED_DIR / "pdf").exists():
        for meta_file in sorted((DERIVED_DIR / "pdf").glob("*/meta.json")):
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if data.get("source_sha256") == file_hash:
                hits.append({"kind": "derived-pdf-sha256", "path": str(meta_file.relative_to(REPO_ROOT)), "source": data.get("source")})

    # 3. wiki/sources/*.md (URL / YouTube ID / arXiv ID in text)
    sources_dir = WIKI_DIR / "sources"
    if sources_dir.exists():
        for page in sorted(sources_dir.glob("*.md")):
            txt = page.read_text(encoding="utf-8")
            fm, _, _ = split_frontmatter(txt)
            title = (fm or {}).get("title") or page.stem
            if norm_target and norm_target in txt:
                hits.append({"kind": "wiki-source-url", "path": str(page.relative_to(REPO_ROOT)), "title": title})
            elif yt_id and yt_id in txt:
                hits.append({"kind": "wiki-source-youtube-id", "path": str(page.relative_to(REPO_ROOT)), "title": title})
            elif arxiv_id and arxiv_id in txt:
                hits.append({"kind": "wiki-source-arxiv-id", "path": str(page.relative_to(REPO_ROOT)), "title": title})

    # 4. Raw PDF hash comparison if file_hash provided
    if file_hash and RAW_SOURCES_DIR.exists():
        for pdf in sorted(RAW_SOURCES_DIR.glob("*.pdf")):
            if sha256_file(pdf) == file_hash:
                hits.append({"kind": "raw-pdf-sha256", "path": str(pdf.relative_to(REPO_ROOT))})

    # Deduplicate hits by (kind, path)
    seen: set[tuple[str, str]] = set()
    unique: list[dict] = []
    for h in hits:
        key = (h["kind"], h["path"])
        if key not in seen:
            seen.add(key)
            unique.append(h)
    return unique


def url_head_ok(url: str, timeout: float = 15.0) -> tuple[bool, str]:
    req = urllib.request.Request(
        url,
        method="HEAD",
        headers={"User-Agent": "llm-wiki-ingest/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300, resp.headers.get("Content-Type", "")
    except Exception:
        # Fallback lightweight GET range in case HEAD is rejected
        req2 = urllib.request.Request(
            url,
            headers={"User-Agent": "llm-wiki-ingest/1.0", "Range": "bytes=0-64"},
        )
        try:
            with urllib.request.urlopen(req2, timeout=timeout) as resp:
                return 200 <= resp.status < 300, resp.headers.get("Content-Type", "")
        except Exception:
            return False, ""


def resolve_smart_url(url: str) -> tuple[str, str | None]:
    """Resolve wrapper paper URLs (HF Papers, arXiv /abs/) to full HTML or PDF."""
    m = HF_PAPER_RE.match(url.strip()) or ARXIV_ABS_RE.match(url.strip())
    if not m:
        return url, None
    paper_id = m.group(1)
    html_url = f"https://arxiv.org/html/{paper_id}"
    ok, ctype = url_head_ok(html_url)
    if ok and "html" in ctype.lower():
        return html_url, f"Resolved {url} -> {html_url} (full arXiv HTML)"
    pdf_url = f"https://arxiv.org/pdf/{paper_id}.pdf"
    return pdf_url, f"Resolved {url} -> {pdf_url} (arXiv HTML unavailable; falling back to PDF)"


def is_pdf_url(url: str) -> bool:
    path = urllib.parse.urlsplit(url).path.lower()
    if path.endswith(".pdf") or "/pdf/" in path:
        return True
    ok, ctype = url_head_ok(url)
    return ok and "application/pdf" in ctype.lower()


def download_pdf_atomically(url: str, slug: str, force: bool = False) -> tuple[Path, str]:
    """Download a PDF into derived/.staging/, validate magic bytes & dedupe, then promote to raw/sources/."""
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    RAW_SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    dest = RAW_SOURCES_DIR / f"{slug}.pdf"
    if dest.exists() and not force:
        raise FileExistsError(f"Immutable raw PDF already exists: {dest}")

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f"{slug}-", suffix=".pdf.part", dir=STAGING_DIR)
    tmp_path = Path(tmp_name)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "llm-wiki-ingest/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_fd, "wb") as out:
            shutil.copyfileobj(resp, out)
        magic = tmp_path.read_bytes()[:5]
        if magic != b"%PDF-":
            raise RuntimeError(f"Downloaded file is not a PDF (magic={magic!r}) from {url}")
        digest = sha256_file(tmp_path)
        if not force:
            dups = find_existing_duplicate(url, file_hash=digest)
            if dups:
                tmp_path.unlink(missing_ok=True)
                raise DuplicateSourceError(dups)
        shutil.move(str(tmp_path), str(dest))
        return dest, digest
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


class DuplicateSourceError(Exception):
    def __init__(self, hits: list[dict]):
        super().__init__("Duplicate source detected")
        self.hits = hits


def qmd_shortlist(query_text: str, limit: int = 12) -> str:
    qmd = shutil.which("qmd")
    if not qmd or not query_text.strip():
        return "_qmd unavailable or empty query._"
    # Prefer fast BM25 search + vector search via `qmd query`
    proc = subprocess.run(
        [qmd, "search", query_text[:200], "-n", str(limit)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out:
        proc2 = subprocess.run(
            [qmd, "query", query_text[:200], "-n", str(limit)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        out = proc2.stdout.strip()
    return out or "_No matching wiki pages found._"


def extract_title_and_keywords(source_md: Path) -> tuple[str, str]:
    text = source_md.read_text(encoding="utf-8", errors="replace")
    title = source_md.stem.replace("-", " ")
    for line in text.splitlines()[:40]:
        if line.startswith("# "):
            title = line[2:].strip()
            break
    # Collect up to 120 chars of headings + title for qmd candidate lookup
    headings = [ln.lstrip("# ").strip() for ln in text.splitlines()[:250] if ln.startswith("## ")][:6]
    query = " ".join([title] + headings)
    return title, query


def video_provenance(slug: str) -> list[str]:
    """Every tracked provenance/derived path for an ingested video.

    Reads ``raw/sources/<slug>.meta.json`` for the exact video, thumbnail, and
    caption paths (the container is not always .mp4), then adds the derived
    artifacts that exist. Gitignored frames/audio are excluded. Used for the
    brief's suggested ``finalize --add`` list so no second commit is needed.
    """
    paths: list[str] = []
    meta_path = RAW_SOURCES_DIR / f"{slug}.meta.json"
    if meta_path.exists():
        paths.append(str(meta_path.relative_to(REPO_ROOT)))
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            meta = {}
        for key in ("video", "thumbnail"):
            value = meta.get(key)
            if value:
                paths.append(str(value))
        paths.extend(str(c) for c in (meta.get("captions") or []) if c)
    else:
        for ext in (".mp4", ".webm", ".mkv", ".mov"):
            cand = RAW_SOURCES_DIR / f"{slug}{ext}"
            if cand.exists():
                paths.append(str(cand.relative_to(REPO_ROOT)))
                break

    for cap in sorted(RAW_SOURCES_DIR.glob(f"{slug}.*.vtt")):
        paths.append(str(cap.relative_to(REPO_ROOT)))

    for thumb in sorted((RAW_ASSETS_DIR / slug).glob("thumbnail.*")):
        paths.append(str(thumb.relative_to(REPO_ROOT)))

    vid_dir = DERIVED_DIR / "video" / slug
    for name in ("understanding.md", "meta.json", "transcript.json", "frames.json"):
        if (vid_dir / name).exists():
            paths.append(f"derived/video/{slug}/{name}")

    seen: set[str] = set()
    ordered: list[str] = []
    for p in paths:
        norm = p.replace("\\", "/")
        if norm in seen:
            continue
        seen.add(norm)
        if (REPO_ROOT / norm).exists():
            ordered.append(norm)
    return sorted(ordered)


def video_channel_note(vid_dir: Path) -> list[str]:
    """Notes about the crystallized channel profile used for this video."""
    meta_path = vid_dir / "meta.json"
    if not meta_path.exists():
        return []
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    profile = meta.get("channel_profile") or (meta.get("models") or {}).get("channel_profile")
    if not profile:
        return []
    bits = []
    if profile.get("host"):
        role = f" ({profile['host_role']})" if profile.get("host_role") else ""
        bits.append(f"host {profile['host']}{role}")
    guests = [g for g in (profile.get("recurring_guests") or []) if g]
    if guests:
        bits.append("guests: " + ", ".join(guests))
    if profile.get("language"):
        bits.append(f"language {profile['language']}")
    where = profile.get("path") or f"scripts/channels/{profile.get('id')}.yaml"
    note = f"Channel profile `{profile.get('id')}` ({where})"
    if bits:
        note += " — " + "; ".join(bits)
    note += (
        ". Bind speakers to these roles (the profile outranks transcript guesses);"
        " read the `Speaker map` section of `understanding.md` before attributing claims."
    )
    return [note]


def write_brief(
    slug: str,
    kind: str,
    original_target: str,
    resolved_target: str,
    source_text_path: Path,
    provenance_paths: list[str],
    extra_notes: list[str],
) -> Path:
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    brief_path = STAGING_DIR / f"{slug}-brief.md"
    title, query = extract_title_and_keywords(source_text_path)
    text = source_text_path.read_text(encoding="utf-8", errors="replace")
    line_count = len(text.splitlines())
    char_count = len(text)
    candidates = qmd_shortlist(query, limit=12)

    lines = [
        f"# Ingest Brief: {title}",
        "",
        f"- **Prepared:** {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"- **Kind:** `{kind}`",
        f"- **Slug:** `{slug}`",
        f"- **Original target:** {original_target}",
        f"- **Resolved target:** {resolved_target}",
        f"- **Source text to read:** `{source_text_path.relative_to(REPO_ROOT)}` ({line_count:,} lines, {char_count:,} chars, ~{char_count // 4:,} tokens)",
        "",
        "## Exact `sources:` frontmatter entries",
        "```yaml",
        "sources:",
    ]
    for p in provenance_paths:
        lines.append(f"  - {p}")
    lines += ["```", ""]
    if extra_notes:
        lines.append("## Notes")
        for n in extra_notes:
            lines.append(f"- {n}")
        lines.append("")

    lines += [
        "## Candidate existing wiki pages (from `qmd`)",
        "Read only the relevant pages below (do NOT load full `wiki/index.md` or `wiki/overview.md`):",
        "",
        "```text",
        candidates,
        "```",
        "",
        "## Phase-2 Compilation Checklist",
        "1. Read the source text in bounded chunks and inspect key figures/frames.",
        "2. Create `wiki/sources/<slug>.md` + create/update relevant concept, entity, and topic pages.",
        "   - Include `summary: \"...\"` in every page's YAML frontmatter.",
        "   - Use extensionless `[[stem|Label]]` wikilinks (bare `[[stem]]` inside Markdown tables).",
        "   - Escape literal money `$` as `\\$` in body text (never in frontmatter or wikilink labels).",
        "3. Do **NOT** hand-edit `wiki/index.md`, `wiki/hot.md`, `wiki/overview.md`'s coverage table, or `wiki/log.md`.",
        "4. Run one command to reindex, lint, log, commit, and refresh `qmd`:",
        "```bash",
        f".venv/bin/python scripts/wiki_ctl.py finalize \\",
        f"  --op ingest --title \"{title}\" \\",
        f"  --bullet \"Summary of pages created and updated\" \\",
        f"  --commit-msg \"ingest: {title}\" \\",
        "  " + " ".join(f"--add {p}" for p in provenance_paths),
        "```",
        "",
    ]
    brief_path.write_text("\n".join(lines), encoding="utf-8")
    return brief_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Phase-1 offline source preparation & dedupe pre-flight.")
    ap.add_argument("target", help="URL (YouTube, arXiv, HF Papers, PDF, web page) or local file path")
    ap.add_argument("--slug", help="Override source slug")
    ap.add_argument("--dpi", type=int, default=300, help="PDF rasterization DPI (default 300)")
    ap.add_argument("--diarize", action="store_true", help="Enable speaker diarization for video_rip.py")
    ap.add_argument("--no-diarize", action="store_true", help="Force speaker diarization off (beats --diarize and a channel profile's diarize: true)")
    ap.add_argument("--skip-frames", action="store_true", help="Skip frame extraction + vision descriptions (talking-head/podcast videos)")
    ap.add_argument("--no-skip-frames", action="store_true", help="Force frame extraction + vision descriptions on (beats --skip-frames and a channel profile's skip_frames: true)")
    ap.add_argument("--channel-profile", default=None, help="Force a channel profile by id or YAML path for video_rip.py")
    ap.add_argument("--no-channel-profile", action="store_true", help="Disable automatic channel-profile matching for video_rip.py")
    ap.add_argument("--check-duplicate-only", action="store_true", help="Check for duplicates and exit without fetching")
    ap.add_argument("--force", action="store_true", help="Bypass duplicate check / overwrite derived artifacts")
    args = ap.parse_args(argv)

    target = args.target.strip()
    is_url = target.startswith(("http://", "https://"))
    local_path = None if is_url else Path(target).resolve()
    file_hash = sha256_file(local_path) if (local_path and local_path.is_file()) else None

    # Step 1: Deterministic duplicate check BEFORE any download
    if not args.force:
        dups = find_existing_duplicate(target, file_hash=file_hash)
        if dups:
            print("DUPLICATE DETECTED — skipping ingest:", file=sys.stderr)
            for d in dups:
                print(f"  - [{d['kind']}] {d['path']}" + (f" ({d['title']})" if d.get("title") else ""), file=sys.stderr)
            return 10

    if args.check_duplicate_only:
        print(f"No duplicate found for: {target}")
        return 0

    notes: list[str] = []
    py = sys.executable

    # Case A: Local file
    if not is_url:
        assert local_path is not None
        if not local_path.exists():
            print(f"error: file not found: {local_path}", file=sys.stderr)
            return 2
        slug = args.slug or slugify(local_path.stem)
        if local_path.suffix.lower() == ".pdf":
            cmd = [py, str(REPO_ROOT / "scripts" / "pdfrip.py"), str(local_path), "--slug", slug, "--dpi", str(args.dpi)]
            if args.force:
                cmd.append("--force")
            r = subprocess.run(cmd, cwd=str(REPO_ROOT))
            if r.returncode != 0:
                return r.returncode
            trans = DERIVED_DIR / "pdf" / slug / "transcription.md"
            meta = DERIVED_DIR / "pdf" / slug / "meta.json"
            prov = [str(local_path.relative_to(REPO_ROOT)), str(trans.relative_to(REPO_ROOT)), str(meta.relative_to(REPO_ROOT))]
            brief = write_brief(slug, "pdf", target, target, trans, prov, notes)
            print(f"brief: {brief.relative_to(REPO_ROOT)}")
            return 0
        else:
            prov = [str(local_path.relative_to(REPO_ROOT))]
            brief = write_brief(slug, "local-text", target, target, local_path, prov, notes)
            print(f"brief: {brief.relative_to(REPO_ROOT)}")
            return 0

    # Case B: YouTube URL
    if extract_youtube_id(target):
        slug = args.slug or slugify(extract_youtube_id(target) or "video")
        cmd = [py, str(REPO_ROOT / "scripts" / "video_rip.py"), target]
        if args.slug:
            cmd += ["--slug", slug]
        if args.diarize:
            cmd.append("--diarize")
        if args.no_diarize:
            cmd.append("--no-diarize")
        if args.skip_frames:
            cmd.append("--skip-frames")
        if args.no_skip_frames:
            cmd.append("--no-skip-frames")
        if args.channel_profile:
            cmd += ["--channel-profile", args.channel_profile]
        if args.no_channel_profile:
            cmd.append("--no-channel-profile")
        if args.force:
            cmd.append("--force")
        r = subprocess.run(cmd, cwd=str(REPO_ROOT))
        if r.returncode != 0:
            return r.returncode
        # Discover resulting slug dir under derived/video/
        vid_dir = DERIVED_DIR / "video" / slug
        if not vid_dir.exists():
            # Fallback: most recently modified understanding.md
            candidates = sorted((DERIVED_DIR / "video").glob("*/understanding.md"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not candidates:
                print("error: video_rip finished but understanding.md not found", file=sys.stderr)
                return 1
            vid_dir = candidates[0].parent
            slug = vid_dir.name
        und = vid_dir / "understanding.md"
        prov = video_provenance(slug)
        notes.extend(video_channel_note(vid_dir))
        brief = write_brief(slug, "video", target, target, und, prov, notes)
        print(f"brief: {brief.relative_to(REPO_ROOT)}")
        return 0

    # Case C: Smart URL resolution (HF Papers / arXiv /abs/)
    resolved, note = resolve_smart_url(target)
    if note:
        print(note, flush=True)
        notes.append(note)

    # Case D: Remote PDF URL
    if is_pdf_url(resolved):
        url_stem = Path(urllib.parse.urlsplit(resolved).path).stem or "paper"
        slug = args.slug or slugify(url_stem)
        try:
            pdf_path, _ = download_pdf_atomically(resolved, slug, force=args.force)
        except DuplicateSourceError as e:
            print("DUPLICATE DETECTED (by SHA-256 after staging) — removed staging file:", file=sys.stderr)
            for d in e.hits:
                print(f"  - [{d['kind']}] {d['path']}", file=sys.stderr)
            return 10
        print(f"downloaded PDF: {pdf_path.relative_to(REPO_ROOT)}", flush=True)
        cmd = [py, str(REPO_ROOT / "scripts" / "pdfrip.py"), str(pdf_path), "--slug", slug, "--dpi", str(args.dpi)]
        if args.force:
            cmd.append("--force")
        r = subprocess.run(cmd, cwd=str(REPO_ROOT))
        if r.returncode != 0:
            return r.returncode
        trans = DERIVED_DIR / "pdf" / slug / "transcription.md"
        meta = DERIVED_DIR / "pdf" / slug / "meta.json"
        prov = [str(pdf_path.relative_to(REPO_ROOT)), str(trans.relative_to(REPO_ROOT)), str(meta.relative_to(REPO_ROOT))]
        brief = write_brief(slug, "pdf", target, resolved, trans, prov, notes)
        print(f"brief: {brief.relative_to(REPO_ROOT)}")
        return 0

    # Case E: Web article / arXiv HTML via webrip.py
    cmd = [py, str(REPO_ROOT / "scripts" / "webrip.py"), resolved]
    if args.slug:
        cmd += ["--slug", args.slug]
    if args.force:
        cmd.append("--force")
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    if proc.returncode != 0:
        return proc.returncode
    m = re.search(r"^slug:\s*(\S+)", proc.stdout, re.M)
    slug = m.group(1) if m else (args.slug or slugify(resolved))
    md_path = RAW_SOURCES_DIR / f"{slug}.md"
    prov = [
        f"raw/sources/{slug}.html",
        f"raw/sources/{slug}.md",
        f"raw/sources/{slug}.meta.json",
    ]
    if (RAW_SOURCES_DIR / f"{slug}.bib").exists():
        prov.append(f"raw/sources/{slug}.bib")
    prov = [p for p in prov if (REPO_ROOT / p).exists()]
    brief = write_brief(slug, "web", target, resolved, md_path, prov, notes)
    print(f"brief: {brief.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
