"""Regression tests for barter upload body limits and byte validation."""
import asyncio
import sys
import unittest
from pathlib import Path

from common.exceptions import AppError
from services.barter_service.uploads import (
    UPLOAD_BODY_LIMIT_BYTES,
    validate_image_bytes,
)

ROOT = Path(__file__).resolve().parents[1]
SERVICE_DIR = ROOT / "services" / "barter_service"
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
import main as barter_main  # noqa: E402  (needs the service directory on sys.path)


class UploadValidationTests(unittest.TestCase):
    def test_real_image_signatures_are_accepted(self):
        samples = {
            "image/jpeg": b"\xff\xd8\xff\xe0JFIF",
            "image/png": b"\x89PNG\r\n\x1a\nrest",
            "image/gif": b"GIF89a-rest",
            "image/webp": b"RIFF1234WEBP-rest",
        }
        for content_type, data in samples.items():
            with self.subTest(content_type=content_type):
                validate_image_bytes(content_type, data)

    def test_svg_is_parsed_as_svg_xml(self):
        validate_image_bytes(
            "image/svg+xml",
            b'<svg xmlns="http://www.w3.org/2000/svg"><circle r="1"/></svg>',
        )

    def test_declared_type_must_match_actual_bytes(self):
        cases = [
            ("image/png", b"plain text"),
            ("image/jpeg", b"\x89PNG\r\n\x1a\n"),
            ("image/webp", b"RIFF1234JPEG"),
            ("image/svg+xml", b"<html></html>"),
            ("image/svg+xml", b'<!DOCTYPE svg [<!ENTITY x "boom">]><svg>&x;</svg>'),
            ("application/octet-stream", b"\x89PNG\r\n\x1a\n"),
        ]
        for content_type, data in cases:
            with self.subTest(content_type=content_type, data=data[:12]):
                with self.assertRaises(AppError):
                    validate_image_bytes(content_type, data)


class UploadBodyLimitTests(unittest.TestCase):
    def setUp(self):
        self.middleware = barter_main.UploadBodyLimitMiddleware(None, max_bytes=1024)

    @staticmethod
    async def _fake_app(scope, receive, send):
        while True:
            message = await receive()
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 201, "headers": []})
        await send({"type": "http.response.body", "body": b"created"})

    @staticmethod
    async def _chunks(*chunks):
        for chunk in chunks:
            yield {"type": "http.request", "body": chunk, "more_body": True}
        yield {"type": "http.request", "body": b"", "more_body": False}

    def _run(self, *, chunks, headers=(), app=None):
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/barter/images",
            "headers": list(headers),
        }
        messages = []
        source = self._chunks(*chunks).__aiter__()

        async def receive():
            return await source.__anext__()

        async def send(message):
            messages.append(message)

        middleware = barter_main.UploadBodyLimitMiddleware(
            app or self._fake_app, max_bytes=1024
        )
        asyncio.run(middleware(scope, receive, send))
        return messages

    def test_declared_oversized_body_is_rejected_before_parsing(self):
        messages = self._run(
            chunks=[b"x"],
            headers=[(b"content-length", b"1025")],
        )
        self.assertEqual(messages[0]["status"], 413)
        self.assertIn(b"too large", messages[1]["body"])

    def test_streamed_oversized_body_is_rejected(self):
        messages = self._run(
            chunks=[b"x" * 600, b"x" * 600],
        )
        self.assertEqual(messages[0]["status"], 413)

    def test_body_at_limit_is_passed_through(self):
        messages = self._run(chunks=[b"x" * 1024])
        self.assertEqual(messages[0]["status"], 201)
        self.assertEqual(messages[1]["body"], b"created")

    def test_non_upload_paths_are_not_limited(self):
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/barter/listings",
            "headers": [(b"content-length", b"999999")],
        }
        messages = []

        async def send(message):
            messages.append(message)

        middleware = barter_main.UploadBodyLimitMiddleware(
            self._fake_app, max_bytes=1024
        )
        asyncio.run(middleware(scope, self._chunks(b"x").__aiter__().__anext__, send))
        self.assertEqual(messages[0]["status"], 201)

    def test_batch_limit_covers_eight_files(self):
        from common.config import settings

        self.assertEqual(
            UPLOAD_BODY_LIMIT_BYTES,
            8 * settings.UPLOAD_MAX_BYTES + 64 * 1024,
        )


class ComposeIsolationTests(unittest.TestCase):
    def test_barter_app_registers_the_upload_body_limit(self):
        self.assertTrue(
            any(
                middleware.cls is barter_main.UploadBodyLimitMiddleware
                for middleware in barter_main.app.user_middleware
            )
        )

    def test_barter_media_is_not_mounted_from_schools_upload_root(self):
        source = (ROOT / "docker-compose.override.yml").read_text(encoding="utf-8")
        barter_block = source.split("  barter_service:", 1)[1].split(
            "\n  activities_service:", 1
        )[0]
        self.assertNotIn(
            "/Users/ravi/Desktop/schoolers/images:/srv/barter-media", barter_block
        )
        self.assertIn("barter-media:/srv/barter-media", barter_block)


if __name__ == "__main__":
    unittest.main()
