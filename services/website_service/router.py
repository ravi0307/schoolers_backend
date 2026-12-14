import re
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from common.config import settings
from common.database import get_db
from common.dependencies import CurrentUser, require_feature, require_role
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.storage import (
    ALLOWED_IMAGE_TYPES,
    get_upload_dir,
    media_type_for_filename,
)
import repository as repo
from schemas import (
    PublishedWebsite,
    WebsiteBuilderContent,
    WebsiteBuilderState,
    WebsiteQueryCreate,
    WebsiteQueryRead,
    WebsiteQueryResponseRequest,
    WebsiteVersionList,
    WebsiteVersionRead,
)

router = APIRouter(prefix="/website", tags=["website-builder"])
public_router = APIRouter(prefix="/public/sites", tags=["public-website"])

WEBSITE_IMAGE_TYPES = {
    "image/jpeg": b"\xff\xd8\xff",
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": b"RIFF",
}
WEBSITE_ASSET_NAME = re.compile(r"website_\d+_\d{8}_\d{6}_\d+\.(?:jpg|png|gif|webp)")
WEBSITE_ASSET_DIR = "website-assets"


def _website_asset_dir() -> Path:
    """Directory holding images uploaded from the website builder.

    Builder images are referenced by the public site, so they live outside the
    per-school category layout and are served by filename only. The school id is
    embedded in the filename for traceability and collision safety.
    """
    directory = get_upload_dir() / WEBSITE_ASSET_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _site_state(site) -> WebsiteBuilderState:
    return WebsiteBuilderState(
        draft=site.draft if site else None,
        published=site.published if site else None,
        updated_at=site.modified_at if site else None,
        published_at=site.published_at if site else None,
    )


def _published_response(site) -> PublishedWebsite:
    content = site.published
    return PublishedWebsite(
        school_id=site.school_id,
        school_name=content["school_name"],
        canvas_size=content["canvas_size"],
        canvas_background=content.get("canvas_background", "#ffffff"),
        settings=content.get("settings", {}),
        nodes=content["nodes"],
        testimonials=content["testimonials"],
        published_at=site.published_at,
    )


@router.get("/builder", response_model=WebsiteBuilderState)
def get_builder(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return _site_state(repo.get_site(db, school_id))


@router.put("/builder/draft", response_model=WebsiteBuilderState)
def save_builder_draft(
    payload: WebsiteBuilderContent,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    content = payload.as_json()
    if len(str(content).encode("utf-8")) > 1_000_000:
        raise AppError("Website content must be 1 MB or smaller")
    return _site_state(repo.save_draft(db, school_id, content))


@router.post("/builder/publish", response_model=PublishedWebsite)
def publish_builder(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    site = repo.publish_site(db, school_id)
    if site is None:
        raise NotFoundError("Save a website draft before publishing")
    # Every publish freezes the draft into a numbered, immutable version so
    # the admin history panel is server-side and shared across browsers.
    repo.record_version(db, school_id, site.draft)
    return _published_response(site)


@router.post("/builder/assets")
async def upload_builder_asset(
    file: UploadFile = File(...),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    content_type = file.content_type or ""
    signature = WEBSITE_IMAGE_TYPES.get(content_type)
    if signature is None:
        raise AppError("Only JPEG, PNG, GIF, and WebP images are allowed")
    data = await file.read(settings.UPLOAD_MAX_BYTES + 1)
    if len(data) > settings.UPLOAD_MAX_BYTES:
        raise AppError("Image must be 5 MB or smaller")
    if not _matches_image_signature(content_type, data, signature):
        raise AppError("The uploaded file does not match its image type")
    extension = ALLOWED_IMAGE_TYPES.get(content_type)
    if extension is None:
        raise AppError("Only JPEG, PNG, GIF, and WebP images are allowed")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    filename = f"website_{school_id}_{timestamp}{extension}"
    (_website_asset_dir() / filename).write_bytes(data)
    return {"url": f"/api/v1/website/builder/assets/{filename}"}

@router.get("/queries", response_model=list[WebsiteQueryRead])
def get_website_queries(
    status: str | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.list_website_queries_by_status(db, school_id, status)


@router.patch("/queries/{query_id}/status", response_model=WebsiteQueryRead)
def respond_to_website_query(
    query_id: int,
    payload: WebsiteQueryResponseRequest,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    query = repo.respond_to_website_query(db, school_id, query_id, payload.status, payload.response)
    if query is None:
        raise NotFoundError("Website query not found for this school")
    return query


@router.get("/testimonials", response_model=list[dict])
def get_testimonials(
    status: str = "live",
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    if status not in {"live", "pending", "rejected"}:
        raise NotFoundError("Unknown testimonial status")
    return repo.list_testimonials(db, school_id, status)


@router.get("/versions", response_model=WebsiteVersionList)
def list_website_versions(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    versions = [
        WebsiteVersionRead(
            version_number=version.version_number,
            content=version.content,
            published_at=version.published_at,
            modified_at=version.modified_at,
        )
        for version in repo.list_versions(db, school_id)
    ]
    site = repo.get_site(db, school_id)
    active_number = None
    if site is not None and site.published:
        active_number = versions[0].version_number if versions else None
    return WebsiteVersionList(
        versions=versions,
        active_version_number=active_number,
        current_published_at=site.published_at if site else None,
    )


@router.get("/builder/assets/{filename}")
def serve_builder_asset(filename: str):
    if not WEBSITE_ASSET_NAME.fullmatch(filename):
        raise NotFoundError("Image not found")
    path = _website_asset_dir() / filename
    if not path.is_file():
        raise NotFoundError("Image not found")
    return FileResponse(path, media_type=media_type_for_filename(filename))


@router.get("/{school_id}", response_model=WebsiteBuilderState)
def get_builder_for_school(
    school_id: int,
    db: Session = Depends(get_db),
    scoped_school_id: int = Depends(require_feature("website_enabled")),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    if school_id != scoped_school_id:
        raise NotFoundError("Website builder not found for this school")
    return _site_state(repo.get_site(db, scoped_school_id))


def _matches_image_signature(content_type: str, data: bytes, signature: bytes | tuple[bytes, ...]) -> bool:
    if content_type == "image/webp":
        return len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    signatures = signature if isinstance(signature, tuple) else (signature,)
    return any(data.startswith(item) for item in signatures)


@public_router.get("/by-name/{school_name}", response_model=PublishedWebsite)
def public_site_by_name(school_name: str, db: Session = Depends(get_db)):
    site = repo.find_published_site_by_slug(db, school_name)
    if site is None or not repo.is_website_enabled(db, site.school_id):
        raise NotFoundError("This school website is currently unavailable")
    return _published_response(site)


@public_router.get("/{school_id}", response_model=PublishedWebsite)
def public_site(school_id: int, db: Session = Depends(get_db)):
    if not repo.is_website_enabled(db, school_id):
        raise NotFoundError("This school website is currently unavailable")
    site = repo.get_published_site(db, school_id)
    if site is None:
        raise NotFoundError("This school has not published a website yet")
    return _published_response(site)


@public_router.post("/{school_id}/queries", response_model=WebsiteQueryRead, status_code=201)
def submit_website_query(
    school_id: int,
    payload: WebsiteQueryCreate,
    db: Session = Depends(get_db),
):
    # Distinguish a missing school from an existing but disabled inquiry service.
    website_enabled = repo.is_website_enabled(db, school_id)
    if website_enabled is None:
        raise NotFoundError("This school has not published a website yet")
    if not website_enabled:
        raise ForbiddenError("Contact inquiries are disabled for this school's website")
    if repo.get_published_site(db, school_id) is None:
        raise NotFoundError("This school has not published a website yet")
    return repo.create_website_query(db, school_id, payload.model_dump())
