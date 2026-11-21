"""
Schoolers Leave Service — standalone microservice.
Reads all configuration from the single shared common/.env via common.config.
"""
from fastapi import FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from common.config import settings
from common.exception_handlers import register_exception_handlers

from router import router


class UploadBodyLimitMiddleware:
    """ASGI middleware to limit total request body size.

    Counts bytes actually received during streaming to handle both Content-Length
    and chunked transfer encoding. Enforces the limit before multipart parsing
    so oversized bodies are rejected without filling temporary storage.
    """

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        total_received = 0
        body_limit_exceeded = False

        async def limited_receive():
            nonlocal total_received, body_limit_exceeded
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                total_received += len(body)
                if total_received > self.max_bytes:
                    body_limit_exceeded = True
                    # Return an empty body to signal end of request
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        # Buffer the response so we can replace it if limit exceeded
        response_started = False
        response_status = 200
        response_headers = []
        response_body_chunks = []

        async def buffering_send(message):
            nonlocal response_started, response_status, response_headers, body_limit_exceeded
            if message["type"] == "http.response.start":
                response_started = True
                response_status = message["status"]
                response_headers = message.get("headers", [])
                # Don't send yet, buffer it
                return
            if message["type"] == "http.response.body":
                response_body_chunks.append(message.get("body", b""))
                # Don't send yet, buffer it
                return

        try:
            await self.app(scope, limited_receive, buffering_send)
        except Exception:
            pass  # We'll handle response below

        if body_limit_exceeded:
            import json
            error_body = json.dumps(
                {"detail": f"Request body too large. Maximum {self.max_bytes} bytes allowed."}
            ).encode()
            await send({
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"application/json")],
            })
            await send({
                "type": "http.response.body",
                "body": error_body,
            })
        else:
            # Send the original response
            if response_started:
                await send({
                    "type": "http.response.start",
                    "status": response_status,
                    "headers": response_headers,
                })
                for chunk in response_body_chunks:
                    await send({
                        "type": "http.response.body",
                        "body": chunk,
                    })


app = FastAPI(title="Schoolers Leave Service", debug=settings.DEBUG)
app.add_middleware(GZipMiddleware, minimum_size=500)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Limit total request body to UPLOAD_MAX_BYTES + overhead for multipart boundaries
app.add_middleware(UploadBodyLimitMiddleware, max_bytes=settings.UPLOAD_MAX_BYTES + 1024)


register_exception_handlers(app)

@app.get("/health")
def health():
    return {"status": "ok", "service": "Schoolers Leave Service", "env": settings.ENV}


API_PREFIX = "/api/v1"
app.include_router(router, prefix=API_PREFIX)
