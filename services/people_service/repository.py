import random
import re
import secrets

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy import exists, or_

from common.models import (
    Staff,
    Parent,
    Student,
    ParentStudent,
    TeacherClassSubject,
    RouteStudent,
    Pilot,
    SchoolClass,
    School,
    User,
    Subject,
    AcademicYear,
    ClassEnrollment,
    PromotionBatch,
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
        if v is None:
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
        if v is not None:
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

    tcs = TeacherClassSubject(
        staff_id=staff_id,
        class_id=data["class_id"],
        subject_id=data["subject_id"],
        is_class_teacher=data.get("is_class_teacher", False),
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
        if v is not None:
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


def student_response(db: Session, student: Student, attendance_date=None) -> dict:
    return student_responses(db, [student], attendance_date)[0]


def student_responses(db: Session, students: list[Student], attendance_date=None) -> list[dict]:
    """Serialise students with one batched lookup per relation.

    The list endpoint used to call a per-student helper, which produced an
    N+1 query pattern on schools with hundreds of students. Class names,
    parents, and attendance are now fetched for the whole page at once.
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
        attendance_rows = (
            db.query(Attendance.student_id, Attendance.status)
            .filter(
                Attendance.student_id.in_(student_ids),
                Attendance.date == attendance_date,
            )
            .all()
        )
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


def commit_promotion(
    db: Session, school_id: int, user_id: int | None, source_year_id: int | None,
    target_year_id: int, assignments: list[dict], idempotency_key: str,
) -> dict:
    """Apply enrollment rows + class-cache updates atomically. Idempotent by
    (school, idempotency_key): retries return the prior receipt."""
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
        ))
        if status in ("promoted", "retained", "enrolled", "new"):
            student.class_id = to_class
        applied.append({
            "student_id": student.student_id,
            "class_id": to_class,
            "status": status,
        })
    db.commit()
    return {"batch_id": batch.batch_id, "status": "committed",
            "applied": len(applied), "rows": applied, "duplicate_receipt": False}


def _promotion_receipt(db: Session, batch, duplicate: bool) -> dict:
    rows = (
        db.query(ClassEnrollment)
        .filter(ClassEnrollment.batch_id == batch.batch_id)
        .all()
    )
    return {
        "batch_id": batch.batch_id,
        "status": batch.status,
        "applied": len(rows),
        "rows": [
            {"student_id": r.student_id, "class_id": r.class_id, "status": r.status}
            for r in rows
        ],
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
