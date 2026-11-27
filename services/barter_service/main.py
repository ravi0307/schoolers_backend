"""
Schoolers Barter Service — standalone microservice.
Reads all configuration from the single shared common/.env via common.config.
"""
import json

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.cors import CORSMiddleware

from common.config import settings
from common.exception_handlers import register_exception_handlers

from router import router
from uploads import UPLOAD_BODY_LIMIT_BYTES


class UploadBodyLimitMiddleware:
    """Reject oversized barter upload bodies before multipart parsing.

    Starlette spools multipart parts while parsing the request, which happens
    before the route can apply its per-file limit. Counting the raw body here
    keeps a single oversized request from filling temporary storage.
    """

    def __init__(self, app, max_bytes: int = UPLOAD_BODY_LIMIT_BYTES):
        self.app = app
        self.max_bytes = max_bytes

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
        if (
            scope["type"] != "http"
            or scope["method"] not in ("POST", "PUT", "PATCH")
            or not scope["path"].endswith("/images")
        ):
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

        total_received = 0
        body_limit_exceeded = False

        async def limited_receive():
            nonlocal total_received, body_limit_exceeded
            message = await receive()
            if message["type"] == "http.request":
                total_received += len(message.get("body", b""))
                if total_received > self.max_bytes:
                    body_limit_exceeded = True
                    # Signal end of body so multipart parsing stops early.
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        response_started = False
        response_status = 200
        response_headers = []
        response_body_messages = []

        async def buffering_send(message):
            nonlocal response_started, response_status, response_headers
            if message["type"] == "http.response.start":
                response_started = True
                response_status = message["status"]
                response_headers = message.get("headers", [])
                return
            if message["type"] == "http.response.body":
                response_body_messages.append(message)

        try:
            await self.app(scope, limited_receive, buffering_send)
        except Exception:
            if not body_limit_exceeded:
                raise

        if body_limit_exceeded:
            await self._too_large(send)
        elif response_started:
            await send({
                "type": "http.response.start",
                "status": response_status,
                "headers": response_headers,
            })
            for message in response_body_messages:
                await send(message)


app = FastAPI(title="Schoolers Barter Service", debug=settings.DEBUG)
app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(UploadBodyLimitMiddleware, max_bytes=UPLOAD_BODY_LIMIT_BYTES)


register_exception_handlers(app)

@app.get("/health")
def health():
    return {"status": "ok", "service": "Schoolers Barter Service", "env": settings.ENV}


API_PREFIX = "/api/v1"
app.include_router(router, prefix=API_PREFIX)
