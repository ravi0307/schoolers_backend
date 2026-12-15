"""Schoolers Billing Service."""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from common.config import settings
from common.exception_handlers import register_exception_handlers
from router import router

app = FastAPI(title="Schoolers Billing Service", debug=settings.DEBUG)
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ORIGINS,
                   allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
register_exception_handlers(app)


@app.get("/health")
def health():
    return {"status": "ok", "service": "Schoolers Billing Service", "env": settings.ENV}


app.include_router(router, prefix="/api/v1")
