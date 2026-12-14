from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from common.models import (
    AcademicEvent, TimetableEntry, Period, SchoolClass, Staff, Subject,
)
from common.exceptions import ConflictError, NotFoundError
from common.holidays import holidays_in_range
from common.week import DAY_ABBREVIATIONS, monday_of, week_dates


DAY_ORDER = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def subject_in_school(db: Session, school_id: int, subject_id: int) -> bool:
    return db.query(Subject.subject_id).filter(
        Subject.subject_id == subject_id, Subject.school_id == school_id
    ).first() is not None


def teacher_in_school(db: Session, school_id: int, teacher_id: int) -> bool:
    """True when the staff id is an active teacher inside this school."""
    return db.query(Staff.staff_id).filter(
        Staff.staff_id == teacher_id,
        Staff.school_id == school_id,
        Staff.person_type == "teacher",
        Staff.is_active.is_(True),
    ).first() is not None


def _parse_period_times(period_time: str) -> tuple[time | None, time | None]:
    parts = [part.strip() for part in period_time.split("-", 1)]
    if len(parts) != 2:
        return None, None
    try:
        return tuple(
            datetime.strptime(part, "%I:%M %p").time()
            for part in parts
        )
    except ValueError:
        return None, None


def get_class_in_school(db: Session, class_id: int, school_id: int) -> SchoolClass | None:
    """The class, but only if it belongs to the caller's school."""
    return db.query(SchoolClass).filter(
        SchoolClass.class_id == class_id,
        SchoolClass.school_id == school_id,
        SchoolClass.is_active.is_(True),
    ).first()


def get_class_timetable(db: Session, class_id: int, school_id: int | None = None) -> list[TimetableEntry]:
    query = db.query(TimetableEntry).filter(TimetableEntry.class_id == class_id)
    if school_id is not None:
        query = query.filter(TimetableEntry.school_id == school_id)
    return query.all()


def get_class_week(
    db: Session,
    class_id: int,
    school_id: int,
    week_start: date | None = None,
) -> dict:
    """Resolve a class's recurring timetable against one calendar week.

    ``week_start`` may be any day inside the week; it is normalised to that
    week's Monday. Holidays are named, dated rows, so a column is only red when
    one of the week's actual dates matches a holiday — a date outside the
    displayed week never highlights anything.
    """
    start = monday_of(week_start or date.today())
    entries = get_class_timetable(db, class_id, school_id)
    holidays = holidays_in_range(db, school_id, start, start + timedelta(days=6))
    days = []
    for abbreviation, day_date in week_dates(start):
        occasion = holidays.get(day_date)
        days.append(
            {
                "day_of_week": abbreviation,
                "date": day_date,
                "is_holiday": occasion is not None,
                "is_school_day": occasion is None,
                "holiday_name": occasion,
                "entries": [e for e in entries if e.day_of_week == abbreviation],
            }
        )
    return {
        "class_id": class_id,
        "school_id": school_id,
        "week_start": start,
        "week_end": start + timedelta(days=6),
        "days": days,
    }


def get_class_day(
    db: Session,
    class_id: int,
    school_id: int,
    day_date: date,
) -> dict:
    """Resolve the effective timetable for one calendar date.

    The recurring weekday template is always returned as ``regular_entries``;
    a holiday does not delete or rewrite it. ``active_entries`` is the subset
    that may actually run: everything on an ordinary day, and only explicit
    holiday overrides on a closed day. Academic events are reported alongside
    the schedule but are never altered here.
    """
    abbreviation = DAY_ABBREVIATIONS[day_date.weekday()]
    entries = [
        entry
        for entry in get_class_timetable(db, class_id, school_id)
        if entry.day_of_week == abbreviation
    ]
    occasion = holidays_in_range(db, school_id, day_date, day_date).get(day_date)
    is_holiday = occasion is not None

    events = (
        db.query(AcademicEvent)
        .filter(
            AcademicEvent.school_id == school_id,
            AcademicEvent.is_active.is_(True),
            AcademicEvent.start_date <= day_date,
            AcademicEvent.end_date >= day_date,
        )
        .order_by(AcademicEvent.start_date, AcademicEvent.title)
        .all()
    )

    # Filter events by applicable_class_ids:
    # - Empty list means school-wide (visible to all classes)
    # - Non-empty list means event is targeted to specific classes
    def _event_applies_to_class(event: AcademicEvent) -> bool:
        class_ids = event.applicable_class_ids or []
        return len(class_ids) == 0 or class_id in class_ids

    events = [event for event in events if _event_applies_to_class(event)]

    active = [
        entry for entry in entries
        if not is_holiday or entry.is_holiday_override
    ]
    return {
        "class_id": class_id,
        "school_id": school_id,
        "date": day_date,
        "day_of_week": abbreviation,
        "is_holiday": is_holiday,
        "is_school_day": not is_holiday,
        "holiday_name": occasion,
        "academic_events": [
            {
                "event_id": event.event_id,
                "title": event.title,
                "event_type": event.event_type,
                "start_date": event.start_date,
                "end_date": event.end_date,
            }
            for event in events
        ],
        "regular_entries": entries,
        "active_entries": active,
    }


def _teacher_entry_sort_key(entry: dict) -> tuple:
    """Start time, then period number, then id: stable even for missing times."""
    start = entry["period_start_time"]
    period_no = entry["period_no"]
    return (
        start is None,
        start if start is not None else time.min,
        period_no is None,
        period_no if period_no is not None else 0,
        entry["entry_id"],
    )


def _teacher_entry_rows(
    db: Session, school_id: int, staff_id: int, day_of_week: str | None = None
) -> list[dict]:
    """The staff member's slots with display names and resolved period times.

    Each join is on a primary key, so a row cannot be multiplied by a lookup;
    the entry school and staff filters are applied before any of them. The
    returned dictionaries are shaped for ``TeacherTimetableEntryRead``.
    """
    query = (
        db.query(TimetableEntry, SchoolClass, Subject, Staff, Period)
        .outerjoin(SchoolClass, SchoolClass.class_id == TimetableEntry.class_id)
        .outerjoin(Subject, Subject.subject_id == TimetableEntry.subject_id)
        .outerjoin(Staff, Staff.staff_id == TimetableEntry.staff_id)
        .outerjoin(Period, Period.period_id == TimetableEntry.period_id)
        .filter(
            TimetableEntry.school_id == school_id,
            TimetableEntry.staff_id == staff_id,
        )
    )
    if day_of_week is not None:
        query = query.filter(TimetableEntry.day_of_week == day_of_week)

    rows = []
    for entry, school_class, subject, staff, period in query.all():
        start, end = _entry_bounds(entry, period)
        rows.append(
            {
                "entry_id": entry.entry_id,
                "school_id": entry.school_id,
                "class_id": entry.class_id,
                "class_name": school_class.name if school_class is not None else None,
                "subject_id": entry.subject_id,
                "subject_name": subject.name if subject is not None else None,
                # The column is staff_id; the API keeps teacher_id for clients.
                "teacher_id": entry.staff_id,
                "teacher_name": staff.name if staff is not None else None,
                "period_id": entry.period_id,
                "period_no": period.period_no if period is not None else None,
                "period_start_time": start,
                "period_end_time": end,
                "day_of_week": entry.day_of_week,
                "date": None,
                "is_holiday_override": bool(entry.is_holiday_override),
                "is_active_on_date": True,
            }
        )
    return rows


def _teacher_entries_on_date(
    rows: list[dict], day_date: date, is_holiday: bool
) -> list[dict]:
    """Stamp a calendar date on each row and resolve whether it may run.

    A closed day empties the schedule unless an entry is explicitly marked as
    an extra class, matching the active-entry rule used by ``get_class_day``.
    """
    entries = []
    for row in rows:
        item = dict(row)
        item["date"] = day_date
        item["is_active_on_date"] = not is_holiday or item["is_holiday_override"]
        entries.append(item)
    entries.sort(key=_teacher_entry_sort_key)
    return entries


def _events_for_classes(
    db: Session, school_id: int, day_date: date, class_ids: set[int]
) -> list[dict]:
    """School-wide and class-targeted events that apply on ``day_date``."""
    events = (
        db.query(AcademicEvent)
        .filter(
            AcademicEvent.school_id == school_id,
            AcademicEvent.is_active.is_(True),
            AcademicEvent.start_date <= day_date,
            AcademicEvent.end_date >= day_date,
        )
        .order_by(AcademicEvent.start_date, AcademicEvent.title)
        .all()
    )
    result = []
    for event in events:
        applicable = event.applicable_class_ids or []
        if applicable and not (set(applicable) & class_ids):
            continue
        result.append(
            {
                "event_id": event.event_id,
                "title": event.title,
                "event_type": event.event_type,
                "start_date": event.start_date,
                "end_date": event.end_date,
            }
        )
    return result


def get_teacher_week(
    db: Session, school_id: int, staff_id: int, week_start: date | None = None
) -> dict:
    """The teacher's own recurring slots resolved against one calendar week."""
    start = monday_of(week_start or date.today())
    end = start + timedelta(days=6)
    holidays = holidays_in_range(db, school_id, start, end)

    # Read the template once: entries are weekday rows, not dated rows, so the
    # same slots are re-stamped for each displayed date below.
    rows_by_day = {}
    for row in _teacher_entry_rows(db, school_id, staff_id):
        rows_by_day.setdefault(row["day_of_week"], []).append(row)

    days = []
    for abbreviation, day_date in week_dates(start):
        occasion = holidays.get(day_date)
        is_holiday = occasion is not None
        entries = _teacher_entries_on_date(
            rows_by_day.get(abbreviation, []), day_date, is_holiday
        )
        days.append(
            {
                "school_id": school_id,
                "staff_id": staff_id,
                "day_of_week": abbreviation,
                "date": day_date,
                "is_holiday": is_holiday,
                "is_school_day": not is_holiday,
                "holiday_name": occasion,
                # A week column carries no event feed; the day endpoint does.
                "academic_events": [],
                "entries": entries,
            }
        )
    return {
        "school_id": school_id,
        "staff_id": staff_id,
        "week_start": start,
        "week_end": end,
        "days": days,
    }


def get_teacher_day(
    db: Session, school_id: int, staff_id: int, day_date: date
) -> dict:
    """The teacher's effective schedule for one date, with closures resolved."""
    abbreviation = DAY_ABBREVIATIONS[day_date.weekday()]
    occasion = holidays_in_range(db, school_id, day_date, day_date).get(day_date)
    is_holiday = occasion is not None
    rows = _teacher_entry_rows(db, school_id, staff_id, abbreviation)
    entries = [
        entry
        for entry in _teacher_entries_on_date(rows, day_date, is_holiday)
        if entry["is_active_on_date"]
    ]
    # Academic events are independent of whether a holiday suppresses the
    # regular lessons. Scope them to every class the teacher is assigned to
    # on this weekday, not only to classes with an active entry on this date.
    class_ids = {row["class_id"] for row in rows}

    return {
        "school_id": school_id,
        "staff_id": staff_id,
        "date": day_date,
        "day_of_week": abbreviation,
        "is_holiday": is_holiday,
        "is_school_day": not is_holiday,
        "holiday_name": occasion,
        "academic_events": _events_for_classes(db, school_id, day_date, class_ids),
        "entries": entries,
    }


def get_entry(db: Session, entry_id: int, school_id: int | None = None) -> TimetableEntry | None:
    query = db.query(TimetableEntry).filter(TimetableEntry.entry_id == entry_id)
    if school_id is not None:
        query = query.filter(TimetableEntry.school_id == school_id)
    return query.first()


def _to_minutes(value: time) -> int:
    return value.hour * 60 + value.minute


def _display_time(value: time) -> str:
    """``time(8, 0)`` -> ``8:00 AM`` (no leading zero, matching the UI)."""
    return value.strftime("%I:%M %p").lstrip("0")


def _resolve_bounds(
    start: time | None, end: time | None, period: Period | None
) -> tuple[time | None, time | None]:
    """Use an entry's own times, falling back to its period's template."""
    if period is not None:
        period_start, period_end = _parse_period_times(period.period_time)
        start = start or period_start
        end = end or period_end
    return start, end


def _entry_bounds(entry: TimetableEntry, period: Period | None) -> tuple[time | None, time | None]:
    return _resolve_bounds(entry.period_start_time, entry.period_end_time, period)


def _assert_slot_available(
    db: Session,
    *,
    school_id: int,
    class_id: int,
    day_of_week: str,
    start: time | None,
    end: time | None,
    teacher_id: int | None,
    exclude_entry_id: int | None = None,
    period_by_id: dict[int, Period] | None = None,
) -> None:
    """Reject a slot that doubles up a class or a teacher at the same time.

    A class may only have one period at a time on a day. A teacher may only be
    in one class at a time. Both are checked here rather than trusted from the
    client, because the browser's in-memory index can be stale and the API is
    reachable directly.
    """
    if start is None or end is None:
        raise ConflictError("The period must have a start and an end time")
    if _to_minutes(end) <= _to_minutes(start):
        raise ConflictError("The end time must be later than the start time")

    query = db.query(TimetableEntry).filter(
        TimetableEntry.school_id == school_id,
        TimetableEntry.day_of_week == day_of_week,
    )
    if exclude_entry_id is not None:
        query = query.filter(TimetableEntry.entry_id != exclude_entry_id)
    periods = period_by_id or {p.period_id: p for p in db.query(Period).all()}

    start_minutes = _to_minutes(start)
    end_minutes = _to_minutes(end)
    for other in query.all():
        other_start, other_end = _entry_bounds(other, periods.get(other.period_id))
        if other_start is None or other_end is None:
            continue
        if not (
            start_minutes < _to_minutes(other_end)
            and end_minutes > _to_minutes(other_start)
        ):
            continue
        if other.class_id == class_id:
            raise ConflictError(
                f"This class already has a period on {day_of_week} from "
                f"{_display_time(other_start)} to {_display_time(other_end)}"
            )
        if teacher_id is not None and other.staff_id == teacher_id:
            raise ConflictError(
                f"This teacher is already teaching on {day_of_week} from "
                f"{_display_time(other_start)} to {_display_time(other_end)}"
            )


def create_week_period(
    db: Session,
    class_id: int,
    period_time: str | None,
    school_id: int,
    created_by: int | None = None,
    subject_id: int | None = None,
    teacher_id: int | None = None,
    day_of_week: str | None = None,
    period_id: int | None = None,
) -> list[TimetableEntry]:
    school_class = get_class_in_school(db, class_id, school_id)
    if not school_class:
        return []

    if subject_id is not None and not subject_in_school(db, school_id, subject_id):
        raise NotFoundError("Subject not found for this school")

    # Never trust a teacher id from the body: it must be an active teacher in
    # this same school. (Previously unvalidated, which allowed cross-school ids.)
    if teacher_id is not None and not teacher_in_school(db, school_id, teacher_id):
        raise NotFoundError("Teacher not found for this school")

    if day_of_week is not None and day_of_week not in DAY_ORDER:
        raise NotFoundError("Unknown day of week")

    period = None
    if period_id is not None:
        period = db.query(Period).filter(Period.period_id == period_id).first()
        if period is None:
            raise NotFoundError("Period not found")
        # The row's time is shared by every class, so reuse it verbatim.
        period_time = period.period_time

    if period is None:
        if not period_time:
            raise ConflictError("A period time is required to create a new period")
        last_period = db.query(Period).order_by(Period.period_no.desc()).first()
        period = Period(
            period_no=(last_period.period_no + 1 if last_period else 1),
            period_time=period_time,
        )
        db.add(period)
        db.flush()

    period_start_time, period_end_time = _parse_period_times(period.period_time)
    if period_start_time is None or period_end_time is None:
        raise ConflictError("Period time must look like '9:00 AM - 9:45 AM'")

    days = (day_of_week,) if day_of_week else DAY_ORDER
    period_by_id = {p.period_id: p for p in db.query(Period).all()}
    for day in days:
        duplicate = db.query(TimetableEntry.entry_id).filter(
            TimetableEntry.school_id == school_id,
            TimetableEntry.class_id == class_id,
            TimetableEntry.day_of_week == day,
            TimetableEntry.period_id == period.period_id,
        ).first()
        if duplicate is not None:
            raise ConflictError(f"This class already has a period in the {day} slot")
        _assert_slot_available(
            db,
            school_id=school_id,
            class_id=class_id,
            day_of_week=day,
            start=period_start_time,
            end=period_end_time,
            teacher_id=teacher_id,
            period_by_id=period_by_id,
        )

    entries = [
        TimetableEntry(
            school_id=school_id,
            class_id=class_id,
            day_of_week=day,
            period_id=period.period_id,
            subject_id=subject_id,
            staff_id=teacher_id,
            period_start_time=period_start_time,
            period_end_time=period_end_time,
            created_by=created_by,
        )
        for day in days
    ]
    db.add_all(entries)
    db.commit()
    for entry in entries:
        db.refresh(entry)
    return entries


def update_entry(
    db: Session,
    entry: TimetableEntry,
    subject_id: int | None,
    teacher_id: int | None,
    period_start_time,
    period_end_time,
    school_id: int,
    is_holiday_override: bool | None = None,
    *,
    clear_subject: bool = False,
    clear_teacher: bool = False,
) -> TimetableEntry:
    """Update one slot.

    A ``None`` value means "leave this field alone"; ``clear_subject`` and
    ``clear_teacher`` are how a caller asks to unassign it. Without them the
    UI could not turn a lesson into a break or drop a teacher, because ``None``
    is already the "unchanged" sentinel.
    """
    if subject_id is not None:
        if not subject_in_school(db, school_id, subject_id):
            raise NotFoundError("Subject not found for this school")
    if teacher_id is not None:
        if not teacher_in_school(db, school_id, teacher_id):
            raise NotFoundError("Teacher not found for this school")

    if clear_teacher:
        resulting_teacher = None
    elif teacher_id is not None:
        resulting_teacher = teacher_id
    else:
        resulting_teacher = entry.staff_id

    # Validate the *resulting* slot, not just the fields that changed: moving
    # the start time can make an unchanged end time invalid, and swapping the
    # teacher can collide with another class.
    period = db.query(Period).filter(Period.period_id == entry.period_id).first()
    resolved_start, resolved_end = _resolve_bounds(
        period_start_time if period_start_time is not None else entry.period_start_time,
        period_end_time if period_end_time is not None else entry.period_end_time,
        period,
    )
    _assert_slot_available(
        db,
        school_id=school_id,
        class_id=entry.class_id,
        day_of_week=entry.day_of_week,
        start=resolved_start,
        end=resolved_end,
        teacher_id=resulting_teacher,
        exclude_entry_id=entry.entry_id,
    )

    if clear_subject:
        entry.subject_id = None
    elif subject_id is not None:
        entry.subject_id = subject_id
    if clear_teacher:
        entry.staff_id = None
    elif teacher_id is not None:
        entry.staff_id = teacher_id
    if period_start_time is not None:
        entry.period_start_time = period_start_time
    if period_end_time is not None:
        entry.period_end_time = period_end_time
    # The override flag is set explicitly by the caller, not derived here.
    # It used to be inferred from "is this weekday a recurring holiday?", but
    # holidays are now specific dates while an entry is a weekday template with
    # no date, so there is nothing to compare and any guess would be wrong.
    if is_holiday_override is not None:
        entry.is_holiday_override = is_holiday_override
    db.commit()
    db.refresh(entry)
    return entry


def clear_override(db: Session, entry: TimetableEntry) -> TimetableEntry:
    entry.is_holiday_override = False
    db.commit()
    db.refresh(entry)
    return entry


def delete_entry(db: Session, entry: TimetableEntry) -> None:
    """Hard-delete a timetable entry. Returns the entry id for confirmation."""
    db.delete(entry)
    db.commit()


def clear_class_schedule(db: Session, class_id: int, school_id: int) -> int:
    """Remove every entry for one class, keeping the shared period rows.

    Periods are global templates shared by every class, so deleting them here
    would silently remove another class's row. Only the class's entries go.
    """
    deleted = db.query(TimetableEntry).filter(
        TimetableEntry.school_id == school_id,
        TimetableEntry.class_id == class_id,
    ).delete(synchronize_session=False)
    db.commit()
    return int(deleted or 0)


def copy_class_schedule(
    db: Session,
    class_id: int,
    source_class_id: int,
    school_id: int,
    created_by: int | None = None,
) -> dict:
    """Copy a source class's weekly template onto a target class.

    Existing target slots win, and a copy never introduces a teacher clash:
    a row whose teacher is already teaching somewhere else at that time is
    skipped and reported instead of being written. That makes the operation
    safe to repeat and safe to run over a partly-filled timetable.
    """
    if class_id == source_class_id:
        raise ConflictError("Choose a different class to copy from")

    source_entries = db.query(TimetableEntry).filter(
        TimetableEntry.school_id == school_id,
        TimetableEntry.class_id == source_class_id,
    ).all()
    target_entries = db.query(TimetableEntry).filter(
        TimetableEntry.school_id == school_id,
        TimetableEntry.class_id == class_id,
    ).all()
    target_slots = {(entry.day_of_week, entry.period_id) for entry in target_entries}
    periods = {period.period_id: period for period in db.query(Period).all()}

    copied = 0
    skipped_existing = 0
    skipped_conflicts = 0
    teacher_cleared = 0
    for entry in source_entries:
        slot = (entry.day_of_week, entry.period_id)
        if slot in target_slots:
            skipped_existing += 1
            continue
        start, end = _entry_bounds(entry, periods.get(entry.period_id))
        # Class overlap is a real conflict: the target already teaches at that
        # time on that day, so this row cannot fit and is skipped.
        try:
            _assert_slot_available(
                db,
                school_id=school_id,
                class_id=class_id,
                day_of_week=entry.day_of_week,
                start=start,
                end=end,
                teacher_id=None,
                period_by_id=periods,
            )
        except ConflictError:
            skipped_conflicts += 1
            continue

        # A source teacher is by definition already teaching the source class
        # at this time, so copying the teacher would double-book them. Keep the
        # subject and time, clear the teacher, and let the admin assign a free
        # one. This is why copying is useful rather than instantly conflicting.
        teacher_id = entry.staff_id
        if teacher_id is not None:
            try:
                _assert_slot_available(
                    db,
                    school_id=school_id,
                    class_id=class_id,
                    day_of_week=entry.day_of_week,
                    start=start,
                    end=end,
                    teacher_id=teacher_id,
                    period_by_id=periods,
                )
            except ConflictError:
                teacher_id = None
                teacher_cleared += 1

        db.add(
            TimetableEntry(
                school_id=school_id,
                class_id=class_id,
                day_of_week=entry.day_of_week,
                period_id=entry.period_id,
                subject_id=entry.subject_id,
                staff_id=teacher_id,
                period_start_time=entry.period_start_time,
                period_end_time=entry.period_end_time,
                created_by=created_by,
                is_holiday_override=entry.is_holiday_override,
            )
        )
        # Flush so the next slot's conflict check can see this row even when
        # the session is configured with autoflush disabled (as the tests are).
        db.flush()
        target_slots.add(slot)
        copied += 1

    db.commit()
    return {
        "class_id": class_id,
        "source_class_id": source_class_id,
        "copied": copied,
        "skipped_existing": skipped_existing,
        "skipped_conflicts": skipped_conflicts,
        "teacher_cleared": teacher_cleared,
    }
