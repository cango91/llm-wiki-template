#!/usr/bin/env python3
"""Crystallized per-channel SOP profiles for the video ingest pipeline.

A channel profile is a small YAML file under ``scripts/channels/`` that captures
what a recurring YouTube channel or program needs *every* time it is ingested:

- who hosts and who recurs as guest (with roles, e.g. off-screen host),
- ASR spelling hints (``whisper_prompt`` / ``extra_prompt_terms``),
- language, and
- stage defaults (``skip_frames`` for talking-head shows, ``diarize`` for
  multi-voice interviews).

Profiles are matched automatically by ``channel_id`` or channel name and injected
into ``video_rip.py`` (Whisper ``initial_prompt``, caption language, frame
description, synthesis, and stage defaults), so one human correction compounds
across every future episode instead of being re-derived per session.

See ``scripts/channels/example.yaml`` for a worked example.

Inspired by GenericAgent's crystallized memories / SOPs.

Usage (from the repo root)::

    from channel_profiles import find_profile, asr_prompt, prompt_block

    profile, reason = find_profile(
        channel_id="UCXmPLExAMPLExAMPLExAMPLExAMPL", channel_name="Example Channel"
    )
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - requirements-video.txt pulls PyYAML
    yaml = None  # type: ignore[assignment]

CHANNELS_DIR = Path(__file__).resolve().parent / "channels"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _display_path(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return str(path)


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #
def normalize(text: object) -> str:
    """Lowercase, strip diacritics, and collapse whitespace for fuzzy matching.

    ``"Céline Müller"`` and ``"Celine Muller"`` both normalize to ``"celine muller"``,
    and Turkish dotless ``ı`` / dotted ``İ`` both fold to ``"i"``.
    Diacritic folding matters because YouTube channel names, captions, and ASR
    output disagree on Turkish ``ı/İ/ü/ö/ç/ğ/ş`` rendering.
    """
    if text is None:
        return ""
    folded = str(text).replace("ı", "i").replace("İ", "i")
    decomposed = unicodedata.normalize("NFKD", folded)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", stripped).strip().lower()


def _as_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()]


def _as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _as_guest(value: object) -> dict:
    """Normalize a recurring-guest entry (string or mapping) to a dict."""
    if isinstance(value, dict):
        guest = dict(value)
        guest["name"] = str(guest.get("name") or "").strip()
        guest["title"] = str(guest.get("title") or "").strip()
        guest["role"] = str(guest.get("role") or "").strip()
        guest["aliases"] = _as_list(guest.get("aliases"))
        return guest
    return {"name": str(value).strip(), "title": "", "role": "", "aliases": []}


# --------------------------------------------------------------------------- #
# Profile model
# --------------------------------------------------------------------------- #
@dataclass
class ChannelProfile:
    """A crystallized SOP for one YouTube channel / program."""

    id: str
    path: Path | None = None
    channel_id: str = ""
    channel_names: list[str] = field(default_factory=list)
    program: str = ""
    host: str = ""
    host_role: str = ""
    host_aliases: list[str] = field(default_factory=list)
    recurring_guests: list[dict] = field(default_factory=list)
    language: str | None = None
    whisper_prompt: str = ""
    extra_prompt_terms: list[str] = field(default_factory=list)
    skip_frames: bool = False
    diarize: bool = False
    notes: str = ""
    raw: dict = field(default_factory=dict)

    # -- convenience ------------------------------------------------------ #
    @property
    def all_names(self) -> list[str]:
        names = list(self.channel_names)
        if self.program and self.program not in names:
            names.append(self.program)
        return names

    def aliases_for(self, name: str) -> list[str]:
        """Aliases for `name` (host aliases or a guest's aliases)."""
        if self.host and normalize(name) == normalize(self.host):
            return self.host_aliases
        for guest in self.recurring_guests:
            if normalize(name) == normalize(guest.get("name", "")):
                return guest.get("aliases", [])
        return []

    def people_lines(self) -> list[str]:
        lines: list[str] = []
        if self.host:
            suffix = f" — {self.host_role}" if self.host_role else ""
            aliases = ", ".join(self.host_aliases)
            alias_txt = f" (also transcribed: {aliases})" if aliases else ""
            lines.append(f"- Host{suffix}: {self.host}{alias_txt}")
        for guest in self.recurring_guests:
            name = guest.get("name", "")
            if not name:
                continue
            bits = []
            if guest.get("title"):
                bits.append(guest["title"])
            if guest.get("role"):
                bits.append(guest["role"])
            aliases = ", ".join(guest.get("aliases", []))
            alias_txt = f" (also transcribed: {aliases})" if aliases else ""
            detail = f" ({'; '.join(bits)})" if bits else ""
            lines.append(f"- Guest{detail}: {name}{alias_txt}")
        return lines

    def summary(self) -> dict:
        """Compact JSON-safe record for `derived/video/<slug>/meta.json`."""
        return {
            "id": self.id,
            "path": _display_path(self.path),
            "channel_id": self.channel_id,
            "program": self.program,
            "host": self.host,
            "host_role": self.host_role,
            "recurring_guests": [g.get("name") for g in self.recurring_guests if g.get("name")],
            "language": self.language,
            "whisper_prompt": self.whisper_prompt,
            "skip_frames": self.skip_frames,
            "diarize": self.diarize,
        }


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def load_profile(path: Path) -> ChannelProfile:
    """Load and validate one YAML channel profile."""
    if yaml is None:
        raise RuntimeError("PyYAML is not installed. Run: pip install -r requirements-video.txt")
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:  # type: ignore[union-attr]
        raise ValueError(f"{path}: invalid YAML: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a YAML mapping at the top level")

    pid = str(data.get("id") or path.stem).strip()
    language = data.get("language")
    return ChannelProfile(
        id=pid,
        path=path,
        channel_id=str(data.get("channel_id") or "").strip(),
        channel_names=_as_list(data.get("channel_names") or data.get("channel_name")),
        program=str(data.get("program") or "").strip(),
        host=str(data.get("host") or "").strip(),
        host_role=str(data.get("host_role") or "").strip(),
        host_aliases=_as_list(data.get("host_aliases")),
        recurring_guests=[_as_guest(g) for g in (data.get("recurring_guests") or [])],
        language=str(language).strip() if language not in (None, "") else None,
        whisper_prompt=str(data.get("whisper_prompt") or "").strip(),
        extra_prompt_terms=_as_list(data.get("extra_prompt_terms")),
        skip_frames=_as_bool(data.get("skip_frames")),
        diarize=_as_bool(data.get("diarize")),
        notes=str(data.get("notes") or "").strip(),
        raw=data,
    )


def load_all_profiles(directory: Path | str | None = None) -> list[ChannelProfile]:
    """Load every ``*.yaml`` / ``*.yml`` profile in `directory` (default ``scripts/channels``)."""
    directory = Path(directory) if directory else CHANNELS_DIR
    if not directory.is_dir():
        return []
    profiles: list[ChannelProfile] = []
    seen: dict[str, Path] = {}
    for path in sorted(directory.glob("*.y*ml")):
        profile = load_profile(path)
        if profile.id in seen:
            raise ValueError(
                f"duplicate channel profile id {profile.id!r}: "
                f"{seen[profile.id]} and {path}"
            )
        seen[profile.id] = path
        profiles.append(profile)
    return profiles


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
def match_profile(
    profiles: list[ChannelProfile],
    channel_id: str | None = None,
    channel_name: str | None = None,
    title: str | None = None,
    description: str | None = None,
) -> tuple[ChannelProfile | None, str]:
    """Match a profile against yt-dlp probe fields.

    Precedence: exact ``channel_id`` -> exact channel/program name -> substring
    channel/program name -> program name in title/description. Returns
    ``(profile, reason)``; ``reason`` is ``""`` when nothing matched.
    """
    cid = normalize(channel_id)
    cname = normalize(channel_name)

    if cid:
        for profile in profiles:
            if normalize(profile.channel_id) and normalize(profile.channel_id) == cid:
                return profile, "channel_id"

    if cname:
        for profile in profiles:
            for name in profile.all_names:
                if normalize(name) and normalize(name) == cname:
                    return profile, "channel_name"

    if cname and len(cname) >= 4:
        for profile in profiles:
            for name in profile.all_names:
                needle = normalize(name)
                if needle and len(needle) >= 4 and (needle in cname or cname in needle):
                    return profile, "channel_name~"

    haystack = f"{normalize(title)} {normalize(description)}".strip()
    if haystack:
        for profile in profiles:
            for name in profile.all_names:
                needle = normalize(name)
                if needle and len(needle) >= 6 and needle in haystack:
                    return profile, "program"

    return None, ""


def find_profile(
    profile_arg: str | None = None,
    *,
    disabled: bool = False,
    channel_id: str | None = None,
    channel_name: str | None = None,
    title: str | None = None,
    description: str | None = None,
    profiles: list[ChannelProfile] | None = None,
    directory: Path | str | None = None,
) -> tuple[ChannelProfile | None, str]:
    """Resolve the profile for a video.

    ``profile_arg`` forces a profile: either a path to a YAML file or a profile
    ``id``. ``disabled=True`` skips matching entirely.
    """
    if disabled:
        return None, "disabled"

    if profile_arg:
        candidate = Path(profile_arg).expanduser()
        if candidate.suffix in (".yaml", ".yml") or candidate.is_file():
            return load_profile(candidate), "explicit-path"
        all_profiles = profiles if profiles is not None else load_all_profiles(directory)
        wanted = normalize(profile_arg)
        for profile in all_profiles:
            if normalize(profile.id) == wanted:
                return profile, "explicit-id"
        available = ", ".join(p.id for p in all_profiles) or "(none)"
        raise ValueError(f"unknown channel profile {profile_arg!r}; available: {available}")

    all_profiles = profiles if profiles is not None else load_all_profiles(directory)
    return match_profile(all_profiles, channel_id, channel_name, title, description)


# --------------------------------------------------------------------------- #
# Prompt injection
# --------------------------------------------------------------------------- #
def asr_prompt(profile: ChannelProfile | None, extra: str | None = None) -> str | None:
    """Build the Whisper ``initial_prompt`` from a profile (plus optional extras).

    Deduplicates case-insensitively while preserving order. Returns ``None`` when
    nothing is available so callers can pass ``initial_prompt=None``.
    """
    terms: list[str] = []
    if profile is not None:
        if profile.whisper_prompt:
            terms.extend(t.strip() for t in profile.whisper_prompt.split(",") if t.strip())
        terms.extend(t.strip() for t in profile.extra_prompt_terms if t.strip())
    if extra:
        terms.extend(t.strip() for t in str(extra).split(",") if t.strip())

    seen: set[str] = set()
    ordered: list[str] = []
    for term in terms:
        key = normalize(term)
        if not key or key in seen:
            continue
        seen.add(key)
        ordered.append(term)
    return ", ".join(ordered) if ordered else None


def prompt_block(profile: ChannelProfile | None) -> str:
    """Human-curated channel context block for vision/synthesis prompts.

    Returns ``""`` when there is no profile. Includes known people (so speaker
    labels can be bound to roles) and the profile notes (so past corrections,
    e.g. a mis-heard vocative, are not repeated).
    """
    if profile is None:
        return ""
    lines: list[str] = []
    header = f"Channel profile ({profile.id})"
    if profile.program:
        header += f" — program: {profile.program}"
    lines.append(header + ":")
    lines.extend(profile.people_lines())
    if profile.language:
        lines.append(f"- Language: {profile.language}")
    if profile.notes:
        lines.append("- Notes (human-curated; outrank transcript guesses):")
        for note_line in profile.notes.splitlines():
            if note_line.strip():
                lines.append(f"  {note_line.strip()}")
    return "\n".join(lines) + "\n"
