import re
from copy import deepcopy
from datetime import datetime, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from common.models import WebsiteBuilderSite, WebsiteQuery, School
from common.models import WebsiteVersion


def get_site(db: Session, school_id: int) -> WebsiteBuilderSite | None:
    return db.query(WebsiteBuilderSite).filter(
        WebsiteBuilderSite.school_id == school_id
    ).first()


def save_draft(db: Session, school_id: int, content: dict) -> WebsiteBuilderSite:
    site = get_site(db, school_id)
    if site is None:
        site = WebsiteBuilderSite(school_id=school_id, draft=content)
        db.add(site)
    else:
        site.draft = content
    db.commit()
    db.refresh(site)
    return site


def publish_site(db: Session, school_id: int) -> WebsiteBuilderSite | None:
    site = get_site(db, school_id)
    if site is None:
        return None
    site.published = deepcopy(site.draft)
    site.published_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(site)
    return site


def get_published_site(db: Session, school_id: int) -> WebsiteBuilderSite | None:
    site = get_site(db, school_id)
    return site if site and site.published is not None else None


def is_website_enabled(db: Session, school_id: int) -> bool | None:
    """Return the feature state, or None when the school does not exist."""
    school = db.query(School).filter(School.school_id == school_id).first()
    return school.website_enabled if school else None


def record_version(db: Session, school_id: int, content: dict) -> WebsiteVersion:
    """Freeze the school's current site content as the next numbered version.

    Called by the publish endpoint; the draft itself is never touched here —
    restoring a version copies its content back into the draft client-side.
    """
    latest = (
        db.query(WebsiteVersion)
        .filter(WebsiteVersion.school_id == school_id)
        .order_by(WebsiteVersion.version_number.desc())
        .first()
    )
    version = WebsiteVersion(
        school_id=school_id,
        version_number=(latest.version_number if latest else 0) + 1,
        content=deepcopy(content),
        published_at=datetime.now(timezone.utc),
    )
    db.add(version)
    db.commit()
    db.refresh(version)
    return version


def list_versions(db: Session, school_id: int) -> list[WebsiteVersion]:
    return db.query(WebsiteVersion).filter(
        WebsiteVersion.school_id == school_id
    ).order_by(
        WebsiteVersion.version_number.desc(),
        WebsiteVersion.version_id.desc(),
    ).all()


def find_published_site_by_slug(db: Session, slug: str) -> WebsiteBuilderSite | None:
    expected_slug = normalize_slug(slug)
    if not expected_slug:
        return None
    school_name = WebsiteBuilderSite.published["school_name"].astext
    school_slug = func.lower(
        func.btrim(
            func.regexp_replace(school_name, "[^a-zA-Z0-9]+", "-", "g"),
            "-",
        )
    )
    return db.query(WebsiteBuilderSite).filter(
        WebsiteBuilderSite.published.is_not(None),
        school_slug == expected_slug,
    ).first()

def create_website_query(db: Session, school_id: int, payload: dict) -> WebsiteQuery:
    query = WebsiteQuery(school_id=school_id, **payload)
    db.add(query)
    db.commit()
    db.refresh(query)
    return query


def list_website_queries(db: Session, school_id: int) -> list[WebsiteQuery]:
    return db.query(WebsiteQuery).filter(
        WebsiteQuery.school_id == school_id
    ).order_by(
        WebsiteQuery.created_at.desc(),
        WebsiteQuery.query_id.desc(),
    ).all()


def list_website_queries_by_status(
    db: Session,
    school_id: int,
    status: str | None = None,
) -> list[WebsiteQuery]:
    query = db.query(WebsiteQuery).filter(WebsiteQuery.school_id == school_id)
    if status:
        query = query.filter(WebsiteQuery.review_status == status)
    return query.order_by(
        WebsiteQuery.created_at.desc(),
        WebsiteQuery.query_id.desc(),
    ).all()


def respond_to_website_query(
    db: Session,
    school_id: int,
    query_id: int,
    status: str,
    response: str | None,
) -> WebsiteQuery | None:
    """Move a contact submission into 'responded' (with the reply text) or
    'resolved'. Status-only transitions never touch the stored reply, so a
    'resolved' query keeps the response written earlier."""
    query = (
        db.query(WebsiteQuery)
        .filter(
            WebsiteQuery.school_id == school_id,
            WebsiteQuery.query_id == query_id,
        )
        .first()
    )
    if query is None:
        return None
    if status == "responded" and response:
        query.response_body = response.strip()[:5000]
        query.responded_at = datetime.now(timezone.utc)
    query.review_status = status
    db.commit()
    db.refresh(query)
    return query


def list_testimonials(db: Session, school_id: int, status: str = "live") -> list[dict]:
    """Read the school's stored testimonial documents by lifecycle state.

    Testimonials live inside the builder draft (and the published snapshot),
    keyed as `testimonials` (approved/live) and `pending_testimonials`
    (awaiting moderation). Anything the school previously rejected is kept in
    `rejected_testimonials` so a declined quote can be reviewed again without
    the family submitting it twice.
    """
    site = get_site(db, school_id)
    if site is None:
        return []
    source = site.published if status == "live" and site.published is not None else site.draft
    key = {"live": "testimonials", "pending": "pending_testimonials", "rejected": "rejected_testimonials"}.get(status, "testimonials")
    testimonials = source.get(key) if isinstance(source, dict) else None
    return list(testimonials or [])


def normalize_slug(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
