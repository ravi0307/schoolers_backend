"""Teacher responsibility resolution.

A teacher is still one authenticated role. This module resolves the *reason*
that role may touch a class: subject teaching assignment, class-teacher
responsibility, or an explicitly granted school-level permission.

Nothing here trusts request payload identity fields. Callers pass the staff id
derived from ``CurrentUser.linked_person_id`` and the school id derived from
the JWT, never client-supplied ids.
"""
from datetime import date

from sqlalchemy import inspect, or_
from sqlalchemy.orm import Session

from common.models import (
    ClassTeacherAssignment,
    SchoolClass,
    TeacherClassSubject,
    TeacherPermission,
)
from common.authz import is_school_admin


def _active_window(row, on_date: date | None) -> bool:
    if on_date is None:
        return True
    if row.valid_from is not None and on_date < row.valid_from:
        return False
    if row.valid_to is not None and on_date > row.valid_to:
        return False
    return True


def class_teacher_assignments(
    db: Session,
    staff_id: int,
    school_id: int | None = None,
    class_id: int | None = None,
    academic_year_id: int | None = None,
    on_date: date | None = None,
) -> list[ClassTeacherAssignment]:
    """Current assignments by default.

    Passing an explicit ``on_date`` allows an as-of-history query; callers must
    opt into a past date rather than accidentally treating an expired
    assignment as a live responsibility.
    """
    if on_date is None:
        on_date = date.today()
    q = db.query(ClassTeacherAssignment).filter(
        ClassTeacherAssignment.staff_id == staff_id,
        ClassTeacherAssignment.is_active.is_(True),
    )
    if school_id is not None:
        q = q.filter(ClassTeacherAssignment.school_id == school_id)
    if class_id is not None:
        q = q.filter(ClassTeacherAssignment.class_id == class_id)
    if academic_year_id is not None:
        q = q.filter(
            or_(
                ClassTeacherAssignment.academic_year_id.is_(None),
                ClassTeacherAssignment.academic_year_id == academic_year_id,
            )
        )
    rows = q.all()
    return [row for row in rows if _active_window(row, on_date)]


def _class_has_explicit_assignment(
    db: Session, class_id: int, school_id: int | None = None
) -> bool:
    """Any explicit record for the class, including other teachers'.

    The legacy pointer is a compatibility cache for classes that never gained
    an explicit assignment. Once an administrator records a responsibility for
    the class — even for a different teacher, and even if that record is later
    deactivated — the pointer is stale and must not authorize anyone.
    """
    q = db.query(ClassTeacherAssignment.assignment_id).filter(
        ClassTeacherAssignment.class_id == class_id
    )
    if school_id is not None:
        q = q.filter(ClassTeacherAssignment.school_id == school_id)
    return q.first() is not None


def is_class_teacher(
    db: Session,
    staff_id: int | None,
    class_id: int,
    academic_year_id: int | None = None,
    on_date: date | None = None,
) -> bool:
    """Explicit responsibility first, legacy class pointer as a fallback."""
    if not staff_id:
        return False
    if class_teacher_assignments(
        db, staff_id, class_id=class_id,
        academic_year_id=academic_year_id, on_date=on_date,
    ):
        return True
    if _class_has_explicit_assignment(db, class_id):
        return False
    legacy = (
        db.query(SchoolClass.class_id)
        .filter(
            SchoolClass.class_id == class_id,
            SchoolClass.class_teacher_staff_id == staff_id,
        )
        .first()
    )
    return legacy is not None


def has_class_teacher_responsibility(
    db: Session,
    staff_id: int | None,
    class_id: int,
    school_id: int | None = None,
    academic_year_id: int | None = None,
    on_date: date | None = None,
) -> bool:
    """School/year/date-safe class-teacher check for authorization callers.

    ``is_class_teacher`` is intentionally broad for legacy reads; this variant
    additionally binds the explicit assignment to the caller's school and year
    and tolerates databases created before ``class_teacher_assignments``
    existed. The legacy class pointer is consulted only when no explicit
    assignment record exists for this class — a superseded pointer must not
    authorize another teacher, and a deactivated or expired responsibility
    must not be resurrected by it.
    """
    if not staff_id:
        return False

    has_assignments = inspect(db.connection()).has_table(
        ClassTeacherAssignment.__tablename__
    )
    if has_assignments:
        if class_teacher_assignments(
            db, staff_id, school_id=school_id, class_id=class_id,
            academic_year_id=academic_year_id, on_date=on_date,
        ):
            return True
        explicit = db.query(ClassTeacherAssignment.assignment_id).filter(
            ClassTeacherAssignment.staff_id == staff_id,
            ClassTeacherAssignment.class_id == class_id,
        )
        if school_id is not None:
            explicit = explicit.filter(
                ClassTeacherAssignment.school_id == school_id
            )
        if explicit.first() is not None:
            return False
        if _class_has_explicit_assignment(db, class_id, school_id):
            return False

    if school_id is None:
        return False
    return (
        db.query(SchoolClass.class_id)
        .filter(
            SchoolClass.class_id == class_id,
            SchoolClass.school_id == school_id,
            SchoolClass.class_teacher_staff_id == staff_id,
        )
        .first()
        is not None
    )


def teaching_assignments(
    db: Session,
    staff_id: int,
    class_id: int | None = None,
    subject_id: int | None = None,
    academic_year_id: int | None = None,
    on_date: date | None = None,
) -> list[TeacherClassSubject]:
    """Current assignments by default, like ``class_teacher_assignments``.

    An explicit ``on_date`` is an as-of-history query; omitting it must never
    treat an expired teaching assignment as a live authorization.
    """
    if on_date is None:
        on_date = date.today()
    q = db.query(TeacherClassSubject).filter(
        TeacherClassSubject.staff_id == staff_id,
        TeacherClassSubject.is_active.is_(True),
    )
    if class_id is not None:
        q = q.filter(TeacherClassSubject.class_id == class_id)
    if subject_id is not None:
        q = q.filter(TeacherClassSubject.subject_id == subject_id)
    if academic_year_id is not None:
        q = q.filter(
            or_(
                TeacherClassSubject.academic_year_id.is_(None),
                TeacherClassSubject.academic_year_id == academic_year_id,
            )
        )
    return [row for row in q.all() if _active_window(row, on_date)]


def teaches_subject(
    db: Session, staff_id: int | None, class_id: int, subject_id: int,
    academic_year_id: int | None = None, on_date: date | None = None,
) -> bool:
    if not staff_id:
        return False
    return bool(
        teaching_assignments(
            db, staff_id, class_id, subject_id, academic_year_id, on_date
        )
    )


def can_monitor_class(
    db: Session, staff_id: int | None, class_id: int,
    academic_year_id: int | None = None, on_date: date | None = None,
    *, school_id: int | None = None,
) -> bool:
    """Read access for the class: Class Teacher or assigned Subject Teacher.

    ``school_id`` binds the Class Teacher check to the caller's verified school,
    matching ``can_mark_attendance``. Subject assignments are resolved through
    the class id, which is already verified to belong to that school. This is a
    read-only grant; it never authorizes attendance writes or corrections.
    """
    if not staff_id:
        return False
    class_teacher = (
        has_class_teacher_responsibility(
            db, staff_id, class_id, school_id=school_id,
            academic_year_id=academic_year_id, on_date=on_date,
        )
        if school_id is not None
        else is_class_teacher(db, staff_id, class_id, academic_year_id, on_date)
    )
    return class_teacher or bool(
        teaching_assignments(
            db, staff_id, class_id=class_id,
            academic_year_id=academic_year_id, on_date=on_date,
        )
    )


def can_mark_attendance(
    db: Session, staff_id: int | None, class_id: int, subject_id: int | None = None,
    academic_year_id: int | None = None, on_date: date | None = None,
    *, school_id: int | None = None,
) -> bool:
    """Attendance ownership belongs to the assigned Class Teacher.

    ``subject_id`` is accepted for call-site compatibility only: a subject
    assignment never grants attendance writes, even when the same teacher also
    coordinates another class. Class Teacher responsibility is the sole grant.

    Authorization callers pass ``school_id`` from the verified session so an
    explicit responsibility from another school can never authorize a write.
    """
    del subject_id
    if not staff_id:
        return False
    if school_id is not None:
        return has_class_teacher_responsibility(
            db, staff_id, class_id, school_id=school_id,
            academic_year_id=academic_year_id, on_date=on_date,
        )
    return is_class_teacher(
        db, staff_id, class_id, academic_year_id, on_date
    )


def has_permission(
    db: Session, staff_id: int | None, school_id: int, permission_key: str
) -> bool:
    if not staff_id:
        return False
    return (
        db.query(TeacherPermission.permission_id)
        .filter(
            TeacherPermission.staff_id == staff_id,
            TeacherPermission.school_id == school_id,
            TeacherPermission.permission_key == permission_key,
            TeacherPermission.is_active.is_(True),
        )
        .first()
        is not None
    )


def require_teacher_actor(current_user) -> int:
    """Return the linked staff id or refuse an unlinked teacher account."""
    from common.exceptions import ForbiddenError

    if not current_user.linked_person_id:
        raise ForbiddenError("This teacher account isn't linked to a teacher record")
    return current_user.linked_person_id


def responsibilities(
    db: Session,
    staff_id: int,
    school_id: int | None = None,
    academic_year_id: int | None = None,
) -> dict:
    """A presentation-ready responsibility snapshot for nav and profile."""
    assignments = teaching_assignments(
        db, staff_id, academic_year_id=academic_year_id
    )
    class_rows = class_teacher_assignments(
        db, staff_id, school_id=school_id, academic_year_id=academic_year_id
    )
    legacy_classes = [
        row.class_id
        for row in db.query(SchoolClass).filter(
            SchoolClass.school_id == school_id,
            SchoolClass.class_teacher_staff_id == staff_id,
        ).all()
    ] if school_id is not None else []
    # Any explicit record (even inactive or belonging to another teacher)
    # supersedes the compatibility pointer. A deactivated or superseded
    # responsibility must not reappear as a "legacy" one in this snapshot.
    explicit_query = db.query(ClassTeacherAssignment.class_id)
    if school_id is not None:
        explicit_query = explicit_query.filter(
            ClassTeacherAssignment.school_id == school_id
        )
    superseded_class_ids = {row.class_id for row in explicit_query.all()}
    legacy_classes = [
        class_id for class_id in legacy_classes
        if class_id not in superseded_class_ids
    ]
    permissions = [
        row.permission_key
        for row in db.query(TeacherPermission).filter(
            TeacherPermission.staff_id == staff_id,
            TeacherPermission.is_active.is_(True),
        ).all()
    ]
    return {
        "staff_id": staff_id,
        "class_teacher_classes": [
            {
                "assignment_id": row.assignment_id,
                "class_id": row.class_id,
                "academic_year_id": row.academic_year_id,
                "responsibility_type": row.responsibility_type,
                "valid_from": row.valid_from,
                "valid_to": row.valid_to,
                "source": "assignment",
            }
            for row in class_rows
        ] + [
            {
                "assignment_id": None,
                "class_id": class_id,
                "academic_year_id": None,
                "responsibility_type": "primary",
                "valid_from": None,
                "valid_to": None,
                "source": "legacy",
            }
            for class_id in legacy_classes
        ],
        "subject_assignments": [
            {
                "id": row.id,
                "class_id": row.class_id,
                "subject_id": row.subject_id,
                "academic_year_id": row.academic_year_id,
                "valid_from": row.valid_from,
                "valid_to": row.valid_to,
                "is_active": row.is_active,
            }
            for row in assignments
        ],
        "permissions": sorted(set(permissions)),
    }


def is_admin_actor(current_user) -> bool:
    return is_school_admin(current_user.role)
