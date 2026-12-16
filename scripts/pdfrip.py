#!/usr/bin/env python3
"""pdfrip.py — rasterize a PDF into page images and transcribe them with a vision model.

This replaces pdf2text for math-heavy, table-heavy, or scanned PDFs. Raw sources
stay immutable; derived artifacts go under derived/pdf/<slug>/.

Model-agnostic: transcribes through any OpenAI-compatible vision endpoint.
The endpoint is resolved in this order: models.local.toml ([server] base_url /
api_key, [vision] model — written by scripts/init_wiki.py), then the
MLX_SERVE_URL / OPENAI_BASE_URL / OPENAI_API_KEY environment variables, then
mlx-serve at http://127.0.0.1:11234. Works with mlx-serve, Ollama, LM Studio,
vLLM, or OpenAI itself; --base-url / --api-key / --model override everything.

Usage:
  .venv/bin/python scripts/pdfrip.py raw/sources/foo.pdf --slug foo
  .venv/bin/python scripts/pdfrip.py raw/sources/foo.pdf --slug foo --dpi 300 --model <id>
  .venv/bin/python scripts/pdfrip.py raw/sources/foo.pdf --slug foo --base-url https://api.openai.com/v1 --model gpt-4o
  .venv/bin/python scripts/pdfrip.py raw/sources/foo.pdf --slug foo --raster-only

Requirements (see requirements-pdf.txt):
  pdf2image pillow
  Poppler must be installed (pdftoppm/pdftocairo).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from pdf2image import convert_from_path
from PIL import Image

from wiki_common import load_models_local, openai_api_url, resolve_vision_endpoint

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_SOURCES = REPO_ROOT / "raw" / "sources"
DERIVED = REPO_ROOT / "derived"

DEFAULT_PROMPT = (
    "You are a faithful document transcriber. Transcribe this PDF page into "
    "Markdown. Preserve reading order. Use LaTeX for mathematical formulas "
    "(inline `$...$` and display `$$...$$`), HTML tables for tables, and keep "
    "headings, lists, code blocks, and captions. Do not summarize, paraphrase, "
    "or invent content. Ignore page headers, footers, and page numbers. If a "
    "formula or table is unclear, transcribe what is visible and mark uncertainty "
    "with an HTML comment."
)


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "pdf-source"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def display_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def list_models(base: str, api_key: str | None = None) -> dict:
    req = urllib.request.Request(openai_api_url(base, "/v1/models"))
    if api_key:
        req.add_header("authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def pick_vision_model(
    base: str,
    api_key: str | None = None,
    *,
    use_configured: bool = True,
) -> str:
    """Pick a vision model: models.local.toml [vision] model, else server autodetect.

    When ``use_configured`` is False (e.g. ``--base-url`` overrode the server in
    ``models.local.toml``), the configured model id is skipped so a local model
    name is not sent to a different endpoint.

    mlx-serve advertises ``capabilities`` / ``input_modalities`` / ``state`` per
    model; plain OpenAI-compatible servers (Ollama, LM Studio, OpenAI) do not,
    in which case the first listed model is the best guess — set an explicit
    model in models.local.toml (or pass ``--model``) when that matters.
    """
    if use_configured:
        configured = str((load_models_local().get("vision") or {}).get("model") or "").strip()
        if configured:
            return configured
    data = list_models(base, api_key).get("data", [])
    ready: list[str] = []
    fallback: list[str] = []
    for model in data:
        caps = model.get("capabilities") or []
        modalities = model.get("input_modalities") or []
        if "vision" in caps and "image" in modalities:
            if model.get("state") == "ready":
                ready.append(model["id"])
            else:
                fallback.append(model["id"])
        elif not caps and not modalities and model.get("id"):
            fallback.append(model["id"])
    if ready:
        return ready[0]
    if fallback:
        return fallback[0]
    raise RuntimeError(
        "No vision-capable model found on the server. Set [vision] model in "
        "models.local.toml (or pass --model), or load a vision model there."
    )


def rasterize(
    pdf_path: Path,
    out_dir: Path,
    dpi: int,
    first_page: int | None,
    last_page: int | None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = convert_from_path(
        str(pdf_path),
        dpi=dpi,
        fmt="png",
        first_page=first_page,
        last_page=last_page,
        output_folder=str(out_dir),
        paths_only=True,
        thread_count=2,
    )
    start = first_page or 1
    renamed: list[Path] = []
    for i, src in enumerate(paths):
        page_no = start + i
        target = out_dir / f"page-{page_no:03d}.png"
        Path(src).rename(target)
        renamed.append(target)
    return renamed


def validate_pages(pages: list[Path]) -> None:
    for page in pages:
        if not page.exists() or page.stat().st_size == 0:
            raise RuntimeError(f"empty page image: {page}")
        with page.open("rb") as f:
            magic = f.read(8)
        if magic[:4] != b"\x89PNG":
            raise RuntimeError(f"not a PNG: {page}")
        with Image.open(page) as im:
            im.verify()
            if im.width < 16 or im.height < 16:
                raise RuntimeError(f"page image too small: {page} ({im.width}x{im.height})")


def transcribe_page(
    base: str,
    model: str,
    image: Path,
    prompt: str,
    max_tokens: int,
    api_key: str | None = None,
    reasoning_effort: str | None = None,
) -> str:
    data = base64.b64encode(image.read_bytes()).decode("ascii")
    body: dict = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Transcribe this page faithfully."},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{data}"},
                    },
                ],
            },
        ],
        "max_tokens": max_tokens,
        "temperature": 0,
    }
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    headers = {"content-type": "application/json"}
    if api_key:
        headers["authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        openai_api_url(base, "/v1/chat/completions"),
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            payload = json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"vision model request failed ({e.code}): {detail}") from e
    return payload["choices"][0]["message"]["content"]


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Rasterize a PDF and transcribe pages with a vision model."
    )
    ap.add_argument("pdf", type=Path, help="PDF path (usually under raw/sources/)")
    ap.add_argument("--slug", help="derived artifact slug (default: PDF stem)")
    ap.add_argument("--dpi", type=int, default=300, help="render DPI (default 300)")
    ap.add_argument("--first-page", type=int, default=None)
    ap.add_argument("--last-page", type=int, default=None)
    ap.add_argument(
        "--model",
        help="vision model id (default: models.local.toml [vision] model, else the server's first ready vision model)",
    )
    ap.add_argument(
        "--base-url",
        help="OpenAI-compatible endpoint (default: models.local.toml [server] base_url, else MLX_SERVE_URL / OPENAI_BASE_URL, else http://127.0.0.1:11234)",
    )
    ap.add_argument("--api-key", help="bearer token (default: models.local.toml [server] api_key, else OPENAI_API_KEY)")
    ap.add_argument(
        "--reasoning-effort",
        default=None,
        help="optional reasoning_effort for the request (default: models.local.toml [vision] reasoning_effort, else omitted; pass 'none' for mlx-serve thinking models)",
    )
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--prompt", default=DEFAULT_PROMPT)
    ap.add_argument(
        "--raster-only",
        action="store_true",
        help="only rasterize, skip transcription",
    )
    ap.add_argument("--resume", action="store_true", help="resume an interrupted transcription in place")
    ap.add_argument("--force", action="store_true", help="overwrite existing derived artifacts")
    args = ap.parse_args()

    pdf_path = args.pdf.resolve()
    if not pdf_path.exists():
        print(f"error: PDF not found: {pdf_path}", file=sys.stderr)
        return 2
    if not pdf_path.is_file():
        print(f"error: not a file: {pdf_path}", file=sys.stderr)
        return 2

    slug = args.slug or slugify(pdf_path.stem)
    out_dir = DERIVED / "pdf" / slug
    if out_dir.exists() and not args.force and not args.resume:
        print(
            f"error: {out_dir} already exists; pass --force to regenerate or --resume to continue",
            file=sys.stderr,
        )
        return 2
    if args.force and out_dir.exists():
        for page in out_dir.glob("page-*.png"):
            page.unlink()
        for name in ("transcription.md", "meta.json"):
            (out_dir / name).unlink(missing_ok=True)

    existing_pages = sorted(out_dir.glob("page-*.png")) if (args.resume and out_dir.exists()) else []
    if existing_pages:
        pages = existing_pages
        validate_pages(pages)
        print(f"reusing {len(pages)} existing rasterized page(s) in {out_dir}", flush=True)
    else:
        try:
            pages = rasterize(pdf_path, out_dir, args.dpi, args.first_page, args.last_page)
        except Exception as e:
            print(f"error: rasterization failed: {e}", file=sys.stderr)
            print("hint: install Poppler (brew install poppler) and check the PDF path", file=sys.stderr)
            return 1
        validate_pages(pages)
        print(f"rasterized {len(pages)} page(s) to {out_dir}", flush=True)

    base_url, api_key = resolve_vision_endpoint()
    base_overridden = bool(args.base_url)
    if args.base_url:
        base_url = args.base_url.rstrip("/")
    if args.api_key:
        api_key = args.api_key

    if args.reasoning_effort is not None:
        reasoning_effort = args.reasoning_effort.strip() or None
    elif not base_overridden:
        cfg_effort = str((load_models_local().get("vision") or {}).get("reasoning_effort") or "").strip()
        reasoning_effort = cfg_effort or None
    else:
        reasoning_effort = None

    try:
        model = args.model or (
            "none"
            if args.raster_only
            else pick_vision_model(base_url, api_key, use_configured=not base_overridden)
        )
    except Exception as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    trans_path = out_dir / "transcription.md"
    done_pages: set[int] = set()
    if args.resume and trans_path.exists():
        existing_md = trans_path.read_text(encoding="utf-8")
        done_pages = {int(m.group(1)) for m in re.finditer(r"^## Page (\d+)\s*$", existing_md, re.M)}
        print(f"resuming transcription: {len(done_pages)}/{len(pages)} page(s) already done", flush=True)
    else:
        header = [
            f"# Transcription of {display_path(pdf_path)}",
            "",
            f"- model: {model}",
            f"- endpoint: {base_url}",
            f"- dpi: {args.dpi}",
            f"- pages: {len(pages)}",
            f"- generated: {datetime.now(timezone.utc).isoformat()}",
            "",
        ]
        trans_path.write_text("\n".join(header), encoding="utf-8")

    if not args.raster_only:
        total = len(pages)
        for idx, page in enumerate(pages, start=1):
            page_no = int(page.stem.split("-")[-1])
            if page_no in done_pages:
                continue
            print(f"[{idx}/{total}] transcribing page {page_no}...", flush=True)
            try:
                text = transcribe_page(
                    base_url,
                    model,
                    page,
                    args.prompt,
                    args.max_tokens,
                    api_key,
                    reasoning_effort,
                )
            except Exception as e:
                print(f"error: transcription failed for page {page_no}: {e}", file=sys.stderr)
                return 1
            with trans_path.open("a", encoding="utf-8") as fh:
                fh.write(f"## Page {page_no}\n\n{text.strip()}\n\n")
                fh.flush()

    meta = {
        "source": display_path(pdf_path),
        "slug": slug,
        "dpi": args.dpi,
        "model": model,
        "endpoint": base_url,
        "pages": len(pages),
        "page_files": [str(p.relative_to(REPO_ROOT)) for p in pages],
        "source_sha256": sha256(pdf_path),
        "generated": datetime.now(timezone.utc).isoformat(),
        "prompt": args.prompt,
        "max_tokens": args.max_tokens,
        "raster_only": args.raster_only,
    }
    (out_dir / "meta.json").write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {trans_path}", flush=True)
    print(f"wrote {out_dir / 'meta.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
