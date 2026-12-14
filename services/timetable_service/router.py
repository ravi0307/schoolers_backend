from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import require_role, require_school_scope, CurrentUser
from common.exceptions import NotFoundError
from common import teacher_scope
import repository as repo
from schemas import (
    TeacherTimetableDayRead, TeacherTimetableWeekRead,
    TimetableDateRead,
    TimetableEntryRead, TimetableEntryUpdate, TimetableWeekCreate, TimetableWeekRead,
)

router = APIRouter(prefix="/timetable", tags=["timetable"])


def _assert_class_read_scope(
    db: Session, school_id: int, class_id: int, current_user: CurrentUser
) -> None:
    """Teachers only read classes they actually coordinate or teach.

    Parents and admins keep the existing school-scoped access. A teacher denied
    by responsibility gets the same 404 as an unknown class, so the endpoint
    never confirms that the class exists.
    """
    if current_user.role != "teacher":
        return
    staff_id = teacher_scope.require_teacher_actor(current_user)
    if not teacher_scope.can_monitor_class(
        db, staff_id, class_id, school_id=school_id
    ):
        raise NotFoundError("Class not found")


@router.get("/class/{class_id}", response_model=list[TimetableEntryRead])
def get_class_timetable(
    class_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    # Scoped to the caller's school: without school_id this leaked any other
    # school's class timetable to any authenticated parent/teacher/admin.
    if not repo.get_class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    _assert_class_read_scope(db, school_id, class_id, current_user)
    return repo.get_class_timetable(db, class_id, school_id)


@router.get("/class/{class_id}/week", response_model=TimetableWeekRead)
def get_class_week(
    class_id: int,
    week_start: date | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    """The class timetable for one calendar week, with holiday flags resolved.

    ``week_start`` is optional and defaults to the current week; any day inside
    the desired week is accepted and normalised to its Monday.
    """
    if not repo.get_class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    _assert_class_read_scope(db, school_id, class_id, current_user)
    return repo.get_class_week(db, class_id, school_id, week_start)


@router.get("/class/{class_id}/day", response_model=TimetableDateRead)
def get_class_day(
    class_id: int,
    day: date = Query(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    """The effective schedule for one date, with closures resolved.

    A holiday empties ``active_entries`` (except explicit extra classes) while
    leaving ``regular_entries`` intact, so callers can tell "no lesson" apart
    from "lesson deleted".
    """
    if not repo.get_class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    _assert_class_read_scope(db, school_id, class_id, current_user)
    return repo.get_class_day(db, class_id, school_id, day)


@router.get("/teacher/me/week", response_model=TeacherTimetableWeekRead)
def get_my_teacher_week(
    week_start: date | None = None,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """The signed-in teacher's own week, with holidays resolved by date.

    The staff id is derived from the token's linked person record; no teacher
    or class id is accepted from the caller. ``week_start`` may be any day in
    the desired week and is normalised to that week's Monday.
    """
    staff_id = teacher_scope.require_teacher_actor(current_user)
    return repo.get_teacher_week(db, school_id, staff_id, week_start)


@router.get("/teacher/me/day", response_model=TeacherTimetableDayRead)
def get_my_teacher_day(
    day: date = Query(...),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """The signed-in teacher's effective schedule for one date.

    Only active entries are returned: a holiday clears the day unless an entry
    is explicitly marked as an extra class.
    """
    staff_id = teacher_scope.require_teacher_actor(current_user)
    return repo.get_teacher_day(db, school_id, staff_id, day)


@router.post("/class/{class_id}/period", response_model=list[TimetableEntryRead], status_code=201)
def create_week_period(
    class_id: int,
    payload: TimetableWeekCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    entries = repo.create_week_period(
        db,
        class_id,
        payload.period_time,
        school_id,
        current_user.user_id,
        payload.subject_id,
        payload.teacher_id,
        payload.day_of_week,
        payload.period_id,
    )
    if not entries:
        raise NotFoundError("Class not found")
    return entries


@router.delete("/class/{class_id}/schedule")
def clear_class_schedule(
    class_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Remove the class's weekly entries, leaving the shared period rows."""
    if not repo.get_class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    deleted = repo.clear_class_schedule(db, class_id, school_id)
    return {"class_id": class_id, "deleted": deleted}


@router.post("/class/{class_id}/copy-from/{source_class_id}")
def copy_class_schedule(
    class_id: int,
    source_class_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Copy one class's weekly template onto another, skipping filled slots."""
    if not repo.get_class_in_school(db, class_id, school_id):
        raise NotFoundError("Class not found")
    if not repo.get_class_in_school(db, source_class_id, school_id):
        raise NotFoundError("Source class not found")
    return repo.copy_class_schedule(
        db, class_id, source_class_id, school_id, current_user.user_id
    )


@router.get("/entry/{entry_id}", response_model=TimetableEntryRead)
def get_entry(
    entry_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin")),
):
    entry = repo.get_entry(db, entry_id, school_id)
    if not entry:
        raise NotFoundError("Timetable entry not found")
    if current_user.role == "teacher":
        staff_id = teacher_scope.require_teacher_actor(current_user)
        if not teacher_scope.can_monitor_class(
            db, staff_id, entry.class_id, school_id=school_id
        ):
            # Same 404 as an unknown entry: an unauthorized teacher must not
            # learn that the entry exists.
            raise NotFoundError("Timetable entry not found")
    return entry


@router.api_route(
    "/entry/{entry_id}",
    methods=["POST", "PUT", "PATCH"],
    response_model=TimetableEntryRead,
)
def update_entry(
    entry_id: int,
    payload: TimetableEntryUpdate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    entry = repo.get_entry(db, entry_id, school_id)
    if not entry:
        raise NotFoundError("Timetable entry not found")
    # An explicit JSON null is how the drawer says "unassign", so use the set
    # of fields the client actually sent instead of the (also-None) defaults.
    sent = payload.model_fields_set
    return repo.update_entry(
        db,
        entry,
        payload.subject_id,
        payload.teacher_id,
        payload.period_start_time,
        payload.period_end_time,
        school_id,
        payload.is_holiday_override,
        clear_subject="subject_id" in sent and payload.subject_id is None,
        clear_teacher="teacher_id" in sent and payload.teacher_id is None,
    )


@router.patch("/entry/{entry_id}/clear-override", response_model=TimetableEntryRead)
def clear_override(
    entry_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    entry = repo.get_entry(db, entry_id, current_user.school_id)
    if not entry:
        raise NotFoundError("Timetable entry not found")
    return repo.clear_override(db, entry)


@router.delete("/entry/{entry_id}")
def delete_entry(
    entry_id: int,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    entry = repo.get_entry(db, entry_id, school_id)
    if not entry:
        raise NotFoundError("Timetable entry not found")
    repo.delete_entry(db, entry)
    return {"entry_id": entry_id, "deleted": True}
