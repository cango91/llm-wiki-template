#!/usr/bin/env python3
"""init_wiki.py — one-shot setup for a fresh local-llm-wiki checkout.

Idempotent; safe to re-run. Steps:

  1. Detects a model server and writes models.local.toml (gitignored) unless
     one already exists (--force to redo). Detection order:
       MLX_SERVE_URL / OPENAI_BASE_URL env -> mlx-serve (http://127.0.0.1:11234)
       -> Ollama (http://127.0.0.1:11434/v1) -> LM Studio (http://127.0.0.1:1234/v1).
     Picks the first ready vision model when the server advertises
     capabilities; otherwise leaves [vision] model empty to set by hand.
  2. Installs the git pre-commit hook (scripts/hooks/pre-commit).
  3. Verifies llmwiki-tool and qmd, printing install hints when missing.
  4. Creates .venv (unless --no-venv) and installs requirements-core.txt;
     --with-webrip / --with-pdf / --with-video (or --all) add the extras.
  5. Runs the deterministic lint gate over the sample scaffold (--skip-lint).

Usage:
  python3 scripts/init_wiki.py [--force] [--no-venv] [--all]
                               [--with-webrip] [--with-pdf] [--with-video]
                               [--skip-lint]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MODELS_LOCAL = REPO_ROOT / "models.local.toml"
MODELS_EXAMPLE = REPO_ROOT / "models.example.toml"
HOOK_SRC = REPO_ROOT / "scripts" / "hooks" / "pre-commit"
HOOK_DST = REPO_ROOT / ".git" / "hooks" / "pre-commit"
VENV = REPO_ROOT / ".venv"

DETECT_CANDIDATES = [
    ("mlx-serve", "http://127.0.0.1:11234"),
    ("ollama", "http://127.0.0.1:11434/v1"),
    ("lm-studio", "http://127.0.0.1:1234/v1"),
]

LLMWIKI_HINT = "cargo install llmwiki-tooling   # provides the `llmwiki-tool` binary"
QMD_HINT = "npm install -g @tobilu/qmd"


def ok(msg: str) -> None:
    print(f"  ok   {msg}")


def warn(msg: str) -> None:
    print(f"  warn {msg}")


def fail(msg: str) -> None:
    print(f"  fail {msg}")


def _api_url(base: str, path: str) -> str:
    """Join an OpenAI-compatible base URL with an API path without doubling `/v1`."""
    b = base.strip().rstrip("/")
    p = "/" + path.lstrip("/")
    if b.endswith("/v1") and (p == "/v1" or p.startswith("/v1/")):
        p = p[3:] or "/"
    return b + p


def _is_loopback(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def is_apple_silicon() -> bool:
    return sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64")


# --------------------------------------------------------------------------- #
# 1. Model server detection
# --------------------------------------------------------------------------- #
def probe_models(base: str, api_key: str | None, timeout: float = 2.5) -> dict | None:
    req = urllib.request.Request(_api_url(base, "/v1/models"))
    if api_key:
        req.add_header("authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError, TimeoutError):
        return None


def first_vision_model(data: dict | None) -> str:
    """First ready vision model, if the server advertises capabilities."""
    for model in (data or {}).get("data", []) or []:
        caps = model.get("capabilities") or []
        modalities = model.get("input_modalities") or []
        if "vision" in caps and "image" in modalities and model.get("state") == "ready":
            return str(model.get("id") or "")
    return ""


def detect_server() -> tuple[str, str, str, str | None] | None:
    """Return (label, base_url, vision_model, api_key) for the first live server."""
    env_key = os.environ.get("OPENAI_API_KEY", "").strip() or None
    mlx_env = os.environ.get("MLX_SERVE_URL", "").strip()
    openai_env = os.environ.get("OPENAI_BASE_URL", "").strip()

    # Each candidate is (label, base_url, key_to_send)
    candidates: list[tuple[str, str, str | None]] = []
    if mlx_env:
        candidates.append(("mlx-serve", mlx_env.rstrip("/"), None))
    elif openai_env:
        candidates.append(("openai-compatible", openai_env.rstrip("/"), env_key))
    for label, base in DETECT_CANDIDATES:
        candidates.append((label, base, None))

    for label, base, key in candidates:
        probe_key = key if (key and (label == "openai-compatible" or not _is_loopback(base))) else None
        data = probe_models(base, probe_key)
        if data is not None:
            return label, base.rstrip("/"), first_vision_model(data), probe_key
    return None


def write_models_local(label: str, base: str, vision_model: str, api_key: str | None) -> None:
    lines = [
        f"# Written by scripts/init_wiki.py on {date.today().isoformat()} "
        f"(detected: {label}).",
        "# Edit freely; gitignored. See models.example.toml for all keys.",
        "",
        "[server]",
        f'base_url = "{base}"',
    ]
    if api_key:
        lines.append('api_key_env = "OPENAI_API_KEY"')
    else:
        lines.append('# api_key = ""')
        lines.append('# api_key_env = "OPENAI_API_KEY"')
    lines += ["", "[vision]"]
    if vision_model:
        lines.append(f'model = "{vision_model}"')
    else:
        lines.append('# No vision model advertised; set one explicitly, e.g. "gpt-4o".')
        lines.append('model = ""')
    lines.append("")
    MODELS_LOCAL.write_text("\n".join(lines), encoding="utf-8")


def step_models(force: bool) -> None:
    print("1/6 models.local.toml")
    if MODELS_LOCAL.exists() and not force:
        ok(f"{MODELS_LOCAL.name} already exists (kept; --force to rewrite)")
        return
    found = detect_server()
    if found:
        label, base, vision_model, api_key = found
        write_models_local(label, base, vision_model, api_key)
        detail = f"vision model: {vision_model}" if vision_model else "set [vision] model by hand"
        ok(f"detected {label} at {base} ({detail})")
        if api_key:
            ok("bearer key will be read from OPENAI_API_KEY")
    else:
        if MODELS_EXAMPLE.exists():
            shutil.copyfile(MODELS_EXAMPLE, MODELS_LOCAL)
            warn("no model server reachable; copied models.example.toml -> models.local.toml")
        else:
            warn("no model server reachable and no models.example.toml to copy")
        warn("pdf transcription needs a reachable OpenAI-compatible vision endpoint")


# --------------------------------------------------------------------------- #
# 2. Git hooks
# --------------------------------------------------------------------------- #
def step_hooks() -> None:
    print("2/6 git hooks")
    git_dir = REPO_ROOT / ".git"
    if not git_dir.is_dir():
        warn("no .git directory; run `git init` first (hook not installed)")
        return
    if not HOOK_SRC.is_file():
        warn(f"missing {HOOK_SRC.relative_to(REPO_ROOT)}")
        return
    HOOK_DST.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HOOK_SRC, HOOK_DST)
    HOOK_DST.chmod(HOOK_DST.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    ok("installed .git/hooks/pre-commit (runs wiki_lint.py --staged)")


# --------------------------------------------------------------------------- #
# 3. Tool verification
# --------------------------------------------------------------------------- #
def step_tools() -> None:
    print("3/6 tooling")
    llmwiki = shutil.which("llmwiki-tool") or (
        str(Path.home() / ".cargo" / "bin" / "llmwiki-tool")
        if (Path.home() / ".cargo" / "bin" / "llmwiki-tool").exists()
        else None
    )
    if llmwiki:
        ok(f"llmwiki-tool: {llmwiki}")
    else:
        fail(f"llmwiki-tool not found — {LLMWIKI_HINT}")

    qmd = shutil.which("qmd")
    if qmd:
        ok(f"qmd: {qmd}")
    else:
        fail(f"qmd not found — {QMD_HINT}")


# --------------------------------------------------------------------------- #
# 4. Virtualenv + requirements
# --------------------------------------------------------------------------- #
def step_venv(with_requirements: list[str]) -> Path | None:
    print("4/6 python environment")
    if VENV.exists():
        python = VENV / "bin" / "python"
        if python.exists():
            ok(f".venv exists ({python})")
        else:
            warn(f".venv exists but has no bin/python; recreating")
            shutil.rmtree(VENV)
            python = None
    else:
        python = None

    if python is None:
        print("  ...   creating .venv (python3 -m venv .venv)")
        try:
            subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
        except subprocess.CalledProcessError as e:
            fail(f"venv creation failed: {e}")
            return None
        python = VENV / "bin" / "python"
        ok("created .venv")

    pip = [str(python), "-m", "pip", "install", "--quiet"]
    for req in ["requirements-core.txt", *with_requirements]:
        path = REPO_ROOT / req
        if not path.exists():
            warn(f"{req} missing; skipped")
            continue
        print(f"  ...   pip install -r {req}")
        try:
            subprocess.run([*pip, "-r", str(path)], check=True)
            ok(f"installed {req}")
        except subprocess.CalledProcessError as e:
            fail(f"pip install -r {req} failed: {e}")
    return python


# --------------------------------------------------------------------------- #
# 5. Reindex + lint gate
# --------------------------------------------------------------------------- #
def step_reindex(python: Path | None) -> None:
    print("5/6 reindex")
    py = str(python) if python else (shutil.which("python3") or "python3")
    cmd = [py, str(REPO_ROOT / "scripts" / "wiki_build_index.py")]
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
    except OSError as e:
        warn(f"could not run reindex: {e}")
        return
    if proc.returncode == 0:
        ok((proc.stdout.strip().splitlines() or ["wiki_build_index: up to date"])[-1])
    else:
        warn(f"wiki_build_index.py exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:200]}")


def step_lint(python: Path | None) -> int:
    print("6/6 lint gate")
    py = python or shutil.which("python3") or "python3"
    cmd = [str(py), str(REPO_ROOT / "scripts" / "wiki_ctl.py"), "lint", "--check-raw"]
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True)
    except OSError as e:
        warn(f"could not run lint: {e}")
        return 1
    tail = (proc.stdout + proc.stderr).strip().splitlines()
    for line in tail[-6:]:
        print(f"       {line}")
    if proc.returncode == 0:
        ok("wiki_ctl.py lint: PASS")
    else:
        fail(f"wiki_ctl.py lint: exit {proc.returncode} (fix before committing)")
    return proc.returncode


def selected_requirements(
    *,
    install_all: bool = False,
    with_webrip: bool = False,
    with_pdf: bool = False,
    with_video: bool = False,
    apple_silicon: bool | None = None,
) -> tuple[list[str], list[str]]:
    """Return ``(extra_requirements, warnings)`` for the current platform.

    ``--all`` installs webrip + pdf everywhere and adds ``requirements-video.txt``
    (which depends on Apple Silicon ``mlx-whisper``) only on macOS arm64.
    Explicit ``--with-video`` is always honored (with a warning off Apple Silicon).
    """
    on_apple_silicon = is_apple_silicon() if apple_silicon is None else apple_silicon
    extras: list[str] = []
    warnings: list[str] = []
    if install_all or with_webrip:
        extras.append("requirements-webrip.txt")
    if install_all or with_pdf:
        extras.append("requirements-pdf.txt")
    if with_video:
        if not on_apple_silicon:
            warnings.append(
                "requirements-video.txt needs Apple Silicon (mlx-whisper); installing as requested"
            )
        extras.append("requirements-video.txt")
    elif install_all:
        if on_apple_silicon:
            extras.append("requirements-video.txt")
        else:
            warnings.append(
                "skipped requirements-video.txt (optional Apple Silicon mlx-whisper pipeline)"
            )
    return extras, warnings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-shot setup for a fresh local-llm-wiki checkout.")
    ap.add_argument("--force", action="store_true", help="rewrite models.local.toml even if it exists")
    ap.add_argument("--no-venv", action="store_true", help="skip .venv creation / pip installs")
    ap.add_argument("--with-webrip", action="store_true", help="also install requirements-webrip.txt")
    ap.add_argument("--with-pdf", action="store_true", help="also install requirements-pdf.txt")
    ap.add_argument("--with-video", action="store_true", help="also install requirements-video.txt (Apple Silicon)")
    ap.add_argument(
        "--all",
        action="store_true",
        help="install webrip + pdf requirements (+ video on Apple Silicon)",
    )
    ap.add_argument("--skip-lint", action="store_true", help="skip the final lint gate")
    args = ap.parse_args(argv)

    extras, req_warnings = selected_requirements(
        install_all=args.all,
        with_webrip=args.with_webrip,
        with_pdf=args.with_pdf,
        with_video=args.with_video,
    )

    step_models(args.force)
    step_hooks()
    step_tools()
    if args.no_venv:
        print("4/6 python environment")
        existing = VENV / "bin" / "python"
        if existing.exists():
            ok(f"skipped (--no-venv); using existing {existing}")
            python = existing
        else:
            ok("skipped (--no-venv)")
            python = None
    else:
        for msg in req_warnings:
            warn(msg)
        python = step_venv(extras)
    if not args.skip_lint:
        step_reindex(python)
    lint_rc = 0 if args.skip_lint else step_lint(python)

    print()
    print("Next steps:")
    print("  1. Open the repo root in Zettlr (or Obsidian) so wikilinks resolve.")
    print("  2. Ingest a source:  /ingest <url-or-path>   (or see AGENTS.md)")
    print("  3. Health check:     .venv/bin/python scripts/wiki_ctl.py status")
    return lint_rc


if __name__ == "__main__":
    raise SystemExit(main())
