"""Regression tests for the ASGI upload body limiter.

The gateway buffers a rewriteable copy of a bounded body before proxying, so
the limiter must never hand a truncated body to the application, and it must
keep observing real disconnects after the replayed body has been consumed.
"""
import asyncio
import unittest

from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from common.body_limits import UploadBodyLimitMiddleware


def _scope(path="/upload", method="POST", headers=None):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "query_string": b"",
    }


def _receiver(messages):
    iterator = iter(messages)

    async def receive():
        return next(iterator)

    return receive


def _collector(sent):
    async def send(message):
        sent.append(message)

    return send


class UploadBodyLimitMiddlewareTests(unittest.TestCase):
    def test_partial_body_followed_by_disconnect_is_not_dispatched(self):
        called = []
        sent = []

        async def app(scope, receive, send):
            called.append(scope)

        middleware = UploadBodyLimitMiddleware(app, max_bytes=100, path_suffix="")
        asyncio.run(middleware(
            _scope(),
            _receiver([
                {"type": "http.request", "body": b"partial", "more_body": True},
                {"type": "http.disconnect"},
            ]),
            _collector(sent),
        ))

        self.assertEqual(called, [])
        self.assertEqual(sent, [])

    def test_full_body_is_replayed_once_then_receive_is_delegated(self):
        observed = []

        async def app(scope, receive, send):
            observed.append(await receive())
            observed.append(await receive())

        middleware = UploadBodyLimitMiddleware(app, max_bytes=100, path_suffix="")
        asyncio.run(middleware(
            _scope(),
            _receiver([
                {"type": "http.request", "body": b'{"ok":true}', "more_body": False},
                {"type": "http.disconnect"},
            ]),
            _collector([]),
        ))

        self.assertEqual(observed[0]["body"], b'{"ok":true}')
        self.assertFalse(observed[0]["more_body"])
        self.assertEqual(observed[1]["type"], "http.disconnect")

    def test_cors_wraps_the_limiter_when_added_last(self):
        # Starlette applies the most recently added middleware outermost, so
        # this order mirrors gateway.main and must decorate the limiter's 413.
        async def ok(request):
            return PlainTextResponse("ok")

        app = Starlette(routes=[Route("/upload", ok, methods=["POST"])])
        app.add_middleware(UploadBodyLimitMiddleware, max_bytes=4, path_suffix="")
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["https://parent.example"],
            allow_methods=["*"],
            allow_headers=["*"],
        )

        sent = []
        asyncio.run(app(
            _scope(headers=[(b"origin", b"https://parent.example")]),
            _receiver([
                {"type": "http.request", "body": b"too large", "more_body": False},
            ]),
            _collector(sent),
        ))

        start = next(message for message in sent if message["type"] == "http.response.start")
        self.assertEqual(start["status"], 413)
        headers = {key.decode(): value.decode() for key, value in start["headers"]}
        self.assertEqual(headers.get("access-control-allow-origin"), "https://parent.example")


if __name__ == "__main__":
    unittest.main()
