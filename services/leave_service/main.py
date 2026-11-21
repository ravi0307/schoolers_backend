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
    """Limit total request body size for multipart upload endpoints."""

    def __init__(self, app, max_bytes: int):
        super().__init__(app)
        self.max_bytes = max_bytes

    async def dispatch(self, request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    length = int(content_length)
                    if length > self.max_bytes:
                        return JSONResponse(
                            status_code=413,
                            content={"detail": f"Request body too large. Maximum {self.max_bytes} bytes allowed."},
                        )
                except ValueError:
                    pass
        return await call_next(request)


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
