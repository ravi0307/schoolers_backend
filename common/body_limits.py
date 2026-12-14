"""Bounded request bodies for image-upload endpoints.

Starlette spools multipart parts while parsing, so the cap has to be applied
at the ASGI layer before a route calls ``request.body()``. The gateway and the
barter service share this middleware to enforce the same batch-sized limit;
oversized streamed requests are rejected without being buffered upstream.
"""
import json

from common.config import settings

MAX_UPLOADS_PER_REQUEST = 8
# Enough room for multipart boundaries and part headers for a full batch.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
UPLOAD_BODY_LIMIT_BYTES = (
    MAX_UPLOADS_PER_REQUEST * settings.UPLOAD_MAX_BYTES
    + MULTIPART_OVERHEAD_BYTES
)


class UploadBodyLimitMiddleware:
    """Reject oversized upload bodies before multipart parsing or proxying.

    ``path_prefix``/``path_suffix`` can scope the cap to specific routes; an
    empty suffix matches every path (the gateway uses this for all proxied
    bodies).
    """

    def __init__(
        self,
        app,
        max_bytes: int = UPLOAD_BODY_LIMIT_BYTES,
        path_prefix: str = "",
        path_suffix: str = "/images",
    ):
        self.app = app
        self.max_bytes = max_bytes
        self.path_prefix = path_prefix
        self.path_suffix = path_suffix

    def _applies(self, scope) -> bool:
        return (
            scope["type"] == "http"
            and scope["method"] in ("POST", "PUT", "PATCH")
            and scope["path"].startswith(self.path_prefix)
            and (not self.path_suffix or scope["path"].endswith(self.path_suffix))
        )

    async def _too_large(self, send):
        body = json.dumps({
            "detail": (
                f"Request body too large. Maximum {self.max_bytes} bytes allowed."
            )
        }).encode()
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if not self._applies(scope):
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                if int(declared) > self.max_bytes:
                    await self._too_large(send)
                    return
            except (TypeError, ValueError):
                pass

        # Buffer at most max_bytes + one chunk, then reject before the route
        # (and its request.body()/multipart parser) ever sees the body.
        body = bytearray()
        complete = False
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                # Never replay a partial body as a complete request. There is
                # no client left to answer, so stop without dispatching.
                return
            if message["type"] != "http.request":
                continue
            body.extend(message.get("body", b""))
            if len(body) > self.max_bytes:
                await self._too_large(send)
                return
            if not message.get("more_body", False):
                complete = True
                break

        if not complete:
            return

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            # Let the application observe later disconnects normally.
            return await receive()

        await self.app(scope, replay_receive, send)
