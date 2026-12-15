from sqlalchemy.orm import Session
from sqlalchemy import func, distinct

from common.email import (
    FIELD_LABELS,
    school_recipients,
    send_record_updated_email,
    send_school_removed_email,
    send_school_registered_email,
)
from common.models import School, Staff, Student, Parent, User, Mark, SchoolAuditLog
from common.exceptions import AppError, ConflictError, NotFoundError
from common.security import generate_temp_password, hash_password, verify_password
from common.authz import ADMIN_ROLE, SUBMASTER_ROLE
from services.people_service import repository as people_repo


def _username_base(first_name: str, last_name: str) -> str:
    """firstname.lastname with every space removed, lowercased."""
    return f"{first_name}.{last_name}".replace(" ", "").lower()


def _unique_username(db: Session, first_name: str, last_name: str, exclude_user_id: int | None = None) -> str:
    """Return firstname.lastname, suffixed (2, 3, …) until free."""
    base = _username_base(first_name, last_name)
    candidate = base
    n = 2
    while (
        db.query(User.username)
        .filter(User.username == candidate, User.user_id != exclude_user_id)
        .first()
    ):
        candidate = f"{base}{n}"
        n += 1
    return candidate


def _provision_admin_user(
    db: Session, school: School, first_name: str, last_name: str
) -> tuple[int, str, str]:
    """Create the school's admin login; returns its id and temporary credentials."""
    username = _unique_username(db, first_name, last_name)
    password = generate_temp_password()
    user = User(
        school_id=school.school_id,
        role=ADMIN_ROLE,
        username=username,
        email=school.primary_email or school.alternative_email,
        password_hash=hash_password(password),
        is_active=False,
        admin_credentials_pending=True,
    )
    db.add(user)
    db.flush()
    return user.user_id, username, password


def _sync_admin_user(db: Session, school: School, first_name: str, last_name: str) -> dict | None:
    """Provision or rename the school's admin login from first/last name.

    Returns fresh credentials when a login is created or an interrupted
    credential-delivery attempt is retried.
    """
    pending_user = (
        db.query(User)
        .filter(
            User.school_id == school.school_id,
            User.role == ADMIN_ROLE,
            User.admin_credentials_pending.is_(True),
        )
        .with_for_update()
        .first()
    )
    if pending_user is not None:
        username = _unique_username(
            db, first_name, last_name, exclude_user_id=pending_user.user_id
        )
        password = generate_temp_password()
        pending_user.username = username
        pending_user.email = school.primary_email or school.alternative_email
        pending_user.password_hash = hash_password(password)
        pending_user.is_active = False
        db.flush()
        return {
            "school_id": school.school_id,
            "admin_user_id": pending_user.user_id,
            "admin_username": username,
            "admin_password": password,
        }

    user = (
        db.query(User)
        .filter(
            User.school_id == school.school_id,
            User.role == "admin",
            User.is_active.is_(True),
        )
        .first()
    )
    if user is None:
        user_id, username, password = _provision_admin_user(
            db, school, first_name, last_name
        )
        return {
            "school_id": school.school_id,
            "admin_user_id": user_id,
            "admin_username": username,
            "admin_password": password,
        }
    email = school.primary_email or school.alternative_email
    if first_name and last_name:
        username = _unique_username(db, first_name, last_name, exclude_user_id=user.user_id)
        if username != user.username:
            user.username = username
            db.flush()
    if email and user.email != email:
        user.email = email
        db.flush()
    return None


def _mark_admin_credentials_delivered(db: Session, credentials: dict) -> bool:
    """Activate the provisioned login only if its emailed password is current."""
    school = (
        db.query(School)
        .filter(School.school_id == credentials["school_id"])
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if school is None or not school.is_active:
        db.rollback()
        return False

    admin = (
        db.query(User)
        .filter(User.user_id == credentials["admin_user_id"])
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if (
        admin is None
        or not admin.admin_credentials_pending
        or not verify_password(credentials["admin_password"], admin.password_hash)
    ):
        db.rollback()
        return False
    admin.admin_credentials_pending = False
    admin.is_active = True
    db.commit()
    return True


def _discard_admin_after_delivery_failure(
    db: Session,
    school: School,
    credentials: dict,
    actor_user_id: int | None,
    actor_role: str | None,
) -> bool:
    """Remove an undelivered login only if this attempt is still current."""
    db.query(School).filter(School.school_id == school.school_id).with_for_update().one()
    admin = (
        db.query(User)
        .filter(
            User.user_id == credentials["admin_user_id"],
            User.school_id == school.school_id,
            User.role == ADMIN_ROLE,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    removed = False
    if (
        admin is not None
        and admin.admin_credentials_pending
        and verify_password(credentials["admin_password"], admin.password_hash)
    ):
        db.delete(admin)
        removed = True
    record_audit(
        db,
        school_id=school.school_id,
        action="school.admin_credentials_delivery_failed",
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        details={"admin_username": credentials["admin_username"]},
    )
    db.commit()
    return removed


def list_schools(db: Session, created_by_user_id: int | None = None) -> list[School]:
    """Active schools, optionally narrowed to one Sub-Master's own creations.

    ``created_by_user_id`` is only passed for a Sub-Master; Master and school
    admins keep their existing visibility. NULL ownership rows (pre-existing
    and Master-created schools) never match a Sub-Master filter.
    """
    query = db.query(School).filter(School.is_active.is_(True))
    if created_by_user_id is not None:
        query = query.filter(School.created_by_user_id == created_by_user_id)
    return query.order_by(School.school_id).all()


def assign_owner(
    db: Session,
    school: School,
    owner_user_id: int | None,
    actor_user_id: int,
    actor_role: str,
) -> School:
    """Assign (or clear) the Sub-Master whose billing scope contains a school.

    ``schools.billing_owner_user_id`` is the dedicated field for billing
    authorization. It is separate from ``created_by_user_id`` (operational
    ownership for the Schools portal, notifications, etc.) so a billing handoff
    does not grant portal access. NULL means Master-only billing. This is the
    supported, audited way to bring a school into a Sub-Master's billing scope:
    the target must be an existing, active Sub-Master account. Passing ``None``
    returns the school to Master-only billing.
    """
    owner_username = None
    if owner_user_id is not None:
        owner = db.query(User).filter(User.user_id == owner_user_id).first()
        if owner is None or owner.role != SUBMASTER_ROLE:
            raise AppError("The billing owner must be an existing Sub-Master account")
        if not owner.is_active:
            raise AppError("The selected Sub-Master account is inactive")
        owner_username = owner.username
    school = (
        db.query(School)
        .filter(School.school_id == school.school_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    previous = school.billing_owner_user_id
    school.billing_owner_user_id = owner_user_id
    record_audit(
        db,
        school_id=school.school_id,
        action="school.owner_assigned",
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        details={
            "previous_owner_user_id": previous,
            "owner_user_id": owner_user_id,
            "owner_username": owner_username,
        },
    )
    db.commit()
    db.refresh(school)
    return school


def get_school(db: Session, school_id: int) -> School | None:
    return db.query(School).filter(School.school_id == school_id, School.is_active.is_(True)).first()


def get_school_for_audit(db: Session, school_id: int) -> School | None:
    """Lookup school for audit read operations, including soft-deleted schools.

    Keeps active/inactive schools blocked on operational routes; audit history
    remains accessible for Master and Sub-Master ownership verification.
    Sub-Master ownership is verified in the router.
    """
    return db.query(School).filter(School.school_id == school_id).first()


def _clean_school_data(data: dict) -> dict:
    """Normalise the optional onboarding descriptors before persisting.

    An all-blank code becomes NULL (so the unique index allows many unset
    schools) and codes are stored upper-case. Explicitly passed null values
    are preserved to allow clearing fields (except for required fields).
    """
    if "code" in data:
        code = (data.get("code") or "").strip()
        data["code"] = code.upper() or None
    for key in ("school_type", "category"):
        if key in data:
            if data[key] is not None:
                value = data[key].strip()
                data[key] = value or None
    # Allow explicit null for established_year (optional field)
    if "established_year" in data and data["established_year"] is None:
        pass  # Keep the explicit None to allow clearing
    return data


def record_audit(
    db: Session,
    *,
    school_id: int,
    action: str,
    actor_user_id: int | None = None,
    actor_role: str | None = None,
    details: dict | None = None,
) -> SchoolAuditLog:
    """Append one sensitive-operation record. Caller owns the commit.

    ``details`` must never carry credentials, passwords, or notification
    message bodies; callers pass field names, transitions, and identifiers.
    """
    entry = SchoolAuditLog(
        school_id=school_id,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        action=action,
        details=details or {},
    )
    db.add(entry)
    db.flush()
    return entry


def list_audit(db: Session, school_id: int, limit: int = 100, offset: int = 0) -> list[dict]:
    """Newest-first audit rows for one school, with the actor's username."""
    rows = (
        db.query(SchoolAuditLog, User.username)
        .outerjoin(User, User.user_id == SchoolAuditLog.actor_user_id)
        .filter(SchoolAuditLog.school_id == school_id)
        .order_by(SchoolAuditLog.created_at.desc(), SchoolAuditLog.audit_id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [
        {
            "audit_id": entry.audit_id,
            "action": entry.action,
            "actor_username": username,
            "actor_role": entry.actor_role,
            "details": entry.details,
            "created_at": entry.created_at,
        }
        for entry, username in rows
    ]


def create_school(
    db: Session,
    data: dict,
    actor_user_id: int | None = None,
    actor_role: str | None = None,
) -> School:
    data = _clean_school_data(dict(data))
    # Ownership is only meaningful relative to a Sub-Master: it is the scope
    # filter for their school list, dashboard, and school-scoped endpoints.
    # A Master-created school has no Sub-Master owner, so it stays Master-only
    # until a Master explicitly assigns one (PATCH /schools/{id}/owner).
    if actor_user_id is not None and actor_role == SUBMASTER_ROLE:
        data["created_by_user_id"] = actor_user_id
    school = School(**data)
    db.add(school)
    db.flush()  # Generate school_id without committing
    credentials = None
    if school.first_name and school.last_name:
        credentials = _sync_admin_user(db, school, school.first_name, school.last_name)
        if credentials:
            school.admin_username = credentials["admin_username"]
            school.admin_password = credentials["admin_password"]
    # Audit write in same transaction as school creation
    record_audit(
        db,
        school_id=school.school_id,
        action="school.created",
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        details={"name": school.name, "code": school.code},
    )
    db.commit()  # Single atomic commit for school + audit
    # Send email after commit succeeds
    credentials_delivered = send_school_registered_email(
        school.name,
        school_recipients(school),
        username=getattr(school, "admin_username", None),
        password=getattr(school, "admin_password", None),
    )
    if school.first_name and school.last_name and not credentials_delivered:
        removed = _discard_admin_after_delivery_failure(
            db, school, credentials, actor_user_id, actor_role
        )
        cleanup_result = (
            "The administrator login was removed."
            if removed
            else "Cleanup did not remove the administrator login because its state "
            "no longer matched this delivery attempt."
        )
        raise AppError(
            f"School {school.school_id} was created, but its administrator "
            "credentials could not be delivered. "
            f"{cleanup_result} Do not retry school creation. Retry PATCH /schools/"
            f"{school.school_id} after resolving email delivery.",
            status_code=503,
        )
    if credentials and credentials_delivered and not _mark_admin_credentials_delivered(
        db, credentials
    ):
        raise AppError(
            f"School {school.school_id} was created, but administrator credentials "
            "could not be finalized. Retry PATCH "
            f"/schools/{school.school_id}.",
            status_code=503,
        )
    return school


def update_school(
    db: Session,
    school: School,
    data: dict,
    actor_user_id: int | None = None,
    actor_role: str | None = None,
    audit_action: str = "school.updated",
    audit_details: dict | None = None,
) -> School:
    school = (
        db.query(School)
        .filter(School.school_id == school.school_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    # Re-check ownership under the row lock: a Sub-Master must still be the
    # current owner at the moment the lock is held. If a Master transferred
    # ownership between the initial read and this lock, the write fails.
    if actor_user_id is not None and actor_role == SUBMASTER_ROLE:
        if school.created_by_user_id != actor_user_id:
            raise NotFoundError(f"School {school.school_id} not found")
    data = _clean_school_data(dict(data))
    first_name = data.get("first_name")
    last_name = data.get("last_name")
    old_primary = school.primary_email
    changes = []
    for k in ("primary_email", "alternative_email"):
        if k in data and data[k] is not None and str(getattr(school, k)) != str(data[k]):
            changes.append((k, getattr(school, k), data[k]))
    # Nullable descriptor fields that can be explicitly set to null
    nullable_descriptors = {"code", "school_type", "category", "established_year", "gstin"}
    for k, v in data.items():
        if v is not None:
            setattr(school, k, v)
        elif k in nullable_descriptors:
            # Allow explicit null for these fields to clear them
            setattr(school, k, None)
    credentials = None
    if school.first_name and school.last_name:
        credentials = _sync_admin_user(db, school, school.first_name, school.last_name)
    # Audit write in same transaction as school update
    record_audit(
        db,
        school_id=school.school_id,
        action=audit_action,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        details=audit_details if audit_details is not None else {"fields": sorted(data.keys())},
    )
    db.commit()
    db.refresh(school)
    # Contact change notification must fire before credential delivery,
    # because delivery failure (422-427) would skip this notification.
    if changes:
        labeled = [
            (FIELD_LABELS.get(k, k.replace("_", " ").title()), str(old) if old else "(not set)", str(new))
            for k, old, new in changes
        ]
        recipients = list(dict.fromkeys(addr.strip() for addr in (old_primary, school.primary_email) if addr and addr.strip()))
        if recipients:
            send_record_updated_email(
                "School administrator contact",
                school.name,
                school.name,
                labeled,
                recipients,
                db=db,
                school_email=school.primary_email,
                school_phone=school.primary_contact,
            )
    if credentials:
        school.admin_username = credentials["admin_username"]
        school.admin_password = credentials["admin_password"]
        credentials_delivered = send_school_registered_email(
            school.name,
            school_recipients(school),
            username=credentials["admin_username"],
            password=credentials["admin_password"],
        )
        if not credentials_delivered:
            removed = _discard_admin_after_delivery_failure(
                db, school, credentials, actor_user_id, actor_role
            )
            cleanup_result = (
                "The new admin login was removed."
                if removed
                else "Cleanup did not remove the admin login because its state "
                "no longer matched this delivery attempt."
            )
            raise AppError(
                f"School {school.school_id} was updated, but credentials could not "
                f"be delivered. {cleanup_result} Retry PATCH "
                f"/schools/{school.school_id} after resolving email delivery.",
                status_code=503,
            )
        if not _mark_admin_credentials_delivered(db, credentials):
            raise AppError(
                f"School {school.school_id} was updated, but administrator "
                "credentials could not be finalized. Retry PATCH "
                f"/schools/{school.school_id}.",
                status_code=503,
            )
    return school


def update_school_status(
    db: Session,
    school: School,
    status: str,
    actor_user_id: int | None = None,
    actor_role: str | None = None,
) -> School:
    """Update school status and record the transition in audit log."""
    previous = school.status
    school.status = status
    record_audit(
        db,
        school_id=school.school_id,
        action="school.status_changed",
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        details={"from": previous, "to": status},
    )
    db.commit()
    db.refresh(school)
    return school


def delete_school(
    db: Session,
    school: School,
    actor_user_id: int | None = None,
    actor_role: str | None = None,
) -> None:
    # Acquire the row lock and re-check ownership (Sub-Master must still own
    # the school at lock time) before proceeding with the cascade.
    school = (
        db.query(School)
        .filter(School.school_id == school.school_id)
        .with_for_update()
        .populate_existing()
        .one()
    )
    if actor_user_id is not None and actor_role == SUBMASTER_ROLE:
        if school.created_by_user_id != actor_user_id:
            raise NotFoundError(f"School {school.school_id} not found")
    # Removing a school must take its whole people tree offline: staff (and the
    # teacher/pilot/login records synced from them), students, teachers and
    # parents, plus every login account that belongs to the school (admin,
    # staff, teacher, parent) so nobody can authenticate anymore.
    school.is_active = False
    db.flush()
    people_repo.deactivate_school_staff(db, school.school_id)
    people_repo.deactivate_school_students(db, school.school_id)
    people_repo.deactivate_school_teachers(db, school.school_id)
    people_repo.deactivate_school_parents(db, school.school_id)
    people_repo.deactivate_school_users(db, school.school_id)
    record_audit(
        db,
        school_id=school.school_id,
        action="school.deleted",
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        details={"name": school.name},
    )
    db.commit()
    send_school_removed_email(school.name, school_recipients(school), db=db)


def compute_stats(db: Session, school_id: int) -> dict:
    # Teachers are staff rows; count non-teaching employees separately so the
    # two figures do not overlap.
    teachers = db.query(func.count(Staff.staff_id)).filter(
        Staff.school_id == school_id,
        Staff.person_type == "teacher",
        Staff.is_active.is_(True),
    ).scalar()
    staff = db.query(func.count(Staff.staff_id)).filter(
        Staff.school_id == school_id,
        Staff.person_type != "teacher",
        Staff.is_active.is_(True),
    ).scalar()
    students = db.query(func.count(Student.student_id)).filter(Student.school_id == school_id, Student.is_active.is_(True)).scalar()
    parents = db.query(func.count(distinct(Parent.parent_id))).filter(Parent.school_id == school_id, Parent.is_active.is_(True)).scalar()
    return {"teachers": teachers, "staff": staff, "students": students, "parents": parents}


# ---- Marking system (Phase 2, marks_feature) ----


def marking_impact_counts(db: Session, school_id: int) -> dict:
    """Published-data counts shown in the switch confirmation.

    Switching only affects NEW examinations and entries; these counts tell
    the admin how much history keeps its captured format. The examinations
    count is 0 until the examinations table lands (Phase 3).
    """
    marks = (
        db.query(Student.student_id)
        .join(Mark, Mark.student_id == Student.student_id)
        .filter(Student.school_id == school_id)
        .count()
    )
    return {"marks": marks, "examinations": 0}


def set_marking_system(
    db: Session, school: School, value: str, confirm: bool = False
) -> School:
    if school.marking_system == value:
        return school
    counts = marking_impact_counts(db, school.school_id)
    if (counts["marks"] > 0 or counts["examinations"] > 0) and not confirm:
        raise ConflictError(
            f"Switching marking system affects {counts['marks']} existing marks "
            f"and {counts['examinations']} examinations. Published history keeps "
            f"its format; only new examinations use '{value}'. "
            f"Resubmit with confirm=true to proceed."
        )
    school.marking_system = value
    db.commit()
    db.refresh(school)
    return school
