#!/usr/bin/env python3
"""Unit tests for model endpoint normalization, detection, and cross-platform setup.

Run from the repo root::

    .venv/bin/python scripts/tests/test_endpoints.py
    .venv/bin/python -m unittest discover -s scripts/tests -v

Uses only stdlib ``unittest`` + ``http.server`` (no network calls).
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import init_wiki  # noqa: E402
import video_rip  # noqa: E402
import wiki_common  # noqa: E402

try:
    import pdfrip  # noqa: E402
except ImportError:  # pragma: no cover - optional when requirements-pdf.txt not installed
    pdfrip = None  # type: ignore[assignment]

# 1x1 transparent PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class _MockServer:
    """Tiny local HTTP server that records requests and serves JSON responses."""

    def __init__(self, routes: dict[str, tuple[int, dict]]):
        self.routes = routes
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                status, payload = outer.routes.get(self.path, (404, {"error": f"unexpected path: {self.path}"}))
                encoded = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:
                self._handle()

            def do_POST(self) -> None:
                self._handle()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_MockServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=2)


class ApiUrlTests(unittest.TestCase):
    def test_joins_without_doubling_v1(self) -> None:
        cases = [
            ("http://127.0.0.1:11234", "/v1/models", "http://127.0.0.1:11234/v1/models"),
            ("http://127.0.0.1:11434/v1", "/v1/models", "http://127.0.0.1:11434/v1/models"),
            ("http://127.0.0.1:1234/v1/", "/v1/chat/completions", "http://127.0.0.1:1234/v1/chat/completions"),
            ("https://api.openai.com/v1", "/v1/chat/completions", "https://api.openai.com/v1/chat/completions"),
            ("https://openrouter.ai/api/v1", "/v1/models", "https://openrouter.ai/api/v1/models"),
            ("http://127.0.0.1:11234", "/health", "http://127.0.0.1:11234/health"),
        ]
        for base, path, expected in cases:
            self.assertEqual(wiki_common.openai_api_url(base, path), expected)
            self.assertEqual(init_wiki._api_url(base, path), expected)


class ResolveEndpointTests(unittest.TestCase):
    def test_loopback_does_not_leak_openai_api_key_unless_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.local.toml"
            cfg.write_text('[server]\nbase_url = "http://127.0.0.1:11434/v1"\n', encoding="utf-8")
            with (
                mock.patch.object(wiki_common, "MODELS_LOCAL_PATH", cfg),
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret"}, clear=True),
            ):
                base, key = wiki_common.resolve_vision_endpoint()
        self.assertEqual(base, "http://127.0.0.1:11434/v1")
        self.assertIsNone(key)

    def test_non_loopback_or_explicit_api_key_env_reads_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "models.local.toml"
            cfg.write_text('[server]\nbase_url = "https://api.openai.com/v1"\n', encoding="utf-8")
            with (
                mock.patch.object(wiki_common, "MODELS_LOCAL_PATH", cfg),
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-secret"}, clear=True),
            ):
                base, key = wiki_common.resolve_vision_endpoint()
        self.assertEqual(base, "https://api.openai.com/v1")
        self.assertEqual(key, "sk-secret")

    def test_openai_base_url_env_reads_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.toml"
            with (
                mock.patch.object(wiki_common, "MODELS_LOCAL_PATH", missing),
                mock.patch.dict(
                    os.environ,
                    {"OPENAI_BASE_URL": "http://127.0.0.1:9999/v1", "OPENAI_API_KEY": "sk-local"},
                    clear=True,
                ),
            ):
                base, key = wiki_common.resolve_vision_endpoint()
        self.assertEqual(base, "http://127.0.0.1:9999/v1")
        self.assertEqual(key, "sk-local")


class InitWikiTests(unittest.TestCase):
    def test_detect_ollama_with_v1_and_no_key_leak(self) -> None:
        routes = {"/v1/models": (200, {"data": [{"id": "llava:latest"}]})}
        with _MockServer(routes) as srv:
            candidates = [("ollama", f"{srv.base_url}/v1")]
            with (
                mock.patch.object(init_wiki, "DETECT_CANDIDATES", candidates),
                mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-should-not-send"}, clear=True),
            ):
                found = init_wiki.detect_server()
            self.assertIsNotNone(found)
            label, base, vision, key = found  # type: ignore[misc]
            self.assertEqual(label, "ollama")
            self.assertEqual(base, f"{srv.base_url}/v1")
            self.assertEqual(vision, "")
            self.assertIsNone(key)
            self.assertEqual(len(srv.requests), 1)
            self.assertEqual(srv.requests[0]["path"], "/v1/models")
            self.assertIsNone(srv.requests[0]["auth"])

    def test_detect_openai_base_url_sends_bearer_without_doubling_v1(self) -> None:
        routes = {"/v1/models": (200, {"data": [{"id": "gpt-4o"}]})}
        with _MockServer(routes) as srv:
            with (
                mock.patch.object(init_wiki, "DETECT_CANDIDATES", []),
                mock.patch.dict(
                    os.environ,
                    {"OPENAI_BASE_URL": f"{srv.base_url}/v1", "OPENAI_API_KEY": "sk-test"},
                    clear=True,
                ),
            ):
                found = init_wiki.detect_server()
            self.assertIsNotNone(found)
            label, base, _, key = found  # type: ignore[misc]
            self.assertEqual(label, "openai-compatible")
            self.assertEqual(base, f"{srv.base_url}/v1")
            self.assertEqual(key, "sk-test")
            self.assertEqual(srv.requests[0]["path"], "/v1/models")
            self.assertEqual(srv.requests[0]["auth"], "Bearer sk-test")

    def test_detect_mlx_serve_picks_ready_vision_model(self) -> None:
        routes = {
            "/v1/models": (
                200,
                {
                    "data": [
                        {"id": "text-only", "capabilities": ["chat"], "state": "ready"},
                        {
                            "id": "vision-model",
                            "capabilities": ["chat", "vision"],
                            "input_modalities": ["text", "image"],
                            "state": "ready",
                        },
                    ]
                },
            )
        }
        with _MockServer(routes) as srv:
            with (
                mock.patch.object(init_wiki, "DETECT_CANDIDATES", [("mlx-serve", srv.base_url)]),
                mock.patch.dict(os.environ, {}, clear=True),
            ):
                found = init_wiki.detect_server()
            self.assertEqual(found, ("mlx-serve", srv.base_url, "vision-model", None))

    def test_selected_requirements_skips_video_off_apple_silicon(self) -> None:
        extras_linux, warns_linux = init_wiki.selected_requirements(install_all=True, apple_silicon=False)
        self.assertEqual(extras_linux, ["requirements-webrip.txt", "requirements-pdf.txt"])
        self.assertTrue(any("requirements-video.txt" in w for w in warns_linux))

        extras_mac, warns_mac = init_wiki.selected_requirements(install_all=True, apple_silicon=True)
        self.assertEqual(
            extras_mac,
            ["requirements-webrip.txt", "requirements-pdf.txt", "requirements-video.txt"],
        )
        self.assertEqual(warns_mac, [])

        extras_explicit, warns_explicit = init_wiki.selected_requirements(
            with_video=True, apple_silicon=False
        )
        self.assertEqual(extras_explicit, ["requirements-video.txt"])
        self.assertEqual(len(warns_explicit), 1)


@unittest.skipIf(pdfrip is None, "pdfrip dependencies not installed")
class PdfRipEndpointTests(unittest.TestCase):
    def test_transcribe_against_v1_endpoint_omits_reasoning_effort_by_default(self) -> None:
        routes = {
            "/v1/models": (200, {"data": [{"id": "gpt-4o"}]}),
            "/v1/chat/completions": (
                200,
                {"choices": [{"message": {"content": "# Page Heading\n\n$E = mc^2$"}}]},
            ),
        }
        with _MockServer(routes) as srv, tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "page-001.png"
            img.write_bytes(TINY_PNG)
            # Even when models.local.toml points at another model, use_configured=False queries the server.
            with mock.patch.object(
                pdfrip,
                "load_models_local",
                return_value={"vision": {"model": "local-only-model"}},
            ):
                picked = pdfrip.pick_vision_model(f"{srv.base_url}/v1", "sk-key", use_configured=False)
            self.assertEqual(picked, "gpt-4o")

            out = pdfrip.transcribe_page(
                f"{srv.base_url}/v1",
                picked,
                img,
                prompt="Transcribe.",
                max_tokens=1024,
                api_key="sk-key",
            )
            self.assertIn("$E = mc^2$", out)

            self.assertEqual([r["path"] for r in srv.requests], ["/v1/models", "/v1/chat/completions"])
            self.assertEqual(srv.requests[1]["auth"], "Bearer sk-key")
            self.assertNotIn("reasoning_effort", srv.requests[1]["body"])

            # Explicit reasoning_effort IS forwarded when requested.
            pdfrip.transcribe_page(
                f"{srv.base_url}/v1",
                picked,
                img,
                prompt="Transcribe.",
                max_tokens=1024,
                api_key="sk-key",
                reasoning_effort="none",
            )
            self.assertEqual(srv.requests[2]["body"].get("reasoning_effort"), "none")


class VideoRipEndpointTests(unittest.TestCase):
    def test_mlx_base_url_falls_back_to_server_section(self) -> None:
        with (
            mock.patch.object(
                video_rip,
                "load_models_local",
                return_value={"server": {"base_url": "http://127.0.0.1:19999"}},
            ),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(video_rip._mlx_base_url(), "http://127.0.0.1:19999")

        with (
            mock.patch.object(
                video_rip,
                "load_models_local",
                return_value={
                    "server": {"base_url": "http://127.0.0.1:19999"},
                    "video": {"base_url": "http://127.0.0.1:18888"},
                },
            ),
            mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(video_rip._mlx_base_url(), "http://127.0.0.1:18888")

    def test_mlx_url_handles_v1_and_health(self) -> None:
        with mock.patch.object(video_rip, "MLX", "http://127.0.0.1:11234/v1"):
            self.assertEqual(video_rip._mlx_url("/v1/models"), "http://127.0.0.1:11234/v1/models")
            self.assertEqual(video_rip._mlx_url("/health"), "http://127.0.0.1:11234/health")


if __name__ == "__main__":
    unittest.main(verbosity=2)
