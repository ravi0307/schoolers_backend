import random
import re
import secrets
from datetime import date, timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import and_, exists, func, inspect, or_, tuple_

from common import teacher_scope
from common.models import (
    Staff,
    Parent,
    Student,
    ParentStudent,
    TeacherClassSubject,
    ClassTeacherAssignment,
    TeacherPermission,
    RouteStudent,
    Pilot,
    SchoolClass,
    School,
    User,
    Subject,
    AcademicYear,
    ClassEnrollment,
    ClassSubject,
    PromotionBatch,
    ClassMapping,
    Attendance,
)
from common.audit import bulk_modified_columns
from common.exceptions import AppError, ConflictError, NotFoundError
from common.email import (
    FIELD_LABELS,
    send_record_updated_email,
    send_staff_added_email,
    send_staff_removed_email,
    send_student_added_email,
    send_student_removed_email,
)
from common.logins import provision_login
from common.security import generate_temp_password, hash_password


# ---- Teachers (staff rows with person_type='teacher') ----
# The teachers table no longer exists: a teacher is a staff member whose
# person_type is 'teacher'. teacher_id is reported as an alias of staff_id so
# existing clients keep working unchanged.
TEACHER_PERSON_TYPE = "teacher"


# Fields that may be explicitly set to null via PATCH to clear their value.
# For other fields, None in PATCH means "omitted, leave unchanged".
CLEARABLE_NULL_FIELDS = {"date_of_joining"}


def _fmt_value(db: Session, field: str, value) -> str:
    if field == "class_id":
        row = db.query(SchoolClass.name).filter(
            SchoolClass.class_id == int(value), SchoolClass.is_active.is_(True)
        ).first()
        return row[0] if row else str(value)
    if field == "documents":
        docs = value or []
        return f"{len(docs)} document(s)" if docs else "(none)"
    if field == "photo_url":
        return "photo set" if value else "(none)"
    if value is None:
        return "(not set)"
    return str(value)


def _changed_fields(db: Session, obj, data: dict) -> list[tuple[str, object, object]]:
    changes = []
    for k, v in data.items():
        # date_of_joining can be cleared explicitly: None is a valid change.
        if v is None and k not in CLEARABLE_NULL_FIELDS:
            continue
        old = getattr(obj, k, None)
        if str(old) != str(v):
            changes.append((k, old, v))
    return changes


def _notify_record_update(
    db: Session,
    record_type: str,
    record_name: str,
    school_id: int,
    changes: list[tuple[str, object, object]],
    recipients: list[str],
) -> None:
    to_addrs = list(dict.fromkeys(addr.strip() for addr in recipients if addr and addr.strip()))
    if not changes or not to_addrs:
        return
    labeled = [
        (FIELD_LABELS.get(k, k.replace("_", " ").title()), _fmt_value(db, k, old), _fmt_value(db, k, new))
        for k, old, new in changes
    ]
    school_row = (
        db.query(School.name, School.primary_email, School.primary_contact)
        .filter(School.school_id == school_id)
        .first()
    )
    if school_row:
        school, school_email, school_phone = school_row[0], school_row[1], school_row[2]
    else:
        school, school_email, school_phone = school_name(db, school_id), None, None
    send_record_updated_email(
        record_type, record_name, school, labeled, to_addrs,
        db=db, school_email=school_email, school_phone=school_phone,
    )


def teacher_response(staff: Staff) -> dict:
    return {
        "teacher_id": staff.staff_id,
        "staff_id": staff.staff_id,
        "school_id": staff.school_id,
        "name": staff.name,
        "role": staff.role,
        "role_title": staff.role_title,
        "person_type": staff.person_type,
        "phone": staff.phone or "",
        "email": staff.email,
        "present_address": staff.present_address,
        "permanent_address": staff.permanent_address,
        "date_of_birth": staff.date_of_birth,
        "date_of_joining": staff.date_of_joining,
        "emergency_number": staff.emergency_number,
        "gender": staff.gender,
        "is_active": staff.is_active,
    }


def _teacher_query(db: Session, school_id: int):
    return db.query(Staff).filter(
        Staff.school_id == school_id,
        Staff.person_type == TEACHER_PERSON_TYPE,
        Staff.is_active.is_(True),
    )


def list_teachers(db: Session, school_id: int) -> list[dict]:
    rows = _teacher_query(db, school_id).order_by(Staff.name).all()
    return [teacher_response(r) for r in rows]


def get_teacher(db: Session, school_id: int, teacher_id: int) -> Staff | None:
    return _teacher_query(db, school_id).filter(Staff.staff_id == teacher_id).first()


def create_teacher(db: Session, school_id: int, data: dict) -> dict:
    values = {k: v for k, v in data.items() if k != "role_title"}
    values["role_title"] = data.get("role_title")
    # role is the free-text label; person_type is what the API actually keys on.
    values.setdefault("role", data.get("role_title") or "Teacher")
    staff = Staff(school_id=school_id, person_type=TEACHER_PERSON_TYPE, **values)
    db.add(staff)
    db.flush()
    # Same onboarding contract as staff: a login exists so the email can carry
    # working sign-in details.
    credentials = provision_login(
        db,
        school_id=school_id,
        role="teacher",
        name=staff.name or "",
        email=staff.email,
        linked_person_id=staff.staff_id,
    )
    db.commit()
    db.refresh(staff)
    if staff.email:
        school_email, school_phone = school_contact(db, school_id)
        username, password = credentials or (None, None)
        send_staff_added_email(
            school_name(db, school_id), staff.name, [staff.email],
            db=db, school_email=school_email, school_phone=school_phone,
            username=username, password=password,
        )
    return teacher_response(staff)


def update_teacher(db: Session, staff: Staff, data: dict) -> dict:
    changes = _changed_fields(db, staff, data)
    old_email = staff.email
    for k, v in data.items():
        # date_of_joining can be cleared explicitly: None is a valid value.
        if v is not None or k in CLEARABLE_NULL_FIELDS:
            setattr(staff, k, v)
    staff.person_type = TEACHER_PERSON_TYPE
    db.commit()
    db.refresh(staff)
    if changes:
        _notify_record_update(
            db, "Teacher", staff.name, staff.school_id, changes, [old_email, staff.email]
        )
    return teacher_response(staff)


def delete_teacher(db: Session, staff: Staff) -> None:
    staff.is_active = False
    # Keep any linked login from outliving the teacher record.
    db.query(User).filter(
        User.role == "teacher",
        User.linked_person_id == staff.staff_id,
        User.is_active.is_(True),
    ).update({User.is_active: False, **bulk_modified_columns()}, synchronize_session=False)
    db.commit()


def add_teaching_assignment(db: Session, school_id: int, data: dict) -> TeacherClassSubject:
    subject = db.query(Subject).filter(
        Subject.subject_id == data["subject_id"], Subject.school_id == school_id
    ).first()
    if not subject:
        raise ConflictError("Subject does not belong to this school")

    staff_id = data.get("staff_id", data.get("teacher_id"))
    teacher = get_teacher(db, school_id, staff_id) if staff_id else None
    if not teacher:
        raise ConflictError("Teacher does not belong to this school")

    school_class = db.query(SchoolClass).filter(
        SchoolClass.class_id == data["class_id"],
        SchoolClass.school_id == school_id,
        SchoolClass.is_active.is_(True),
    ).first()
    if not school_class:
        raise ConflictError("Class does not belong to this school")

    existing = (
        db.query(TeacherClassSubject)
        .filter(
            TeacherClassSubject.staff_id == staff_id,
            TeacherClassSubject.class_id == data["class_id"],
            TeacherClassSubject.subject_id == data["subject_id"],
        )
        .first()
    )
    if existing:
        raise ConflictError("This teacher is already assigned to that class and subject")

    academic_year_id = data.get("academic_year_id")
    if academic_year_id is not None:
        year = db.query(AcademicYear).filter(
            AcademicYear.year_id == academic_year_id,
            AcademicYear.school_id == school_id,
        ).first()
        if not year:
            raise ConflictError("Academic year does not belong to this school")

    valid_from = data.get("valid_from")
    valid_to = data.get("valid_to")
    if valid_from and valid_to and valid_from > valid_to:
        raise ConflictError("valid_from must be on or before valid_to")

    tcs = TeacherClassSubject(
        staff_id=staff_id,
        class_id=data["class_id"],
        subject_id=data["subject_id"],
        is_class_teacher=data.get("is_class_teacher", False),
        academic_year_id=academic_year_id,
        valid_from=valid_from,
        valid_to=valid_to,
        is_active=data.get("is_active", True),
    )
    db.add(tcs)
    db.commit()
    db.refresh(tcs)
    return tcs


def teaching_load(db: Session, teacher_id: int) -> list[TeacherClassSubject]:
    return (
        db.query(TeacherClassSubject)
        .filter(TeacherClassSubject.staff_id == teacher_id)
        .all()
    )


def _teacher_in_school(db: Session, school_id: int, staff_id: int) -> Staff:
    teacher = get_teacher(db, school_id, staff_id)
    if not teacher:
        raise ConflictError("Teacher does not belong to this school")
    return teacher


def _class_in_school(db: Session, school_id: int, class_id: int) -> SchoolClass:
    school_class = db.query(SchoolClass).filter(
        SchoolClass.class_id == class_id,
        SchoolClass.school_id == school_id,
        SchoolClass.is_active.is_(True),
    ).first()
    if not school_class:
        raise ConflictError("Class does not belong to this school")
    return school_class


def create_class_teacher_assignment(
    db: Session, school_id: int, data: dict, granted_by: int | None = None
) -> ClassTeacherAssignment:
    staff_id = data.get("staff_id", data.get("teacher_id"))
    _teacher_in_school(db, school_id, staff_id)
    _class_in_school(db, school_id, data["class_id"])

    academic_year_id = data.get("academic_year_id")
    if academic_year_id is not None:
        year = db.query(AcademicYear).filter(
            AcademicYear.year_id == academic_year_id,
            AcademicYear.school_id == school_id,
        ).first()
        if not year:
            raise ConflictError("Academic year does not belong to this school")

    valid_from, valid_to = data.get("valid_from"), data.get("valid_to")
    if valid_from and valid_to and valid_from > valid_to:
        raise ConflictError("valid_from must be on or before valid_to")

    row = ClassTeacherAssignment(
        school_id=school_id,
        staff_id=staff_id,
        class_id=data["class_id"],
        academic_year_id=academic_year_id,
        responsibility_type=data.get("responsibility_type", "primary"),
        valid_from=valid_from,
        valid_to=valid_to,
        is_active=data.get("is_active", True),
        modified_by=granted_by,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def list_class_teacher_assignments(
    db: Session,
    school_id: int,
    staff_id: int | None = None,
    class_id: int | None = None,
) -> list[ClassTeacherAssignment]:
    q = db.query(ClassTeacherAssignment).filter(
        ClassTeacherAssignment.school_id == school_id
    )
    if staff_id is not None:
        q = q.filter(ClassTeacherAssignment.staff_id == staff_id)
    if class_id is not None:
        q = q.filter(ClassTeacherAssignment.class_id == class_id)
    return q.order_by(ClassTeacherAssignment.class_id, ClassTeacherAssignment.assignment_id).all()


def deactivate_class_teacher_assignment(
    db: Session, school_id: int, assignment_id: int
) -> bool:
    row = db.query(ClassTeacherAssignment).filter(
        ClassTeacherAssignment.assignment_id == assignment_id,
        ClassTeacherAssignment.school_id == school_id,
    ).first()
    if not row:
        return False
    row.is_active = False
    db.commit()
    return True


def grant_teacher_permission(
    db: Session, school_id: int, staff_id: int, permission_key: str, granted_by: int
) -> TeacherPermission:
    _teacher_in_school(db, school_id, staff_id)
    row = db.query(TeacherPermission).filter(
        TeacherPermission.school_id == school_id,
        TeacherPermission.staff_id == staff_id,
        TeacherPermission.permission_key == permission_key,
    ).first()
    if row is None:
        row = TeacherPermission(
            school_id=school_id,
            staff_id=staff_id,
            permission_key=permission_key,
            granted_by=granted_by,
        )
        db.add(row)
    else:
        row.is_active = True
        row.granted_by = granted_by
    db.commit()
    db.refresh(row)
    return row


def revoke_teacher_permission(
    db: Session, school_id: int, staff_id: int, permission_key: str
) -> bool:
    row = db.query(TeacherPermission).filter(
        TeacherPermission.school_id == school_id,
        TeacherPermission.staff_id == staff_id,
        TeacherPermission.permission_key == permission_key,
    ).first()
    if not row:
        return False
    row.is_active = False
    db.commit()
    return True


# ---- Staff ----
def list_staff(db: Session, school_id: int, search: str | None = None) -> list[Staff]:
    q = db.query(Staff).filter(Staff.school_id == school_id, Staff.is_active.is_(True))
    if search:
        like = f"%{search}%"
        q = q.filter(or_(Staff.name.ilike(like), Staff.role.ilike(like)))
    return q.order_by(Staff.name).all()


def get_staff(db: Session, school_id: int, staff_id: int) -> Staff | None:
    return (
        db.query(Staff)
        .filter(Staff.school_id == school_id, Staff.staff_id == staff_id, Staff.is_active.is_(True))
        .first()
    )


def infer_person_type(role: str | None) -> str:
    """Best-effort person_type for older payloads that only send a role label.

    person_type is the discriminator everything else keys on, so clients that
    still say role="Pilot" must not silently become a plain staff member.
    """
    label = str(role or "").strip().lower()
    if "pilot" in label or "driver" in label:
        return "pilot"
    if "teacher" in label:
        return "teacher"
    if "admin" in label:
        return "admin"
    return "staff"


def is_subadmin_label(role: str | None) -> bool:
    """True when a staff role label names the Sub-Admin role.

    The Add Staff form submits the role as a free-text label; "Sub-Admin" is
    the one label that decides the login role the new account gets. Matching
    ignores case, spaces, hyphens and punctuation so a crafted variant
    ("subadmin", "SUB ADMIN") cannot slip past the assignment guard — and the
    guard keys on exactly this helper, so detection and enforcement can never
    disagree.
    """
    return re.sub(r"[^a-z]", "", str(role or "").lower()) == "subadmin"


def linked_login_roles(db: Session, staff_id: int) -> set[str]:
    """Roles of every users row linked to this staff record (any state).

    Read fresh from the database on each guard — the persisted role is the
    only thing the authorization decision may trust, never anything in the
    request. Inactive rows count too, so a deactivated Sub-Admin login is
    still a protected target.
    """
    return {
        row
        for (row,) in db.query(User.role).filter(User.linked_person_id == staff_id).all()
    }


def create_staff(db: Session, school_id: int, data: dict) -> Staff:
    values = dict(data)
    # A payload that does not choose a person_type must still be classified by
    # its role label; only an explicitly sent value is trusted as-is. The one
    # exception is the Sub-Admin label: it decides the login role below, so its
    # person_type is pinned to "admin" and a crafted person_type cannot
    # disagree with the privileged role the account actually receives.
    if is_subadmin_label(values.get("role")):
        values["person_type"] = "admin"
    elif values.get("person_type") is None:
        values["person_type"] = infer_person_type(values.get("role"))
    staff = Staff(school_id=school_id, **values)
    db.add(staff)
    db.flush()
    # Every new staff member gets a login so their onboarding email can carry
    # working sign-in details; a driver's login is provisioned with the rest
    # of the pilot wiring below. The Sub-Admin label is the only way the staff
    # form produces a privileged login: everything else stays teacher/staff,
    # exactly as before the role existed.
    if staff.person_type == "pilot" and not is_subadmin_label(staff.role):
        credentials = _sync_pilot_from_staff(
            db, staff, initial_password=generate_temp_password()
        )
    else:
        if is_subadmin_label(staff.role):
            login_role = "subadmin"
        else:
            login_role = "teacher" if staff.person_type == TEACHER_PERSON_TYPE else "staff"
        credentials = provision_login(
            db,
            school_id=school_id,
            role=login_role,
            name=staff.name or "",
            email=staff.email,
            linked_person_id=staff.staff_id,
        )
    db.commit()
    db.refresh(staff)
    if staff.email:
        school_email, school_phone = school_contact(db, school_id)
        username, password = credentials or (None, None)
        send_staff_added_email(
            school_name(db, school_id), staff.name, [staff.email],
            db=db, school_email=school_email, school_phone=school_phone,
            username=username, password=password,
        )
    return staff


def _sync_pilot_from_staff(
    db: Session, staff: Staff, initial_password: str | None = None
) -> tuple[str, str] | None:
    """Keep the driver row and driver login in step with the staff record.

    A driver needs a pilots row to exist at all, and every driver gets a login
    so the transport portal keeps working. The login id is the staff id.
    Returns (username, temp_password) only when this call creates the login —
    the one moment the plaintext password is knowable — else None.
    """
    pilot = db.query(Pilot).filter(Pilot.staff_id == staff.staff_id).first()
    user = (
        db.query(User)
        .filter(
            User.linked_person_id == staff.staff_id, User.role == "pilot"
        )
        .first()
    )

    if not staff.is_active:
        # A deactivated driver loses the driver row and the login with it.
        if pilot:
            pilot.is_active = False
        if user:
            user.is_active = False
        return None

    if pilot is None:
        pilot = Pilot(staff_id=staff.staff_id, is_active=True)
        db.add(pilot)
        db.flush()
    else:
        pilot.is_active = True

    credentials: tuple[str, str] | None = None
    if user is None:
        username = f"pilot_{staff.school_id}_{staff.staff_id}"
        password = initial_password or secrets.token_urlsafe(32)
        user = User(
            school_id=staff.school_id,
            role="pilot",
            username=username,
            email=staff.email or None,
            password_hash=hash_password(password),
            is_active=True,
        )
        db.add(user)
        db.flush()
        credentials = (username, password)
    else:
        user.school_id = staff.school_id
        user.is_active = True
    user.linked_person_id = staff.staff_id
    return credentials


def update_staff(db: Session, staff: Staff, data: dict) -> Staff:
    changes = _changed_fields(db, staff, data)
    old_email = staff.email
    old_label = staff.role
    old_active = staff.is_active
    for k, v in data.items():
        # date_of_joining can be cleared explicitly: None is a valid value.
        if v is not None or k in CLEARABLE_NULL_FIELDS:
            setattr(staff, k, v)
    if staff.person_type == "pilot" and not is_subadmin_label(staff.role):
        _sync_pilot_from_staff(db, staff)
    _sync_subadmin_login(db, staff, old_label=old_label, old_active=old_active)
    db.commit()
    db.refresh(staff)
    if changes:
        _notify_record_update(db, "Staff member", staff.name, staff.school_id, changes, [old_email, staff.email])
    return staff


def _sync_subadmin_login(
    db: Session, staff: Staff, *, old_label: str | None, old_active: bool
) -> None:
    """Keep the linked login's role and state in step with an edited record.

    Only the Sub-Admin boundary is synchronized, and only for logins in
    staff/teacher/subadmin roles: relabelling a record into Sub-Admin
    promotes its login, relabelling it out demotes a Sub-Admin login back to
    staff, and toggling is_active mirrors onto a Sub-Admin login so the
    activate/deactivate path closes through PATCH as well as DELETE. Admin
    logins and everything else are never touched here — existing behaviour
    for every other role is unchanged, and authorization for who may perform
    these edits lives in the router (common.authz), not here.
    """
    user = (
        db.query(User)
        .filter(
            User.linked_person_id == staff.staff_id,
            User.role.in_(("staff", "teacher", "subadmin")),
        )
        .first()
    )
    if user is None:
        return
    was_subadmin_label = is_subadmin_label(old_label)
    is_subadmin_label_now = is_subadmin_label(staff.role)
    if is_subadmin_label_now and not was_subadmin_label and user.role in ("staff", "teacher"):
        user.role = "subadmin"
    elif was_subadmin_label and not is_subadmin_label_now and user.role == "subadmin":
        user.role = "staff"
    if user.role == "subadmin" and staff.is_active != old_active:
        user.is_active = staff.is_active
    db.add(user)


def delete_staff(db: Session, staff: Staff) -> None:
    email = staff.email
    name = staff.name
    school = school_name(db, staff.school_id)
    staff.is_active = False
    # Block the login and drop the driver's route assignment with the driver.
    db.query(User).filter(
        User.linked_person_id == staff.staff_id, User.is_active.is_(True)
    ).update({User.is_active: False, **bulk_modified_columns()}, synchronize_session=False)
    for pilot in db.query(Pilot).filter(Pilot.staff_id == staff.staff_id).all():
        pilot.is_active = False
    db.commit()
    if email:
        school_email, school_phone = school_contact(db, staff.school_id)
        send_staff_removed_email(
            school, name, [email],
            db=db, school_email=school_email, school_phone=school_phone,
        )


def school_name(db: Session, school_id: int) -> str:
    row = db.query(School.name).filter(School.school_id == school_id).first()
    return row[0] if row else "your school"


def school_contact(db: Session, school_id: int) -> tuple[str | None, str | None]:
    """Verified signature details for a school — (primary email, phone)."""
    row = (
        db.query(School.primary_email, School.primary_contact)
        .filter(School.school_id == school_id)
        .first()
    )
    return (row[0], row[1]) if row else (None, None)


def parent_contact_for_student(db: Session, student_id: int) -> tuple[str | None, str | None]:
    """(name, email) of the first linked, active parent — used to address
    student lifecycle mail to the right person."""
    parent = _parent_for_student(db, student_id)
    if not parent:
        return None, None
    return parent.name, parent.email


def parent_email_for_student(db: Session, student_id: int) -> str | None:
    """The email of the first linked, active parent — used to notify about
    student lifecycle events (students themselves carry no email column)."""
    parent = _parent_for_student(db, student_id)
    return parent.email if parent and parent.email else None


def deactivate_school_staff(db: Session, school_id: int) -> int:
    """Mark every active staff member of a school inactive.

    Used when the school (i.e. its admin account) is removed by a master.
    Because teachers and pilots are staff rows, one pass covers every employee;
    their login accounts are blocked alongside.
    """
    staff_rows = (
        db.query(Staff)
        .filter(Staff.school_id == school_id, Staff.is_active.is_(True))
        .all()
    )
    for staff in staff_rows:
        staff.is_active = False
    for pilot in (
        db.query(Pilot)
        .join(Staff, Staff.staff_id == Pilot.staff_id)
        .filter(Staff.school_id == school_id, Pilot.is_active.is_(True))
        .all()
    ):
        pilot.is_active = False
    db.flush()
    return len(staff_rows)


def deactivate_school_students(db: Session, school_id: int) -> int:
    """Mark every active student of a school inactive."""
    result = (
        db.query(Student)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .update({Student.is_active: False, **bulk_modified_columns()}, synchronize_session=False)
    )
    db.flush()
    return int(result)


def deactivate_school_teachers(db: Session, school_id: int) -> int:
    """Mark every active teacher of a school inactive.

    Kept for callers that only want to retire teaching staff; the rows are
    staff records with person_type='teacher'.
    """
    result = (
        db.query(Staff)
        .filter(
            Staff.school_id == school_id,
            Staff.person_type == TEACHER_PERSON_TYPE,
            Staff.is_active.is_(True),
        )
        .update({Staff.is_active: False, **bulk_modified_columns()}, synchronize_session=False)
    )
    db.flush()
    return int(result)


def deactivate_school_parents(db: Session, school_id: int) -> int:
    """Mark every active parent of a school inactive."""
    result = (
        db.query(Parent)
        .filter(Parent.school_id == school_id, Parent.is_active.is_(True))
        .update({Parent.is_active: False, **bulk_modified_columns()}, synchronize_session=False)
    )
    db.flush()
    return int(result)


def deactivate_school_users(db: Session, school_id: int) -> int:
    """Block every login account that belongs to a school.

    Covers the school's admin, staff, teacher and parent accounts (and also the
    pilot users synced from staff rows) so nobody from a removed school can
    authenticate anymore.
    """
    result = (
        db.query(User)
        .filter(User.school_id == school_id, User.is_active.is_(True))
        .update({User.is_active: False, **bulk_modified_columns()}, synchronize_session=False)
    )
    db.flush()
    return int(result)


# ---- Parents ----
def list_parents(db: Session, school_id: int) -> list[Parent]:
    return db.query(Parent).filter(Parent.school_id == school_id, Parent.is_active.is_(True)).order_by(Parent.name).all()


def _norm_phone(value: object) -> str:
    """Comparable phone key: digits only, with the India country code (91)
    and a trunk zero stripped when the subscriber number follows, so
    +91 90000 0001, 09-000-0000 and 9000000001 all compare equal."""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    for prefix in ("91", "0"):
        if len(digits) > 10 and digits.startswith(prefix):
            digits = digits[len(prefix):]
    return digits[-10:] if len(digits) > 10 else digits


def match_parent_by_phone(db: Session, school_id: int, parent_data: dict) -> Parent | None:
    """An existing ACTIVE parent of this school reachable at the given phone.

    One account per parent-school: enrollment reuses the parent whose phone
    matches, so a second child of the same household lands on the same
    account instead of minting a duplicate. Phone (verified by the school's
    admin at enrollment time) is the matching key — never email alone, which
    would allow an account takeover by entering someone else's address.
    """
    phone = _norm_phone(parent_data.get("phone"))
    if not phone:
        return None
    for parent in (
        db.query(Parent)
        .filter(Parent.school_id == school_id, Parent.is_active.is_(True))
        .order_by(Parent.parent_id)
        .all()
    ):
        if _norm_phone(parent.phone) == phone:
            return parent
    return None


def refresh_parent_fields(parent: Parent, parent_data: dict) -> None:
    """Apply freshly-typed non-None contact fields onto an existing parent."""
    for key, value in parent_data.items():
        if value is not None:
            setattr(parent, key, value)


def link_parent_student(db: Session, parent_id: int, student_id: int) -> bool:
    """Idempotent linkage: re-enrolments and retries must not duplicate rows."""
    existing = (
        db.query(ParentStudent.id)
        .filter(
            ParentStudent.parent_id == parent_id,
            ParentStudent.student_id == student_id,
        )
        .first()
    )
    if existing:
        return False
    db.add(ParentStudent(parent_id=parent_id, student_id=student_id, relationship_="Parent"))
    db.commit()
    return True


def create_parent(db: Session, school_id: int, data: dict) -> Parent:
    parent = Parent(school_id=school_id, **data)
    db.add(parent)
    db.flush()
    # The login exists from the moment the parent does, so any later
    # onboarding email (or forgot-password) finds a real account.
    provision_login(
        db,
        school_id=school_id,
        role="parent",
        name=parent.name or "",
        email=parent.email,
        linked_person_id=parent.parent_id,
    )
    db.commit()
    db.refresh(parent)
    return parent


def get_parent(db: Session, school_id: int, parent_id: int) -> Parent | None:
    return db.query(Parent).filter(
        Parent.parent_id == parent_id,
        Parent.school_id == school_id,
        Parent.is_active.is_(True),
    ).first()


def _parent_for_student(db: Session, student_id: int) -> Parent | None:
    return (
        db.query(Parent)
        .join(ParentStudent, ParentStudent.parent_id == Parent.parent_id)
        .filter(
            ParentStudent.student_id == student_id,
            Parent.is_active.is_(True),
        )
        .order_by(Parent.parent_id)
        .first()
    )


def student_response(
    db: Session,
    student: Student,
    attendance_date=None,
    attendance_class_id: int | None = None,
) -> dict:
    classes = (
        {student.student_id: attendance_class_id}
        if attendance_class_id is not None else None
    )
    return student_responses(db, [student], attendance_date, classes)[0]


def student_responses(
    db: Session,
    students: list[Student],
    attendance_date=None,
    attendance_classes: dict[int, int] | None = None,
) -> list[dict]:
    """Serialise students with one batched lookup per relation.

    The list endpoint used to call a per-student helper, which produced an
    N+1 query pattern on schools with hundreds of students. Class names,
    parents, and attendance are now fetched for the whole page at once.

    ``attendance_classes`` binds each status lookup to the class that
    authorized the row; without it the legacy, class-agnostic lookup is kept
    for admin and parent callers.
    """
    if not students:
        return []

    student_ids = [student.student_id for student in students]
    class_ids = {student.class_id for student in students if student.class_id}
    class_names = {}
    if class_ids:
        class_names = dict(
            db.query(SchoolClass.class_id, SchoolClass.name)
            .filter(SchoolClass.class_id.in_(class_ids))
            .all()
        )

    parents: dict[int, Parent] = {}
    parent_rows = (
        db.query(ParentStudent.student_id, Parent)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .filter(
            ParentStudent.student_id.in_(student_ids),
            Parent.is_active.is_(True),
        )
        .order_by(ParentStudent.student_id, Parent.parent_id)
        .all()
    )
    for student_id, parent in parent_rows:
        parents.setdefault(student_id, parent)

    attendance_status: dict[int, str | None] = {}
    if attendance_date is not None:
        attendance_query = db.query(Attendance.student_id, Attendance.status).filter(
            Attendance.student_id.in_(student_ids),
            Attendance.date == attendance_date,
        )
        if attendance_classes is not None:
            pairs = [
                (student.student_id, attendance_classes.get(student.student_id))
                for student in students
                if attendance_classes.get(student.student_id) is not None
            ]
            if pairs:
                attendance_query = attendance_query.filter(
                    tuple_(Attendance.student_id, Attendance.class_id).in_(pairs)
                )
        attendance_rows = attendance_query.all()
        for student_id, status in attendance_rows:
            if student_id not in attendance_status:
                attendance_status[student_id] = (status or "").lower() or None

    responses = []
    for student in students:
        parent = parents.get(student.student_id)
        responses.append({
            "student_id": student.student_id,
            "school_id": student.school_id,
            "class_id": student.class_id,
            "class_name": class_names.get(student.class_id),
            "admission_no": student.admission_no,
            "roll_number": student.roll_number,
            "name": student.name,
            "date_of_birth": student.date_of_birth,
            "gender": student.gender,
            "photo_url": student.photo_url,
            "aadhaar_number": student.aadhaar_number,
            "birth_certificate_number": student.birth_certificate_number,
            "documents": student.documents or [],
            "present_today": student.present_today,
            "attendance_status": attendance_status.get(student.student_id),
            "parent_id": parent.parent_id if parent else None,
            "parent_name": parent.name if parent else None,
            "parent_phone": parent.phone if parent else None,
            "parent_email": parent.email if parent else None,
            "parent_address": parent.address if parent else None,
            "parent_emergency_number": parent.emergency_number if parent else None,
        })
    return responses


def create_student_parent(
    db: Session,
    school_id: int,
    student_id: int,
    parent_data: dict,
) -> tuple[Parent, tuple[str, str] | None]:
    """Attach a brand-new parent to a student.

    Returns (parent, credentials): the parent gets a login at creation time so
    the enrolment email can carry working sign-in details, and the credentials
    are returned only at this creation moment.
    """
    parent = Parent(school_id=school_id, **parent_data)
    db.add(parent)
    try:
        db.flush()
    except IntegrityError:
        # Two concurrent enrolments for the same household raced past the
        # phone match; the (school_id, phone) unique index broke the tie so
        # only one parent account exists. Surface it, never 500.
        db.rollback()
        raise ConflictError(
            "A parent account with this phone already exists for this school"
        )
    db.add(ParentStudent(parent_id=parent.parent_id, student_id=student_id, relationship_="Parent"))
    credentials = provision_login(
        db,
        school_id=school_id,
        role="parent",
        name=parent.name or "",
        email=parent.email,
        linked_person_id=parent.parent_id,
    )
    db.commit()
    db.refresh(parent)
    return parent, credentials


def update_student_parent(
    db: Session,
    school_id: int,
    student_id: int,
    parent_id: int | None,
    parent_data: dict,
) -> tuple[Parent | None, tuple[str, str] | None]:
    """Attach or replace the student's parent, reusing existing accounts.

    Returns (parent, credentials). Credentials are present ONLY at the moment
    a login is freshly provisioned (first-time account; the caller emails
    them once). A reused account — matched by phone, or linked by parent_id —
    keeps its username and password untouched and returns no credentials.
    """
    parent = _parent_for_student(db, student_id)
    if parent_id is not None:
        parent = (
            db.query(Parent)
            .filter(
                Parent.parent_id == parent_id,
                Parent.school_id == school_id,
                Parent.is_active.is_(True),
            )
            .first()
        )
        if parent is None:
            return None, None
        if not _parent_for_student(db, student_id):
            db.add(ParentStudent(parent_id=parent_id, student_id=student_id, relationship_="Parent"))
    elif parent is None and parent_data:
        # Same household, second child? Reuse the school's existing parent
        # account instead of minting a duplicate identity + login.
        reused = match_parent_by_phone(db, school_id, parent_data)
        if reused is not None:
            refresh_parent_fields(reused, parent_data)
            db.add(ParentStudent(parent_id=reused.parent_id, student_id=student_id, relationship_="Parent"))
            db.commit()
            db.refresh(reused)
            return reused, None
        return create_student_parent(db, school_id, student_id, parent_data)

    if parent is not None:
        refresh_parent_fields(parent, parent_data)
        db.commit()
        db.refresh(parent)
    return parent, None


def children_of_parent(db: Session, parent_id: int) -> list[Student]:
    # Phase 0 school guard: a linkage row alone is not trusted across
    # schools. The join requires parent and student to share a school, so
    # corrupt or guessed linkages spanning schools return nothing instead
    # of leaking the other school's children.
    return (
        db.query(Student)
        .join(ParentStudent, ParentStudent.student_id == Student.student_id)
        .join(Parent, Parent.parent_id == ParentStudent.parent_id)
        .filter(
            ParentStudent.parent_id == parent_id,
            Student.is_active.is_(True),
            Student.school_id == Parent.school_id,
        )
        .all()
    )


# ---- Students ----
def list_students(
    db: Session,
    school_id: int,
    search: str | None = None,
    class_id: int | None = None,
    unassigned_only: bool = False,
    page: int = 1,
    page_size: int = 25,
    attendance_date=None,
    include_inactive: bool = False,
) -> tuple[list[Student], int]:
    q = db.query(Student).filter(Student.school_id == school_id)
    if not include_inactive:
        q = q.filter(Student.is_active.is_(True))
    if class_id:
        q = q.filter(Student.class_id == class_id)
    if unassigned_only:
        q = q.filter(
            ~exists().where(RouteStudent.student_id == Student.student_id)
        )
    if search:
        like = f"%{search}%"
        q = q.filter(
            or_(
                Student.name.ilike(like),
                Student.admission_no.ilike(like),
                Student.roll_number.ilike(like),
            )
        )
    total = q.count()
    rows = (
        q.order_by(Student.name)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return rows, total


def students_summary(db: Session, school_id: int, the_date=None) -> dict:
    """Return summary counts for the student dashboard.

    Attendance status is evaluated from the Attendance table for `the_date`
    (defaults to today), so unmarked students are distinguished from present
    and absent rather than being lumped into present.
    """
    from datetime import date as _date
    if the_date is None:
        the_date = _date.today()
    base = db.query(Student).filter(Student.school_id == school_id)
    total_students = base.count()
    active_students = base.filter(Student.is_active.is_(True)).count()

    present = (
        db.query(Attendance.student_id)
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id, Student.is_active.is_(True), Attendance.date == the_date, Attendance.status.ilike("present"))
        .distinct()
        .count()
    )
    absent = (
        db.query(Attendance.student_id)
        .join(Student, Student.student_id == Attendance.student_id)
        .filter(Student.school_id == school_id, Student.is_active.is_(True), Attendance.date == the_date, Attendance.status.ilike("absent"))
        .distinct()
        .count()
    )
    marked = present + absent
    not_marked_today = max(active_students - marked, 0)

    return {
        "total_students": total_students,
        "active_students": active_students,
        "present_today": present,
        "absent_today": absent,
        "not_marked_today": not_marked_today,
    }


def get_student(db: Session, school_id: int, student_id: int) -> Student | None:
    return db.query(Student).filter(Student.school_id == school_id, Student.student_id == student_id, Student.is_active.is_(True)).first()


# ---- Teacher Portal student directory ---------------------------------------
# A teacher's roster is not the school directory: every row must be justified
# by a current responsibility for the class, and the projection must never
# carry identity documents or parent/guardian data.

TEACHER_STUDENT_FIELDS = (
    "student_id", "school_id", "class_id", "class_name", "admission_no",
    "roll_number", "name", "date_of_birth", "gender", "photo_url",
    "present_today", "attendance_status",
)

ACTIVE_ENROLLMENT_STATUSES = ("enrolled", "promoted", "retained", "new")
MARKED_ATTENDANCE_STATUSES = ("present", "absent", "leave")


def _teacher_scoped_class_ids(
    db: Session, school_id: int, staff_id: int, academic_year_id: int | None
) -> list[int]:
    """Union of class-teacher and subject-teaching responsibilities.

    ``responsibilities`` already applies active/effective-date rules and drops
    deferred legacy pointers; the class rows are additionally bound to the
    JWT school because subject assignments carry no school column of their own.
    """
    snapshot = teacher_scope.responsibilities(
        db, staff_id, school_id, academic_year_id
    )
    class_ids = {
        row["class_id"] for row in snapshot["class_teacher_classes"]
    } | {row["class_id"] for row in snapshot["subject_assignments"]}
    if not class_ids:
        return []
    return [
        row[0]
        for row in db.query(SchoolClass.class_id).filter(
            SchoolClass.class_id.in_(class_ids),
            SchoolClass.school_id == school_id,
            SchoolClass.is_active.is_(True),
        ).all()
    ]


def _school_academic_year(
    db: Session, school_id: int, year_id: int | None = None
) -> AcademicYear | None:
    q = db.query(AcademicYear).filter(AcademicYear.school_id == school_id)
    if year_id is not None:
        return q.filter(AcademicYear.year_id == year_id).first()
    today = date.today()
    current = q.filter(
        AcademicYear.is_active.is_(True),
        AcademicYear.start_date <= today,
        AcademicYear.end_date >= today,
    ).order_by(AcademicYear.start_date.desc(), AcademicYear.year_id.desc()).first()
    if current:
        return current
    return q.filter(AcademicYear.is_active.is_(True)).order_by(
        AcademicYear.start_date.desc(), AcademicYear.year_id.desc()
    ).first()


def _teacher_student_base_query(
    db: Session,
    school_id: int,
    class_ids: list[int],
    academic_year_id: int | None,
    status: str,
    class_id: int | None,
):
    """Status/year/class scope before search and attendance filters.

    Returns ``(query, effective_class)``. A year-scoped roster qualifies
    through the enrollment class for that year; without a year the student's
    current cached class remains the basis for every decision.
    """
    if not class_ids:
        return None, None
    if academic_year_id is not None:
        # A year must belong to this school, and the historical enrollment
        # class (not today's cached student.class_id) must be in the teacher's
        # responsibility set for that year.
        if _school_academic_year(db, school_id, academic_year_id) is None:
            return None, None
        effective_class = (
            db.query(ClassEnrollment.class_id)
            .filter(
                ClassEnrollment.student_id == Student.student_id,
                ClassEnrollment.academic_year_id == academic_year_id,
                ClassEnrollment.status.in_(ACTIVE_ENROLLMENT_STATUSES),
                ClassEnrollment.class_id.in_(class_ids),
            )
            .limit(1)
            # The historical `not_marked` filter nests this scalar inside an
            # EXISTS, two SELECT levels below the roster student. SQLAlchemy
            # 2.0 auto-correlates only the immediate parent, so bind this
            # scalar to the outer Student row explicitly.
            .correlate(Student)
            .scalar_subquery()
        )
        q = db.query(Student).filter(
            Student.school_id == school_id,
            effective_class.is_not(None),
        )
    else:
        effective_class = Student.class_id
        q = db.query(Student).filter(
            Student.school_id == school_id,
            Student.class_id.in_(class_ids),
        )
    if class_id is not None:
        q = q.filter(effective_class == class_id)
    if status == "active":
        q = q.filter(Student.is_active.is_(True))
    elif status == "inactive":
        q = q.filter(Student.is_active.is_(False))
    return q, effective_class


def _teacher_student_attendance_filter(q, the_date: date, category: str | None, effective_class):
    if the_date is None:
        return q
    if category is None:
        return q
    attendance_match = and_(
        Attendance.student_id == Student.student_id,
        Attendance.class_id == effective_class,
        Attendance.date == the_date,
    )
    if category == "not_marked":
        return q.filter(
            ~exists().where(
                and_(
                    attendance_match,
                    func.lower(Attendance.status).in_(MARKED_ATTENDANCE_STATUSES),
                )
            )
        )
    return q.join(Attendance, attendance_match).filter(
        func.lower(Attendance.status) == category
    )


def _teacher_student_order(q, sort_by: str, sort_dir: str, effective_class):
    sort_columns = {
        "name": Student.name,
        "admission_no": Student.admission_no,
        "roll_number": Student.roll_number,
        "class_name": SchoolClass.name,
    }
    column = sort_columns[sort_by]  # allowlist only; no client-built SQL
    if sort_by == "class_name":
        q = q.join(SchoolClass, SchoolClass.class_id == effective_class)
    ordered = column.asc() if sort_dir == "asc" else column.desc()
    return q.order_by(ordered, Student.student_id.asc())


def _teacher_average_attendance(
    db: Session, base_query, the_date: date, effective_class
) -> float | None:
    """Present / marked percent over the 30 days ending on ``the_date``.

    Only real Attendance rows count. Unmarked days are absent from the marked
    denominator, and a window with no marked rows yields None (never 0%).
    Rows are bound to the same class that qualified the student.
    """
    if base_query is None:
        return None
    try:
        date_from = the_date - timedelta(days=29)
    except OverflowError:
        date_from = date.min
    student_ids = base_query.with_entities(
        Student.student_id.label("student_id"),
        effective_class.label("effective_class_id"),
    ).subquery()
    rows = (
        db.query(func.lower(Attendance.status), func.count())
        .join(
            student_ids,
            and_(
                student_ids.c.student_id == Attendance.student_id,
                student_ids.c.effective_class_id == Attendance.class_id,
            ),
        )
        .filter(
            Attendance.date >= date_from,
            Attendance.date <= the_date,
            func.lower(Attendance.status).in_(MARKED_ATTENDANCE_STATUSES),
        )
        .group_by(func.lower(Attendance.status))
        .all()
    )
    counts = {status: count for status, count in rows}
    marked = sum(counts.values())
    if not marked:
        return None
    return round(counts.get("present", 0) / marked * 100, 2)


def _project_teacher_student(
    student: Student,
    response: dict,
    effective_class_id: int | None = None,
    class_name: str | None = None,
) -> dict:
    projected = {key: response.get(key) for key in TEACHER_STUDENT_FIELDS}
    if effective_class_id is not None:
        projected["class_id"] = effective_class_id
    if class_name is not None:
        projected["class_name"] = class_name
    projected["is_active"] = bool(student.is_active)
    return projected


def teacher_student_directory(
    db: Session,
    school_id: int,
    staff_id: int,
    *,
    search: str | None = None,
    class_id: int | None = None,
    academic_year_id: int | None = None,
    status: str = "active",
    attendance_date: date | None = None,
    attendance_category: str | None = None,
    sort_by: str = "name",
    sort_dir: str = "asc",
    page: int = 1,
    page_size: int = 25,
) -> dict:
    class_ids = _teacher_scoped_class_ids(
        db, school_id, staff_id, academic_year_id
    )
    base, effective_class = _teacher_student_base_query(
        db, school_id, class_ids, academic_year_id, status, class_id
    )
    total_students = base.count() if base is not None else 0
    the_date = attendance_date or date.today()
    summary = {
        "my_classes": len(class_ids),
        "total_students": total_students,
        "average_attendance": _teacher_average_attendance(
            db, base, the_date, effective_class
        ),
        "class_average": None,
    }
    if base is None:
        return {
            "students": [], "total": 0, "page": page,
            "page_size": page_size, "summary": summary,
        }

    q = base
    if search:
        like = f"%{search}%"
        q = q.filter(
            or_(
                Student.name.ilike(like),
                Student.admission_no.ilike(like),
                Student.roll_number.ilike(like),
            )
        )
    q = _teacher_student_attendance_filter(
        q, the_date, attendance_category, effective_class
    )
    total = q.count()
    paged = (
        _teacher_student_order(q, sort_by, sort_dir, effective_class)
        .add_columns(effective_class.label("effective_class_id"))
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    rows = []
    attendance_classes: dict[int, int] = {}
    for student, resolved_class_id in paged:
        rows.append(student)
        if resolved_class_id is not None:
            attendance_classes[student.student_id] = resolved_class_id
    class_names = {}
    if attendance_classes:
        class_names = dict(
            db.query(SchoolClass.class_id, SchoolClass.name)
            .filter(SchoolClass.class_id.in_(set(attendance_classes.values())))
            .all()
        )
    responses = student_responses(db, rows, the_date, attendance_classes)
    return {
        "students": [
            _project_teacher_student(
                student,
                response,
                attendance_classes.get(student.student_id),
                class_names.get(attendance_classes.get(student.student_id)),
            )
            for student, response in zip(rows, responses)
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
        "summary": summary,
    }


def _class_teacher_name(
    db: Session, school_id: int, class_id: int, year_id: int | None
) -> str | None:
    today = date.today()
    q = (
        db.query(Staff.name)
        .join(
            ClassTeacherAssignment,
            ClassTeacherAssignment.staff_id == Staff.staff_id,
        )
        .filter(
            ClassTeacherAssignment.school_id == school_id,
            ClassTeacherAssignment.class_id == class_id,
            ClassTeacherAssignment.is_active.is_(True),
            or_(
                ClassTeacherAssignment.valid_from.is_(None),
                ClassTeacherAssignment.valid_from <= today,
            ),
            or_(
                ClassTeacherAssignment.valid_to.is_(None),
                ClassTeacherAssignment.valid_to >= today,
            ),
        )
    )
    if year_id is not None:
        q = q.filter(
            or_(
                ClassTeacherAssignment.academic_year_id.is_(None),
                ClassTeacherAssignment.academic_year_id == year_id,
            )
        )
    row = q.order_by(ClassTeacherAssignment.assignment_id.desc()).first()
    if row:
        return row[0]
    # A deactivated/expired explicit record means no current class teacher; do
    # not fall back to the compatibility pointer in that case.
    if db.query(ClassTeacherAssignment.assignment_id).filter(
        ClassTeacherAssignment.school_id == school_id,
        ClassTeacherAssignment.class_id == class_id,
    ).first():
        return None
    legacy = (
        db.query(Staff.name)
        .select_from(SchoolClass)
        .join(Staff, Staff.staff_id == SchoolClass.class_teacher_staff_id)
        .filter(
            SchoolClass.class_id == class_id,
            SchoolClass.school_id == school_id,
        )
        .first()
    )
    return legacy[0] if legacy else None


def _teacher_subjects(
    db: Session,
    school_id: int,
    staff_id: int,
    class_id: int,
    year_id: int | None,
    is_class_teacher: bool,
) -> list[dict]:
    taught = {
        row.subject_id
        for row in teacher_scope.teaching_assignments(
            db, staff_id, class_id=class_id, academic_year_id=year_id
        )
    }
    ownership = {subject_id: "teaches" for subject_id in taught}
    if is_class_teacher:
        offered: list[int] = []
        if inspect(db.connection()).has_table(ClassSubject.__tablename__):
            offered = [
                row[0]
                for row in db.query(ClassSubject.subject_id).filter(
                    ClassSubject.class_id == class_id
                ).all()
            ]
        if not offered:
            today = date.today()
            fallback = db.query(TeacherClassSubject.subject_id).filter(
                TeacherClassSubject.class_id == class_id,
                TeacherClassSubject.is_active.is_(True),
                or_(
                    TeacherClassSubject.valid_from.is_(None),
                    TeacherClassSubject.valid_from <= today,
                ),
                or_(
                    TeacherClassSubject.valid_to.is_(None),
                    TeacherClassSubject.valid_to >= today,
                ),
            )
            if year_id is not None:
                fallback = fallback.filter(
                    or_(
                        TeacherClassSubject.academic_year_id.is_(None),
                        TeacherClassSubject.academic_year_id == year_id,
                    )
                )
            offered = [row[0] for row in fallback.all()]
        for subject_id in offered:
            ownership.setdefault(subject_id, "read_only")
    if not ownership:
        return []
    names = dict(
        db.query(Subject.subject_id, Subject.name).filter(
            Subject.school_id == school_id,
            Subject.subject_id.in_(ownership),
        ).all()
    )
    return [
        {
            "subject_id": subject_id,
            "subject_name": names.get(subject_id),
            "ownership": owner,
        }
        for subject_id, owner in sorted(ownership.items())
    ]


def _teacher_attendance_summary(
    db: Session, student_id: int, class_id: int, date_from: date, date_to: date
) -> dict | None:
    rows = (
        db.query(func.lower(Attendance.status), func.count())
        .filter(
            Attendance.student_id == student_id,
            Attendance.class_id == class_id,
            Attendance.date >= date_from,
            Attendance.date <= date_to,
        )
        .group_by(func.lower(Attendance.status))
        .all()
    )
    if not rows:
        return None
    counts = dict(rows)
    present = counts.get("present", 0)
    absent = counts.get("absent", 0)
    leave = counts.get("leave", 0)
    marked = present + absent + leave
    return {
        "percent": round(present / marked * 100, 2) if marked else None,
        "present": present,
        "absent": absent,
        "leave": leave,
        "total_marked": marked,
        "date_from": date_from,
        "date_to": date_to,
    }


def teacher_student_detail(
    db: Session,
    school_id: int,
    staff_id: int,
    student_id: int,
    *,
    academic_year_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict | None:
    """One authorized student, or None for every unknown/outsider case."""
    student = (
        db.query(Student)
        .filter(Student.student_id == student_id, Student.school_id == school_id)
        .first()
    )
    if student is None:
        return None
    class_ids = _teacher_scoped_class_ids(
        db, school_id, staff_id, academic_year_id
    )
    effective_class_id = student.class_id
    year = None
    if academic_year_id is not None:
        year = _school_academic_year(db, school_id, academic_year_id)
        if year is None:
            return None
        enrollment = (
            db.query(ClassEnrollment)
            .filter(
                ClassEnrollment.student_id == student_id,
                ClassEnrollment.academic_year_id == academic_year_id,
                ClassEnrollment.status.in_(ACTIVE_ENROLLMENT_STATUSES),
                ClassEnrollment.class_id.in_(class_ids),
            )
            .first()
        )
        if enrollment is None:
            return None
        effective_class_id = enrollment.class_id
    elif effective_class_id not in class_ids:
        return None

    if year is None:
        year = _school_academic_year(db, school_id, academic_year_id)
    is_class_teacher = teacher_scope.has_class_teacher_responsibility(
        db, staff_id, effective_class_id, school_id, academic_year_id
    )
    if date_from is None or date_to is None:
        today = date.today()
        default_from = today - timedelta(days=89)
        default_to = today
        if year is not None:
            default_from, default_to = year.start_date, year.end_date
        date_from = date_from or default_from
        date_to = date_to or default_to
    if date_from > date_to:
        raise AppError("date_from cannot be after date_to", status_code=400)

    effective_class_name = (
        db.query(SchoolClass.name)
        .filter(
            SchoolClass.class_id == effective_class_id,
            SchoolClass.school_id == school_id,
        )
        .scalar()
    )
    response = student_response(
        db, student, date.today(), effective_class_id
    )
    detail = _project_teacher_student(
        student, response, effective_class_id, effective_class_name
    )
    detail.update({
        "class_teacher_name": _class_teacher_name(
            db, school_id, effective_class_id, academic_year_id
        ),
        "academic_year_id": year.year_id if year else None,
        "academic_year_name": year.name if year else None,
        "subjects": _teacher_subjects(
            db, school_id, staff_id, effective_class_id,
            academic_year_id, is_class_teacher,
        ),
        "attendance": _teacher_attendance_summary(
            db, student_id, effective_class_id, date_from, date_to
        ),
    })
    return detail


def create_student(db: Session, school_id: int, data: dict) -> Student:
    # Validate that the class belongs to this school and is active.
    class_id = data.get("class_id")
    if class_id is None:
        raise AppError("Class is required", status_code=400)
    school_class = (
        db.query(SchoolClass)
        .filter(
            SchoolClass.class_id == int(class_id),
            SchoolClass.school_id == school_id,
            SchoolClass.is_active.is_(True),
        )
        .first()
    )
    if school_class is None:
        raise AppError("Class not found or does not belong to this school", status_code=400)

    # Generate admission_no if not provided.
    if not data.get("admission_no"):
        data["admission_no"] = f"S{school_id:03d}-{random.randint(1000, 9999)}"

    # Auto-generate roll_number server-side (never manual input, never
    # regenerated on edit). Lock the school row to serialize concurrent
    # enrolments so two requests cannot receive the same roll number.
    # SQLite does not support FOR UPDATE; on SQLite we skip the explicit lock
    # (single-writer model means concurrency is already serialized).
    from sqlalchemy import text as _text
    bind = db.get_bind()
    if bind.dialect.name != "sqlite":
        db.execute(_text("SELECT 1 FROM schoolers.schools WHERE school_id = :sid FOR UPDATE"), {"sid": school_id})
    existing_count = (
        db.query(Student)
        .filter(Student.school_id == school_id, Student.roll_number.is_not(None))
        .count()
    )
    roll_number = f"SCH{school_id:03d}-{existing_count + 1:04d}"
    data["roll_number"] = roll_number

    student = Student(school_id=school_id, **data)
    db.add(student)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Retry once: a concurrent enrolment may have taken this roll number.
        existing_count = (
            db.query(Student)
            .filter(Student.school_id == school_id, Student.roll_number.is_not(None))
            .count()
        )
        roll_number = f"SCH{school_id:03d}-{existing_count + 1:04d}"
        data["roll_number"] = roll_number
        student = Student(school_id=school_id, **data)
        db.add(student)
        db.commit()
    db.refresh(student)
    return student


def update_student(db: Session, student: Student, data: dict) -> Student:
    for k, v in data.items():
        if v is not None:
            setattr(student, k, v)
    db.commit()
    db.refresh(student)
    return student


def update_student_with_changes(
    db: Session,
    school_id: int,
    student: Student,
    data: dict,
    parent_id: int | None,
    parent_data: dict,
) -> Student:
    """Apply the student (and optional parent) edits done through the admin
    portal and email the parent(s) with the changed fields.

    When a parent link is established for the first time (this is the child's
    effective enrollment for that parent) the parent gets the proper
    enrollment welcome email — with fresh sign-in details when a new account
    was provisioned, or the existing-account notice when an account was
    reused — instead of a generic record-update mail that would carry no
    credentials.
    """
    old_parent = _parent_for_student(db, student.student_id)
    old_email = old_parent.email if old_parent else None

    changes = _changed_fields(db, student, data)

    for key, value in parent_data.items():
        if value is None:
            continue
        old = getattr(old_parent, key, None) if old_parent else None
        if str(old) != str(value):
            changes.append((key, old, value))

    update_student(db, student, data)
    new_parent, credentials = update_student_parent(db, school_id, student.student_id, parent_id, parent_data)

    if old_parent is None and new_parent is not None:
        # First link for this parent: enrolment email with the correct
        # sign-in information, exactly like POST /students.
        school_email, school_phone = school_contact(db, school_id)
        username, password = credentials or (None, None)
        send_student_added_email(
            school_name(db, school_id),
            student.name,
            [new_parent.email] if new_parent.email else [],
            db=db,
            school_email=school_email,
            school_phone=school_phone,
            recipient_name=new_parent.name,
            username=username,
            password=password,
            existing_account=credentials is None,
        )
    elif changes:
        new_email = new_parent.email if new_parent else None
        _notify_record_update(db, "Student", student.name, school_id, changes, [old_email, new_email])
    return student


def delete_student(db: Session, student: Student) -> None:
    parent_name, parent_email = parent_contact_for_student(db, student.student_id)
    school = school_name(db, student.school_id)
    school_email, school_phone = school_contact(db, student.school_id)
    student.is_active = False
    db.commit()
    if parent_email:
        send_student_removed_email(
            school, student.name, [parent_email],
            db=db, school_email=school_email, school_phone=school_phone,
            recipient_name=parent_name,
        )


# ---- Promotion and carry-forward (Phase 5) ----
# students.class_id is the CURRENT-class cache; class_enrollments is the
# history. Promotion writes enrollment rows plus the cache update in ONE
# transaction; published marks/sessions keep pointing at student_id (and
# sessions embed class-at-time), so history is never rewritten.


_ACTIVE_ENROLLMENT = ("enrolled", "promoted", "retained", "new")


def get_academic_year(db: Session, school_id: int, year_id: int):
    return (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id, AcademicYear.year_id == year_id)
        .first()
    )


def _bump_year_date(value, new_year: int):
    """Move a date to another year, clamping 29 Feb to the 28th."""
    try:
        return value.replace(year=new_year)
    except ValueError:
        return value.replace(year=new_year, day=28)


def _next_year_name(current: AcademicYear) -> str:
    """Derive the following year's label from the current one.

    The seeded convention is `2026-27` (or `2026-2027`). Anything else falls
    back to deriving the label from the start/end dates.
    """
    match = re.match(r"^(\d{4})-(\d{2}|\d{4})$", (current.name or "").strip())
    if match:
        start = int(match.group(1)) + 1
        tail = match.group(2)
        suffix = str(start + 1)[-2:] if len(tail) == 2 else str(start + 1)
        return f"{start}-{suffix}"
    start_year = current.start_date.year + 1
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def get_or_create_promotion_context(db: Session, school_id: int) -> dict:
    """Return the current and next academic year for the promotion screen.

    "Current" is the active year (else the latest by start date). "Next" is
    the nearest year after it; when the school has none yet it is created
    idempotently from the current year's dates so the target dropdown is
    never empty. The created year is inactive until the admin promotes.
    """
    years = (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id)
        .order_by(AcademicYear.start_date)
        .all()
    )
    if not years:
        raise NotFoundError("No academic year configured for this school")

    # Pick the latest active year (not the earliest) so the promotion screen
    # defaults to the current year instead of an obsolete one.
    current = next((y for y in reversed(years) if y.is_active), years[-1])
    # Prevent runaway auto-creation when the school has no active year.
    # If current is inactive we treat the current year as the "next" and
    # never auto-provision, otherwise the dashboard would create a new
    # inactive year on every load.
    if not current.is_active:
        following = [y for y in years if y.start_date > current.start_date]
        nxt = following[0] if following else current
    else:
        following = [y for y in years if y.start_date > current.start_date]
        if following:
            nxt = following[0]
        else:
            start = _bump_year_date(current.start_date, current.start_date.year + 1)
            end = _bump_year_date(current.end_date, current.end_date.year + 1)
            nxt = AcademicYear(
                school_id=school_id,
                name=_next_year_name(current),
                start_date=start,
                end_date=end,
                is_active=False,
                is_founding=False,
            )
            db.add(nxt)
            try:
                db.commit()
            except Exception:
                db.rollback()
                nxt = (
                    db.query(AcademicYear)
                    .filter(
                        AcademicYear.school_id == school_id,
                        AcademicYear.name == _next_year_name(current),
                    )
                    .first()
                )
                if nxt is None:
                    raise
            else:
                db.refresh(nxt)

    fresh = (
        db.query(AcademicYear)
        .filter(AcademicYear.school_id == school_id)
        .order_by(AcademicYear.start_date)
        .all()
    )
    return {
        "current": {"year_id": current.year_id, "name": current.name},
        "next": {"year_id": nxt.year_id, "name": nxt.name},
        "years": [
            {"year_id": y.year_id, "name": y.name, "is_active": y.is_active}
            for y in fresh
        ],
    }


def active_enrollment(db: Session, student_id: int, year_id: int):
    return (
        db.query(ClassEnrollment)
        .filter(
            ClassEnrollment.student_id == student_id,
            ClassEnrollment.academic_year_id == year_id,
            ClassEnrollment.status.in_(_ACTIVE_ENROLLMENT),
        )
        .first()
    )


def students_in_class_year(db: Session, class_id: int, year_id: int) -> list[Student]:
    """Prior-year class views filter by enrollment, not the current cache."""
    return (
        db.query(Student)
        .join(
            ClassEnrollment,
            (ClassEnrollment.student_id == Student.student_id)
            & (ClassEnrollment.academic_year_id == year_id)
            & (ClassEnrollment.class_id == class_id)
            & (ClassEnrollment.status.in_(_ACTIVE_ENROLLMENT)),
        )
        .order_by(Student.name)
        .all()
    )


def preview_promotion(
    db: Session, school_id: int, source_year_id: int | None,
    target_year_id: int, class_map: dict[int, int],
) -> dict:
    """Dry run: no writes. Suggests per-student moves, lists exceptions."""
    if get_academic_year(db, school_id, target_year_id) is None:
        raise NotFoundError("Target academic year not found")
    if source_year_id is not None and get_academic_year(db, school_id, source_year_id) is None:
        raise NotFoundError("Source academic year not found")
    query = db.query(Student).filter(
        Student.school_id == school_id, Student.is_active.is_(True)
    )
    # NOTE: no class pre-filter here. Students outside the mapping surface
    # as exceptions below instead of vanishing silently from the preview.
    proposed, exceptions, already_done = [], [], []
    for student in query.order_by(Student.name).all():
        if active_enrollment(db, student.student_id, target_year_id) is not None:
            already_done.append(student.student_id)
            continue
        to_class = class_map.get(student.class_id)
        suggested = "promoted"
        if to_class is None and source_year_id is None and not class_map:
            # Founding-year reconciliation: no mapping to apply, so every
            # active student is proposed into their current class as enrolled.
            to_class, suggested = student.class_id, "enrolled"
        if to_class is None:
            exceptions.append({
                "student_id": student.student_id,
                "reason": "no target class mapped; assign one at commit",
            })
            continue
        to_row = (
            db.query(SchoolClass)
            .filter(SchoolClass.school_id == school_id, SchoolClass.class_id == to_class)
            .first()
        )
        if to_row is None:
            exceptions.append({
                "student_id": student.student_id,
                "reason": f"target class {to_class} is not in this school",
            })
            continue
        if suggested == "enrolled":
            final_status = "enrolled"
        else:
            final_status = "retained" if to_class == student.class_id else "promoted"
        proposed.append({
            "student_id": student.student_id,
            "student_name": student.name,
            "from_class_id": student.class_id,
            "to_class_id": to_class,
            "suggested_status": final_status,
        })
    return {"proposed": proposed, "exceptions": exceptions, "already_done": already_done}


def _notify_parents(db, school_id, student, target_year_name):
    """Best-effort in-app notification for a promoted student.

    The notifications service requires the master role to send, so we write
    directly to the school_notifications table instead. This is the only
    option that has a side effect beyond the enrollment row.

    The notification type must be one of the permitted CHECK constraint values
    ('Dues', 'Activation', 'General'); we use 'General' for promotion notices.
    The insert runs inside a savepoint so a notification failure never aborts
    the promotion transaction.
    """
    from common.models import SchoolNotification
    from sqlalchemy.exc import IntegrityError

    sp = db.begin_nested()
    try:
        db.add(SchoolNotification(
            school_id=school_id,
            type="General",  # Permitted by the type CHECK constraint
            message=(
                f"{student.name} has been promoted for {target_year_name}. "
                "Please review the student's new class and subject enrollment."
            ),
            status="Sent",
        ))
        db.flush()
        sp.commit()
    except IntegrityError:
        # Notification insert failed (e.g., constraint violation). Release the
        # savepoint only so the enrollment transaction can still commit.
        sp.rollback()


def _carry_forward_subjects(db, school_id, student_id, source_year_id, target_year_id, destination_class_id: int | None = None):
    """Copy elective subject enrollments from the source year to the target.

    `carry_forward_electives` is the only option that changes state: without
    it, promoted students start the target year with no subject rows and the
    Subject Enrollment tab shows the full destination catalog as available.

    Only source-year rows with ``state='enrolled'`` are carried. Existing
    target-year rows that were explicitly dropped are left untouched. When a
    destination class is supplied, only subjects that the destination class
    offers (via ``ClassSubject``) are carried; classes with no offering rows
    keep the legacy behavior of carrying every enrolled source subject.
    """
    from common.models import StudentSubject, ClassSubject

    if source_year_id is None or source_year_id == target_year_id:
        return 0

    # Build the set of subjects the destination class offers, when the class
    # has any offering rows. Classes without offering rows keep legacy behavior.
    offered_subject_ids: set[int] | None = None
    if destination_class_id is not None:
        offering_rows = (
            db.query(ClassSubject.subject_id)
            .filter(ClassSubject.class_id == destination_class_id)
            .all()
        )
        if offering_rows:
            offered_subject_ids = {r[0] for r in offering_rows}

    carried = 0
    for row in (
        db.query(StudentSubject)
        .filter(
            StudentSubject.student_id == student_id,
            StudentSubject.academic_year_id == source_year_id,
            StudentSubject.state == "enrolled",
        )
        .all()
    ):
        # Skip subjects the destination class does not offer
        if offered_subject_ids is not None and row.subject_id not in offered_subject_ids:
            continue

        existing = (
            db.query(StudentSubject)
            .filter(
                StudentSubject.student_id == student_id,
                StudentSubject.subject_id == row.subject_id,
                StudentSubject.academic_year_id == target_year_id,
            )
            .first()
        )
        if existing is not None:
            # Preserve an explicit drop: never reactivate a dropped row.
            if existing.state == "dropped":
                continue
            # An existing enrolled row is fine; refresh the optional flag.
            existing.is_optional = row.is_optional
            continue
        db.add(StudentSubject(
            student_id=student_id,
            subject_id=row.subject_id,
            academic_year_id=target_year_id,
            state="enrolled",
            is_optional=row.is_optional,
        ))
        carried += 1
    return carried


def commit_promotion(
    db: Session, school_id: int, user_id: int | None, source_year_id: int | None,
    target_year_id: int, assignments: list[dict], idempotency_key: str,
    options: dict | None = None, class_map: dict[int, int] | None = None,
) -> dict:
    """Apply enrollment rows + class-cache updates atomically. Idempotent by
    (school, idempotency_key): retries return the prior receipt.

    `options` (PromotionOptions) is persisted on the batch row so the
    confirmation screen and later audit can replay what was ticked.
    `class_map` is persisted alongside so the batch is self-describing.
    Per-assignment `remarks` are stored on the enrollment row.
    """
    from sqlalchemy.exc import IntegrityError

    if get_academic_year(db, school_id, target_year_id) is None:
        raise NotFoundError("Target academic year not found")
    if source_year_id is not None and get_academic_year(db, school_id, source_year_id) is None:
        raise NotFoundError("Source academic year not found")
    prior = (
        db.query(PromotionBatch)
        .filter(
            PromotionBatch.school_id == school_id,
            PromotionBatch.idempotency_key == idempotency_key,
        )
        .first()
    )
    if prior is not None:
        return _promotion_receipt(db, prior, duplicate=True)
    batch = PromotionBatch(
        school_id=school_id, source_year_id=source_year_id,
        target_year_id=target_year_id, created_by=user_id,
        status="committed", idempotency_key=idempotency_key,
        options=options,
        class_map=[
            {"from_class_id": int(src), "to_class_id": int(dst)}
            for src, dst in (class_map or {}).items()
        ],
    )
    db.add(batch)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        prior = (
            db.query(PromotionBatch)
            .filter(
                PromotionBatch.school_id == school_id,
                PromotionBatch.idempotency_key == idempotency_key,
            )
            .first()
        )
        return _promotion_receipt(db, prior, duplicate=True)
    applied = []
    for item in assignments:
        student = (
            db.query(Student)
            .filter(Student.student_id == item["student_id"], Student.school_id == school_id)
            .first()
        )
        if student is None or not student.is_active:
            raise NotFoundError(f"Student {item['student_id']} not found")
        status = item["status"]
        to_class = item.get("to_class_id")
        if status in ("promoted", "retained", "enrolled", "new"):
            if to_class is None:
                raise AppError("A target class is required for this status", status_code=400)
            if (
                db.query(SchoolClass)
                .filter(SchoolClass.school_id == school_id, SchoolClass.class_id == to_class)
                .first()
                is None
            ):
                raise NotFoundError(f"Class {to_class} not found")
        elif to_class is not None:
            raise AppError("Transferred/withdrawn students take no target class", status_code=400)
        if active_enrollment(db, student.student_id, target_year_id) is not None:
            raise ConflictError(f"Student {student.student_id} is already enrolled for the year")
        db.add(ClassEnrollment(
            student_id=student.student_id,
            class_id=to_class if to_class is not None else student.class_id,
            academic_year_id=target_year_id,
            status=status,
            batch_id=batch.batch_id,
            decided_by=user_id,
            remarks=item.get("remarks"),
        ))
        if status in ("promoted", "retained", "enrolled", "new"):
            student.class_id = to_class
        # `carry_forward_electives` is the only option that changes state:
        # promoted/retained students keep their source-year elective rows so
        # the target year doesn't start empty.
        if options and options.get("carry_forward_electives", True):
            _carry_forward_subjects(
                db, school_id, student.student_id, source_year_id, target_year_id,
                destination_class_id=to_class,
            )
        # `notify_parents` is best-effort: an in-app notification for the
        # promoted student's family. It never blocks the enrollment.
        if options and options.get("notify_parents", False):
            target_year = get_academic_year(db, school_id, target_year_id)
            _notify_parents(db, school_id, student, target_year.name if target_year else str(target_year_id))
        applied.append({
            "student_id": student.student_id,
            "class_id": to_class,
            "status": status,
            "remarks": item.get("remarks"),
        })
    db.commit()
    return {
        "batch_id": batch.batch_id, "status": "committed",
        "applied": len(applied), "rows": applied, "duplicate_receipt": False,
        "options": options, "class_map": class_map,
    }


def _promotion_receipt(db: Session, batch, duplicate: bool) -> dict:
    """Build a full receipt for an idempotent retry.

    Retries must return the same shape as the commit path: options, the
    class map snapshot, and per-row remarks. Without these the confirmation
    screen and later audit would show an empty batch for a duplicate call.
    """
    rows = (
        db.query(ClassEnrollment, Student)
        .join(Student, Student.student_id == ClassEnrollment.student_id)
        .filter(ClassEnrollment.batch_id == batch.batch_id)
        .order_by(Student.name)
        .all()
    )
    return {
        "batch_id": batch.batch_id,
        "status": batch.status,
        "applied": len(rows),
        "rows": [
            {
                "student_id": r.student_id,
                "student_name": student.name,
                "class_id": r.class_id,
                "status": r.status,
                "remarks": r.remarks,
            }
            for r, student in rows
        ],
        "options": batch.options,
        "class_map": batch.class_map,
        "duplicate_receipt": duplicate,
    }


def get_promotion_batch(db: Session, school_id: int, batch_id: int):
    return (
        db.query(PromotionBatch)
        .filter(PromotionBatch.school_id == school_id, PromotionBatch.batch_id == batch_id)
        .first()
    )


def list_promotion_batches(db: Session, school_id: int):
    return (
        db.query(PromotionBatch)
        .filter(PromotionBatch.school_id == school_id)
        .order_by(PromotionBatch.batch_id.desc())
        .all()
    )


def count_promotion_rows(db: Session, batch_ids: list[int]) -> dict[int, int]:
    """Students per batch for the history table, in one grouped query."""
    if not batch_ids:
        return {}
    from sqlalchemy import func

    return {
        batch_id: total
        for batch_id, total in (
            db.query(ClassEnrollment.batch_id, func.count(ClassEnrollment.enroll_id))
            .filter(ClassEnrollment.batch_id.in_(batch_ids))
            .group_by(ClassEnrollment.batch_id)
            .all()
        )
    }


# ---- Class Mappings ----
def list_class_mappings(db: Session, school_id: int, source_year_id: int, target_year_id: int):
    """Get all class mappings for a promotion cycle."""
    from common.models import ClassMapping
    return (
        db.query(ClassMapping)
        .filter(
            ClassMapping.school_id == school_id,
            ClassMapping.source_year_id == source_year_id,
            ClassMapping.target_year_id == target_year_id,
            ClassMapping.is_active.is_(True),
        )
        .order_by(ClassMapping.source_class_id)
        .all()
    )


def upsert_class_mapping(
    db: Session, school_id: int, source_year_id: int, target_year_id: int,
    source_class_id: int, destination_class_id: int
):
    """Create or update a class mapping."""
    from common.models import ClassMapping
    mapping = (
        db.query(ClassMapping)
        .filter(
            ClassMapping.school_id == school_id,
            ClassMapping.source_year_id == source_year_id,
            ClassMapping.target_year_id == target_year_id,
            ClassMapping.source_class_id == source_class_id,
        )
        .first()
    )
    if mapping:
        mapping.destination_class_id = destination_class_id
        mapping.is_active = True
    else:
        mapping = ClassMapping(
            school_id=school_id,
            source_year_id=source_year_id,
            target_year_id=target_year_id,
            source_class_id=source_class_id,
            destination_class_id=destination_class_id,
        )
        db.add(mapping)
    db.commit()
    db.refresh(mapping)
    return mapping


def delete_class_mapping(db: Session, school_id: int, source_year_id: int, target_year_id: int, source_class_id: int):
    """Soft delete a class mapping."""
    from common.models import ClassMapping
    mapping = (
        db.query(ClassMapping)
        .filter(
            ClassMapping.school_id == school_id,
            ClassMapping.source_year_id == source_year_id,
            ClassMapping.target_year_id == target_year_id,
            ClassMapping.source_class_id == source_class_id,
        )
        .first()
    )
    if mapping:
        mapping.is_active = False
        db.commit()
    return mapping


# ---- Enhanced Preview with KPIs ----
def preview_promotion_with_kpis(
    db: Session, school_id: int, source_year_id: int | None,
    target_year_id: int, class_map: dict[int, int],
    options: dict
) -> dict:
    """Enhanced preview with KPI counts for dashboard."""
    if source_year_id is not None:
        ay = get_academic_year(db, school_id, source_year_id)
        if ay is None:
            raise NotFoundError("Source academic year not found")
    ay_target = get_academic_year(db, school_id, target_year_id)
    if ay_target is None:
        raise NotFoundError("Target academic year not found")

    # Get class mappings from DB if not provided in class_map
    db_mappings = {}
    if source_year_id is not None:
        for m in list_class_mappings(db, school_id, source_year_id, target_year_id):
            db_mappings[m.source_class_id] = m.destination_class_id
    
    # Merge: class_map from request takes precedence over saved mappings
    final_map = {**db_mappings, **class_map}

    query = db.query(Student).filter(
        Student.school_id == school_id, Student.is_active.is_(True)
    )
    
    # Get all students in source year if specified
    if source_year_id is not None:
        # Students enrolled in source year — load the enrollment class_id too
        enrollments_in_year = {
            r.student_id: r.class_id
            for r in db.query(ClassEnrollment.student_id, ClassEnrollment.class_id)
            .filter(
                ClassEnrollment.academic_year_id == source_year_id,
                ClassEnrollment.status.in_(("enrolled", "promoted", "retained", "new"))
            ).all()
        }
        student_ids_in_year = list(enrollments_in_year.keys())
        if student_ids_in_year:
            query = query.filter(Student.student_id.in_(student_ids_in_year))
        else:
            # No enrollment rows exist for the source year; nothing to preview
            query = query.filter(Student.is_active.is_(False))
    
    proposed, exceptions, already_done = [], [], []
    eligible_count = 0
    exception_count = 0
    class_mapping_count = len(final_map)
    
    for student in query.order_by(Student.name).all():
        if active_enrollment(db, student.student_id, target_year_id) is not None:
            already_done.append(student.student_id)
            continue
        
        # Use the source-year enrollment class, falling back to the current
        # Student.class_id cache when enrollment rows don't exist (founding year).
        source_class_id = enrollments_in_year.get(
            student.student_id, student.class_id
        ) if source_year_id is not None else student.class_id
        
        to_class = final_map.get(source_class_id)
        suggested = "promoted"
        exception_reason = None
        
        if to_class is None and source_year_id is None and not final_map:
            # Founding-year reconciliation
            to_class, suggested = source_class_id, "enrolled"
        elif to_class is None:
            exception_count += 1
            exceptions.append({
                "student_id": student.student_id,
                "student_name": student.name,
                "from_class_id": source_class_id,
                "reason": "no target class mapped; assign one at commit",
            })
            continue
        
        to_row = (
            db.query(SchoolClass)
            .filter(SchoolClass.school_id == school_id, SchoolClass.class_id == to_class)
            .first()
        )
        if to_row is None:
            exception_count += 1
            exceptions.append({
                "student_id": student.student_id,
                "student_name": student.name,
                "from_class_id": source_class_id,
                "reason": f"target class {to_class} is not in this school",
            })
            continue
        
        if suggested == "enrolled":
            final_status = "enrolled"
        else:
            final_status = "retained" if to_class == source_class_id else "promoted"
        
        eligible_count += 1
        proposed.append({
            "student_id": student.student_id,
            "student_name": student.name,
            "from_class_id": source_class_id,
            "to_class_id": to_class,
            "suggested_status": final_status,
            "exception_reason": exception_reason,
        })
    
    total_students = len(proposed) + exception_count + len(already_done)
    
    return {
        "proposed": proposed,
        "exceptions": exceptions,
        "already_done": already_done,
        "total_students": total_students,
        "eligible_students": eligible_count,
        "exception_count": exception_count,
        "class_mappings_count": class_mapping_count,
    }


# ---- Enhanced Batch Listing with Pagination ----
def list_promotion_batches_paginated(
    db: Session, school_id: int, page: int = 1, page_size: int = 20,
    search: str | None = None, status: str | None = None
) -> tuple[list, int]:
    """List promotion batches with pagination and filters."""
    query = db.query(PromotionBatch).filter(PromotionBatch.school_id == school_id)
    
    if status:
        query = query.filter(PromotionBatch.status == status)
    
    if search:
        term = search.strip()
        clauses = []
        if term.isdigit():
            clauses.append(PromotionBatch.batch_id == int(term))
        # Match year names without dropping numeric searches that found nothing.
        clauses.append(
            PromotionBatch.target_year_id.in_(
                db.query(AcademicYear.year_id).filter(
                    AcademicYear.school_id == school_id,
                    AcademicYear.name.ilike(f"%{term}%"),
                )
            )
        )
        clauses.append(
            PromotionBatch.source_year_id.in_(
                db.query(AcademicYear.year_id).filter(
                    AcademicYear.school_id == school_id,
                    AcademicYear.name.ilike(f"%{term}%"),
                )
            )
        )
        query = query.filter(or_(*clauses))
    
    total = query.count()
    batches = (
        query.order_by(PromotionBatch.batch_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return batches, total


# ---- Enhanced Batch Detail ----
def get_promotion_batch_detail(db: Session, school_id: int, batch_id: int) -> dict | None:
    """Get detailed batch information including class map and row counts."""
    batch = get_promotion_batch(db, school_id, batch_id)
    if not batch:
        return None
    
    # Class map: the batch's own audit snapshot wins; fall back to the live
    # mappings only when no snapshot was persisted at all (class_map is None).
    class_map = batch.class_map if batch.class_map is not None else []
    if class_map == [] and batch.class_map is None and batch.source_year_id and batch.target_year_id:
        mappings = list_class_mappings(db, school_id, batch.source_year_id, batch.target_year_id)
        class_map = [
            {"from_class_id": m.source_class_id, "to_class_id": m.destination_class_id}
            for m in mappings
        ]

    class_names = {
        c.class_id: c.name
        for c in db.query(SchoolClass).filter(SchoolClass.school_id == school_id).all()
    }

    # Get rows with student details
    rows = (
        db.query(ClassEnrollment, Student)
        .join(Student, Student.student_id == ClassEnrollment.student_id)
        .filter(ClassEnrollment.batch_id == batch_id)
        .order_by(Student.name)
        .all()
    )

    # Count by status
    counts = {}
    for r, _student in rows:
        counts[r.status] = counts.get(r.status, 0) + 1

    return {
        "batch_id": batch.batch_id,
        "school_id": batch.school_id,
        "source_year_id": batch.source_year_id,
        "target_year_id": batch.target_year_id,
        "status": batch.status,
        "applied": len(rows),
        "created_at": batch.created_at,
        "created_by": batch.created_by,
        "options": batch.options,
        "class_map": class_map,
        "rows": [
            {
                "student_id": r.student_id,
                "student_name": student.name,
                "admission_no": student.admission_no,
                "class_id": r.class_id,
                "class_name": class_names.get(r.class_id),
                "status": r.status,
                "decided_by": r.decided_by,
                "decided_at": r.decided_at,
                "remarks": r.remarks,
            }
            for r, student in rows
        ],
        "counts": counts,
    }


# ---- Individual Promotion Eligibility ----
def get_student_promotion_eligibility(
    db: Session, school_id: int, student_id: int, source_year_id: int | None,
    target_year_id: int, class_map: dict[int, int]
) -> dict | None:
    """Eligibility for promoting a single student.

    Mirrors `preview_promotion`'s rules so an individual decision and a batch
    preview never disagree: already-enrolled students are blocked, unmapped
    classes are blocked, and the founding-year (no source year, no map) case
    proposes "enrolled" into the current class.
    """
    student = db.query(Student).filter(
        Student.school_id == school_id, Student.student_id == student_id
    ).first()
    if not student:
        return None

    current_class_name = None
    if student.class_id:
        current_class_name = (
            db.query(SchoolClass.name)
            .filter(
                SchoolClass.school_id == school_id,
                SchoolClass.class_id == student.class_id,
            )
            .scalar()
        )

    def _blocked(reason: str, already_promoted: bool = False) -> dict:
        return {
            "student_id": student_id,
            "student_name": student.name,
            "current_class_id": student.class_id,
            "current_class_name": current_class_name,
            "already_promoted": already_promoted,
            "eligible": False,
            "reason": reason,
        }

    if active_enrollment(db, student_id, target_year_id) is not None:
        return _blocked("Already enrolled in target year", already_promoted=True)

    to_class = class_map.get(student.class_id)
    founding_year = to_class is None and source_year_id is None and not class_map
    if founding_year:
        to_class, suggested = student.class_id, "enrolled"
    elif to_class is None:
        return _blocked("No target class mapped for current class")

    to_row = db.query(SchoolClass).filter(
        SchoolClass.school_id == school_id, SchoolClass.class_id == to_class
    ).first()
    if not to_row:
        return _blocked(f"Target class {to_class} not found")

    # Founding-year reconciliation keeps "enrolled" (no promotion); every
    # other case promotes or retains based on the destination class.
    if not founding_year:
        suggested = "retained" if to_class == student.class_id else "promoted"

    return {
        "student_id": student_id,
        "student_name": student.name,
        "current_class_id": student.class_id,
        "current_class_name": current_class_name,
        "proposed_class_id": to_class,
        "proposed_class_name": to_row.name,
        "eligible": True,
        "suggested_status": suggested,
        "reason": None,
    }
