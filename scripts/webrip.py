#!/usr/bin/env python3
"""webrip.py — fetch a rendered HTML URL and produce an immutable raw source.

Generic HTML-to-Markdown pipeline:
  1. Fetch the URL and save the original HTML to raw/sources/<slug>.html.
  2. Isolate the main article with readability-lxml (falls back to the full HTML).
  3. Extract inline (data:...) and external images into raw/assets/<slug>/.
  4. Convert common custom tags (d-math, d-cite, d-footnote, figure/figcaption)
     and unwrap unknown tags so their text survives Markdown conversion.
  5. Convert to Markdown with markdownify.
  6. Write metadata JSON and validate image links, magic bytes, and leftovers.

Usage:
  python3 scripts/webrip.py URL --slug SLUG [--force]

Requirements (see requirements-webrip.txt):
  trafilatura readability-lxml beautifulsoup4 lxml markdownify
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import struct
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from bs4 import BeautifulSoup
from readability import Document
import markdownify
import trafilatura

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_SOURCES = REPO_ROOT / "raw" / "sources"
RAW_ASSETS = REPO_ROOT / "raw" / "assets"
USER_AGENT = "webrip/1.0 (local-llm-wiki)"

# Tags that markdownify knows how to convert. Anything else is unwrapped so its
# text is preserved instead of being silently dropped.
STANDARD_TAGS = {
    "a", "b", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4",
    "h5", "h6", "hr", "img", "li", "ol", "p", "pre", "strong", "table", "td",
    "th", "tr", "ul", "span", "div", "sup", "sub", "section", "figure",
    "figcaption", "dl", "dt", "dd", "kbd", "s", "u", "small", "center", "abbr",
    "caption", "col", "colgroup", "tbody", "thead", "tfoot", "iframe", "video",
    "audio", "picture", "source", "object", "embed", "param", "map", "area",
    "canvas", "details", "summary", "aside", "header", "footer", "nav", "main",
    "article", "body", "html",
}


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def derive_slug(url: str, title: str | None) -> str:
    if title:
        slug = slugify(title)
        if slug:
            return slug
    parsed = urllib.parse.urlparse(url)
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if parts and parts[-1] in ("index.html", "index.htm"):
        parts = parts[:-1]
    return slugify("-".join(parts)) or "web-source"


def fetch_url(url: str, timeout: float = 30.0) -> tuple[bytes, str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
        content_type = resp.headers.get("Content-Type", "")
        final_url = resp.geturl()
    return data, content_type, final_url


def parse_html(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def extract_title(html: str) -> str | None:
    soup = parse_html(html)
    title_tag = soup.find("title")
    if title_tag and title_tag.get_text(strip=True):
        return title_tag.get_text(strip=True)
    d_title = soup.find("d-title")
    if d_title:
        h1 = d_title.find("h1")
        if h1:
            return h1.get_text(strip=True)
    return None


def extract_metadata(html: str) -> dict:
    meta: dict = {}
    try:
        raw = trafilatura.extract(
            html,
            output_format="json",
            with_metadata=True,
            include_images=False,
            include_links=True,
            include_tables=True,
        )
        if raw:
            data = json.loads(raw)
            for key in ("title", "author", "date", "comments", "description", "language", "fingerprint"):
                if data.get(key):
                    meta[key] = data[key]
    except Exception as exc:  # trafilatura can fail on unusual HTML; keep going.
        meta["trafilatura_error"] = str(exc)

    soup = parse_html(html)

    # Distill pages carry a d-byline with the full author list and published date.
    byline = soup.find(class_="d-byline")
    if byline:
        authors_div = byline.find(class_="authors")
        if authors_div:
            authors = []
            for span in authors_div.find_all(class_="author"):
                text = span.get_text(" ", strip=True)
                # Drop contribution markers and trailing commas from the byline.
                text = re.sub(r"[∗†§‡]", "", text)
                text = text.strip().rstrip(",").strip()
                if text:
                    authors.append(text)
            if authors:
                meta["authors"] = authors
        published = byline.find(class_="published")
        if published:
            text = published.get_text(" ", strip=True)
            text = re.sub(r"^Published\s+", "", text).strip()
            if text:
                meta["published"] = text

    if not meta.get("title"):
        meta["title"] = extract_title(html)

    return meta


def extract_bibliography(html: str, url: str, slug: str) -> Path | None:
    soup = parse_html(html)
    bib = soup.find("d-bibliography")
    if not bib or not bib.get("src"):
        return None
    bib_url = urllib.parse.urljoin(url, bib.get("src"))
    try:
        data, _ctype, _final = fetch_url(bib_url)
    except Exception:
        return None
    path = RAW_SOURCES / f"{slug}.bib"
    path.write_bytes(data)
    return path


def save_image(
    src: str,
    base_url: str,
    assets_dir: Path,
    counter: int,
    seen: dict[str, Path],
) -> Path:
    src = urllib.parse.unquote(src)
    if src in seen:
        return seen[src]

    if src.startswith("data:"):
        match = re.match(r"data:([^;]+)(;base64)?,(.*)", src, re.S)
        if not match:
            raise ValueError(f"unsupported data URI: {src[:80]}")
        mime = match.group(1).lower()
        is_base64 = bool(match.group(2))
        payload = match.group(3)
        ext = mimetypes.guess_extension(mime) or ".img"
        ext = ext.lower()
        if ext == ".jpe":
            ext = ".jpg"
        name = f"figure-{counter:02d}{ext}"
        path = assets_dir / name
        if is_base64:
            data = base64.b64decode(payload)
        else:
            data = urllib.parse.unquote(payload).encode("utf-8")
        path.write_bytes(data)
        seen[src] = path
        return path

    resolved = urllib.parse.urljoin(base_url, src)
    req = urllib.request.Request(
        resolved,
        headers={
            "User-Agent": USER_AGENT,
            "Referer": base_url,
            "Accept": "image/*,*/*;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
        content_type = resp.headers.get("Content-Type", "")
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or Path(
        urllib.parse.urlparse(resolved).path
    ).suffix or ".img"
    ext = ext.lower()
    if ext == ".jpe":
        ext = ".jpg"
    name = f"figure-{counter:02d}{ext}"
    path = assets_dir / name
    path.write_bytes(data)
    seen[src] = path
    return path


def process_images(
    soup: BeautifulSoup, base_url: str, assets_dir: Path
) -> tuple[dict[str, str], list[str]]:
    seen: dict[str, Path] = {}
    counter = 0
    image_map: dict[str, str] = {}
    processed: set[int] = set()
    warnings: list[str] = []

    # LaTeXML pages reference figure graphics via <object type="image/svg+xml"
    # data="...">; convert them to <img> so the download pipeline picks them up.
    for obj in list(soup.find_all("object")):
        data = obj.get("data", "")
        if not data:
            obj.decompose()
            continue
        img = soup.new_tag("img")
        img["src"] = data
        for attr in ("width", "height", "alt"):
            if obj.get(attr):
                img[attr] = obj[attr]
        obj.replace_with(img)

    # Figures first: attach the figcaption (child or following sibling) as alt text.
    for fig in list(soup.find_all("figure")):
        imgs = fig.find_all("img")
        if not imgs:
            fig.unwrap()
            continue

        caption = ""
        cap = fig.find("figcaption")
        if cap:
            caption = cap.get_text(" ", strip=True)
            cap.decompose()
        else:
            sibling = fig.find_next_sibling()
            if sibling and "figcaption" in sibling.get("class", []):
                caption = sibling.get_text(" ", strip=True)
                sibling.decompose()

        for img in imgs:
            src = img.get("src", "")
            if not src:
                img.decompose()
                continue
            try:
                local = save_image(src, base_url, assets_dir, counter, seen)
            except Exception as exc:
                warnings.append(f"could not fetch image {src[:120]}: {exc}")
                img.decompose()
                continue
            counter += 1
            processed.add(id(img))
            img["src"] = os.path.relpath(local, REPO_ROOT)
            img["alt"] = caption or img.get("alt", "")
            image_map[img["src"]] = img["alt"]

        fig.unwrap()

    # Images outside figures (skip the ones already handled above).
    for img in list(soup.find_all("img")):
        if id(img) in processed:
            continue
        src = img.get("src", "")
        if not src:
            img.decompose()
            continue
        try:
            local = save_image(src, base_url, assets_dir, counter, seen)
        except Exception as exc:
            warnings.append(f"could not fetch image {src[:120]}: {exc}")
            img.decompose()
            continue
        counter += 1
        img["src"] = os.path.relpath(local, REPO_ROOT)
        img["alt"] = img.get("alt", "")
        image_map[img["src"]] = img["alt"]

    # Inline SVG diagrams.
    for svg in list(soup.find_all("svg")):
        data = str(svg).encode("utf-8")
        name = f"figure-{counter:02d}.svg"
        counter += 1
        path = assets_dir / name
        path.write_bytes(data)
        img = soup.new_tag("img")
        img["src"] = os.path.relpath(path, REPO_ROOT)
        img["alt"] = svg.get("title", "") or "Diagram"
        svg.replace_with(img)
        image_map[img["src"]] = img["alt"]

    return image_map, warnings


def unwrap_image_divs(html: str) -> str:
    """Readability drops images nested inside <div> containers.

    Unwrapping divs that contain images keeps them visible to readability while
    leaving the surrounding structure intact.
    """
    soup = parse_html(html)
    for div in list(soup.find_all("div")):
        if div.find("img"):
            div.unwrap()
    return str(soup)


def flatten_image_tables(soup: BeautifulSoup) -> None:
    """Turn layout tables that hold images into image paragraphs plus captions.

    markdownify drops images inside table cells, so flatten such tables into a
    div of paragraphs: one image per paragraph followed by the caption text.
    """
    for table in list(soup.find_all("table")):
        imgs = table.find_all("img")
        if not imgs:
            continue

        caption_parts: list[str] = []
        for cell in table.find_all(["td", "th"]):
            if cell.find("img"):
                continue
            text = cell.get_text(" ", strip=True)
            if text:
                caption_parts.append(text)

        replacement = soup.new_tag("div")
        alt = caption_parts[0] if caption_parts else ""
        for img in imgs:
            img["alt"] = img.get("alt") or alt
            paragraph = soup.new_tag("p")
            paragraph.append(img.extract())
            replacement.append(paragraph)
        for part in caption_parts:
            paragraph = soup.new_tag("p")
            paragraph.string = part
            replacement.append(paragraph)
        table.replace_with(replacement)


def preprocess_html(
    summary_html: str,
    base_url: str,
    assets_dir: Path,
) -> tuple[str, dict[str, str]]:
    soup = parse_html(summary_html)

    # Remove boilerplate and non-article containers.
    for tag in soup.find_all(
        ["style", "script", "d-front-matter", "d-bibliography", "article-header", "d-byline-container", "d-title"]
    ):
        tag.decompose()

    # Distill uses inline style spans for emphasis.
    for span in soup.find_all("span"):
        style = span.get("style", "")
        if "font-style: italic" in style:
            span.name = "em"
            span.attrs = {}
        elif "font-weight: 700" in style:
            span.name = "strong"
            span.attrs = {}
        else:
            span.unwrap()

    # Math tags: preserve LaTeX text as Markdown math.
    for math_tag in soup.find_all("d-math"):
        text = math_tag.get_text()
        block = "block" in str(math_tag.attrs)
        replacement = soup.new_tag("span")
        replacement.string = f"$$ {text} $$" if block else f"$ {text} $"
        math_tag.replace_with(replacement)

    # arXiv LaTeXML math: keep the LaTeX alttext as Markdown math. The
    # MathML body renders as garbled Unicode; alttext carries the source LaTeX.
    for math_tag in soup.find_all("math"):
        alt = math_tag.get("alttext")
        if not alt:
            continue
        block = math_tag.get("display") == "block"
        replacement = soup.new_tag("span")
        replacement.string = f"$$ {alt} $$" if block else f"$ {alt} $"
        math_tag.replace_with(replacement)

    # Citations: keep the bibliography keys as provenance text.
    for cite in soup.find_all("d-cite"):
        keys = cite.get("key") or cite.get("bibtex-key") or ""
        cite.replace_with(f" [cite: {keys}] ")

    # Footnotes: inline the note text.
    for footnote in soup.find_all("d-footnote"):
        text = footnote.get_text()
        footnote.replace_with(f" (Note: {text}) ")

    image_map, warnings = process_images(soup, base_url, assets_dir)
    flatten_image_tables(soup)

    # readability can select a table cell as the article root; unwrap stray
    # table cells so markdownify does not flatten their contents into one line.
    for tag in soup.find_all(["td", "tr", "th"]):
        if tag.find_parent("table") is None:
            tag.unwrap()

    # Unwrap unknown tags so their text survives markdownify.
    for tag in list(soup.find_all()):
        if tag.name not in STANDARD_TAGS:
            tag.unwrap()

    markdown = markdownify.markdownify(
        str(soup), heading_style="ATX", strip=["style", "script"]
    )
    return markdown, image_map, warnings


def clean_markdown(markdown: str) -> str:
    lines = []
    for line in markdown.splitlines():
        stripped = line.strip()
        # Distill inserts <br> and <hr> scaffolding; drop the stray backslashes.
        if stripped == "\\":
            lines.append("")
        else:
            lines.append(line.rstrip())

    # Drop leading separators and blank lines left by the page scaffolding.
    while lines and lines[0].strip() in ("", "---"):
        lines.pop(0)

    # Collapse runs of blank lines to a single blank line.
    collapsed: list[str] = []
    blank = False
    for line in lines:
        if line.strip() == "":
            if not blank:
                collapsed.append("")
            blank = True
        else:
            collapsed.append(line)
            blank = False

    text = "\n".join(collapsed).strip()

    # Normalize the paper's custom approximation notation to LaTeX.
    text = text.replace("~=~", r"\approx")
    text = text.replace(r"~\approx~", r"\approx")
    text = text.replace(r"\~\\approx\~", r"\approx")

    return text + "\n"


def latexml_top_level_sections(html: str) -> set[str]:
    """IDs of top-level <section class="ltx_section"> elements in LaTeXML HTML."""
    soup = parse_html(html)
    return {sec["id"] for sec in soup.find_all("section", class_="ltx_section") if sec.get("id")}


def png_dimensions(path: Path) -> tuple[int, int] | None:
    data = path.read_bytes()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    # IHDR starts at byte 16: width (4 bytes), height (4 bytes), big-endian.
    if len(data) < 24:
        return None
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def validate(
    md_path: Path,
    assets_dir: Path,
    image_map: dict[str, str],
    meta: dict,
    min_body_chars: int = 300,
) -> list[str]:
    errors: list[str] = []
    markdown = md_path.read_text(encoding="utf-8")

    if not markdown.strip():
        errors.append("markdown is empty")
    if min_body_chars > 0:
        # Strip the 6-line metadata header produced by build_markdown_header
        parts = markdown.split("\n\n", 2)
        body_only = parts[2].strip() if len(parts) >= 3 else markdown.strip()
        if len(body_only) < min_body_chars:
            errors.append(
                f"extracted body is suspiciously short ({len(body_only)} chars < {min_body_chars}); "
                "page is likely JS-rendered — pass --allow-short or fetch an HTML/PDF alternate"
            )
    if "data:image" in markdown:
        errors.append("markdown still contains data:image URIs")
    if "<img" in markdown:
        errors.append("markdown still contains raw <img> tags")
    for tag in ("d-math", "d-cite", "d-footnote"):
        if tag in markdown:
            errors.append(f"markdown still contains <{tag}> tags")

    for match in re.finditer(r"!\[[^\]]*\]\(([^)]+)\)", markdown):
        link = match.group(1)
        path = REPO_ROOT / link
        if not path.exists():
            errors.append(f"image link does not resolve: {link}")
            continue
        data = path.read_bytes()
        if not data:
            errors.append(f"image file is empty: {link}")
        elif link.endswith(".png") and not data.startswith(b"\x89PNG\r\n\x1a\n"):
            errors.append(f"PNG magic bytes missing: {link}")
        elif link.endswith(".svg") and b"<svg" not in data[:512] and b"<?xml" not in data[:512]:
            errors.append(f"SVG content missing: {link}")

    title = meta.get("title")
    if title and title not in markdown:
        errors.append("title not found in markdown")

    asset_files = list(assets_dir.glob("*"))
    if len(image_map) != len(asset_files):
        errors.append(
            f"image map count ({len(image_map)}) does not match asset files ({len(asset_files)})"
        )

    return errors


def build_markdown_header(meta: dict, url: str, fetched_at: str) -> str:
    title = meta.get("title") or "Web source"
    authors = meta.get("authors") or []
    if not authors and meta.get("author"):
        authors = [meta["author"]]
    published = meta.get("published") or meta.get("date") or "unknown"
    lines = [
        f"# {title}",
        "",
        f"Source: {url}",
        f"Fetched: {fetched_at}",
        f"Authors: {', '.join(authors) if authors else 'unknown'}",
        f"Published: {published}",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch a rendered HTML URL into raw/sources and raw/assets.")
    parser.add_argument("url", help="URL to fetch")
    parser.add_argument("--slug", help="Raw source slug (default: derived from title or URL)")
    parser.add_argument("--allow-short", action="store_true", help="Allow extracted bodies shorter than 300 chars")
    parser.add_argument("--force", action="store_true", help="Overwrite generated raw files (development only)")
    args = parser.parse_args(argv)

    url = args.url
    fetched_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        html_bytes, content_type, final_url = fetch_url(url)
    except Exception as exc:
        print(f"fetch failed: {exc}", file=sys.stderr)
        return 1

    html = html_bytes.decode("utf-8", errors="replace")
    meta = extract_metadata(html)
    title = meta.get("title") or extract_title(html)
    slug = args.slug or derive_slug(final_url, title)
    slug = slugify(slug)
    if not slug:
        print("could not derive a slug; pass --slug", file=sys.stderr)
        return 1

    html_path = RAW_SOURCES / f"{slug}.html"
    md_path = RAW_SOURCES / f"{slug}.md"
    meta_path = RAW_SOURCES / f"{slug}.meta.json"
    assets_dir = RAW_ASSETS / slug

    existing = [p for p in (html_path, md_path, meta_path) if p.exists()]
    if assets_dir.exists():
        existing.append(assets_dir)
    if existing and not args.force:
        print(
            "raw files already exist; refusing to overwrite immutable raw sources:\n"
            + "\n".join(str(p) for p in existing)
            + "\nUse --force only for development re-webripping.",
            file=sys.stderr,
        )
        return 1

    RAW_SOURCES.mkdir(parents=True, exist_ok=True)
    if args.force and assets_dir.exists():
        for stale in assets_dir.iterdir():
            stale.unlink()
    assets_dir.mkdir(parents=True, exist_ok=True)
    html_path.write_bytes(html_bytes)

    # readability isolates the article; fall back to the full document if it fails.
    readable_html = unwrap_image_divs(html)
    try:
        summary_html = Document(readable_html).summary(html_partial=True)
        if not summary_html.strip():
            summary_html = readable_html
    except Exception:
        summary_html = readable_html

    # readability can silently drop whole sections of arXiv LaTeXML pages
    # (sections dominated by tables or figures); fall back to the full
    # document when top-level sections went missing from the summary.
    source_sections = latexml_top_level_sections(html)
    if source_sections and not source_sections.issubset(latexml_top_level_sections(summary_html)):
        missing = sorted(source_sections - latexml_top_level_sections(summary_html))
        print(f"readability dropped sections {missing}; falling back to full document")
        summary_html = readable_html

    markdown, image_map, image_warnings = preprocess_html(summary_html, final_url, assets_dir)
    markdown = clean_markdown(markdown)

    # Drop a duplicate article title if the page repeats the title as its first heading.
    if title:
        lines = markdown.splitlines()
        if lines and lines[0].strip() in (f"# {title}", f"## {title}"):
            markdown = "\n".join(lines[1:]).lstrip()

    header = build_markdown_header(meta, url, fetched_at)
    markdown = header + "\n" + markdown

    comments = meta.get("comments")
    if comments and comments.strip() not in markdown:
        markdown += "\n\n## Comments (extracted)\n\n" + comments.strip() + "\n"

    md_path.write_text(markdown, encoding="utf-8")

    bibliography_path = extract_bibliography(html, final_url, slug)

    images = []
    for rel_path, caption in image_map.items():
        path = REPO_ROOT / rel_path
        dimensions = png_dimensions(path)
        images.append(
            {
                "path": rel_path,
                "caption": caption,
                "bytes": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "dimensions": dimensions,
            }
        )

    tool_versions: dict[str, str] = {}
    for package in ("trafilatura", "readability-lxml", "markdownify", "beautifulsoup4", "lxml"):
        try:
            tool_versions[package] = version(package)
        except Exception:
            tool_versions[package] = "unknown"

    meta_record = {
        "url": url,
        "final_url": final_url,
        "fetched_at": fetched_at,
        "content_type": content_type,
        "title": title,
        "authors": meta.get("authors") or ([meta["author"]] if meta.get("author") else []),
        "published": meta.get("published") or meta.get("date"),
        "comments": meta.get("comments"),
        "html_path": os.path.relpath(html_path, REPO_ROOT),
        "markdown_path": os.path.relpath(md_path, REPO_ROOT),
        "assets_dir": os.path.relpath(assets_dir, REPO_ROOT),
        "bibliography_path": os.path.relpath(bibliography_path, REPO_ROOT) if bibliography_path else None,
        "images": images,
        "image_warnings": image_warnings,
        "html_sha256": hashlib.sha256(html_bytes).hexdigest(),
        "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "tool_versions": tool_versions,
    }
    meta_path.write_text(json.dumps(meta_record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    errors = validate(
        md_path,
        assets_dir,
        image_map,
        meta_record,
        min_body_chars=0 if args.allow_short else 300,
    )
    print(f"slug: {slug}")
    print(f"html: {html_path} ({len(html_bytes)} bytes)")
    print(f"markdown: {md_path} ({len(markdown)} chars)")
    print(f"images: {len(image_map)} in {assets_dir}")
    if image_warnings:
        print("image warnings:", file=sys.stderr)
        for warning in image_warnings:
            print(f"  - {warning}", file=sys.stderr)
    if bibliography_path:
        print(f"bibliography: {bibliography_path}")
    if errors:
        print("validation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    print("validation: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
