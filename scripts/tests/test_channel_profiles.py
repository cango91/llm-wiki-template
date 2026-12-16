#!/usr/bin/env python3
"""Unit tests for crystallized channel profiles, stage flags, and video provenance.

Run from the repo root::

    .venv/bin/python scripts/tests/test_channel_profiles.py
    .venv/bin/python -m unittest discover -s scripts/tests -t scripts   # alternative

No third-party test runner required (stdlib ``unittest`` only).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

import channel_profiles  # noqa: E402
import ingest_prepare  # noqa: E402
import video_rip  # noqa: E402

# A real ingested episode slug, when this repo has one (the template scaffold
# does not; the test skips itself until raw/sources/<slug>.meta.json exists).
LOCAL_EPISODE_SLUG = "example-episode"


def ns(**kwargs) -> argparse.Namespace:
    """Namespace with the flags `resolve_stage_flags` reads, defaulting to off."""
    base = {
        "language": None,
        "prompt": None,
        "diarize": False,
        "no_diarize": False,
        "skip_frames": False,
        "no_skip_frames": False,
        "no_vision": False,
    }
    base.update(kwargs)
    return argparse.Namespace(**base)


class NormalizeTests(unittest.TestCase):
    def test_folds_diacritics_and_case(self):
        self.assertEqual(channel_profiles.normalize("Céline Müller"), "celine muller")
        self.assertEqual(channel_profiles.normalize("  EXAMPLE   CHANNEL \n"), "example channel")

    def test_folds_turkish_dotless_i_and_dotted_I(self):
        self.assertEqual(channel_profiles.normalize("İSTANBUL"), "istanbul")
        self.assertEqual(channel_profiles.normalize("TÜRKİYE"), "turkiye")

    def test_empty_and_none(self):
        self.assertEqual(channel_profiles.normalize(None), "")
        self.assertEqual(channel_profiles.normalize(""), "")


class ProfileLoadingTests(unittest.TestCase):
    def test_example_profile_loads(self):
        profiles = channel_profiles.load_all_profiles()
        by_id = {p.id: p for p in profiles}
        self.assertIn("example-channel", by_id)
        p = by_id["example-channel"]
        self.assertEqual(p.channel_id, "UCXmPLExAMPLExAMPLExAMPLExAMPL")
        self.assertEqual(p.host, "Example Host")
        self.assertIn("E. Host", p.host_aliases)
        self.assertEqual(p.language, "en")
        self.assertTrue(p.skip_frames)
        self.assertTrue(p.diarize)
        self.assertEqual([g["name"] for g in p.recurring_guests], ["Example Guest"])
        self.assertIn("Example Host", p.whisper_prompt)
        self.assertIn("Example Institute", p.extra_prompt_terms)
        self.assertEqual(p.summary()["path"], "scripts/channels/example.yaml")

    def test_duplicate_ids_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "a.yaml").write_text("id: dup\nhost: A\n", encoding="utf-8")
            (d / "b.yaml").write_text("id: dup\nhost: B\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                channel_profiles.load_all_profiles(d)

    def test_guest_strings_normalized_to_dicts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.yaml"
            path.write_text(
                "id: x\nrecurring_guests:\n  - Plain Name\n  - name: Named\n    title: Dr.\n",
                encoding="utf-8",
            )
            prof = channel_profiles.load_profile(path)
            self.assertEqual(prof.recurring_guests[0]["name"], "Plain Name")
            self.assertEqual(prof.recurring_guests[0]["aliases"], [])
            self.assertEqual(prof.recurring_guests[1]["title"], "Dr.")


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.profiles = channel_profiles.load_all_profiles()

    def test_match_by_channel_id(self):
        p, reason = channel_profiles.match_profile(
            self.profiles, channel_id="UCXmPLExAMPLExAMPLExAMPLExAMPL"
        )
        self.assertIsNotNone(p)
        self.assertEqual(p.id, "example-channel")
        self.assertEqual(reason, "channel_id")

    def test_match_by_channel_name_diacritic_insensitive(self):
        p, reason = channel_profiles.match_profile(
            self.profiles, channel_name="EXAMPLE CHANNEL"
        )
        self.assertEqual(p.id, "example-channel")
        self.assertEqual(reason, "channel_name")

    def test_match_by_program_in_title(self):
        p, reason = channel_profiles.match_profile(
            self.profiles,
            channel_name="Some Unknown Channel",
            title="Example Show: new episode",
        )
        self.assertEqual(p.id, "example-channel")
        self.assertEqual(reason, "program")

    def test_no_match(self):
        p, reason = channel_profiles.match_profile(
            self.profiles, channel_id="UCxxxx", channel_name="Nothing Here"
        )
        self.assertIsNone(p)
        self.assertEqual(reason, "")

    def test_short_channel_name_does_not_substring_match(self):
        for short in ("Exa", "Ch", "AI"):
            p, reason = channel_profiles.match_profile(self.profiles, channel_name=short)
            self.assertIsNone(p, f"{short!r} should not match")
            self.assertEqual(reason, "")

    def test_find_profile_explicit_id_and_path(self):
        p, reason = channel_profiles.find_profile("example-channel")
        self.assertEqual(p.id, "example-channel")
        self.assertEqual(reason, "explicit-id")

        path = SCRIPTS / "channels" / "example.yaml"
        p2, reason2 = channel_profiles.find_profile(str(path))
        self.assertEqual(p2.id, "example-channel")
        self.assertEqual(reason2, "explicit-path")

    def test_find_profile_unknown_id_raises(self):
        with self.assertRaises(ValueError):
            channel_profiles.find_profile("nope", profiles=self.profiles)

    def test_find_profile_disabled(self):
        p, reason = channel_profiles.find_profile(
            "example-channel", disabled=True, profiles=self.profiles
        )
        self.assertIsNone(p)
        self.assertEqual(reason, "disabled")


class PromptTests(unittest.TestCase):
    def setUp(self):
        self.profile, _ = channel_profiles.find_profile("example-channel")

    def test_asr_prompt_contains_hints(self):
        prompt = channel_profiles.asr_prompt(self.profile)
        self.assertIn("Example Host", prompt)
        self.assertIn("Example Guest", prompt)
        self.assertIn("Example Show", prompt)

    def test_asr_prompt_dedupes_case_insensitively(self):
        profile = channel_profiles.ChannelProfile(
            id="t",
            whisper_prompt="Foo, bar",
            extra_prompt_terms=["BAR", " Baz ", "baz"],
        )
        prompt = channel_profiles.asr_prompt(profile)
        self.assertEqual(prompt, "Foo, bar, Baz")

    def test_asr_prompt_extra_appends(self):
        prompt = channel_profiles.asr_prompt(self.profile, extra="Example Institute, Extra Term")
        self.assertTrue(prompt.endswith("Example Institute, Extra Term"))

    def test_asr_prompt_none_without_profile(self):
        self.assertIsNone(channel_profiles.asr_prompt(None))
        self.assertIsNone(channel_profiles.asr_prompt(None, extra="  "))

    def test_prompt_block_names_people_and_notes(self):
        block = channel_profiles.prompt_block(self.profile)
        self.assertIn("Host", block)
        self.assertIn("Example Host", block)
        self.assertIn("off-screen host", block)
        self.assertIn("Example Guest", block)
        self.assertIn("Dr.", block)
        self.assertIn("single-camera", block)  # from the notes
        self.assertEqual(channel_profiles.prompt_block(None), "")


class StageFlagTests(unittest.TestCase):
    def setUp(self):
        self.profile, _ = channel_profiles.find_profile("example-channel")

    def test_profile_defaults_apply(self):
        stage = video_rip.resolve_stage_flags(ns(), self.profile)
        self.assertEqual(stage["language"], "en")
        self.assertTrue(stage["diarize"])
        self.assertTrue(stage["skip_frames"])
        self.assertEqual(stage["prompt_source"], "profile")
        self.assertIn("Example Host", stage["prompt"])

    def test_no_diarize_beats_profile(self):
        stage = video_rip.resolve_stage_flags(ns(no_diarize=True), self.profile)
        self.assertFalse(stage["diarize"])

    def test_diarize_forces_on_without_profile(self):
        stage = video_rip.resolve_stage_flags(ns(diarize=True), None)
        self.assertTrue(stage["diarize"])

    def test_no_diarize_beats_diarize(self):
        stage = video_rip.resolve_stage_flags(ns(diarize=True, no_diarize=True), None)
        self.assertFalse(stage["diarize"])

    def test_cli_prompt_wins_over_profile(self):
        stage = video_rip.resolve_stage_flags(ns(prompt="Foo, Bar"), self.profile)
        self.assertEqual(stage["prompt"], "Foo, Bar")
        self.assertEqual(stage["prompt_source"], "cli")

    def test_cli_language_wins_over_profile(self):
        stage = video_rip.resolve_stage_flags(ns(language="en"), self.profile)
        self.assertEqual(stage["language"], "en")

    def test_no_vision_alias_forces_skip_frames(self):
        stage = video_rip.resolve_stage_flags(ns(no_vision=True), None)
        self.assertTrue(stage["skip_frames"])

    def test_no_skip_frames_beats_profile_and_skip_flags(self):
        stage = video_rip.resolve_stage_flags(ns(no_skip_frames=True), self.profile)
        self.assertFalse(stage["skip_frames"])
        stage2 = video_rip.resolve_stage_flags(
            ns(skip_frames=True, no_vision=True, no_skip_frames=True), self.profile
        )
        self.assertFalse(stage2["skip_frames"])

    def test_no_profile_defaults_to_frames_and_no_diarize(self):
        stage = video_rip.resolve_stage_flags(ns(), None)
        self.assertFalse(stage["skip_frames"])
        self.assertFalse(stage["diarize"])
        self.assertIsNone(stage["language"])
        self.assertIsNone(stage["prompt"])


class VideoProvenanceTests(unittest.TestCase):
    @unittest.skipUnless(
        (REPO_ROOT / "raw" / "sources" / f"{LOCAL_EPISODE_SLUG}.meta.json").exists(),
        "real episode provenance (local repo only)",
    )
    def test_real_episode_includes_captions_thumbnail_and_derived_json(self):
        paths = ingest_prepare.video_provenance(LOCAL_EPISODE_SLUG)
        joined = " ".join(paths)
        self.assertTrue(any(p.endswith(".meta.json") for p in paths), paths)
        self.assertTrue(any(p.endswith(".mp4") for p in paths), paths)
        self.assertTrue(any(".vtt" in p for p in paths), paths)
        self.assertTrue(any("thumbnail." in p for p in paths), paths)
        self.assertIn(f"derived/video/{LOCAL_EPISODE_SLUG}/understanding.md", paths)
        self.assertIn(f"derived/video/{LOCAL_EPISODE_SLUG}/meta.json", paths)
        self.assertIn(f"derived/video/{LOCAL_EPISODE_SLUG}/transcript.json", paths)
        self.assertIn(f"derived/video/{LOCAL_EPISODE_SLUG}/frames.json", paths)
        self.assertNotIn("audio.wav", joined)  # gitignored
        self.assertNotIn("frames/frame-", joined)  # gitignored
        self.assertEqual(paths, sorted(paths))

    def test_synthetic_meta_json_paths_and_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw" / "sources"
            raw.mkdir(parents=True)
            (raw / "v.meta.json").write_text(
                json.dumps(
                    {
                        "video": "raw/sources/v.webm",
                        "thumbnail": "raw/assets/v/thumbnail.webp",
                        "captions": ["raw/sources/v.tr.vtt"],
                    }
                ),
                encoding="utf-8",
            )
            assets = root / "raw" / "assets" / "v"
            assets.mkdir(parents=True)
            (assets / "thumbnail.webp").write_bytes(b"x")
            (raw / "v.webm").write_bytes(b"x")
            (raw / "v.tr.vtt").write_text("WEBVTT\n", encoding="utf-8")
            vid = root / "derived" / "video" / "v"
            vid.mkdir(parents=True)
            for name in ("understanding.md", "meta.json", "transcript.json", "frames.json"):
                (vid / name).write_text("x", encoding="utf-8")

            patched = {
                "REPO_ROOT": root,
                "RAW_SOURCES_DIR": raw,
                "RAW_ASSETS_DIR": root / "raw" / "assets",
                "DERIVED_DIR": root / "derived",
            }
            original = {k: getattr(ingest_prepare, k) for k in patched}
            for k, v in patched.items():
                setattr(ingest_prepare, k, v)
            try:
                paths = ingest_prepare.video_provenance("v")
            finally:
                for k, v in original.items():
                    setattr(ingest_prepare, k, v)

            self.assertIn("raw/sources/v.webm", paths)
            self.assertIn("raw/assets/v/thumbnail.webp", paths)
            self.assertIn("raw/sources/v.tr.vtt", paths)
            self.assertIn("derived/video/v/frames.json", paths)
            self.assertEqual(len(paths), len(set(paths)))
            self.assertEqual(paths, sorted(paths))

    def test_provenance_vtt_glob_fallback_and_png_thumbnail_in_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw" / "sources"
            raw.mkdir(parents=True)
            (raw / "v.webm").write_bytes(b"x")
            (raw / "v.tr.vtt").write_text("WEBVTT\n", encoding="utf-8")
            assets = root / "raw" / "assets" / "v"
            assets.mkdir(parents=True)
            (assets / "thumbnail.png").write_bytes(b"x")
            vid = root / "derived" / "video" / "v"
            vid.mkdir(parents=True)
            und = vid / "understanding.md"
            und.write_text("# Demo Video\n", encoding="utf-8")
            (vid / "meta.json").write_text("{}", encoding="utf-8")

            patched = {
                "REPO_ROOT": root,
                "RAW_SOURCES_DIR": raw,
                "RAW_ASSETS_DIR": root / "raw" / "assets",
                "DERIVED_DIR": root / "derived",
                "STAGING_DIR": root / "derived" / ".staging",
            }
            original = {k: getattr(ingest_prepare, k) for k in patched}
            orig_shortlist = ingest_prepare.qmd_shortlist
            for k, v in patched.items():
                setattr(ingest_prepare, k, v)
            ingest_prepare.qmd_shortlist = lambda query, limit=12: "_stub_"
            try:
                paths = ingest_prepare.video_provenance("v")
                brief = ingest_prepare.write_brief("v", "video", "https://example.com", "https://example.com", und, paths, [])
                brief_text = brief.read_text(encoding="utf-8")
            finally:
                ingest_prepare.qmd_shortlist = orig_shortlist
                for k, v in original.items():
                    setattr(ingest_prepare, k, v)

            self.assertIn("raw/sources/v.webm", paths)
            self.assertIn("raw/sources/v.tr.vtt", paths)
            self.assertIn("raw/assets/v/thumbnail.png", paths)
            self.assertIn("--add raw/assets/v/thumbnail.png", brief_text)
            self.assertIn("--add raw/sources/v.tr.vtt", brief_text)

    def test_channel_note_reads_profile_from_meta(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp)
            (vid / "meta.json").write_text(
                json.dumps(
                    {
                        "channel_profile": {
                            "id": "example-channel",
                            "path": "scripts/channels/example.yaml",
                            "host": "Example Host",
                            "host_role": "off-screen host",
                            "recurring_guests": ["Example Guest"],
                            "language": "en",
                        }
                    }
                ),
                encoding="utf-8",
            )
            notes = ingest_prepare.video_channel_note(vid)
            self.assertEqual(len(notes), 1)
            self.assertIn("example-channel", notes[0])
            self.assertIn("Example Host", notes[0])
            self.assertIn("Example Guest", notes[0])

    def test_channel_note_empty_without_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = Path(tmp)
            (vid / "meta.json").write_text(json.dumps({"models": {}}), encoding="utf-8")
            self.assertEqual(ingest_prepare.video_channel_note(vid), [])
            self.assertEqual(ingest_prepare.video_channel_note(Path(tmp) / "missing"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
