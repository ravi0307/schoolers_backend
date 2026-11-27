"""
Schoolers Barter Service — standalone microservice.
Reads all configuration from the single shared common/.env via common.config.
"""
from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.middleware.cors import CORSMiddleware

from common.body_limits import UPLOAD_BODY_LIMIT_BYTES, UploadBodyLimitMiddleware
from common.config import settings
from common.exception_handlers import register_exception_handlers

from router import router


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
