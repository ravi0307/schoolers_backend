from datetime import date as _date
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from common.authz import (
    assert_can_assign_subadmin,
    assert_can_manage_school_account,
)
from common.database import get_db
from common.dependencies import require_role, require_examinations_enabled, require_school_scope, CurrentUser
from common.email import send_student_added_email
from common.exceptions import AppError, NotFoundError, ForbiddenError
from common import teacher_scope
import repository as repo
from schemas import (
    TeacherCreate, TeacherUpdate, TeacherRead,
    StaffCreate, StaffUpdate, StaffRead,
    ParentCreate, ParentRead,
    StudentCreate, StudentUpdate, StudentRead,
    StudentsListResponse, StudentsSummary,
    TeacherStudentListResponse, TeacherStudentDetailRead,
    TeacherClassSubjectCreate,
    PromotionPreview, PromotionCommit, PromotionBatchRead,
    StudentSubjectEnroll, StudentSubjectUpdate, StudentSubjectRead,
    ClassMapEntry,
    PromotionPreviewResult,
    PromotionBatchDetail,
    PaginatedPromotionBatches,
    IndividualPromotionRequest,
    ClassTeacherAssignmentCreate,
    TeacherPermissionCreate,
)

router = APIRouter(tags=["people"])


# ---- Teachers ----
@router.get("/teachers", response_model=list[TeacherRead])
def list_teachers(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    return repo.list_teachers(db, school_id)


@router.post("/teachers", response_model=TeacherRead, status_code=201)
def create_teacher(
    payload: TeacherCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.create_teacher(db, school_id, payload.model_dump())


@router.patch("/teachers/{teacher_id}", response_model=TeacherRead)
def update_teacher(
    teacher_id: int,
    payload: TeacherUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    teacher = repo.get_teacher(db, school_id, teacher_id)
    if not teacher:
        raise NotFoundError("Teacher not found")
    return repo.update_teacher(db, teacher, payload.model_dump(exclude_unset=True))


@router.delete("/teachers/{teacher_id}", status_code=204)
def delete_teacher(
    teacher_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    teacher = repo.get_teacher(db, school_id, teacher_id)
    if not teacher:
        raise NotFoundError("Teacher not found")
    repo.delete_teacher(db, teacher)


@router.post("/teachers/assignments", status_code=201)
def assign_teaching_load(
    payload: TeacherClassSubjectCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    tcs = repo.add_teaching_assignment(db, school_id, payload.model_dump())
    return {
        "id": tcs.id,
        "staff_id": tcs.staff_id,
        "teacher_id": tcs.staff_id,
        "class_id": tcs.class_id,
        "subject_id": tcs.subject_id,
        "is_class_teacher": tcs.is_class_teacher,
        "academic_year_id": tcs.academic_year_id,
        "valid_from": tcs.valid_from,
        "valid_to": tcs.valid_to,
        "is_active": tcs.is_active,
    }


@router.get("/teachers/{teacher_id}/load")
def teaching_load(
    teacher_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    # Teachers may only read their own load; admins only inside their own
    # school (same tenancy rule as children_of_parent below).
    if current_user.role == "teacher":
        if not current_user.linked_person_id or current_user.linked_person_id != teacher_id:
            raise ForbiddenError("Teachers can only view their own teaching load")
    elif current_user.school_id is None or not repo.get_teacher(db, current_user.school_id, teacher_id):
        raise NotFoundError("Teacher not found")
    return [
        {
            "id": tcs.id,
            "staff_id": tcs.staff_id,
            "teacher_id": tcs.staff_id,
            "class_id": tcs.class_id,
            "subject_id": tcs.subject_id,
            "is_class_teacher": tcs.is_class_teacher,
            "academic_year_id": tcs.academic_year_id,
            "valid_from": tcs.valid_from,
            "valid_to": tcs.valid_to,
            "is_active": tcs.is_active,
        }
        for tcs in repo.teaching_load(db, teacher_id)
    ]


@router.get("/teachers/me/responsibilities")
def my_responsibilities(
    academic_year_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    staff_id = teacher_scope.require_teacher_actor(current_user)
    return teacher_scope.responsibilities(
        db, staff_id, current_user.school_id, academic_year_id
    )


@router.get("/teachers/{teacher_id}/responsibilities")
def teacher_responsibilities(
    teacher_id: int,
    academic_year_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    if current_user.role == "teacher":
        if current_user.linked_person_id != teacher_id:
            raise ForbiddenError("Teachers can only view their own responsibilities")
    elif not repo.get_teacher(db, school_id, teacher_id):
        raise NotFoundError("Teacher not found")
    return teacher_scope.responsibilities(db, teacher_id, school_id, academic_year_id)


@router.post("/teacher-responsibilities/class", status_code=201)
def assign_class_teacher(
    payload: ClassTeacherAssignmentCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    row = repo.create_class_teacher_assignment(
        db, school_id, payload.model_dump(), current_user.user_id
    )
    return {
        "assignment_id": row.assignment_id,
        "school_id": row.school_id,
        "staff_id": row.staff_id,
        "teacher_id": row.staff_id,
        "class_id": row.class_id,
        "academic_year_id": row.academic_year_id,
        "responsibility_type": row.responsibility_type,
        "valid_from": row.valid_from,
        "valid_to": row.valid_to,
        "is_active": row.is_active,
    }


@router.get("/teacher-responsibilities/class")
def list_class_teachers(
    staff_id: int | None = Query(default=None),
    class_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    if current_user.role == "teacher":
        staff_id = teacher_scope.require_teacher_actor(current_user)
    rows = repo.list_class_teacher_assignments(db, school_id, staff_id, class_id)
    return [
        {
            "assignment_id": row.assignment_id,
            "school_id": row.school_id,
            "staff_id": row.staff_id,
            "class_id": row.class_id,
            "academic_year_id": row.academic_year_id,
            "responsibility_type": row.responsibility_type,
            "valid_from": row.valid_from,
            "valid_to": row.valid_to,
            "is_active": row.is_active,
        }
        for row in rows
    ]


@router.patch("/teacher-responsibilities/class/{assignment_id}")
def deactivate_class_teacher(
    assignment_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    if not repo.deactivate_class_teacher_assignment(db, school_id, assignment_id):
        raise NotFoundError("Class teacher assignment not found")
    return {"assignment_id": assignment_id, "is_active": False}


@router.put("/teacher-permissions/{teacher_id}/{permission_key}")
def grant_teacher_permission(
    teacher_id: int,
    permission_key: str,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    if permission_key not in {"school_broadcast", "approve_leave", "manage_timetable"}:
        raise AppError("Unknown teacher permission", status_code=400)
    row = repo.grant_teacher_permission(
        db, school_id, teacher_id, permission_key, current_user.user_id
    )
    return {"staff_id": teacher_id, "permission_key": row.permission_key, "is_active": True}


@router.delete("/teacher-permissions/{teacher_id}/{permission_key}")
def revoke_teacher_permission(
    teacher_id: int,
    permission_key: str,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    if not repo.revoke_teacher_permission(db, school_id, teacher_id, permission_key):
        raise NotFoundError("Teacher permission not found")
    return {"staff_id": teacher_id, "permission_key": permission_key, "is_active": False}


# ---- Staff ----
#
# The Add Staff workflow carries the Sub-Admin role. require_role("admin")
# now admits Sub-Admin too (operational parity), so the two guards below are
# what keep the privileged edges Admin-only:
#
#   * assignment — the Sub-Admin *label* in a create/edit payload may only be
#     sent by an Admin actor (common.authz.assert_can_assign_subadmin);
#   * target — a staff record whose linked login resolves to an Admin or
#     Sub-Admin (the caller's own row included) may not be updated or removed
#     by a Sub-Admin actor (common.authz.assert_can_manage_school_account),
#     with the target roles read from the users rows, never the request.
#
# Ordinary staff management stays Admin-equivalent for Sub-Admin, and Master
# keeps never reaching these endpoints (require_role("admin") only).
@router.get("/staff", response_model=list[StaffRead])
def list_staff(
    search: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.list_staff(db, school_id, search)


@router.post("/staff", response_model=StaffRead, status_code=201)
def create_staff(
    payload: StaffCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    if repo.is_subadmin_label(payload.role):
        assert_can_assign_subadmin(current_user, "assignment")
    return repo.create_staff(db, school_id, payload.model_dump())


@router.patch("/staff/{staff_id}", response_model=StaffRead)
def update_staff(
    staff_id: int,
    payload: StaffUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    staff = repo.get_staff(db, school_id, staff_id)
    if not staff:
        raise NotFoundError("Staff member not found")
    assert_can_manage_school_account(
        current_user, repo.linked_login_roles(db, staff.staff_id), "update")
    if repo.is_subadmin_label(payload.role):
        assert_can_assign_subadmin(current_user, "assignment")
    return repo.update_staff(db, staff, payload.model_dump(exclude_unset=True))


@router.delete("/staff/{staff_id}", status_code=204)
def delete_staff(
    staff_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    staff = repo.get_staff(db, school_id, staff_id)
    if not staff:
        raise NotFoundError("Staff member not found")
    assert_can_manage_school_account(
        current_user, repo.linked_login_roles(db, staff.staff_id), "removal")
    repo.delete_staff(db, staff)


# ---- Parents ----
@router.get("/parents", response_model=list[ParentRead])
def list_parents(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.list_parents(db, school_id)


@router.post("/parents", response_model=ParentRead, status_code=201)
def create_parent(
    payload: ParentCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.create_parent(db, school_id, payload.model_dump())


@router.get("/parents/me/children", response_model=list[StudentRead])
def my_children(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("parent")),
):
    if not current_user.linked_person_id:
        raise ForbiddenError("This parent account isn't linked to a parent record")
    return repo.student_responses(db, repo.children_of_parent(db, current_user.linked_person_id))


@router.get("/parents/{parent_id}/children", response_model=list[StudentRead])
def children_of_parent(
    parent_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "admin")),
):
    # A parent may only list their own children; admins may look up any parent
    # inside their own school.
    if current_user.role == "parent":
        if not current_user.linked_person_id:
            raise ForbiddenError("This parent account isn't linked to a parent record")
        parent_id = current_user.linked_person_id
    elif not repo.get_parent(db, school_id, parent_id):
        raise NotFoundError("Parent not found")
    return repo.student_responses(db, repo.children_of_parent(db, parent_id))


# ---- Students ----
@router.get("/students", response_model=StudentsListResponse)
def list_students(
    search: str | None = Query(default=None),
    class_id: int | None = Query(default=None),
    unassigned_only: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    attendance_date: str | None = Query(default=None, description="ISO date (YYYY-MM-DD) to evaluate attendance status per student"),
    include_inactive: bool = Query(default=False, description="Include inactive students (admin directory only)"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    the_date = None
    if attendance_date:
        from datetime import date as _date
        try:
            the_date = _date.fromisoformat(attendance_date)
        except ValueError:
            raise AppError("attendance_date must be in YYYY-MM-DD format", status_code=400)
    students, total = repo.list_students(
        db, school_id, search, class_id, unassigned_only, page, page_size,
        the_date, include_inactive,
    )
    return {
        "students": repo.student_responses(db, students, the_date),
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/students/summary", response_model=StudentsSummary)
def students_summary(
    date: str | None = Query(default=None, description="ISO date (YYYY-MM-DD) for attendance counts; defaults to today"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    from datetime import date as _date
    the_date = None
    if date:
        try:
            the_date = _date.fromisoformat(date)
        except ValueError:
            raise AppError("date must be in YYYY-MM-DD format", status_code=400)
    return repo.students_summary(db, school_id, the_date)


def _teacher_date_param(value: str | None, name: str) -> _date | None:
    if value is None:
        return None
    try:
        return _date.fromisoformat(value)
    except ValueError:
        raise AppError(f"{name} must be in YYYY-MM-DD format", status_code=400)


@router.get("/teacher/me/students", response_model=TeacherStudentListResponse)
def teacher_my_students(
    response: Response,
    search: str | None = Query(default=None),
    class_id: int | None = Query(default=None),
    academic_year_id: int | None = Query(default=None),
    status: Literal["active", "inactive", "all"] = Query(default="active"),
    attendance_date: str | None = Query(
        default=None, description="ISO date (YYYY-MM-DD) used for attendance filters/status"
    ),
    attendance_category: Literal["present", "absent", "leave", "not_marked"] | None = Query(default=None),
    sort_by: Literal["name", "admission_no", "roll_number", "class_name"] = Query(default="name"),
    sort_dir: Literal["asc", "desc"] = Query(default="asc"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """The signed-in teacher's student directory.

    Scope comes from the JWT-derived school and staff id. No school, class or
    teacher id in the query can widen it: classes are the union of current
    class-teacher and subject-teaching responsibilities, and a requested year
    additionally requires an active enrollment in one of those classes.
    """
    staff_id = teacher_scope.require_teacher_actor(current_user)
    the_date = _teacher_date_param(attendance_date, "attendance_date")
    if attendance_category is not None and the_date is None:
        the_date = _date.today()
    result = repo.teacher_student_directory(
        db,
        school_id,
        staff_id,
        search=search,
        class_id=class_id,
        academic_year_id=academic_year_id,
        status=status,
        attendance_date=the_date,
        attendance_category=attendance_category,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        page_size=page_size,
    )
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/teacher/me/students/{student_id}", response_model=TeacherStudentDetailRead)
def teacher_my_student_detail(
    student_id: int,
    response: Response,
    academic_year_id: int | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """One teacher-scoped student profile, with no family or identity data."""
    staff_id = teacher_scope.require_teacher_actor(current_user)
    from_date = _teacher_date_param(date_from, "date_from")
    to_date = _teacher_date_param(date_to, "date_to")
    if from_date and to_date and from_date > to_date:
        raise AppError("date_from cannot be after date_to", status_code=400)
    detail = repo.teacher_student_detail(
        db,
        school_id,
        staff_id,
        student_id,
        academic_year_id=academic_year_id,
        date_from=from_date,
        date_to=to_date,
    )
    if detail is None:
        raise NotFoundError("Student not found")
    response.headers["Cache-Control"] = "no-store"
    return detail


@router.post("/students", response_model=StudentRead, status_code=201)
def create_student(
    payload: StudentCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    data = payload.model_dump()
    parent_id = data.pop("parent_id", None)
    parent_data = {
        "name": data.pop("parent_name", None),
        "phone": data.pop("parent_phone", None),
        "email": data.pop("parent_email", None),
        "address": data.pop("parent_address", None),
        "emergency_number": data.pop("parent_emergency_number", None),
    }
    parent_data = {key: value for key, value in parent_data.items() if value is not None}
    if parent_data and ("name" not in parent_data or "phone" not in parent_data):
        raise AppError("parent_name and parent_phone are required for a new parent")
    student = repo.create_student(db, school_id, data)
    parent_credentials: tuple[str, str] | None = None
    reused_account = False
    if parent_id:
        # Explicit link: only a parent of THIS school may be linked, and the
        # linkage is an existing account — never a second identity.
        parent = repo.get_parent(db, school_id, parent_id)
        if parent is None:
            raise NotFoundError("Parent not found for this school")
        repo.link_parent_student(db, parent.parent_id, student.student_id)
        reused_account = True
    elif parent_data:
        # Same household, another child? Reuse the school's existing parent
        # account for that phone; otherwise provision a fresh one.
        reused = repo.match_parent_by_phone(db, school_id, parent_data)
        if reused is not None:
            repo.refresh_parent_fields(reused, parent_data)
            repo.link_parent_student(db, reused.parent_id, student.student_id)
            reused_account = True
        else:
            _parent, parent_credentials = repo.create_student_parent(
                db, school_id, student.student_id, parent_data
            )
    parent_name, parent_email = repo.parent_contact_for_student(db, student.student_id)
    if parent_email:
        school_email, school_phone = repo.school_contact(db, school_id)
        username, password = parent_credentials or (None, None)
        send_student_added_email(
            repo.school_name(db, school_id),
            student.name,
            [parent_email],
            db=db,
            school_email=school_email,
            school_phone=school_phone,
            recipient_name=parent_name,
            username=username,
            password=password,
            existing_account=reused_account,
        )
    return repo.student_response(db, student)


@router.patch("/students/{student_id}", response_model=StudentRead)
def update_student(
    student_id: int,
    payload: StudentUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    student = repo.get_student(db, school_id, student_id)
    if not student:
        raise NotFoundError("Student not found")
    data = payload.model_dump(exclude_unset=True)
    parent_id = data.pop("parent_id", None)
    parent_data = {
        "name": data.pop("parent_name", None),
        "phone": data.pop("parent_phone", None),
        "email": data.pop("parent_email", None),
        "address": data.pop("parent_address", None),
        "emergency_number": data.pop("parent_emergency_number", None),
    }
    parent_data = {key: value for key, value in parent_data.items() if value is not None}
    repo.update_student_with_changes(db, school_id, student, data, parent_id, parent_data)
    return repo.student_response(db, student)


@router.delete("/students/{student_id}", status_code=204)
def delete_student(
    student_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    student = repo.get_student(db, school_id, student_id)
    if not student:
        raise NotFoundError("Student not found")
    repo.delete_student(db, student)


# ---- Promotion and carry-forward (Phase 5) ----


@router.post("/promotions/preview", response_model=PromotionPreviewResult)
def preview_promotion(
    payload: PromotionPreview,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Dry run: proposed moves plus exceptions. Writes nothing.

    With no source year and an empty map this is the founding-year
    reconciliation roster: every active student proposed into their
    current class as `enrolled` in the target year.
    """
    require_examinations_enabled(db, school_id)
    class_map = {entry.from_class_id: entry.to_class_id for entry in payload.class_map}
    return repo.preview_promotion(
        db, school_id, payload.source_year_id, payload.target_year_id, class_map
    )


@router.post("/promotions/commit", response_model=dict)
def commit_promotion(
    payload: PromotionCommit,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Transactional promotion commit. Idempotent by (school, idempotency_key):
    a retry returns the prior receipt with duplicate_receipt=True and no new
    writes. Persists options + class_map on the batch for audit replay."""
    require_examinations_enabled(db, school_id)
    class_map = {entry.from_class_id: entry.to_class_id for entry in payload.class_map}
    return repo.commit_promotion(
        db, school_id, current_user.user_id, payload.source_year_id,
        payload.target_year_id, [a.model_dump() for a in payload.assignments],
        payload.idempotency_key,
        options=payload.options.model_dump() if payload.options else None,
        class_map=class_map,
    )


@router.post("/promotions/individual", response_model=dict)
def promote_individual(
    payload: IndividualPromotionRequest,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """One-off administrative promotion for a single student.

    Remarks are mandatory — an individual decision is an explicit act and
    must say why. School + source/target year are validated server-side; the
    commit path enforces the same duplicate-prevention and atomicity rules.
    """
    require_examinations_enabled(db, school_id)
    class_map = {entry.from_class_id: entry.to_class_id for entry in payload.class_map}
    return repo.commit_promotion(
        db, school_id, current_user.user_id, payload.source_year_id,
        payload.target_year_id,
        [{
            "student_id": payload.student_id,
            "to_class_id": payload.to_class_id,
            "status": payload.status,
            "remarks": payload.remarks,
        }],
        f"individual-{payload.student_id}-{payload.target_year_id}-{payload.status}-{payload.to_class_id or 'none'}",
        options=payload.options.model_dump() if payload.options else None,
        class_map=class_map,
    )


@router.post("/promotions/preview-with-kpis", response_model=PromotionPreviewResult)
def preview_promotion_with_kpis(
    payload: PromotionPreview,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Enhanced preview with KPI counts for dashboard display."""
    require_examinations_enabled(db, school_id)
    class_map = {entry.from_class_id: entry.to_class_id for entry in payload.class_map}
    return repo.preview_promotion_with_kpis(
        db, school_id, payload.source_year_id, payload.target_year_id, class_map, payload.options.model_dump() if payload.options else {}
    )


@router.post("/promotions/class-mappings", response_model=ClassMapEntry)
def upsert_class_mapping(
    mapping: ClassMapEntry,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Create or update a class mapping for a promotion cycle."""
    require_examinations_enabled(db, school_id)
    if mapping.source_year_id is None or mapping.target_year_id is None:
        raise AppError("source_year_id and target_year_id are required", status_code=400)
    if mapping.source_year_id == mapping.target_year_id:
        raise AppError("Source and target year must differ", status_code=400)
    row = repo.upsert_class_mapping(
        db, school_id, mapping.source_year_id, mapping.target_year_id,
        mapping.from_class_id, mapping.to_class_id
    )
    return {
        "from_class_id": row.source_class_id,
        "to_class_id": row.destination_class_id,
        "source_year_id": row.source_year_id,
        "target_year_id": row.target_year_id,
    }


@router.delete("/promotions/class-mappings")
def delete_class_mapping(
    source_year_id: int = Query(...),
    target_year_id: int = Query(...),
    source_class_id: int = Query(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Soft delete a class mapping."""
    require_examinations_enabled(db, school_id)
    row = repo.delete_class_mapping(
        db, school_id, source_year_id, target_year_id, source_class_id
    )
    return {
        "deleted": row is not None,
        "from_class_id": source_class_id,
        "source_year_id": source_year_id,
        "target_year_id": target_year_id,
    }


@router.get("/promotions/batches", response_model=PaginatedPromotionBatches)
def list_promotion_batches_paginated(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """List promotion batches with pagination and filters."""
    require_examinations_enabled(db, school_id)
    batches, total = repo.list_promotion_batches_paginated(
        db, school_id, page, page_size, search, status
    )
    applied = repo.count_promotion_rows(db, [b.batch_id for b in batches])
    items = []
    for batch in batches:
        row = PromotionBatchRead.model_validate(batch).model_dump()
        row["applied"] = applied.get(batch.batch_id, 0)
        items.append(row)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/promotions/batches/{batch_id}", response_model=PromotionBatchDetail)
def get_promotion_batch_detail(
    batch_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Get detailed batch information including class map and row counts."""
    require_examinations_enabled(db, school_id)
    detail = repo.get_promotion_batch_detail(db, school_id, batch_id)
    if detail is None:
        raise NotFoundError("Promotion batch not found")
    return detail


@router.post("/promotions/individual-eligibility", response_model=dict)
def get_student_eligibility(
    payload: dict,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Get promotion eligibility for a single student."""
    require_examinations_enabled(db, school_id)
    raw_map = payload.get("class_map") or {}
    if isinstance(raw_map, list):
        class_map = {
            int(entry["from_class_id"]): int(entry["to_class_id"])
            for entry in raw_map
            if entry.get("from_class_id") and entry.get("to_class_id")
        }
    else:
        class_map = {}
        for src, dst in raw_map.items():
            if src in (None, "") or dst in (None, ""):
                continue
            class_map[int(src)] = int(dst)
    student_id = payload.get("student_id")
    target_year_id = payload.get("target_year_id")
    if student_id is None or target_year_id is None:
        raise AppError("student_id and target_year_id are required", status_code=400)
    result = repo.get_student_promotion_eligibility(
        db, school_id,
        int(student_id),
        payload.get("source_year_id"),
        int(target_year_id),
        class_map,
    )
    if result is None:
        raise NotFoundError("Student not found")
    return result


@router.post("/promotions/context", response_model=dict)
def promotion_context(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Defaults for the promotion screen: the current year plus the next one.

    The next academic year is provisioned idempotently when it does not exist
    yet, so the target dropdown always points at a real year that a commit can
    write into. This is a POST because it may create that year.
    """
    require_examinations_enabled(db, school_id)
    return repo.get_or_create_promotion_context(db, school_id)


@router.get("/promotions/class-mappings", response_model=list[ClassMapEntry])
def list_saved_class_mappings(
    source_year_id: int = Query(...),
    target_year_id: int = Query(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Saved class mappings for a promotion cycle (hydrates the mapping table)."""
    require_examinations_enabled(db, school_id)
    mappings = repo.list_class_mappings(db, school_id, source_year_id, target_year_id)
    return [
        {
            "from_class_id": m.source_class_id,
            "to_class_id": m.destination_class_id,
            "source_year_id": m.source_year_id,
            "target_year_id": m.target_year_id,
        }
        for m in mappings
    ]


@router.get("/students/{student_id}/subjects", response_model=list[StudentSubjectRead])
def list_student_subjects(
    student_id: int,
    year_id: int | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    from services.academics_service import repository as acad_repo

    if repo.get_student(db, school_id, student_id) is None:
        raise NotFoundError("Student not found")
    rows = acad_repo.list_student_subjects(db, student_id, year_id)
    subjects = {s.subject_id: s.name for s in acad_repo.list_subjects(db, school_id)}
    return [
        {
            "student_id": r.student_id,
            "subject_id": r.subject_id,
            "subject_name": subjects.get(r.subject_id),
            "academic_year_id": r.academic_year_id,
            "state": r.state,
            "is_optional": r.is_optional,
        }
        for r in rows
    ]


@router.post("/students/{student_id}/subjects", response_model=StudentSubjectRead, status_code=201)
def enroll_student_subject(
    student_id: int,
    payload: StudentSubjectEnroll,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    from services.academics_service import repository as acad_repo

    if repo.get_student(db, school_id, student_id) is None:
        raise NotFoundError("Student not found")
    if acad_repo.get_subject(db, school_id, payload.subject_id) is None:
        raise NotFoundError("Subject not found")
    if acad_repo.get_year(db, school_id, payload.year_id) is None:
        raise NotFoundError("Academic year not found")
    row = acad_repo.enroll_student_subject(
        db, student_id, payload.subject_id, payload.year_id, payload.is_optional
    )
    return {
        "student_id": row.student_id,
        "subject_id": row.subject_id,
        "subject_name": acad_repo.get_subject(db, school_id, row.subject_id).name,
        "academic_year_id": row.academic_year_id,
        "state": row.state,
        "is_optional": row.is_optional,
    }


@router.patch("/students/{student_id}/subjects/{subject_id}", response_model=StudentSubjectRead)
def update_student_subject(
    student_id: int,
    subject_id: int,
    payload: StudentSubjectUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    from services.academics_service import repository as acad_repo
    from common.models import StudentSubject as StudentSubjectModel

    if repo.get_student(db, school_id, student_id) is None:
        raise NotFoundError("Student not found")
    row = (
        db.query(StudentSubjectModel)
        .filter(
            StudentSubjectModel.student_id == student_id,
            StudentSubjectModel.subject_id == subject_id,
        )
        .order_by(StudentSubjectModel.academic_year_id.desc())
        .first()
    )
    if row is None:
        raise NotFoundError("Subject enrollment not found")
    row.state = payload.state
    db.commit()
    db.refresh(row)
    return {
        "student_id": row.student_id,
        "subject_id": row.subject_id,
        "subject_name": acad_repo.get_subject(db, school_id, row.subject_id).name,
        "academic_year_id": row.academic_year_id,
        "state": row.state,
        "is_optional": row.is_optional,
    }
