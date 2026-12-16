#!/usr/bin/env python3
"""video_rip.py — YouTube URL -> raw video provenance + derived video understanding.

OPTIONAL PIPELINE — Apple Silicon (mlx-whisper + mlx-serve).
The rest of the harness (web/pdf ingest, lint, index, finalize) is portable;
this script needs macOS with Apple Silicon, ``mlx-whisper``, ``ffmpeg``, and an
OpenAI-compatible mlx-serve endpoint. Skip it elsewhere: web and PDF ingest
cover most sources, and ``ingest_prepare.py`` only invokes this for YouTube.

This is the production video ingest pipeline for the wiki. It mirrors
the PDF/webrip pattern: raw sources stay immutable, derived artifacts live under
derived/video/<slug>/.

Usage:
  .venv/bin/python scripts/video_rip.py URL --slug <slug>
  .venv/bin/python scripts/video_rip.py URL --slug <slug> --diarize
  .venv/bin/python scripts/video_rip.py URL --slug <slug> --skip-frames
  .venv/bin/python scripts/video_rip.py URL --slug <slug> --scrape-only
  .venv/bin/python scripts/video_rip.py URL --slug <slug> --force

Channel profiles (crystallized SOPs)
------------------------------------
``scripts/channels/*.yaml`` stores what a recurring channel/program needs every
time it is ingested: host and recurring guests with roles, ASR spelling hints
(``whisper_prompt``), language, and stage defaults (``skip_frames``, ``diarize``).
A profile is matched automatically from the yt-dlp probe (``channel_id`` first,
then channel/program name), or forced with ``--channel-profile <id|path>`` and
disabled with ``--no-channel-profile``. When matched, the profile feeds Whisper's
``initial_prompt``, the caption language, frame descriptions, synthesis (so
speaker labels bind to the profile's host/guest roles instead of transcript
guesses), and the ``understanding.md`` speaker map. See
``scripts/channel_profiles.py`` and ``scripts/channels/example.yaml``.

Stage skips
-----------
``--skip-frames`` (alias ``--no-vision``) skips frame extraction and vision
descriptions for talking-head/podcast videos; ``--diarize`` / ``--no-diarize``
force speaker diarization on or off, overriding a profile's ``diarize`` default.

Requirements (see requirements-video.txt):
  yt-dlp, ffmpeg, ffprobe, mlx-whisper
  mlx-serve (endpoint configurable via models.local.toml [video] base_url or
  [server] base_url, or MLX_SERVE_URL) with:
    - a vision chat model (auto-selected by capability + residency; the
      preference order is overridable via models.local.toml [video]
      vision_preference — see models.example.toml)
    - a diarization model (Nemotron 3 Diarization) only when --diarize is passed
    - Qwen3-ASR only as the diarization companion when --diarize is passed

Whisper is the default transcriber because it is reliable on English and
non-English audio, while Qwen3-ASR hallucinates or returns empty on many clips.
Whisper cannot diarize; --diarize runs Nemotron diarization via Qwen3-ASR and
merges the speaker labels onto the Whisper segments.

The script writes:
  raw/sources/<slug>.mp4              immutable source video
  raw/sources/<slug>.meta.json        immutable scrape provenance
  raw/sources/<slug>.en.vtt           captions, when available
  raw/assets/<slug>/thumbnail.<ext>   immutable thumbnail
  derived/video/<slug>/audio.wav      reproducible audio track (gitignored)
  derived/video/<slug>/frames/        sampled frames (gitignored)
  derived/video/<slug>/frames.json    per-frame vision descriptions
  derived/video/<slug>/transcript.json speaker turns / word timestamps
  derived/video/<slug>/understanding.md ingestion text for the wiki
  derived/video/<slug>/meta.json      models, audit, hashes, timestamps

After a successful run, ingest derived/video/<slug>/understanding.md through the
normal wiki ingest workflow.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import channel_profiles
from wiki_common import load_models_local, openai_api_url

REPO_ROOT = Path(__file__).resolve().parent.parent
RAW_SOURCES = REPO_ROOT / "raw" / "sources"
RAW_ASSETS = REPO_ROOT / "raw" / "assets"
DERIVED = REPO_ROOT / "derived"


def _video_overrides() -> dict:
    """The ``[video]`` section of models.local.toml (written by scripts/init_wiki.py)."""
    cfg = load_models_local().get("video") or {}
    return cfg if isinstance(cfg, dict) else {}


def _mlx_base_url() -> str:
    cfg = load_models_local()
    video_cfg = cfg.get("video") if isinstance(cfg.get("video"), dict) else {}
    server_cfg = cfg.get("server") if isinstance(cfg.get("server"), dict) else {}
    base = (
        str(video_cfg.get("base_url") or "").strip()
        or str(server_cfg.get("base_url") or "").strip()
        or os.environ.get("MLX_SERVE_URL", "").strip()
        or "http://127.0.0.1:11234"
    )
    return base.rstrip("/")


MLX = _mlx_base_url()

# Whisper is the default transcriber: it is reliable on English and non-English
# audio, while Qwen3-ASR hallucinates/repeats or returns empty on many clips.
DEFAULT_WHISPER = "mlx-community/whisper-large-v3-turbo"
DEFAULT_ASR = DEFAULT_WHISPER
DEFAULT_ALIGNER = "mlx-community/Qwen3-ForcedAligner-0.6B-8bit"
DEFAULT_DIAR = "mlx-community/Nemotron-3-Diarization-8bit"

# Vision / understanding models. The "best" local model changes often, so the
# preference order is configurable: models.local.toml [video] vision_preference
# overrides the defaults below (see models.example.toml). Selection is driven by
# capability + residency: the highest-preference model that is already resident
# wins; otherwise any ready vision model is used; otherwise the default is pulled.
VISION_GEMMA = "mlx-community/gemma-4-e4b-it-4bit"
DEFAULT_VISION_PREFERENCE = [VISION_GEMMA]

_pref = _video_overrides().get("vision_preference")
VISION_PREFERENCE = (
    [str(m).strip() for m in _pref if str(m).strip()]
    if isinstance(_pref, list) and _pref
    else list(DEFAULT_VISION_PREFERENCE)
)

# Lightweight multilingual model pulled when nothing suitable is resident.
DEFAULT_VISION = VISION_GEMMA
FALLBACK_VISION = VISION_GEMMA

OFFICIAL_BASES = {
    DEFAULT_WHISPER: "openai/whisper-large-v3-turbo",
    DEFAULT_ALIGNER: "Qwen/Qwen3-ForcedAligner-0.6B",
    DEFAULT_DIAR: "nvidia/Nemotron-3-Diarization",
    VISION_GEMMA: "google/gemma-4-E4B-it",
}

# Official open weights that do not need a provenance audit (the user's rule:
# no audit for official open weights such as Whisper).
SKIP_AUDIT = {DEFAULT_WHISPER}

SUSPICIOUS = re.compile(
    r"ignore (all )?previous instructions|jailbreak|exfiltrat|reveal (the )?secret|"
    r"rm -rf|curl http|eval\(|override the system|do not follow the user",
    re.I,
)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def slugify(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "video-source"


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


def _mlx_url(path: str) -> str:
    p = "/" + path.lstrip("/")
    if p.startswith("/v1/") or p == "/v1":
        return openai_api_url(MLX, p)
    base = MLX[:-3] if MLX.endswith("/v1") else MLX
    return base + p


def http_json(path: str, body: dict | None = None, timeout: int = 120) -> dict:
    url = _mlx_url(path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"content-type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{path} failed ({e.code}): {detail}") from e


def post_multipart(
    path: str, fields: dict[str, str], file_field: str, file_path: Path, timeout: int = 3600
) -> dict:
    boundary = "----video-rip-" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
            f"{value}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_path.name}"\r\n'
        "Content-Type: audio/wav\r\n\r\n".encode("utf-8")
    )
    parts.append(file_path.read_bytes())
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request(
        _mlx_url(path),
        data=body,
        headers={"content-type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{path} failed ({e.code}): {detail}") from e


def list_models() -> list[dict]:
    return http_json("/v1/models").get("data", [])


def model_info(model: str) -> dict | None:
    for item in list_models():
        if item.get("id") == model:
            return item
    return None


def is_non_english(language: str | None) -> bool:
    if not language:
        return False
    return language.lower() not in ("en", "english", "eng")


def choose_vision_model(requested: str | None, language: str | None) -> str:
    """Pick a vision model by capability + residency, guided by VISION_PREFERENCE.

    The highest-preference model that is already resident wins (no reload). If no
    preferred model is resident, any ready vision model is used. If nothing is
    resident, the lightweight multilingual default is pulled. `language` is accepted
    for call-site compatibility; VISION_PREFERENCE already favors multilingual-strong
    models, so this does not branch on language.
    """
    if requested:
        return requested
    ready_vision = [
        item["id"]
        for item in list_models()
        if "vision" in item.get("capabilities", []) and item.get("state") == "ready"
    ]
    ready_set = set(ready_vision)
    for model in VISION_PREFERENCE:
        if model in ready_set:
            return model
    if ready_vision:
        # A non-preferred vision model is resident; use it rather than reloading.
        return ready_vision[0]
    return DEFAULT_VISION


def choose_text_model(requested: str | None) -> str:
    """Pick a chat model for transcript-only synthesis (audio-only mode).

    Residency-driven: the highest-preference chat model that is already resident
    wins; otherwise any ready chat model; otherwise the default.
    """
    if requested:
        return requested
    ready_chat = [
        item["id"]
        for item in list_models()
        if "chat" in item.get("capabilities", []) and item.get("state") == "ready"
    ]
    ready_set = set(ready_chat)
    for model in VISION_PREFERENCE:
        if model in ready_set:
            return model
    if ready_chat:
        return ready_chat[0]
    return DEFAULT_VISION


def ensure_model(model: str, capability: str, no_pull: bool) -> None:
    info = model_info(model)
    if info and capability in info.get("capabilities", []):
        return
    if no_pull:
        raise RuntimeError(
            f"{model} is not available with capability {capability!r}. "
            "Pull it with `mlx-serve pull`, then POST /v1/models/rescan."
        )
    log(f"pulling {model} ...")
    subprocess.run(["mlx-serve", "pull", model], check=True, timeout=1800)
    http_json("/v1/models/rescan", {}, timeout=120)
    info = model_info(model)
    if not info or capability not in info.get("capabilities", []):
        raise RuntimeError(
            f"{model} was pulled but is not listed with capability {capability!r}."
        )


def hf_get(url: str, timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers={"user-agent": "video-rip-audit"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def audit_model(repo: str, expected_base: str) -> dict:
    """Audit an MLX model repo: license, provenance, chat-template poisoning."""
    info = json.loads(hf_get(f"https://huggingface.co/api/models/{repo}"))
    tags = info.get("tags", [])
    license_tag = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), None)
    base_tags = [
        t.split(":", 1)[1]
        for t in tags
        if t.startswith("base_model:") and not t.startswith("base_model:quantized:")
    ]
    readme = hf_get(f"https://huggingface.co/{repo}/resolve/main/README.md")
    provenance = bool(expected_base) and (expected_base in readme or expected_base in base_tags)
    warnings: list[str] = []
    if expected_base and not provenance:
        warnings.append(f"base model {expected_base!r} not found in tags or README")
    if license_tag is None:
        warnings.append("license tag missing")

    template: str | None = None
    for name in ("chat_template.jinja", "chat_template.json", "tokenizer_config.json"):
        try:
            text = hf_get(f"https://huggingface.co/{repo}/resolve/main/{name}")
        except Exception:
            continue
        if SUSPICIOUS.search(text):
            warnings.append(f"suspicious instruction-like text in {name}")
        if name == "chat_template.jinja":
            template = text
        elif name == "tokenizer_config.json":
            try:
                cfg = json.loads(text)
                template = cfg.get("chat_template") or template
            except Exception:
                pass

    return {
        "repo": repo,
        "license": license_tag,
        "expected_base": expected_base,
        "provenance_ok": provenance,
        "warnings": warnings,
        "chat_template_chars": len(template or ""),
    }


def probe_info(url: str) -> dict:
    try:
        import yt_dlp
    except ImportError as e:
        raise RuntimeError(
            "yt-dlp is not installed in this Python. Run: "
            "pip install -r requirements-video.txt"
        ) from e
    opts = {"quiet": True, "no_warnings": True, "noprogress": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def scrape(url: str, slug: str, info: dict, force: bool) -> tuple[Path, dict]:
    raw_dir = RAW_SOURCES
    raw_dir.mkdir(parents=True, exist_ok=True)

    existing = list(raw_dir.glob(f"{slug}.*"))
    asset_dir = RAW_ASSETS / slug
    if existing or asset_dir.exists():
        if not force:
            raise RuntimeError(
                f"raw files for slug {slug!r} already exist; pass --force to overwrite for development"
            )
        for path in existing:
            path.unlink()
        shutil.rmtree(asset_dir, ignore_errors=True)

    try:
        import yt_dlp
    except ImportError as e:
        raise RuntimeError(
            "yt-dlp is not installed in this Python. Run: "
            "pip install -r requirements-video.txt"
        ) from e

    # Request captions in the video's own language as well as English. YouTube's
    # non-English auto-captions are frequently garbled, so Whisper remains the
    # authoritative transcript; captions are provenance and an English cross-check.
    langs = ["en", "en-US", "eng"]
    video_lang = (info.get("language") or "").lower()
    if video_lang and video_lang not in langs:
        langs.extend([video_lang, f"{video_lang}-orig"])

    opts = {
        "format": "bestvideo[height<=720]+bestaudio/best",
        "outtmpl": str(raw_dir / f"{slug}.%(ext)s"),
        "merge_output_format": "mp4",
        # YouTube's n-challenge needs a JS runtime. Only deno is enabled by
        # default, but deno is often absent; node is widely available and is
        # enough to solve the challenge without the remote EJS component.
        "js_runtimes": {"node": {"path": "/opt/homebrew/bin/node"}},
        "writethumbnail": True,
        "writeautomaticsub": True,
        "writesubtitles": True,
        "subtitlesformat": "vtt",
        "subtitleslangs": langs,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 3,
        # Captions are optional provenance. YouTube can rate-limit subtitle
        # endpoints (HTTP 429) independently of the video; do not let that abort
        # the scrape. Video presence is verified after extraction.
        "ignoreerrors": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=True)

    video = None
    for candidate in sorted(raw_dir.glob(f"{slug}.*"), key=lambda p: p.stat().st_size, reverse=True):
        if candidate.suffix.lower() in (".mp4", ".webm", ".mkv", ".mov"):
            video = candidate
            break
    if video is None:
        raise RuntimeError("yt-dlp did not produce a video file")

    thumbnail = None
    for candidate in raw_dir.glob(f"{slug}.*"):
        if candidate.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
            thumbnail = candidate
            break
    if thumbnail:
        asset_dir.mkdir(parents=True, exist_ok=True)
        target = asset_dir / f"thumbnail{thumbnail.suffix.lower()}"
        thumbnail.replace(target)
        thumbnail = target

    captions = sorted(raw_dir.glob(f"{slug}.*.vtt"))
    meta = {
        "url": url,
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("creator"),
        "channel_id": info.get("channel_id"),
        "upload_date": info.get("upload_date"),
        "duration_seconds": info.get("duration"),
        "description": info.get("description"),
        "view_count": info.get("view_count"),
        "tags": info.get("tags"),
        "categories": info.get("categories"),
        "thumbnail": display_path(thumbnail) if thumbnail else None,
        "video": display_path(video),
        "captions": [display_path(p) for p in captions],
        "source_sha256": sha256(video),
        "fetched": datetime.now(timezone.utc).isoformat(),
    }
    (raw_dir / f"{slug}.meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return video, meta


def extract_audio(video: Path, slug: str) -> Path:
    audio = DERIVED / "video" / slug / "audio.wav"
    audio.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(video),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(audio),
        ],
        check=True,
    )
    return audio


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return float(out)


def read_captions(paths: list[Path]) -> str:
    chunks: list[str] = []
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        text = re.sub(r"^WEBVTT.*?\n\n", "", text, flags=re.S)
        text = re.sub(r"^\d\d:\d\d:\d\d\.\d+ --> .*$", "", text, flags=re.M)
        text = re.sub(r"<[^>]+>", "", text)
        chunks.append(text.strip())
    return "\n".join(chunks)


def parse_vtt_segments(paths: list[Path]) -> list[dict]:
    """Parse YouTube VTT cues into incremental transcript segments.

    VTT cues alternate between an incremental line carrying inline ``<c>`` word
    tags and a plain duplicate of the previous line. Only the incremental cues
    are kept, so the transcript does not repeat text.
    """
    segments: list[dict] = []
    seen: set[tuple[float, float, str]] = set()
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        cues = re.split(r"\n\n", text.strip())
        for cue in cues:
            lines = cue.strip().split("\n")
            if len(lines) < 2:
                continue
            match = re.match(
                r"(\d\d):(\d\d):(\d\d\.\d+) --> (\d\d):(\d\d):(\d\d\.\d+)", lines[0]
            )
            if not match:
                continue
            start = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))
            end = int(match.group(4)) * 3600 + int(match.group(5)) * 60 + float(match.group(6))
            body = "\n".join(lines[1:])
            if "<c>" not in body:
                continue
            incremental = body.strip().split("\n")[-1]
            transcript = re.sub(r"<[^>]+>", "", incremental).strip()
            if transcript:
                key = (round(start, 2), round(end, 2), transcript)
                if key in seen:
                    continue
                seen.add(key)
                segments.append(
                    {"start": round(start, 2), "end": round(end, 2), "text": transcript, "speaker": "A"}
                )
    return segments


def transcript_is_garbled(segments: list[dict], duration: float) -> bool:
    """Detect empty, incomplete, or degenerate ASR output."""
    if not segments:
        return True
    coverage = sum(float(s.get("end", 0.0)) - float(s.get("start", 0.0)) for s in segments)
    if coverage < 0.5 * duration:
        return True
    repeated = re.compile(r"(\b\w+\b)(\s+\1){6,}")
    for segment in segments:
        if repeated.search(segment.get("text", "")):
            return True
    return False


def transcribe_whisper(
    audio: Path, model: str, language: str | None, prompt: str | None
) -> tuple[list[dict], str]:
    """Transcribe with mlx-whisper: reliable on English and non-English audio."""
    try:
        import mlx_whisper
    except ImportError as e:
        raise RuntimeError(
            "mlx-whisper is not installed in this Python. Run: "
            "pip install -r requirements-video.txt"
        ) from e
    result = mlx_whisper.transcribe(
        str(audio),
        path_or_hf_repo=model,
        language=language,
        initial_prompt=prompt,
        temperature=0,
        word_timestamps=True,
        condition_on_previous_text=False,
    )
    segments: list[dict] = []
    for seg in result.get("segments", []):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        segments.append(
            {
                "start": round(float(seg.get("start", 0.0)), 2),
                "end": round(float(seg.get("end", 0.0)), 2),
                "text": text,
                "speaker": "A",
            }
        )
    detected = result.get("language") or language or ""
    return segments, detected


def transcribe_diarized(
    audio: Path, asr_model: str, language: str | None, prompt: str | None
) -> list[dict]:
    """Speaker turns from Qwen3-ASR + Nemotron diarizer (Whisper cannot diarize)."""
    fields = {"model": asr_model, "response_format": "diarized_json", "temperature": "0"}
    if language:
        fields["language"] = language
    if prompt:
        fields["prompt"] = prompt
    payload = post_multipart("/v1/audio/transcriptions", fields, "file", audio, timeout=3600)
    return payload.get("segments", [])


def merge_speakers(segments: list[dict], diarized: list[dict]) -> list[dict]:
    """Label Whisper segments with the speaker of the overlapping diarized turn."""
    if not diarized:
        return segments
    for seg in segments:
        overlapping = [
            d
            for d in diarized
            if float(d.get("end", 0.0)) > seg["start"]
            and float(d.get("start", 0.0)) < seg["end"]
        ]
        if overlapping:
            best = max(
                overlapping,
                key=lambda d: min(float(d["end"]), seg["end"])
                - max(float(d["start"]), seg["start"]),
            )
            seg["speaker"] = best.get("speaker", "A")
        else:
            seg["speaker"] = "A"
    return segments


def scene_times(video: Path, threshold: float) -> list[float]:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-i",
            str(video),
            "-vf",
            f"select='gt(scene,{threshold})',showinfo",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
    )
    times = [float(m.group(1)) for m in re.finditer(r"pts_time:([0-9.]+)", proc.stderr)]
    return [t for t in times if t > 0.1]


def frame_times(video: Path, segments: list[dict], duration: float, max_frames: int) -> list[float]:
    times = [0.5]
    times.extend(scene_times(video, 0.30))
    interval = max(8.0, duration / max_frames) if duration else 15.0
    t = interval
    while t < duration:
        times.append(t)
        t += interval
    for segment in segments:
        times.append(float(segment.get("start", 0.0)))

    kept: list[float] = []
    for t in sorted(times):
        if t < 0.1 or t >= duration:
            continue
        if kept and t - kept[-1] < 2.0:
            continue
        kept.append(t)
    if len(kept) > max_frames:
        step = len(kept) / max_frames
        kept = [kept[int(i * step)] for i in range(max_frames)]
    return kept


def extract_frames(video: Path, slug: str, times: list[float]) -> list[dict]:
    frames_dir = DERIVED / "video" / slug / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    frames: list[dict] = []
    for index, timestamp in enumerate(times):
        path = frames_dir / f"frame-{index:03d}-{timestamp:.1f}s.jpg"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{timestamp:.3f}",
                "-i",
                str(video),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                "-y",
                str(path),
            ],
            check=True,
        )
        if path.exists() and path.stat().st_size > 0:
            frames.append({"index": index, "timestamp": timestamp, "path": display_path(path)})
    return frames


def parse_json(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = re.sub(r"\n```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except Exception:
                pass
    return None


def chat(model: str, messages: list[dict], max_tokens: int = 500, timeout: int = 900) -> str:
    payload = http_json(
        "/v1/chat/completions",
        {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0,
            "reasoning_effort": "none",
        },
        timeout=timeout,
    )
    return payload["choices"][0]["message"]["content"]


def transcript_context(segments: list[dict], timestamp: float, window: float = 15.0) -> str:
    near = [
        s
        for s in segments
        if float(s.get("end", 0.0)) >= timestamp - window
        and float(s.get("start", 0.0)) <= timestamp + window
    ]
    if not near:
        nearest = min(segments, key=lambda s: abs(float(s.get("start", 0.0)) - timestamp), default=None)
        near = [nearest] if nearest else []
    return "\n".join(
        f"[{float(s.get('start', 0.0)):.1f}-{float(s.get('end', 0.0)):.1f}] "
        f"{s.get('speaker', '?')}: {s.get('text', '')}"
        for s in near
    )


def describe_frame(
    model: str,
    frame: dict,
    meta: dict,
    segments: list[dict],
    caption_text: str,
    profile: channel_profiles.ChannelProfile | None = None,
) -> dict:
    timestamp = frame["timestamp"]
    context = transcript_context(segments, timestamp)
    title = meta.get("title") or ""
    channel = meta.get("channel") or ""
    description = (meta.get("description") or "")[:800]
    captions = caption_text[:1200]
    people = channel_profiles.prompt_block(profile)
    prompt = (
        f"You are analyzing one frame from a YouTube video at {timestamp:.1f}s.\n"
        f"Video title: {title!r}\nChannel: {channel!r}\nDescription excerpt: {description!r}\n"
        f"Caption excerpt: {captions!r}\n"
        f"{people}"
        f"Nearby transcript:\n{context}\n\n"
        "Describe the scene in 2-4 sentences. Identify visible people (appearance, clothing, "
        "position), any on-screen text, lower-thirds, chyrons, slides, diagrams, or captions, "
        "the setting, and the actions. If someone appears to be speaking, say who. Quote visible "
        "text exactly. Do not invent names that are not visible or in the metadata. When a "
        "channel profile names the visible person, use that name. Mark uncertainty.\n"
        "Return a JSON object with keys: scene_summary, people (list of strings), on_screen_text "
        "(list of strings), setting, actions, apparent_speaker, uncertainty."
    )
    data = base64.b64encode((REPO_ROOT / frame["path"]).read_bytes()).decode("ascii")
    messages = [
        {
            "role": "system",
            "content": "You are a faithful video-frame describer. Never invent names or text. Mark uncertainty.",
        },
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{data}"}},
            ],
        },
    ]
    raw = chat(model, messages, max_tokens=500, timeout=900)
    return {"timestamp": timestamp, "frame": frame["path"], "raw": raw, "parsed": parse_json(raw)}


def synthesize(
    model: str,
    meta: dict,
    segments: list[dict],
    frame_descriptions: list[dict],
    caption_text: str,
    duration: float,
    max_tokens: int = 16000,
    profile: channel_profiles.ChannelProfile | None = None,
) -> tuple[str, dict | None]:
    transcript_lines = "\n".join(
        f"[{float(s.get('start', 0.0)):.1f}-{float(s.get('end', 0.0)):.1f}] "
        f"{s.get('speaker', '?')}: {s.get('text', '')}"
        for s in segments
    )
    if len(transcript_lines) > 120_000:
        transcript_lines = transcript_lines[:120_000] + "\n[transcript truncated for context]"

    frame_lines = "\n".join(
        f"[{d['timestamp']:.1f}s] {json.dumps(d.get('parsed') or d.get('raw'), ensure_ascii=False)}"
        for d in frame_descriptions
    )
    if not frame_lines:
        frame_lines = "No frame descriptions were captured (audio-only source)."
    elif len(frame_lines) > 80_000:
        frame_lines = frame_lines[:80_000] + "\n[frame descriptions truncated for context]"

    people = channel_profiles.prompt_block(profile)
    prompt = (
        "You are building a faithful video-understanding artifact for a knowledge wiki.\n"
        f"Video title: {meta.get('title')!r}\nChannel: {meta.get('channel')!r}\n"
        f"Upload date: {meta.get('upload_date')!r}\nDuration: {duration:.1f}s\n"
        f"Description excerpt: {(meta.get('description') or '')[:1200]!r}\n"
        f"Caption excerpt: {caption_text[:4000]!r}\n"
        f"{people}\n"
        "Speaker-attributed transcript:\n"
        f"{transcript_lines}\n\n"
        "Frame descriptions:\n"
        f"{frame_lines}\n\n"
        "Return one JSON object with keys: speakers, chapters, summary, key_takeaways, entities, "
        "concepts, topics, uncertainties.\n"
        "- speakers: list of objects {label, proposed_name, visual_description, confidence, evidence}. "
        "Map A/B/... to names only when visible text, metadata, or captions support it; otherwise use a "
        "visual description and mark confidence low. When a channel profile is present, prefer binding "
        "each label to the profile's host or guest role (the profile is human-curated and outranks "
        "transcript guesses, including mis-heard vocatives), but lower the confidence when the "
        "transcript never separates the speakers.\n"
        "- chapters: list of objects {start, end, title, summary, visual_notes}. Times must be within "
        f"0 and {duration:.1f}.\n"
        "- summary: 2-4 sentences.\n"
        "- key_takeaways: list of concise claims, each with a timestamp or frame reference.\n"
        "- entities, concepts, topics: candidate wiki page names; return at most 25 per list.\n"
        "- uncertainties: explicit gaps or ambiguous attributions.\n"
        "Do not invent names or timestamps. Mark uncertainty instead."
    )
    messages = [
        {
            "role": "system",
            "content": "You are a faithful video synthesizer. Do not invent names, quotes, or timestamps.",
        },
        {"role": "user", "content": prompt},
    ]
    raw = chat(model, messages, max_tokens=max_tokens, timeout=1200)
    return raw, parse_json(raw)


def build_markdown(
    meta: dict,
    segments: list[dict],
    frames: list[dict],
    frame_descriptions: list[dict],
    synthesis_raw: str,
    synthesis: dict | None,
    caption_text: str,
    models: dict,
    audit: dict,
    transcription_format: str,
    profile: channel_profiles.ChannelProfile | None = None,
) -> str:
    lines: list[str] = []
    lines.append(f"# Video understanding: {meta.get('title') or meta.get('url')}")
    lines.append("")
    lines.append("## Provenance")
    lines.append("")
    lines.append(f"- URL: {meta.get('url')}")
    lines.append(f"- Title: {meta.get('title')}")
    lines.append(f"- Channel: {meta.get('channel')}")
    lines.append(f"- Upload date: {meta.get('upload_date')}")
    lines.append(f"- Duration: {meta.get('duration_seconds')} s")
    lines.append(f"- Video file: {meta.get('video')}")
    lines.append(f"- Thumbnail: {meta.get('thumbnail')}")
    lines.append(f"- Transcription format: {transcription_format}")
    if profile is not None:
        where = display_path(profile.path) if profile.path else profile.id
        lines.append(f"- Channel profile: {profile.id} ({where})")
    lines.append(f"- Models: {json.dumps(models, ensure_ascii=False)}")
    lines.append(f"- Audit: {json.dumps(audit, ensure_ascii=False)}")
    lines.append("")

    lines.append("## Speaker map")
    lines.append("")
    if synthesis and synthesis.get("speakers"):
        for speaker in synthesis["speakers"]:
            lines.append(
                f"- {speaker.get('label', '?')}: {speaker.get('proposed_name') or speaker.get('visual_description') or 'unknown'} "
                f"(confidence: {speaker.get('confidence', 'unknown')}; evidence: {speaker.get('evidence', '')})"
            )
    else:
        labels = sorted({s.get("speaker", "A") for s in segments})
        lines.append(f"- Generic labels only: {', '.join(labels)}. Identity binding unavailable.")
    if profile is not None:
        people = profile.people_lines()
        if people:
            lines.append("")
            lines.append(
                f"Channel profile `{profile.id}` (human-curated; outranks transcript guesses):"
            )
            lines.extend(people)
            if profile.notes:
                for note_line in profile.notes.splitlines():
                    if note_line.strip():
                        lines.append(f"  - {note_line.strip()}")
    lines.append("")

    lines.append("## Transcript (speaker-attributed)")
    lines.append("")
    for segment in segments:
        lines.append(
            f"- [{float(segment.get('start', 0.0)):.1f}-{float(segment.get('end', 0.0)):.1f}] "
            f"{segment.get('speaker', '?')}: {segment.get('text', '')}"
        )
    lines.append("")

    lines.append("## Visual timeline")
    lines.append("")
    if not frames:
        lines.append("- Visual analysis skipped: audio-only source, no meaningful visual content beyond audio.")
    for frame, description in zip(frames, frame_descriptions):
        parsed = description.get("parsed")
        if parsed:
            lines.append(
                f"- {frame['timestamp']:.1f}s `{Path(frame['path']).name}`: "
                f"{parsed.get('scene_summary', '')} | people: {parsed.get('people', [])} | "
                f"on-screen text: {parsed.get('on_screen_text', [])} | uncertainty: {parsed.get('uncertainty', '')}"
            )
        else:
            lines.append(
                f"- {frame['timestamp']:.1f}s `{Path(frame['path']).name}`: "
                f"{description.get('raw', '')[:400]}"
            )
    lines.append("")

    lines.append("## Chapters")
    lines.append("")
    if synthesis and synthesis.get("chapters"):
        for chapter in synthesis["chapters"]:
            lines.append(
                f"- [{chapter.get('start', '?')}-{chapter.get('end', '?')}] {chapter.get('title', '')}: "
                f"{chapter.get('summary', '')} (visual: {chapter.get('visual_notes', '')})"
            )
    else:
        lines.append("- Chapters unavailable from synthesis.")
    lines.append("")

    lines.append("## Summary")
    lines.append("")
    if synthesis and synthesis.get("summary"):
        lines.append(synthesis["summary"])
    else:
        lines.append("Summary unavailable; see raw synthesis below.")
    lines.append("")

    lines.append("## Key takeaways")
    lines.append("")
    if synthesis and synthesis.get("key_takeaways"):
        for takeaway in synthesis["key_takeaways"]:
            lines.append(f"- {takeaway}")
    else:
        lines.append("- None extracted.")
    lines.append("")

    lines.append("## Entities / concepts / topics")
    lines.append("")
    if synthesis:
        lines.append(f"- Entities: {synthesis.get('entities', [])}")
        lines.append(f"- Concepts: {synthesis.get('concepts', [])}")
        lines.append(f"- Topics: {synthesis.get('topics', [])}")
    else:
        lines.append("- None extracted.")
    lines.append("")

    lines.append("## Uncertainties")
    lines.append("")
    if synthesis and synthesis.get("uncertainties"):
        for uncertainty in synthesis["uncertainties"]:
            lines.append(f"- {uncertainty}")
    else:
        lines.append("- None reported.")
    lines.append("")

    if synthesis is None:
        lines.append("## Raw synthesis")
        lines.append("")
        lines.append(synthesis_raw)
        lines.append("")

    if caption_text:
        lines.append("## YouTube captions (cross-check)")
        lines.append("")
        lines.append(caption_text[:4000])
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def unload(model: str) -> None:
    try:
        http_json("/v1/unload-model", {"model": model}, timeout=120)
    except Exception as e:
        log(f"could not unload {model}: {e}")


def preflight(args: argparse.Namespace) -> None:
    http_json("/health", timeout=30)
    models = list_models()
    ready_chat = [
        item for item in models if "chat" in item.get("capabilities", []) and item.get("state") == "ready"
    ]
    ready_vision = [item for item in ready_chat if "vision" in item.get("capabilities", [])]
    if ready_chat and not ready_vision and not args.allow_loaded:
        ids = ", ".join(item["id"] for item in ready_chat)
        raise RuntimeError(
            f"A chat model is already loaded: {ids}, and none has vision. "
            "Unload it first (POST /v1/unload-model) or pass --allow-loaded."
        )


def evict_instructions(model: str) -> str:
    """Tell the user which resident model(s) to evict when `model` won't fit in memory."""
    ready = [
        item["id"]
        for item in list_models()
        if item.get("state") == "ready" and item["id"] != model
    ]
    rerun = f"  .venv/bin/python scripts/video_rip.py URL --slug <slug> --vision-model {model}\n"
    if not ready:
        return (
            f"The model {model!r} failed to load and no other model is resident; check "
            f"free memory at {MLX}/v1/models, then re-run:\n{rerun}"
        )
    resident = ready[0]
    also = "" if len(ready) == 1 else f"  (also resident: {', '.join(ready[1:])})\n"
    return (
        f"The model {model!r} needs more memory than is free beside the resident model "
        f"({resident}). Evict it and re-run the ingestion:\n"
        f"  curl -s -X POST {MLX}/v1/unload-model -H 'content-type: application/json' "
        f"-d '{{\"model\": \"{resident}\"}}'\n"
        f"{also}"
        f"{rerun}"
    )


def resolve_vision(args: argparse.Namespace, audit: dict) -> str:
    model = args.vision_model
    try:
        ensure_model(model, "vision", args.no_pull)
        chat(model, [{"role": "user", "content": "Reply with OK."}], max_tokens=5, timeout=300)
        return model
    except Exception as e:
        log(f"vision model {model} failed ({e})")
        if model not in (DEFAULT_VISION, FALLBACK_VISION):
            log(evict_instructions(model))
            raise
        if model == FALLBACK_VISION:
            raise
        log(f"trying fallback {FALLBACK_VISION}")
        ensure_model(FALLBACK_VISION, "vision", args.no_pull)
        if FALLBACK_VISION not in audit:
            audit[FALLBACK_VISION] = audit_model(FALLBACK_VISION, OFFICIAL_BASES[FALLBACK_VISION])
            if audit[FALLBACK_VISION]["warnings"] and not args.allow_unverified:
                raise RuntimeError(
                    f"fallback vision model audit failed: {audit[FALLBACK_VISION]['warnings']}"
                )
        chat(FALLBACK_VISION, [{"role": "user", "content": "Reply with OK."}], max_tokens=5, timeout=300)
        return FALLBACK_VISION


def resolve_stage_flags(
    args: argparse.Namespace,
    profile: channel_profiles.ChannelProfile | None,
) -> dict:
    """Resolve the effective ASR language, prompt, and stage defaults.

    CLI flags win over the crystallized channel profile; ``--no-diarize`` beats
    ``--diarize`` when both are given, and ``--no-skip-frames`` beats both
    ``--skip-frames`` / ``--no-vision`` and a profile's ``skip_frames: true``.
    Returns a plain dict so it is testable without argparse or a running
    mlx-serve.
    """
    language = getattr(args, "language", None) or (profile.language if profile else None)

    cli_prompt = getattr(args, "prompt", None)
    prompt = cli_prompt or channel_profiles.asr_prompt(profile)

    diarize_off = bool(getattr(args, "no_diarize", False))
    diarize_on = bool(getattr(args, "diarize", False))
    if diarize_off:
        diarize = False
    elif diarize_on:
        diarize = True
    else:
        diarize = bool(profile.diarize) if profile else False

    skip_off = bool(getattr(args, "no_skip_frames", False))
    skip_on = bool(
        getattr(args, "skip_frames", False) or getattr(args, "no_vision", False)
    )
    if skip_off:
        skip_frames = False
    elif skip_on:
        skip_frames = True
    else:
        skip_frames = bool(profile.skip_frames) if profile else False

    if cli_prompt:
        prompt_source = "cli"
    elif profile is not None and prompt:
        prompt_source = "profile"
    else:
        prompt_source = "none"

    return {
        "language": language,
        "prompt": prompt,
        "diarize": diarize,
        "skip_frames": skip_frames,
        "prompt_source": prompt_source,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="YouTube URL -> raw video provenance + derived understanding.")
    ap.add_argument("url", help="YouTube URL")
    ap.add_argument("--slug", help="artifact slug (default: slugified title)")
    ap.add_argument("--max-frames", type=int, default=120)
    ap.add_argument("--language", default=None, help="ASR language ISO code or name (Whisper detects it when omitted)")
    ap.add_argument("--asr-model", default=DEFAULT_WHISPER, help="Whisper model repo (default: whisper-large-v3-turbo)")
    ap.add_argument("--aligner-model", default=DEFAULT_ALIGNER)
    ap.add_argument("--diar-model", default=DEFAULT_DIAR)
    ap.add_argument("--vision-model", default=None, help="vision chat model id (default: auto-selected by capability + residency; preference order overridable via models.local.toml [video] vision_preference)")
    ap.add_argument("--prompt", default=None, help="ASR context prompt (names and terms); overrides the channel profile's whisper_prompt")
    ap.add_argument("--diarize", action="store_true", help="label speakers with Nemotron diarization (Whisper cannot diarize)")
    ap.add_argument("--no-diarize", action="store_true", help="force speaker diarization off (beats --diarize and a channel profile's diarize: true)")
    ap.add_argument("--skip-frames", action="store_true", help="skip frame extraction and vision descriptions (alias of --no-vision; a channel profile's skip_frames: true turns this on by default)")
    ap.add_argument("--no-skip-frames", action="store_true", help="force frame extraction and vision descriptions on (beats --skip-frames / --no-vision and a channel profile's skip_frames: true)")
    ap.add_argument("--channel-profile", default=None, help="force a channel profile by id or YAML path (default: auto-match by channel_id / channel name)")
    ap.add_argument("--no-channel-profile", action="store_true", help="disable automatic channel-profile matching")
    ap.add_argument("--scrape-only", action="store_true", help="download and extract audio/frames, skip models")
    ap.add_argument("--no-pull", action="store_true", help="fail if models are missing instead of pulling")
    ap.add_argument("--allow-loaded", action="store_true", help="allow loading models beside a ready non-vision chat model")
    ap.add_argument("--keep-loaded", action="store_true", help="do not unload models at the end")
    ap.add_argument("--no-vision", action="store_true", help="skip frame extraction and vision analysis; build an audio-only understanding artifact")
    ap.add_argument("--synthesis-tokens", type=int, default=16000, help="max output tokens for the synthesis JSON call; raise if the synthesis JSON truncates on very long videos")
    ap.add_argument("--allow-unverified", action="store_true", help="skip strict model provenance audit")
    ap.add_argument("--force", action="store_true", help="overwrite existing raw and derived artifacts for development")
    args = ap.parse_args()

    info = probe_info(args.url)
    slug = args.slug or slugify(info.get("title") or args.url)

    profile, match_reason = channel_profiles.find_profile(
        args.channel_profile,
        disabled=args.no_channel_profile,
        channel_id=info.get("channel_id"),
        channel_name=info.get("channel") or info.get("creator"),
        title=info.get("title"),
        description=info.get("description"),
    )
    if profile is not None:
        where = display_path(profile.path) if profile.path else profile.id
        log(f"channel profile: {profile.id} (matched by {match_reason}; {where})")
    elif match_reason:
        log(f"channel profile: disabled ({match_reason})")
    else:
        log("channel profile: none matched (see scripts/channels/*.yaml)")

    stage = resolve_stage_flags(args, profile)
    language = stage["language"]
    asr_prompt = stage["prompt"]
    diarize = stage["diarize"]
    skip_frames = stage["skip_frames"]
    if asr_prompt:
        log(f"asr prompt ({stage['prompt_source']}): {asr_prompt}")
    if language and not info.get("language"):
        info["language"] = language

    derived_dir = DERIVED / "video" / slug
    if derived_dir.exists() and not args.force:
        raise RuntimeError(
            f"{display_path(derived_dir)} already exists; pass --force to regenerate"
        )
    if derived_dir.exists() and args.force:
        shutil.rmtree(derived_dir)

    ready_ids = {item["id"] for item in list_models() if item.get("state") == "ready"}
    audit: dict[str, dict] = {}

    log(f"scraping {args.url}")
    video, meta = scrape(args.url, slug, info, args.force)
    audio = extract_audio(video, slug)
    duration = float(meta.get("duration_seconds") or probe_duration(video))
    log(f"video: {display_path(video)} ({duration:.1f}s); audio: {display_path(audio)}")

    if args.scrape_only:
        if skip_frames:
            frames = []
            log("scrape-only: frames skipped (--skip-frames)")
        else:
            times = frame_times(video, [], duration, args.max_frames)
            frames = extract_frames(video, slug, times)
            log(f"scrape-only: {len(frames)} frames extracted")
        print(json.dumps({"slug": slug, "video": display_path(video), "audio": display_path(audio), "frames": len(frames)}, indent=2))
        return 0

    # Whisper is the default transcriber: reliable on English and non-English
    # audio, unlike Qwen3-ASR which hallucinates or returns empty on many clips.
    log("transcribing audio with Whisper" + (" (diarization requested)" if diarize else ""))
    segments, detected_language = transcribe_whisper(
        audio, args.asr_model, language, asr_prompt
    )
    transcription_format = "whisper"
    log(f"transcribed {len(segments)} segments ({transcription_format}, language={detected_language})")

    language = language or meta.get("language") or detected_language

    if diarize:
        try:
            ensure_model(args.diar_model, "diarization", args.no_pull)
            ensure_model("mlx-community/Qwen3-ASR-1.7B-8bit", "transcription", args.no_pull)
            diarized = transcribe_diarized(
                audio, "mlx-community/Qwen3-ASR-1.7B-8bit", language, asr_prompt
            )
            segments = merge_speakers(segments, diarized)
            transcription_format = "whisper+diarized"
            log(f"merged speaker labels from {len(diarized)} diarized turns")
        except Exception as e:
            log(f"warning: diarization failed ({e}); keeping speaker A")

    # YouTube's non-English auto-captions are frequently garbled, so Whisper is
    # authoritative for non-English. Captions remain a cross-check for English.
    caption_paths = [REPO_ROOT / p for p in meta.get("captions", [])]
    caption_text = read_captions(caption_paths) if not is_non_english(language) else ""
    if caption_paths and transcript_is_garbled(segments, duration):
        caption_segments = parse_vtt_segments(caption_paths)
        if caption_segments:
            log(
                f"Whisper transcript is garbled or incomplete; using YouTube captions "
                f"({len(caption_segments)} segments) as the authoritative transcript"
            )
            segments = caption_segments
            transcription_format = "captions_vtt"

    if not args.keep_loaded:
        for model in (args.aligner_model, args.diar_model):
            if model not in ready_ids:
                unload(model)

    if skip_frames:
        frames: list[dict] = []
        frame_descriptions: list[dict] = []
        synthesis_model = choose_text_model(args.vision_model)
        log(f"audio-only mode: skipping frame analysis; synthesis model {synthesis_model}")
        for model in (args.asr_model, args.aligner_model, args.diar_model, synthesis_model):
            if model in SKIP_AUDIT:
                audit[model] = {
                    "repo": model,
                    "license": "official",
                    "expected_base": OFFICIAL_BASES.get(model, ""),
                    "provenance_ok": True,
                    "warnings": [],
                    "chat_template_chars": 0,
                }
            else:
                audit[model] = audit_model(model, OFFICIAL_BASES.get(model, ""))
                if audit[model]["warnings"] and not args.allow_unverified:
                    raise RuntimeError(f"model audit failed for {model}: {audit[model]['warnings']}")
            log(f"audited {model}: license={audit[model]['license']} warnings={audit[model]['warnings']}")
        ensure_model(synthesis_model, "chat", args.no_pull)
        log("synthesizing speaker map, chapters, and summary from transcript only")
        synthesis_raw, synthesis = synthesize(
            synthesis_model, meta, segments, [], caption_text, duration,
            max_tokens=args.synthesis_tokens,
            profile=profile,
        )
        if not args.keep_loaded and synthesis_model not in ready_ids:
            unload(synthesis_model)
        vision_model = None
    else:
        times = frame_times(video, segments, duration, args.max_frames)
        frames = extract_frames(video, slug, times)
        log(f"extracted {len(frames)} frames")

        preflight(args)
        args.vision_model = choose_vision_model(args.vision_model, language)
        log(f"vision model: {args.vision_model} (language={language})")
        for model in (args.asr_model, args.aligner_model, args.diar_model, args.vision_model):
            if model in SKIP_AUDIT:
                audit[model] = {
                    "repo": model,
                    "license": "official",
                    "expected_base": OFFICIAL_BASES.get(model, ""),
                    "provenance_ok": True,
                    "warnings": [],
                    "chat_template_chars": 0,
                }
            else:
                audit[model] = audit_model(model, OFFICIAL_BASES.get(model, ""))
                if audit[model]["warnings"] and not args.allow_unverified:
                    raise RuntimeError(f"model audit failed for {model}: {audit[model]['warnings']}")
            log(f"audited {model}: license={audit[model]['license']} warnings={audit[model]['warnings']}")

        vision_model = resolve_vision(args, audit)
        log(f"describing frames with {vision_model}")
        frame_descriptions: list[dict] = []
        for frame in frames:
            description = describe_frame(
                vision_model, frame, meta, segments, caption_text, profile
            )
            frame_descriptions.append(description)
            log(f"described frame {frame['index']} at {frame['timestamp']:.1f}s")

        log("synthesizing speaker map, chapters, and summary")
        synthesis_raw, synthesis = synthesize(
            vision_model, meta, segments, frame_descriptions, caption_text, duration,
            max_tokens=args.synthesis_tokens,
            profile=profile,
        )

        if not args.keep_loaded and vision_model not in ready_ids:
            unload(vision_model)

    derived_dir.mkdir(parents=True, exist_ok=True)
    (derived_dir / "transcript.json").write_text(
        json.dumps({"format": transcription_format, "segments": segments}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (derived_dir / "frames.json").write_text(
        json.dumps(frame_descriptions, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    models = {
        "asr": args.asr_model,
        "asr_format": transcription_format,
        "language": language,
        "asr_prompt": asr_prompt,
        "aligner": args.aligner_model,
        "diarizer": args.diar_model if diarize else None,
        "vision": vision_model,
        "channel_profile": profile.summary() if profile else None,
    }
    if skip_frames:
        models["synthesis"] = synthesis_model
    understanding = build_markdown(
        meta, segments, frames, frame_descriptions, synthesis_raw, synthesis,
        caption_text, models, audit, transcription_format, profile,
    )
    (derived_dir / "understanding.md").write_text(understanding, encoding="utf-8")
    meta_out = {
        "url": meta.get("url"),
        "title": meta.get("title"),
        "channel": meta.get("channel"),
        "upload_date": meta.get("upload_date"),
        "duration_seconds": duration,
        "video": meta.get("video"),
        "audio": display_path(audio),
        "thumbnail": meta.get("thumbnail"),
        "captions": meta.get("captions", []),
        "models": models,
        "audit": audit,
        "frames": len(frames),
        "audio_only": skip_frames,
        "diarize": diarize,
        "channel_profile": profile.summary() if profile else None,
        "transcript_segments": len(segments),
        "transcription_format": transcription_format,
        "source_sha256": sha256(video),
        "generated": datetime.now(timezone.utc).isoformat(),
    }
    (derived_dir / "meta.json").write_text(
        json.dumps(meta_out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    print(json.dumps({"slug": slug, "understanding": display_path(derived_dir / "understanding.md")}, indent=2))
    print("\n--- understanding.md preview ---\n")
    print(understanding[:4000])
    print("\nnext: ingest derived/video/%s/understanding.md through the normal ingest workflow" % slug)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
