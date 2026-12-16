#!/usr/bin/env python3
"""Shared utilities for the local LLM wiki harness (frontmatter, links, paths, model config).

Never modifies anything under raw/.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WIKI_DIR = REPO_ROOT / "wiki"
RAW_SOURCES_DIR = REPO_ROOT / "raw" / "sources"
RAW_ASSETS_DIR = REPO_ROOT / "raw" / "assets"
DERIVED_DIR = REPO_ROOT / "derived"
MODELS_LOCAL_PATH = REPO_ROOT / "models.local.toml"

CATEGORY_ORDER = [
    ("overview", "Overview"),
    ("topics", "Topics"),
    ("entities", "Entities"),
    ("concepts", "Concepts"),
    ("sources", "Sources"),
    ("syntheses", "Syntheses"),
    ("queries", "Queries"),
]

CATEGORY_DIRS = {cat for cat, _ in CATEGORY_ORDER if cat != "overview"}

# Non-content / generated files under wiki/
GENERATED_FILES = {"index.md", "hot.md"}
EXCLUDED_DIRS = {"indexes", ".exports"}

FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
# Matches [[target]] or [[target|label]] even when label contains single brackets like [Part 1].
WIKILINK_RE = re.compile(r"\[\[([^\[\]|\n]+?)(?:\|(.+?))?\]\]")


def strip_code(text: str) -> str:
    """Replace fenced and inline code spans with spaces (preserving line numbers)."""
    def _blank(m: re.Match[str]) -> str:
        return re.sub(r"[^\n]", " ", m.group(0))

    text = FENCED_CODE_RE.sub(_blank, text)
    text = INLINE_CODE_RE.sub(_blank, text)
    return text


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str]:
    """Return (parsed_dict_or_None, raw_frontmatter_yaml, body)."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        return None, "", text
    raw_yaml = m.group(1)
    body = text[m.end():]
    try:
        data = yaml.safe_load(raw_yaml)
    except yaml.YAMLError:
        return None, raw_yaml, body
    if not isinstance(data, dict):
        return None, raw_yaml, body
    return data, raw_yaml, body


def yaml_quote(value: str) -> str:
    """Format a single-line YAML scalar cleanly (always double-quoted for safety)."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", " ")
        .replace("\r", " ")
        .strip()
    )
    return f'"{escaped}"'


def set_frontmatter_field(text: str, key: str, raw_value: str, after: str | None = None) -> str:
    """Insert or replace a single-line scalar field in YAML frontmatter losslessly."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        raise ValueError("File has no YAML frontmatter block")
    fm_lines = m.group(1).splitlines()
    body = text[m.end():]

    key_re = re.compile(rf"^{re.escape(key)}:\s*.*$")
    new_line = f"{key}: {raw_value}"
    for i, ln in enumerate(fm_lines):
        if key_re.match(ln):
            fm_lines[i] = new_line
            return "---\n" + "\n".join(fm_lines) + "\n---\n" + body

    insert_at = len(fm_lines)
    if after:
        after_re = re.compile(rf"^{re.escape(after)}:")
        for i, ln in enumerate(fm_lines):
            if after_re.match(ln):
                insert_at = i + 1
                break
    fm_lines.insert(insert_at, new_line)
    return "---\n" + "\n".join(fm_lines) + "\n---\n" + body


def iter_managed_pages(wiki_dir: Path = WIKI_DIR, include_overview: bool = True) -> list[Path]:
    """Return sorted list of managed wiki markdown pages (excludes index, log, hot, indexes/)."""
    pages: list[Path] = []
    for p in sorted(wiki_dir.rglob("*.md")):
        rel = p.relative_to(wiki_dir)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if p.parent == wiki_dir:
            if p.name in GENERATED_FILES or p.name == "log.md":
                continue
            if p.name == "overview.md" and not include_overview:
                continue
        pages.append(p)
    return pages


def count_unique_sources(sources: list[str] | None) -> int:
    """Count distinct raw sources represented by a frontmatter `sources:` list.

    A single ingested source often lists companion provenance/derived artifacts
    (e.g. foo.html + foo.md + foo.meta.json, or foo.pdf + derived/pdf/foo/...).
    """
    if not sources:
        return 0
    raw_stems: set[str] = set()
    derived_stems: set[str] = set()

    for entry in sources:
        s = str(entry).strip().replace("\\", "/")
        if not s:
            continue
        if s.startswith("raw/sources/"):
            name = s[len("raw/sources/"):]
            # Strip compound suffixes first
            for suf in (".meta.json", ".en.vtt", ".tr.vtt", ".auto.vtt"):
                if name.endswith(suf):
                    name = name[: -len(suf)]
                    break
            else:
                if "." in name:
                    name = name.rsplit(".", 1)[0]
            raw_stems.add(name.lower())
        elif s.startswith("derived/"):
            parts = s.split("/")
            if len(parts) >= 3:
                derived_stems.add(parts[2].lower())
        else:
            raw_stems.add(s.lower())

    if raw_stems:
        return len(raw_stems)
    return len(derived_stems)


def normalize_link_stem(target: str) -> str:
    """Normalize a wikilink target (stripping heading anchor and optional .md)."""
    t = target.strip()
    if "#" in t:
        t = t.split("#", 1)[0].strip()
    if t.endswith(".md"):
        t = t[:-3]
    return t


def extract_wikilinks(text: str) -> list[tuple[str, str | None, int]]:
    """Return list of (raw_target, label_or_None, 1_based_line) outside code blocks."""
    cleaned = strip_code(text)
    results: list[tuple[str, str | None, int]] = []
    for line_no, line in enumerate(cleaned.splitlines(), start=1):
        for m in WIKILINK_RE.finditer(line):
            results.append((m.group(1).strip(), m.group(2), line_no))
    return results


def first_body_sentence(body: str, max_chars: int = 200) -> str:
    """Fallback 1-line summary extracted from the first prose paragraph of a page."""
    lines = []
    for ln in body.splitlines():
        st = ln.strip()
        if not st or st.startswith("#") or st.startswith("![") or st.startswith("<!--"):
            if lines:
                break
            continue
        if st.startswith("|") or st.startswith("```"):
            if lines:
                break
            continue
        lines.append(st)
    para = " ".join(lines).strip()
    # Simplify wikilinks to labels
    para = WIKILINK_RE.sub(lambda m: m.group(2) or normalize_link_stem(m.group(1)), para)
    para = re.sub(r"\s+", " ", para)
    if len(para) > max_chars:
        para = para[: max_chars - 1].rstrip() + "…"
    return para or "Wiki page."


# --------------------------------------------------------------------------- #
# Model endpoints (models.local.toml — written by scripts/init_wiki.py)
# --------------------------------------------------------------------------- #
def _parse_toml_fallback(text: str) -> dict[str, dict[str, Any]]:
    """Minimal TOML parser for flat tables of strings, string lists, bools, ints.

    Used when tomllib is unavailable (Python < 3.11); models.example.toml only
    documents that shape.
    """
    out: dict[str, dict[str, Any]] = {}
    section: dict[str, Any] | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip()
            section = out.setdefault(name, {})
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip(",")
        if section is None:
            section = out.setdefault("top", {})
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            items = [v.strip().strip("\"'") for v in inner.split(",")] if inner else []
            section[key] = [v for v in items if v]
        elif value.startswith(("\"", "'")) and value.endswith(value[0]) and len(value) >= 2:
            section[key] = value[1:-1]
        elif value.lower() in ("true", "false"):
            section[key] = value.lower() == "true"
        else:
            try:
                section[key] = int(value)
            except ValueError:
                section[key] = value
    return out


def load_models_local(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Parse models.local.toml into ``{section: {key: value}}`` (empty if absent)."""
    path = Path(path) if path else MODELS_LOCAL_PATH
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11+

        data = tomllib.loads(text)
    except ModuleNotFoundError:
        data = _parse_toml_fallback(text)
    return {k: (v if isinstance(v, dict) else {}) for k, v in data.items()}


def openai_api_url(base_url: str, path: str) -> str:
    """Join an OpenAI-compatible base URL with an API path without doubling ``/v1``.

    Accepts base URLs with or without a trailing ``/v1`` (e.g.
    ``http://127.0.0.1:11234``, ``http://127.0.0.1:11434/v1``,
    ``https://api.openai.com/v1``) and paths like ``/v1/models`` or
    ``/v1/chat/completions``.
    """
    base = base_url.strip().rstrip("/")
    p = "/" + path.lstrip("/")
    if base.endswith("/v1") and (p == "/v1" or p.startswith("/v1/")):
        p = p[3:] or "/"
    return base + p


def is_loopback_url(url: str) -> bool:
    """Return True if ``url`` points to a local loopback host."""
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def resolve_vision_endpoint() -> tuple[str, str | None]:
    """Return ``(base_url, api_key)`` for an OpenAI-compatible vision endpoint.

    Precedence: models.local.toml ``[server]`` (``base_url``, ``api_key``, or
    the env var named by ``api_key_env``), then ``MLX_SERVE_URL``,
    ``OPENAI_BASE_URL``, and finally ``http://127.0.0.1:11234``.

    ``OPENAI_API_KEY`` is only used automatically when ``api_key_env`` is
    explicitly set in ``[server]`` or when the resolved endpoint is non-loopback
    (or came from ``OPENAI_BASE_URL``), so a shell key is not sent to local
    servers like mlx-serve or Ollama by accident.
    """
    server = load_models_local().get("server", {})
    from_openai_env = False
    base = str(server.get("base_url") or "").strip()
    if not base:
        mlx_env = os.environ.get("MLX_SERVE_URL", "").strip()
        openai_env = os.environ.get("OPENAI_BASE_URL", "").strip()
        if mlx_env:
            base = mlx_env
        elif openai_env:
            base = openai_env
            from_openai_env = True
    if not base:
        base = "http://127.0.0.1:11234"
    base = base.rstrip("/")

    key = str(server.get("api_key") or "").strip()
    if not key:
        env_name = str(server.get("api_key_env") or "").strip()
        if env_name:
            key = os.environ.get(env_name, "").strip()
        elif from_openai_env or not is_loopback_url(base):
            key = os.environ.get("OPENAI_API_KEY", "").strip()
    return base, (key or None)
