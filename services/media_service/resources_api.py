"""Teacher and school-admin endpoints for learning resources."""
from pathlib import Path
import re
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, Response
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, field_validator

import common.storage as storage
from common.authz import is_school_admin
from common.database import get_db
from common.dependencies import CurrentUser, require_role, require_school_scope
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import (
    AcademicYear,
    LearningResource,
    School,
    SchoolClass,
    Staff,
    Subject,
    User,
)
from common import teacher_scope

router = APIRouter(prefix="/resources", tags=["learning-resources"])


class ResourcePayload(dict):
    """JSON payload that also supports attribute access.

    FastAPI serializes this exactly like a plain dict, while existing
    handler-level tests and callers can keep reading ``resource.resource_id``
    the way they did when the handler returned the ORM row itself.
    """

    def __getattr__(self, name: str):
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _resource_payload(db: Session, resource: LearningResource) -> ResourcePayload:
    """Serialize a resource with the display names the portal renders.

    The table columns only carry foreign keys, so a client that shows "Grade 7"
    or "Mathematics" had to invent or omit them. Resolve them here, once, while
    keeping every original column in the payload for backward compatibility.
    """
    payload = ResourcePayload({column.name: getattr(resource, column.name) for column in LearningResource.__table__.columns})
    payload["class_name"] = (
        db.query(SchoolClass.name)
        .filter(SchoolClass.class_id == resource.class_id, SchoolClass.school_id == resource.school_id)
        .scalar()
        if resource.class_id is not None
        else None
    )
    payload["subject_name"] = (
        db.query(Subject.name)
        .filter(Subject.subject_id == resource.subject_id, Subject.school_id == resource.school_id)
        .scalar()
        if resource.subject_id is not None
        else None
    )
    payload["academic_year_name"] = (
        db.query(AcademicYear.name)
        .filter(AcademicYear.year_id == resource.academic_year_id, AcademicYear.school_id == resource.school_id)
        .scalar()
        if resource.academic_year_id is not None
        else None
    )
    payload["uploader_name"] = _uploader_name(db, resource.uploader_user_id)
    payload["section"] = None
    payload["updated_at"] = resource.modified_at
    return payload


def _uploader_name(db: Session, user_id: int | None) -> str | None:
    if user_id is None:
        return None
    user = db.query(User.user_id, User.username, User.linked_person_id).filter(User.user_id == user_id).first()
    if not user:
        return None
    if user.linked_person_id:
        staff_name = db.query(Staff.name).filter(Staff.staff_id == user.linked_person_id).scalar()
        if staff_name:
            return staff_name
    return user.username


def _resource_payloads(db: Session, rows: list[LearningResource]) -> list[dict]:
    """Batch variant of ``_resource_payload`` that avoids one query per row."""
    class_ids = {row.class_id for row in rows if row.class_id is not None}
    subject_ids = {row.subject_id for row in rows if row.subject_id is not None}
    year_ids = {row.academic_year_id for row in rows if row.academic_year_id is not None}
    uploader_ids = {row.uploader_user_id for row in rows if row.uploader_user_id is not None}

    class_names = dict(db.query(SchoolClass.class_id, SchoolClass.name).filter(SchoolClass.class_id.in_(class_ids)).all()) if class_ids else {}
    subject_names = dict(db.query(Subject.subject_id, Subject.name).filter(Subject.subject_id.in_(subject_ids)).all()) if subject_ids else {}
    year_names = dict(db.query(AcademicYear.year_id, AcademicYear.name).filter(AcademicYear.year_id.in_(year_ids)).all()) if year_ids else {}
    users = db.query(User.user_id, User.username, User.linked_person_id).filter(User.user_id.in_(uploader_ids)).all() if uploader_ids else []
    staff_ids = {user.linked_person_id for user in users if user.linked_person_id is not None}
    staff_names = dict(db.query(Staff.staff_id, Staff.name).filter(Staff.staff_id.in_(staff_ids)).all()) if staff_ids else {}
    uploader_names = {
        user.user_id: staff_names.get(user.linked_person_id) or user.username
        for user in users
    }

    payloads = []
    for row in rows:
        payload = ResourcePayload({column.name: getattr(row, column.name) for column in LearningResource.__table__.columns})
        payload["class_name"] = class_names.get(row.class_id)
        payload["subject_name"] = subject_names.get(row.subject_id)
        payload["academic_year_name"] = year_names.get(row.academic_year_id)
        payload["uploader_name"] = uploader_names.get(row.uploader_user_id)
        payload["section"] = None
        payload["updated_at"] = row.modified_at
        payloads.append(payload)
    return payloads


class ResourceUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=500)
    category: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("title", "category", mode="before")
    @classmethod
    def reject_null_required_metadata(cls, value):
        if value is None:
            raise ValueError("Field cannot be null")
        return value


def _can_access(db: Session, user: CurrentUser, resource: LearningResource) -> bool:
    if is_school_admin(user.role):
        return True
    if resource.uploader_user_id == user.user_id:
        return True
    if resource.visibility != "class" or resource.class_id is None:
        return False
    if user.role == "teacher":
        return teacher_scope.can_monitor_class(db, teacher_scope.require_teacher_actor(user), resource.class_id, school_id=resource.school_id)
    # Staff share the teacher's read-only class scope: they may open
    # class-visible resources for classes they monitor, but can never edit
    # or delete a resource they did not upload (see _require_owner).
    if user.role == "staff":
        return teacher_scope.can_monitor_class(db, user.linked_person_id, resource.class_id, school_id=resource.school_id)
    return False


def _monitored_class_ids(db: Session, user: CurrentUser, school_id: int) -> list[int]:
    """Class ids whose class-visible resources this reader may list."""
    if user.linked_person_id is None:
        return []
    return [
        row.class_id
        for row in db.query(SchoolClass.class_id)
        .filter(SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True))
        .all()
        if teacher_scope.can_monitor_class(db, user.linked_person_id, row.class_id, school_id=school_id)
    ]


def _require_owner(user: CurrentUser, resource: LearningResource, verb: str) -> None:
    if not is_school_admin(user.role) and resource.uploader_user_id != user.user_id:
        raise ForbiddenError(f"You can only {verb} resources you uploaded")


@router.get("")
def list_resources(
    q: str | None = Query(default=None, max_length=150),
    category: str | None = Query(default=None, max_length=80),
    class_id: int | None = None,
    subject_id: int | None = None,
    academic_year_id: int | None = None,
    visibility: str | None = Query(default=None, pattern="^(class|private)$"),
    uploaded_from: datetime | None = None,
    uploaded_to: datetime | None = None,
    mine: bool = False,
    sort: str = Query(default="recent", pattern="^(recent|oldest|title|size)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    user: CurrentUser = Depends(require_role("teacher", "staff", "admin")),
):
    query = db.query(LearningResource).filter(LearningResource.school_id == school_id, LearningResource.is_active.is_(True))
    if user.role == "teacher":
        # Raises when the teacher account isn't linked to a staff record.
        teacher_scope.require_teacher_actor(user)
        allowed = _monitored_class_ids(db, user, school_id)
        query = query.filter((LearningResource.uploader_user_id == user.user_id) | ((LearningResource.visibility == "class") & LearningResource.class_id.in_(allowed)))
    elif user.role == "staff":
        # Staff read the same class-visible pool teachers do, read-only.
        allowed = _monitored_class_ids(db, user, school_id)
        query = query.filter((LearningResource.uploader_user_id == user.user_id) | ((LearningResource.visibility == "class") & LearningResource.class_id.in_(allowed)))
    elif not is_school_admin(user.role):
        query = query.filter(LearningResource.uploader_user_id == user.user_id)
    if mine:
        query = query.filter(LearningResource.uploader_user_id == user.user_id)
    if class_id is not None:
        query = query.filter(LearningResource.class_id == class_id)
    if subject_id is not None:
        query = query.filter(LearningResource.subject_id == subject_id)
    if academic_year_id is not None:
        query = query.filter(LearningResource.academic_year_id == academic_year_id)
    if visibility is not None:
        query = query.filter(LearningResource.visibility == visibility)
    if uploaded_from is not None:
        query = query.filter(LearningResource.created_at >= uploaded_from)
    if uploaded_to is not None:
        query = query.filter(LearningResource.created_at <= uploaded_to)
    if category:
        query = query.filter(LearningResource.category == category)
    if q:
        pattern = f"%{q.strip()}%"
        query = query.filter((LearningResource.title.ilike(pattern)) | (LearningResource.description.ilike(pattern)))
    total = query.count()
    order_by = {
        "recent": (LearningResource.created_at.desc(), LearningResource.resource_id.desc()),
        "oldest": (LearningResource.created_at.asc(), LearningResource.resource_id.asc()),
        "title": (LearningResource.title.asc(), LearningResource.resource_id.asc()),
        "size": (LearningResource.file_size.desc(), LearningResource.resource_id.desc()),
    }[sort]
    rows = query.order_by(*order_by).offset((page - 1) * page_size).limit(page_size).all()
    return {"items": _resource_payloads(db, rows), "total": total, "page": page, "page_size": page_size, "total_pages": (total + page_size - 1) // page_size}


@router.post("", status_code=201)
async def upload_resource(
    title: str = Form(..., min_length=1, max_length=150),
    category: str = Form(..., min_length=1, max_length=80),
    file: UploadFile = File(...),
    description: str | None = Form(default=None, max_length=500),
    subject_id: int | None = Form(default=None),
    class_id: int | None = Form(default=None),
    academic_year_id: int | None = Form(default=None),
    visibility: str = Form(default="class"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    if visibility not in {"class", "private"}:
        raise AppError("Visibility must be class or private")
    if not title.strip() or not category.strip():
        raise AppError("Title and category cannot be empty")
    if visibility == "class" and class_id is None:
        raise AppError("A class is required for class visibility")
    if class_id is not None:
        school_class = db.query(SchoolClass).filter(SchoolClass.class_id == class_id, SchoolClass.school_id == school_id, SchoolClass.is_active.is_(True)).first()
        if not school_class:
            raise AppError("Class is not valid for this school")
        if user.role == "teacher" and not teacher_scope.can_monitor_class(db, teacher_scope.require_teacher_actor(user), class_id, school_id=school_id):
            raise ForbiddenError("You can only share resources with classes you teach")
    if subject_id is not None and not db.query(Subject.subject_id).filter(Subject.subject_id == subject_id, Subject.school_id == school_id).first():
        raise AppError("Subject is not valid for this school")
    if academic_year_id is not None and not db.query(AcademicYear.year_id).filter(AcademicYear.year_id == academic_year_id, AcademicYear.school_id == school_id).first():
        raise AppError("Academic year is not valid for this school")

    content_type = (file.content_type or "").split(";")[0].lower()
    filename = Path(file.filename or "upload").name
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename)[:255]
    if content_type not in storage.ALLOWED_DOCUMENT_TYPES:
        raise AppError("Only PDF, DOC/DOCX, and JPEG/PNG documents are allowed")
    data = await file.read(storage.settings.UPLOAD_MAX_BYTES + 1)
    if not data or len(data) > storage.settings.UPLOAD_MAX_BYTES:
        raise AppError("Resource file must be non-empty and no larger than 5 MB")
    _validate_resource_bytes(data, content_type)
    school = db.query(School).filter(School.school_id == school_id).first()
    saved = storage.save_document(data, content_type, school_id, school.name if school else "", filename)
    resource = LearningResource(
        school_id=school_id, uploader_user_id=user.user_id, title=title.strip(),
        description=description, category=category.strip(), subject_id=subject_id,
        class_id=class_id, academic_year_id=academic_year_id, visibility=visibility,
        original_filename=filename, content_type=content_type, file_size=len(data), file_url=saved,
    )
    try:
        db.add(resource)
        db.commit()
    except Exception:
        db.rollback()
        storage.delete_stored_media(f"/api/v1/media/files/{saved}", school_id, school.name if school else "", "documents")
        raise
    # A post-commit refresh failure must not delete the file for a row that
    # has already committed successfully.
    db.refresh(resource)
    return _resource_payload(db, resource)


def _validate_resource_bytes(data: bytes, content_type: str) -> None:
    if content_type == "application/pdf" and not data.startswith(b"%PDF-"):
        raise AppError("File contents do not match PDF format")
    if content_type == "application/msword" and not data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
        raise AppError("File contents do not match DOC format")
    if content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        import io, zipfile
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise AppError("File contents do not match DOCX format")
        except zipfile.BadZipFile as exc:
            raise AppError("File contents do not match DOCX format") from exc
    if content_type in {"image/jpeg", "image/png"}:
        try:
            storage.validate_media_content(data, content_type)
        except ValueError as exc:
            raise AppError(str(exc)) from exc


@router.get("/{resource_id}")
def resource_details(resource_id: int, db: Session = Depends(get_db), school_id: int = Depends(require_school_scope), user: CurrentUser = Depends(require_role("teacher", "staff", "admin"))):
    resource = db.query(LearningResource).filter(LearningResource.resource_id == resource_id, LearningResource.school_id == school_id, LearningResource.is_active.is_(True)).first()
    if not resource:
        raise NotFoundError("Resource not found")
    if not _can_access(db, user, resource):
        raise ForbiddenError("You cannot access this resource")
    return _resource_payload(db, resource)


@router.patch("/{resource_id}")
def update_resource(resource_id: int, payload: ResourceUpdate, db: Session = Depends(get_db), school_id: int = Depends(require_school_scope), user: CurrentUser = Depends(require_role("teacher", "staff", "admin"))):
    resource = db.query(LearningResource).filter(LearningResource.resource_id == resource_id, LearningResource.school_id == school_id, LearningResource.is_active.is_(True)).first()
    if not resource:
        raise NotFoundError("Resource not found")
    _require_owner(user, resource, "edit")
    changes = payload.model_dump(exclude_unset=True)
    if "title" in changes:
        changes["title"] = changes["title"].strip()
        if not changes["title"]:
            raise AppError("Title cannot be empty")
    if "category" in changes:
        changes["category"] = changes["category"].strip()
        if not changes["category"]:
            raise AppError("Category cannot be empty")
    for key, value in changes.items():
        setattr(resource, key, value)
    resource.modified_by = user.user_id
    db.commit()
    db.refresh(resource)
    return _resource_payload(db, resource)


@router.delete("/{resource_id}", status_code=204)
def delete_resource(resource_id: int, db: Session = Depends(get_db), school_id: int = Depends(require_school_scope), user: CurrentUser = Depends(require_role("teacher", "staff", "admin"))):
    resource = db.query(LearningResource).filter(LearningResource.resource_id == resource_id, LearningResource.school_id == school_id, LearningResource.is_active.is_(True)).first()
    if not resource:
        raise NotFoundError("Resource not found")
    _require_owner(user, resource, "delete")
    school = db.query(School).filter(School.school_id == school_id).first()
    stored = resource.file_url
    resource.is_active = False
    resource.modified_by = user.user_id
    db.commit()
    storage.delete_stored_media(f"/api/v1/media/files/{stored}", school_id, school.name if school else "", "documents")
    return Response(status_code=204)


@router.get("/{resource_id}/download")
def download_resource(resource_id: int, db: Session = Depends(get_db), school_id: int = Depends(require_school_scope), user: CurrentUser = Depends(require_role("teacher", "staff", "admin"))):
    resource = db.query(LearningResource).filter(LearningResource.resource_id == resource_id, LearningResource.school_id == school_id, LearningResource.is_active.is_(True)).first()
    if not resource:
        raise NotFoundError("Resource not found")
    if not _can_access(db, user, resource):
        raise ForbiddenError("You cannot access this resource")
    school = db.query(School).filter(School.school_id == school_id).first()
    try:
        path = storage.resolve_document_path(resource.file_url, school_id=school_id, school_name=school.name if school else "")
    except FileNotFoundError as exc:
        raise NotFoundError("Resource file not found") from exc
    return FileResponse(path, media_type=resource.content_type, filename=resource.original_filename, headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})
