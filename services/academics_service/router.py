from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import require_role, require_examinations_enabled, require_school_scope, CurrentUser
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError
from common.parent_notifications import (
    notify_parents_for_parent_ids,
    parents_for_exam,
    schedule_deliveries,
)
import repository as repo
from schemas import (
    ClassCreate, ClassUpdate, ClassRead, SubjectRead, SubjectCreate, SubjectUpdate,
    PeriodRead, PeriodUpdate, HolidayRead, HolidayCreate, HolidayUpdate,
    HolidayConflictsRead, HOLIDAY_CATEGORIES,
    AcademicYearCreate, AcademicYearUpdate, AcademicYearRead,
    AcademicPeriodCreate, AcademicPeriodUpdate, AcademicPeriodRead,
    AcademicEventCreate, AcademicEventUpdate, AcademicEventRead,
    ExaminationTypeCreate, ExaminationTypeUpdate, ExaminationTypeRead,
    GradeScaleCreate, GradeScaleUpdate, GradeScaleRead,
    GradeLevelCreate, GradeLevelUpdate, GradeLevelRead,
    ExaminationCreate, ExaminationUpdate, ExaminationRead, ExaminationCancel,
    SessionCreate, SessionUpdate, SessionRead, SessionWriteResult,
    SessionTimetableRow, SessionVersionRead,
    ClassSubjectSet, ClassSubjectRead,
)

router = APIRouter(tags=["academics"])


# ---- Classes ----
@router.get("/classes", response_model=list[ClassRead])
def list_classes(
    search: str | None = Query(default=None),
    teacher_id: int | None = Query(default=None),
    sort_by: str = Query(default="name"),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "staff")),
):
    return repo.list_classes(db, school_id, search=search, teacher_id=teacher_id, sort_by=sort_by)


@router.post("/classes", response_model=ClassRead, status_code=201)
def create_class(
    payload: ClassCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.create_class(db, school_id, payload.model_dump())


@router.patch("/classes/{class_id}", response_model=ClassRead)
def update_class(
    class_id: int,
    payload: ClassUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    cls = repo.get_class(db, school_id, class_id)
    if not cls:
        raise NotFoundError("Class not found")
    return repo.update_class(db, cls, payload.model_dump(exclude_unset=True))


@router.delete("/classes/{class_id}", status_code=204)
def delete_class(
    class_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    cls = repo.get_class(db, school_id, class_id)
    if not cls:
        raise NotFoundError("Class not found")
    repo.delete_class(db, cls)


# ---- Subjects (per-school catalog, managed by admins) ----
@router.get("/subjects", response_model=list[SubjectRead])
def list_subjects(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    return repo.list_subjects(db, school_id)


@router.post("/subjects", response_model=SubjectRead, status_code=201)
def create_subject(
    payload: SubjectCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    return repo.create_subject(db, school_id, payload.name, payload.code, payload.description)


@router.patch("/subjects/{subject_id}", response_model=SubjectRead)
def update_subject(
    subject_id: int,
    payload: SubjectUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    subject = repo.get_subject(db, school_id, subject_id)
    if not subject:
        raise NotFoundError("Subject not found")
    return repo.update_subject(db, subject, payload.model_dump(exclude_unset=True))


@router.patch("/subjects/{subject_id}/deactivate", response_model=SubjectRead)
def deactivate_subject(
    subject_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    subject = repo.get_subject(db, school_id, subject_id)
    if not subject:
        raise NotFoundError("Subject not found")
    return repo.deactivate_subject(db, subject)


@router.patch("/subjects/{subject_id}/activate", response_model=SubjectRead)
def activate_subject(
    subject_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    subject = repo.get_subject(db, school_id, subject_id)
    if not subject:
        raise NotFoundError("Subject not found")
    return repo.activate_subject(db, subject)


# ---- Periods (global lookup, editable by admin) ----
@router.get("/periods", response_model=list[PeriodRead])
def list_periods(db: Session = Depends(get_db), current_user: CurrentUser = Depends(require_role(
    "parent", "teacher", "admin"
))):
    return repo.list_periods(db)


@router.patch("/periods/{period_id}", response_model=PeriodRead)
def update_period(
    period_id: int,
    payload: PeriodUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    # require_role("admin") also admits Sub-Admin via role_allowed; teachers
    # are read-only on the timetable (they may view periods, not change them).
    current_user: CurrentUser = Depends(require_role("admin")),
):
    period = repo.update_period(
        db,
        period_id,
        school_id,
        payload.period_time,
        payload.period_start_time,
        payload.period_end_time,
    )
    if not period:
        raise NotFoundError("Period not found")
    return period


# ---- Holidays ----
@router.get("/holidays", response_model=list[HolidayRead])
def list_holidays(
    year_id: int | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    category: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(
        require_role("parent", "teacher", "admin", "staff", "pilot")
    ),
):
    """The school's holidays, optionally narrowed by year, dates or category.

    Every bound is inclusive, so a holiday that crosses a bound is returned by
    the day that falls inside it. Without parameters this is the same full list
    earlier clients already received.
    """
    if category is not None and category not in HOLIDAY_CATEGORIES:
        raise AppError("Unknown holiday category", status_code=422)
    if start_date is not None and end_date is not None and end_date < start_date:
        raise AppError("end_date cannot be before start_date", status_code=400)
    return repo.list_holidays(
        db,
        school_id,
        year_id=year_id,
        start_date=start_date,
        end_date=end_date,
        category=category,
    )


@router.get("/holidays/conflicts", response_model=HolidayConflictsRead)
def holiday_conflicts(
    start_date: date = Query(...),
    end_date: date | None = Query(default=None),
    exclude_holiday_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin", "teacher")),
):
    """Report holidays, academic events and examination sessions in a span.

    Read-only and advisory: nothing is deleted or rescheduled. The portal calls
    this before saving a holiday so the administrator can review an overlap with
    an examination or school event and decide explicitly.
    """
    last = end_date or start_date
    if last < start_date:
        raise AppError("end_date cannot be before start_date", status_code=400)
    return repo.holiday_conflicts(
        db, school_id, start_date, last, exclude_holiday_id=exclude_holiday_id
    )


@router.post("/holidays", response_model=list[HolidayRead], status_code=201)
def create_holiday(
    payload: HolidayCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Add one named holiday, on a single day or across a span of them.

    Returns every day created, so a caller that asked for a range can confirm
    exactly how wide the break ended up. A one-day request still returns one row.
    """
    return repo.create_holiday_range(
        db,
        school_id,
        payload.occasion,
        payload.holiday_date,
        payload.end_date,
        payload.category,
        payload.description,
    )


@router.patch("/holidays/{holiday_id}", response_model=list[HolidayRead])
def update_holiday(
    holiday_id: int,
    payload: HolidayUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Reschedule or rename a holiday, along with the rest of its break.

    Scoped to the caller's own school, so another school's holiday_id is a 404
    rather than an edit. Returns the days the break now occupies.
    """
    holiday = repo.get_holiday(db, school_id, holiday_id)
    if holiday is None:
        raise NotFoundError("Holiday not found")
    return repo.update_holiday_range(
        db,
        holiday,
        payload.occasion,
        payload.holiday_date,
        payload.end_date,
        payload.category,
        payload.description,
    )


@router.delete("/holidays/{holiday_id}", status_code=204)
def delete_holiday(
    holiday_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Remove a holiday and every other day of the same break."""
    holiday = repo.get_holiday(db, school_id, holiday_id)
    if holiday is None:
        raise NotFoundError("Holiday not found")
    repo.delete_holiday_group(db, holiday)
    return Response(status_code=204)


# ---- Academic calendar (Phase 1): years, periods, dated events ----


@router.get("/academic-years", response_model=list[AcademicYearRead])
def list_academic_years(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.list_years(db, school_id)


@router.post("/academic-years", response_model=AcademicYearRead, status_code=201)
def create_academic_year(
    payload: AcademicYearCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.create_year(db, school_id, payload.model_dump())


@router.patch("/academic-years/{year_id}", response_model=AcademicYearRead)
def update_academic_year(
    year_id: int,
    payload: AcademicYearUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    year = repo.get_year(db, school_id, year_id)
    if year is None:
        raise NotFoundError("Academic year not found")
    return repo.update_year(db, year, payload.model_dump(exclude_unset=True))


@router.get("/academic-periods", response_model=list[AcademicPeriodRead])
def list_academic_periods(
    year_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    # The year must belong to the caller's school before its periods are read.
    require_examinations_enabled(db, school_id)
    if repo.get_year(db, school_id, year_id) is None:
        raise NotFoundError("Academic year not found")
    return repo.list_academic_periods(db, year_id)


@router.post("/academic-periods", response_model=AcademicPeriodRead, status_code=201)
def create_academic_period(
    payload: AcademicPeriodCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    year = repo.get_year(db, school_id, payload.year_id)
    if year is None:
        raise NotFoundError("Academic year not found")
    return repo.create_period(db, year, payload.model_dump(exclude_unset=True))


@router.patch("/academic-periods/{period_id}", response_model=AcademicPeriodRead)
def update_academic_period(
    period_id: int,
    payload: AcademicPeriodUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    period = repo.get_period_in_school(db, school_id, period_id)
    if period is None:
        raise NotFoundError("Academic period not found")
    return repo.update_period_entry(db, period, payload.model_dump(exclude_unset=True))


@router.get("/academic-events", response_model=list[AcademicEventRead])
def list_academic_events(
    year_id: int | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    if year_id is not None and repo.get_year(db, school_id, year_id) is None:
        raise NotFoundError("Academic year not found")
    return repo.list_events(db, school_id, year_id)


@router.post("/academic-events", response_model=AcademicEventRead, status_code=201)
def create_academic_event(
    payload: AcademicEventCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.create_event(db, school_id, payload.model_dump(exclude_unset=True))


@router.patch("/academic-events/{event_id}", response_model=AcademicEventRead)
def update_academic_event(
    event_id: int,
    payload: AcademicEventUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    event = repo.get_event(db, school_id, event_id)
    if event is None:
        raise NotFoundError("Academic event not found")
    return repo.update_event(db, event, payload.model_dump(exclude_unset=True))


@router.delete("/academic-events/{event_id}", status_code=204)
def delete_academic_event(
    event_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    event = repo.get_event(db, school_id, event_id)
    if event is None:
        raise NotFoundError("Academic event not found")
    repo.delete_event(db, event)
    return Response(status_code=204)


# ---- Examination setup (Phase 2): types, grade scales ----


@router.get("/examination-types", response_model=list[ExaminationTypeRead])
def list_examination_types(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.list_examination_types(db, school_id)


@router.post("/examination-types", response_model=ExaminationTypeRead, status_code=201)
def create_examination_type(
    payload: ExaminationTypeCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.create_examination_type(db, school_id, payload.model_dump(exclude_unset=True))


@router.patch("/examination-types/{type_id}", response_model=ExaminationTypeRead)
def update_examination_type(
    type_id: int,
    payload: ExaminationTypeUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    exam_type = repo.get_examination_type(db, school_id, type_id)
    if exam_type is None:
        raise NotFoundError("Examination type not found")
    return repo.update_examination_type(db, exam_type, payload.model_dump(exclude_unset=True))


@router.get("/grade-scales", response_model=list[GradeScaleRead])
def list_grade_scales(
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.list_grade_scales(db, school_id)


@router.post("/grade-scales", response_model=GradeScaleRead, status_code=201)
def create_grade_scale(
    payload: GradeScaleCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.create_grade_scale(db, school_id, payload.model_dump(exclude_unset=True))


@router.patch("/grade-scales/{scale_id}", response_model=GradeScaleRead)
def update_grade_scale(
    scale_id: int,
    payload: GradeScaleUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    scale = repo.get_grade_scale(db, school_id, scale_id)
    if scale is None:
        raise NotFoundError("Grade scale not found")
    return repo.update_grade_scale(db, scale, payload.model_dump(exclude_unset=True))


@router.post("/grade-scales/{scale_id}/new-version", response_model=GradeScaleRead, status_code=201)
def new_grade_scale_version(
    scale_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Copy-on-write: freeze the current version, open the next with copied levels."""
    require_examinations_enabled(db, school_id)
    scale = repo.get_grade_scale(db, school_id, scale_id)
    if scale is None:
        raise NotFoundError("Grade scale not found")
    return repo.new_grade_scale_version(db, scale)


@router.get("/grade-scales/{scale_id}/levels", response_model=list[GradeLevelRead])
def list_grade_levels(
    scale_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    if repo.get_grade_scale(db, school_id, scale_id) is None:
        raise NotFoundError("Grade scale not found")
    return repo.list_grade_levels(db, scale_id)


@router.post("/grade-scales/{scale_id}/levels", response_model=GradeLevelRead, status_code=201)
def create_grade_level(
    scale_id: int,
    payload: GradeLevelCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    if repo.get_grade_scale(db, school_id, scale_id) is None:
        raise NotFoundError("Grade scale not found")
    return repo.create_grade_level(db, scale_id, payload.model_dump(exclude_unset=True))


@router.patch("/grade-levels/{level_id}", response_model=GradeLevelRead)
def update_grade_level(
    level_id: int,
    payload: GradeLevelUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    level = repo.get_grade_level_in_school(db, school_id, level_id)
    if level is None:
        raise NotFoundError("Grade level not found")
    return repo.update_grade_level(db, level, payload.model_dump(exclude_unset=True))


@router.delete("/grade-levels/{level_id}", status_code=204)
def delete_grade_level(
    level_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    level = repo.get_grade_level_in_school(db, school_id, level_id)
    if level is None:
        raise NotFoundError("Grade level not found")
    repo.delete_grade_level(db, level)
    return Response(status_code=204)


# ---- Examinations and sessions (Phase 3) ----


@router.post("/examinations", response_model=ExaminationRead, status_code=201)
def create_examination(
    payload: ExaminationCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    return repo.create_examination(
        db, school_id, current_user.user_id, payload.model_dump(exclude_unset=True)
    )


@router.get("/examinations", response_model=list[ExaminationRead])
def list_examinations(
    year_id: int | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    if year_id is not None and repo.get_year(db, school_id, year_id) is None:
        raise NotFoundError("Academic year not found")
    return repo.list_examinations(db, school_id, year_id)


@router.get("/examinations/timetable", response_model=list[SessionTimetableRow])
def examination_timetable(
    year_id: int | None = None,
    class_id: int | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    # NOTE: defined before /examinations/{exam_id} so "timetable" is not
    # captured as an exam id.
    require_examinations_enabled(db, school_id)
    allowed_class_ids = None
    if current_user.role == "parent":
        if not current_user.linked_person_id:
            raise ForbiddenError("This parent account isn't linked to a parent record")
        allowed_class_ids = repo.class_ids_for_parent(
            db, school_id, current_user.linked_person_id, year_id
        )
        if class_id is not None and class_id not in allowed_class_ids:
            raise ForbiddenError(
                "You can only view the examination schedule for your own children"
            )
    return repo.timetable(
        db, school_id, year_id, class_id, date_from, date_to,
        class_ids=allowed_class_ids,
    )


@router.get("/examinations/{exam_id}", response_model=ExaminationRead)
def get_examination(
    exam_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    return exam


@router.patch("/examinations/{exam_id}", response_model=ExaminationRead)
def update_examination(
    exam_id: int,
    payload: ExaminationUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    return repo.update_examination_draft(db, exam, payload.model_dump(exclude_unset=True))


@router.post("/examinations/{exam_id}/publish", response_model=ExaminationRead)
def publish_examination(
    exam_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
    background_tasks: BackgroundTasks = None,
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    exam = repo.publish_examination(db, exam)

    parent_ids = [
        parent.parent_id for parent, _ in parents_for_exam(db, school_id, exam.exam_id)
    ]
    created = notify_parents_for_parent_ids(
        db,
        school_id,
        parent_ids,
        category="academics",
        title=f"Examination scheduled: {exam.name}",
        message=(
            f"The examination '{exam.name}' has been published. "
            "Please check the examination schedule in the Parent Portal."
        ),
        source_module="academics",
        source_type="examination",
        source_event_key=f"exam:{exam.exam_id}:published",
        priority="important",
        deep_link="/parent/exams",
    )
    if created:
        db.commit()
        schedule_deliveries(background_tasks, created)
    return exam


@router.post("/examinations/{exam_id}/unpublish", response_model=ExaminationRead)
def unpublish_examination(
    exam_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    return repo.unpublish_examination(db, exam)


@router.post("/examinations/{exam_id}/cancel", response_model=ExaminationRead)
def cancel_examination(
    exam_id: int,
    payload: ExaminationCancel,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    return repo.cancel_examination(db, exam, current_user.user_id, payload.reason)


@router.delete("/examinations/{exam_id}", status_code=204)
def delete_examination(
    exam_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    if exam.status != "draft":
        raise ConflictError("Only draft examinations can be deleted; cancel instead")
    db.delete(exam)
    db.commit()
    return Response(status_code=204)


@router.get("/examinations/{exam_id}/sessions", response_model=list[SessionRead])
def list_examination_sessions(
    exam_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    if repo.get_examination(db, school_id, exam_id) is None:
        raise NotFoundError("Examination not found")
    return repo.list_sessions(db, exam_id)


@router.post("/examinations/{exam_id}/sessions", response_model=SessionWriteResult, status_code=201)
def create_examination_session(
    exam_id: int,
    payload: SessionCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    exam = repo.get_examination(db, school_id, exam_id)
    if exam is None:
        raise NotFoundError("Examination not found")
    session, warnings = repo.create_session(
        db, exam, current_user.user_id, payload.model_dump(exclude_unset=True)
    )
    return {"session": session, "warnings": warnings}


def _session_in_scope(db: Session, school_id: int, session_id: int):
    session = repo.get_session_in_school(db, school_id, session_id)
    if session is None:
        raise NotFoundError("Examination session not found")
    exam = repo.get_examination(db, school_id, session.exam_id)
    if exam is None:  # Cannot happen while the FK holds; guarded regardless.
        raise NotFoundError("Examination not found")
    return session, exam


@router.patch("/sessions/{session_id}", response_model=SessionWriteResult)
def update_examination_session(
    session_id: int,
    payload: SessionUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    session, exam = _session_in_scope(db, school_id, session_id)
    data = payload.model_dump(exclude_unset=True)
    session, warnings = repo.update_session(
        db, exam, session, current_user.user_id, data, data.get("reason")
    )
    return {"session": session, "warnings": warnings}


@router.delete("/sessions/{session_id}", status_code=204)
def delete_examination_session(
    session_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    session, exam = _session_in_scope(db, school_id, session_id)
    repo.delete_session(db, exam, session)
    return Response(status_code=204)


@router.post("/sessions/{session_id}/complete", response_model=SessionWriteResult)
def complete_examination_session(
    session_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    session, exam = _session_in_scope(db, school_id, session_id)
    session, warnings = repo.complete_session(db, exam, session, current_user.user_id)
    return {"session": session, "warnings": warnings}


@router.get("/sessions/{session_id}/versions", response_model=list[SessionVersionRead])
def list_session_versions(
    session_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    session, _ = _session_in_scope(db, school_id, session_id)
    return repo.list_session_versions(db, session.session_id)


# ---- Subject offerings and enrollment (Phase 5) ----


@router.get("/classes/{class_id}/subjects", response_model=list[ClassSubjectRead])
def list_class_offerings(
    class_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    require_examinations_enabled(db, school_id)
    if repo.get_class(db, school_id, class_id) is None:
        raise NotFoundError("Class not found")
    return repo.list_offerings(db, class_id)


@router.get("/promotion/destination-subjects", response_model=dict)
def list_destination_subjects(
    class_id: int,
    year_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Destination subjects for a class in a target year: compulsory +
    elective, with per-subject compatibility flags against the source
    class's offerings. Used by the Subject Enrollment tab."""
    require_examinations_enabled(db, school_id)
    return repo.list_destination_subjects(db, school_id, class_id, year_id)


@router.post("/promotion/validate-enrollment", response_model=dict)
def validate_subject_enrollment(
    payload: dict,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Validate a proposed subject enrollment for a student in a year.

    Returns compatibility flags, duplicate detection, and any blocking
    problems. Writes nothing — this is a dry-run validator.
    """
    require_examinations_enabled(db, school_id)
    return repo.validate_subject_enrollment(
        db, school_id,
        payload.get("student_id"),
        payload.get("subject_id"),
        payload.get("year_id"),
        payload.get("is_optional", False),
        payload.get("class_id"),
    )


@router.post("/classes/{class_id}/subjects", response_model=ClassSubjectRead, status_code=201)
def set_class_offering(
    class_id: int,
    payload: ClassSubjectSet,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    if repo.get_class(db, school_id, class_id) is None:
        raise NotFoundError("Class not found")
    if repo.get_subject(db, school_id, payload.subject_id) is None:
        raise NotFoundError("Subject not found")
    row = repo.set_offering(db, class_id, payload.subject_id, payload.is_required)
    return {
        "class_id": class_id,
        "subject_id": row.subject_id,
        "subject_name": repo.get_subject(db, school_id, row.subject_id).name,
        "is_required": row.is_required,
    }


@router.delete("/classes/{class_id}/subjects/{subject_id}", status_code=204)
def delete_class_offering(
    class_id: int,
    subject_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, school_id)
    if repo.get_class(db, school_id, class_id) is None:
        raise NotFoundError("Class not found")
    repo.delete_offering(db, class_id, subject_id)
    return Response(status_code=204)


