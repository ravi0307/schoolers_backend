"""Regression tests for barter upload body limits and byte validation."""
import asyncio
import sys
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import ANY, AsyncMock, MagicMock, patch, sentinel

from PIL import Image

from common.config import settings
from common.exceptions import AppError
from common.storage import MAX_IMAGE_PIXELS
from services.barter_service.uploads import (
    UPLOAD_BODY_LIMIT_BYTES,
    validate_image_bytes,
)

ROOT = Path(__file__).resolve().parents[1]
SERVICE_DIR = ROOT / "services" / "barter_service"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))
import gateway.main as gateway_main  # noqa: E402
import main as barter_main  # noqa: E402  (needs the service directory on sys.path)
import router as barter_router  # noqa: E402

def _rendered_image(image_format: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (2, 2), "green").save(buffer, format=image_format)
    return buffer.getvalue()


VALID_IMAGES = {
    "image/jpeg": _rendered_image("JPEG"),
    "image/png": _rendered_image("PNG"),
    "image/gif": _rendered_image("GIF"),
    "image/webp": _rendered_image("WEBP"),
}
PNG_BYTES = VALID_IMAGES["image/png"]


class UploadValidationTests(unittest.TestCase):
    def test_real_image_structures_are_accepted(self):
        for content_type, data in VALID_IMAGES.items():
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

    def test_truncated_raster_images_are_rejected(self):
        cases = [
            ("image/png", PNG_BYTES[:20]),
            ("image/png", PNG_BYTES[:-12]),
            ("image/jpeg", b"\xff\xd8\xff\xe0JFIF"),
            ("image/gif", b"GIF89a\x01\x00\x01\x00"),
            ("image/webp", b"RIFF\x04\x00\x00\x00WEBP"),
        ]
        for content_type, data in cases:
            with self.subTest(content_type=content_type):
                with self.assertRaises(AppError):
                    validate_image_bytes(content_type, data)

    def test_utf16_svg_doctype_is_rejected(self):
        svg = '<!DOCTYPE svg [<!ENTITY x "boom">]><svg>&x;</svg>'
        for encoding in ("utf-16", "utf-16-le", "utf-16-be"):
            with self.subTest(encoding=encoding):
                with self.assertRaises(AppError):
                    validate_image_bytes("image/svg+xml", svg.encode(encoding))

    def test_pixel_bomb_dimensions_are_rejected_before_loading_pixels(self):
        fake_image = MagicMock()
        fake_image.__enter__.return_value = fake_image
        fake_image.format = "PNG"
        fake_image.size = (1, MAX_IMAGE_PIXELS + 1)
        fake_image.load.side_effect = AssertionError("pixels were decoded")
        with patch(
            "services.barter_service.uploads.Image.open", return_value=fake_image
        ):
            with self.assertRaisesRegex(AppError, "dimensions are too large"):
                validate_image_bytes("image/png", PNG_BYTES)
        fake_image.load.assert_not_called()

    def test_markers_without_a_decodable_jpeg_frame_are_rejected(self):
        # SOI + SOF + EOI alone are not a JPEG; a decoder must reject them.
        with self.assertRaises(AppError):
            validate_image_bytes("image/jpeg", b"\xff\xd8\xff\xc0\xff\xd9")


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


class FakeUpload:
    """Minimal UploadFile shape for the route-level batch test."""

    def __init__(self, data, content_type):
        self._data = data
        self.content_type = content_type
        self.size = len(data)
        self.headers = {}

    async def read(self, size=-1):
        chunk = self._data[:size] if size and size > 0 else self._data
        self._data = self._data[len(chunk):]
        return chunk


class UploadRouteBatchTests(unittest.TestCase):
    def _persist_in_thread(self, work):
        return work()

    def test_route_reads_the_full_batch_before_one_persistence_call(self):
        captured = {}

        def save_images(db, school_id, user, files):
            captured["db"] = db
            captured["files"] = files
            return []

        files = [
            FakeUpload(VALID_IMAGES["image/png"], "image/png"),
            FakeUpload(PNG_BYTES[:20], "image/png"),
        ]
        sessions = MagicMock()
        sessions.__enter__.return_value = sentinel.worker_db
        with patch.object(barter_router, "SessionLocal", return_value=sessions), \
             patch.object(barter_router, "run_in_threadpool",
                          side_effect=self._persist_in_thread), \
             patch.object(
                 barter_router.repo, "save_images", side_effect=save_images
             ) as persist:
            asyncio.run(barter_router.upload_images(
                files=files, parent_scope=(1, object()),
            ))

        # One transaction for the whole HTTP batch, never one commit per file.
        persist.assert_called_once_with(
            sentinel.worker_db, 1, ANY, captured["files"]
        )
        sessions.__enter__.assert_called_once_with()
        sessions.__exit__.assert_called_once_with(None, None, None)
        self.assertEqual(len(captured["files"]), 2)
        # The real repository validator rejects the second item before writing.
        with self.assertRaises(AppError):
            validate_image_bytes(
                captured["files"][1]["content_type"], captured["files"][1]["data"]
            )

    def test_route_rejects_oversized_second_file_before_persistence(self):
        oversized = FakeUpload(b"x", "image/png")
        oversized.size = settings.UPLOAD_MAX_BYTES + 1
        with patch.object(barter_router, "SessionLocal") as sessions, \
             patch.object(barter_router, "run_in_threadpool",
                          side_effect=self._persist_in_thread), \
             patch.object(barter_router.repo, "save_images") as persist:
            with self.assertRaises(AppError):
                asyncio.run(barter_router.upload_images(
                    files=[
                        FakeUpload(VALID_IMAGES["image/png"], "image/png"),
                        oversized,
                    ],
                    parent_scope=(1, object()),
                ))
        persist.assert_not_called()
        sessions.assert_not_called()


class GatewayUploadBodyLimitTests(unittest.TestCase):
    """The public gateway must cap uploads before request.body() buffers them."""

    def setUp(self):
        self.scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/barter/images",
            "raw_path": b"/api/v1/barter/images",
            "root_path": "",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        }

    @staticmethod
    async def _chunks(*chunks):
        for chunk in chunks:
            yield {"type": "http.request", "body": chunk, "more_body": True}
        yield {"type": "http.request", "body": b"", "more_body": False}

    def _run_app(self, chunks, headers=(), max_bytes=1024,
                 path="/api/v1/barter/images"):
        middleware = next(
            entry for entry in gateway_main.app.user_middleware
            if entry.cls is gateway_main.UploadBodyLimitMiddleware
        )
        old_middleware_limit = middleware.kwargs.get("max_bytes")
        old_route_limit = gateway_main.UPLOAD_BODY_LIMIT_BYTES
        middleware.kwargs["max_bytes"] = max_bytes
        gateway_main.UPLOAD_BODY_LIMIT_BYTES = max_bytes
        gateway_main.app.middleware_stack = None

        scope = dict(self.scope)
        scope["path"] = path
        scope["raw_path"] = path.encode()
        scope["headers"] = list(headers)
        messages = []
        source = self._chunks(*chunks).__aiter__()

        async def receive():
            return await source.__anext__()

        async def send(message):
            messages.append(message)

        try:
            with patch.object(
                gateway_main.client, "request", new_callable=AsyncMock
            ) as upstream:
                upstream.return_value.status_code = 200
                upstream.return_value.content = b""
                upstream.return_value.headers = {}
                asyncio.run(gateway_main.app(scope, receive, send))
        finally:
            middleware.kwargs["max_bytes"] = old_middleware_limit
            gateway_main.UPLOAD_BODY_LIMIT_BYTES = old_route_limit
            gateway_main.app.middleware_stack = None
        return messages, upstream

    def test_gateway_caps_every_proxied_path(self):
        entry = next(
            entry for entry in gateway_main.app.user_middleware
            if entry.cls is gateway_main.UploadBodyLimitMiddleware
        )
        # Build the middleware the way Starlette will, so the effective
        # configuration includes any constructor defaults. The shared default
        # suffix is "/images"; the gateway must explicitly opt out of it.
        self.assertEqual(entry.kwargs.get("path_suffix"), "")
        middleware = entry.cls(app=object(), **entry.kwargs)
        for path in (
            "/api/v1/barter/images",
            "/api/v1/barter/images/",
            "/api/v1/parent/conversations",
            "/api/v1/auth/login",
        ):
            with self.subTest(path=path):
                self.assertTrue(middleware._applies({
                    "type": "http", "method": "POST", "path": path,
                }))

    def test_oversized_streamed_upload_without_content_length_is_rejected(self):
        messages, upstream = self._run_app([b"x" * 600, b"x" * 600])
        self.assertEqual(messages[0]["status"], 413)
        self.assertIn(b"too large", messages[1]["body"])
        upstream.assert_not_called()

    def test_oversized_trailing_slash_upload_is_rejected_before_upstream(self):
        messages, upstream = self._run_app(
            [b"x" * 600, b"x" * 600],
            path="/api/v1/barter/images/",
        )
        self.assertEqual(messages[0]["status"], 413)
        upstream.assert_not_called()

    def test_oversized_streamed_non_upload_path_is_rejected_before_upstream(self):
        messages, upstream = self._run_app(
            [b"x" * 600, b"x" * 600],
            path="/api/v1/parent/conversations",
        )
        self.assertEqual(messages[0]["status"], 413)
        upstream.assert_not_called()

    def test_declared_oversized_upload_is_rejected_before_streaming(self):
        messages, upstream = self._run_app(
            [b"x"], headers=[(b"content-length", b"1025")]
        )
        self.assertEqual(messages[0]["status"], 413)
        upstream.assert_not_called()

    def test_at_limit_upload_is_forwarded(self):
        messages, upstream = self._run_app([b"x" * 1024])
        self.assertEqual(messages[0]["status"], 200)
        upstream.assert_called_once()


if __name__ == "__main__":
    unittest.main()
