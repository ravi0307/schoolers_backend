from datetime import date, datetime

from pydantic import BaseModel, Field


class MediaCreate(BaseModel):
    class_id: int | None = None
    title: str = Field(min_length=1, max_length=150)
    file_url: str
    media_kind: str


class MediaRead(BaseModel):
    media_id: int
    school_id: int
    class_id: int | None
    title: str
    posted_by: str
    icon: str | None
    file_url: str | None
    # Short-lived signed gateway URL for <img>/<video>. `file_url` stays the
    # stored key for management; browser previews must carry a signature.
    preview_url: str | None = None
    media_kind: str | None
    # Workflow metadata. Draft uploads are invisible to parents until an
    # authorized admin approves them.
    description: str | None = None
    album_id: int | None = None
    # Legacy rows may carry NULL here; read models treat NULL as published for
    # parents rather than inventing a historical workflow state.
    visibility: str | None = "parents"
    publication_status: str | None = "published"
    published_at: datetime | None = None
    # Exposed so the UI can decide which items the signed-in user may manage.
    # It is a user id, not staff_id: teachers manage their own uploads by
    # account. Legacy rows are NULL and therefore stay admin-only.
    uploader_user_id: int | None = None
    created_at: datetime | None

    class Config:
        from_attributes = True


# ---------------------------------------------------------------------------
# Parent gallery read models
#
# These are deliberately separate from MediaRead: a parent response never
# includes uploader identities, storage keys, draft rows, or unauthorised child
# associations. `preview_url` is an API path with a short-lived signed token.
# ---------------------------------------------------------------------------


class ParentGalleryMediaRead(BaseModel):
    media_id: int
    title: str
    description: str | None = None
    media_kind: str | None
    preview_url: str | None = None
    thumbnail_url: str | None = None
    album_id: int | None = None
    album_title: str | None = None
    category_name: str | None = None
    event_date: date | None = None
    published_at: datetime | None = None
    duration_seconds: int | None = None
    allow_download: bool = True
    child_activity_count: int = 0


class ParentGalleryPage(BaseModel):
    items: list[ParentGalleryMediaRead]
    total: int
    page: int
    page_size: int
    total_pages: int


class ParentAlbumRead(BaseModel):
    album_id: int
    title: str
    description: str | None = None
    category_id: int | None = None
    category_name: str | None = None
    cover_url: str | None = None
    event_date: date | None = None
    published_at: datetime | None = None
    photo_count: int = 0
    video_count: int = 0
    media_count: int = 0


class TeacherAlbumRead(ParentAlbumRead):
    """Write-response variant for the teacher album endpoints.

    The teacher portal needs ownership and publication metadata to decide
    which edit/delete actions to offer, so these fields must survive the
    response model. The parent read endpoints deliberately keep the narrower
    ParentAlbumRead shape.
    """

    visibility: str | None = None
    publication_status: str | None = None
    created_by: int | None = None
    created_at: datetime | None = None
    academic_year_id: int | None = None


class ParentAlbumPage(BaseModel):
    items: list[ParentAlbumRead]
    total: int
    page: int
    page_size: int
    total_pages: int


class ParentGallerySummaryRead(BaseModel):
    total_photos: int
    total_videos: int
    total_albums: int
    recently_added: int


class GalleryCategoryRead(BaseModel):
    category_id: int
    name: str


class GalleryAcademicYearRead(BaseModel):
    year_id: int
    name: str


class ParentActivityRead(BaseModel):
    media: ParentGalleryMediaRead
    album: ParentAlbumRead | None = None
    student_id: int
    event_date: date | None = None


class ParentActivityPage(BaseModel):
    items: list[ParentActivityRead]
    total: int
    page: int
    page_size: int
    total_pages: int
    # Totals across every activity for the child, not just the current page.
    # The child banner uses these so it never under-reports on page 2+.
    album_count: int = 0
    photo_count: int = 0
    video_count: int = 0


class GalleryReportCreate(BaseModel):
    reason: str = Field(min_length=1, max_length=40)
    description: str | None = Field(default=None, max_length=1000)


class GalleryReportRead(BaseModel):
    report_id: int
    media_id: int
    reason: str
    description: str | None
    status: str
    created_at: datetime | None
    # True when an existing active report was returned instead of inserting a
    # duplicate. Parents get a confirmation either way.
    duplicate: bool = False

    class Config:
        from_attributes = True


class GalleryAlbumCreate(BaseModel):
    title: str = Field(min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=500)
    category_id: int | None = None
    event_date: date | None = None
    academic_year_id: int | None = None
    visibility: str = "parents"
    publication_status: str = "published"


class GalleryAlbumUpdate(BaseModel):
    """PATCH model: omitted visibility/status must stay untouched."""

    title: str | None = Field(default=None, min_length=1, max_length=150)
    description: str | None = Field(default=None, max_length=500)
    category_id: int | None = None
    event_date: date | None = None
    academic_year_id: int | None = None
    visibility: str | None = None
    publication_status: str | None = None


class GalleryCategoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
