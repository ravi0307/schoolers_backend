"""
Schoolers API Gateway.

The single public entry point — same host:port the frontend has always
pointed at (see common/config.py GATEWAY_PORT). Every request under
/api/v1/* is forwarded to the owning microservice based on its first path
segment, using the SERVICE_HOSTS registry in the shared common config.
The frontend needs ZERO changes to work against the microservices split.
"""
import json

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from common.body_limits import UPLOAD_BODY_LIMIT_BYTES, UploadBodyLimitMiddleware
from common.config import settings
from gateway.proxy_headers import forward_headers_from, response_headers_from

app = FastAPI(title="Schoolers API Gateway", debug=settings.DEBUG)

# Add the upload limiter first and CORS second: Starlette applies the most
# recently added middleware outermost, so CORS wraps the limiter and decorates
# its 413 responses for browser clients.
app.add_middleware(
    UploadBodyLimitMiddleware,
    max_bytes=UPLOAD_BODY_LIMIT_BYTES,
    path_suffix="",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# First path segment (after /api/v1/) -> service registry key.
# Most services own a segment matching their module name; a few modules
# expose routes under different top-level names, so those are mapped
# explicitly below (verified against each service's actual router prefix).
ROUTE_MAP = {
    "auth": "auth",
    "schools": "schools",
    "classes": "academics",
    "subjects": "academics",
    "periods": "academics",
    "holidays": "academics",
    "academic-years": "academics",
    "academic-periods": "academics",
    "academic-events": "academics",
    "examination-types": "academics",
    "grade-scales": "academics",
    "grade-levels": "academics",
    "examinations": "academics",
    "sessions": "academics",
    "teachers": "people",
    # Singular /api/v1/teacher/* routes are JWT-scoped self-service endpoints
    # (e.g. teacher/me/students) owned by the people service.
    "teacher": "people",
    # Class-teacher responsibilities and per-teacher permission grants are
    # people-service modules whose segments don't match their module name.
    "teacher-responsibilities": "people",
    "teacher-permissions": "people",
    "staff": "people",
    "parents": "people",
    "students": "people",
    "promotions": "people",
    "promotion": "academics",
    "attendance": "attendance",
    "marks": "marks",
    "results": "marks",
    "timetable": "timetable",
    "routes": "transport",
    "trips": "transport",
    "vehicles": "transport",
    "pilots": "transport",
    "leave": "leave",
    "broadcasts": "communication",
    # Parent Portal Communication lives in the communication service. All
    # /api/v1/parent/* routes are parent-inbox scoped; the people service owns
    # the separate plural /api/v1/parents/* directory endpoints.
    "parent": "communication",
    "media": "media",
    "resources": "media",
    "barter": "barter",
    "activities": "activities",
    "website": "website",
    "public": "website",       # /api/v1/public/sites/{id}
    "notifications": "notifications",
    # Teacher inbox endpoints live beside broadcasts in the communication
    # service (module-specific writes, no event bus).
    "teacher-notifications": "communication",
    "reports": "reports",
    "accounts": "accounts",
    "support": "support",
    "billing": "billing",
}

# Service-to-service calls must use the Compose network directly, not host
# proxy settings inherited by the container.
client = httpx.AsyncClient(timeout=30.0, trust_env=False)


def upstream_path(full_path: str, first_segment: str) -> str:
    if first_segment == "resources":
        # The resources router is mounted under the media service's
        # /api/v1/media prefix; keep the public /api/v1/resources contract.
        return f"media/{full_path}"
    return f"routes/{full_path}" if first_segment in {"vehicles", "pilots"} else full_path


def _body_too_large_response() -> Response:
    return Response(
        content=json.dumps({
            "detail": (
                f"Request body too large. Maximum {UPLOAD_BODY_LIMIT_BYTES} bytes allowed."
            )
        }),
        status_code=413,
        media_type="application/json",
    )


@app.get("/health")
async def health():
    return {"status": "ok", "service": "Schoolers API Gateway", "env": settings.ENV}


@app.get("/health/services")
async def health_services():
    """Pings every registered service's own /health — useful to see which
    services are up without hitting each port individually."""
    results = {}
    for name, base_url in settings.SERVICE_HOSTS.items():
        try:
            r = await client.get(f"{base_url}/health", timeout=3.0)
            results[name] = {"status": "up", "detail": r.json()}
        except Exception as exc:
            results[name] = {"status": "down", "detail": str(exc)}
    return results


@app.api_route("/api/v1/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def proxy(full_path: str, request: Request):
    first_segment = full_path.split("/", 1)[0]
    service_key = ROUTE_MAP.get(first_segment)

    if not service_key:
        return Response(
            content=f'{{"detail":"No service registered for path segment \'{first_segment}\'"}}',
            status_code=404,
            media_type="application/json",
        )

    target_base = settings.SERVICE_HOSTS[service_key]
    target_url = f"{target_base}/api/v1/{upstream_path(full_path, first_segment)}"

    # For POST/PUT/PATCH the middleware already produced a bounded, cached
    # body. Reuse it instead of accumulating a second bytearray; for the other
    # methods bound the stream here so no route can buffer an unbounded body.
    if request.method in ("POST", "PUT", "PATCH"):
        body = await request.body()
    else:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > UPLOAD_BODY_LIMIT_BYTES:
                return _body_too_large_response()
        body = bytes(body)
    if len(body) > UPLOAD_BODY_LIMIT_BYTES:
        return _body_too_large_response()
    forward_headers = forward_headers_from(request.headers)

    try:
        upstream = await client.request(
            request.method,
            target_url,
            params=request.query_params,
            headers=forward_headers,
            content=body,
        )
    except httpx.ConnectError:
        return Response(
            content=f'{{"detail":"Service \'{service_key}\' is unreachable"}}',
            status_code=503,
            media_type="application/json",
        )

    response_headers = response_headers_from(upstream.headers)
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=response_headers,
        media_type=upstream.headers.get("content-type"),
    )
