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


class UploadBodyLimitMiddleware(BaseHTTPMiddleware):
    """Limit total request body size for multipart upload endpoints.

    Counts bytes actually received during streaming to handle both Content-Length
    and chunked transfer encoding. Enforces the limit before multipart parsing
    so oversized bodies are rejected without filling temporary storage.
    """

    def __init__(self, app, max_bytes: int):
        super().__init__(app)
        self.max_bytes = max_bytes

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            # Wrap the request stream to count bytes as they are received
            body_iterator = request.stream()
            total_received = 0

            async def limited_body():
                nonlocal total_received
                async for chunk in body_iterator:
                    total_received += len(chunk)
                    if total_received > self.max_bytes:
                        raise ValueError("Request body too large")
                    yield chunk

            request._stream = limited_body()

        try:
            return await call_next(request)
        except ValueError as exc:
            if "Request body too large" in str(exc):
                return JSONResponse(
                    status_code=413,
                    content={"detail": f"Request body too large. Maximum {self.max_bytes} bytes allowed."},
                )
            raise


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
