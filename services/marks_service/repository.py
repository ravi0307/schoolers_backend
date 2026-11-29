from datetime import date

from sqlalchemy.orm import Session
from sqlalchemy import func, inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from common import teacher_scope, marks_policy
from common.models import (
    Mark, MarkCorrection, MarkCorrectionRequest, SchoolClass, Staff, Student, Subject,
    TeacherClassSubject, ParentStudent, Examination, ExaminationSession,
    AcademicPeriod, AcademicYear, ExaminationType,
    GradeLevel, StudentSubject, ClassEnrollment,
)
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError


def get_for_student(
    db: Session,
    student_id: int,
    published_only: bool = False,
    include_withheld: bool = True,
    subject_ids: list[int] | None = None,
) -> list[Mark]:
    """Parent/student views pass published_only=True (and usually exclude
    withheld); staff views keep the defaults and see drafts with badges.

    ``subject_ids`` is a server-side filter used for subject teachers: they
    may read only the subjects they actually teach, never a student's full
    mark history. Published/withheld rules stay exactly as before.
    """
    q = db.query(Mark).filter(Mark.student_id == student_id)
    if published_only:
        q = q.filter(Mark.workflow_status == "published")
    if not include_withheld:
        q = q.filter(Mark.is_withheld.is_(False))
    if subject_ids is not None:
        q = q.filter(Mark.subject_id.in_(subject_ids))
    return q.all()


def is_parent_of(db: Session, parent_id: int, student_id: int) -> bool:
    """True when the parent record owns this student (parent_student link)."""
    exists = db.query(ParentStudent).filter(
        ParentStudent.parent_id == parent_id,
        ParentStudent.student_id == student_id,
    ).first()
    return exists is not None


def student_exists(db: Session, student_id: int) -> bool:
    return db.query(Student.student_id).filter(Student.student_id == student_id).first() is not None


def subject_exists(db: Session, subject_id: int, school_id: int | None = None) -> bool:
    query = db.query(Subject.subject_id).filter(Subject.subject_id == subject_id)
    if school_id is not None:
        query = query.filter(Subject.school_id == school_id)
    return query.first() is not None


def student_in_school(db: Session, student_id: int, school_id: int) -> bool:
    return db.query(Student.student_id).filter(
        Student.student_id == student_id, Student.school_id == school_id
    ).first() is not None


def class_in_school(db: Session, class_id: int, school_id: int) -> bool:
    return db.query(SchoolClass.class_id).filter(
        SchoolClass.class_id == class_id, SchoolClass.school_id == school_id
    ).first() is not None


def _staff_school_id(db: Session, staff_id: int) -> int | None:
    if inspect(db.connection()).has_table(Staff.__tablename__):
        row = db.query(Staff.school_id).filter(Staff.staff_id == staff_id).first()
        return row[0] if row else None
    return None


def teacher_teaches_student(db: Session, teacher_id: int, student_id: int) -> bool:
    """A teacher may read a student's marks when they currently teach a
    subject in that class or hold a current class-teacher responsibility.

    Active/effective dates and school ownership are checked through
    ``common.teacher_scope``; the legacy class pointer is only a fallback when
    no explicit assignment record exists for this teacher and class.
    """
    student = db.query(Student).filter(Student.student_id == student_id).first()
    if not student:
        return False
    school_class = None
    if inspect(db.connection()).has_table(SchoolClass.__tablename__):
        school_class = db.query(SchoolClass).filter(
            SchoolClass.class_id == student.class_id
        ).first()
        if school_class is None or school_class.school_id != student.school_id:
            return False
        staff_school = _staff_school_id(db, teacher_id)
        if staff_school is not None and staff_school != school_class.school_id:
            return False

    if teacher_scope.teaching_assignments(
        db, teacher_id, class_id=student.class_id
    ):
        return True
    if school_class is not None and teacher_scope.has_class_teacher_responsibility(
        db, teacher_id, student.class_id, school_class.school_id
    ):
        return True
    return False


def teacher_can_grade(db: Session, teacher_id: int, student_id: int, subject_id: int) -> bool:
    """A teacher may only grade a subject they're actually assigned to teach
    in the student's own class."""
    student = db.query(Student).filter(Student.student_id == student_id).first()
    if not student:
        return False
    exists = db.query(TeacherClassSubject).filter(
        TeacherClassSubject.staff_id == teacher_id,
        TeacherClassSubject.class_id == student.class_id,
        TeacherClassSubject.subject_id == subject_id,
    ).first()
    return exists is not None


def get_subject_ids_for_class(db: Session, teacher_id: int, class_id: int) -> list[int]:
    """Subjects this teacher is *currently* assigned to teach in one class.

    Deactivated or expired rows must not grant a read-side subject filter.
    """
    return [
        row.subject_id
        for row in teacher_scope.teaching_assignments(
            db, teacher_id, class_id=class_id
        )
    ]


def get_for_class(
    db: Session,
    class_id: int,
    subject_ids: list[int] | None = None,
    term: str | None = None,
    published_only: bool = False,
    include_withheld: bool = True,
) -> list[Mark]:
    """All marks for students of one class, optionally limited to subjects
    and term. The term filter lives in the query (not Python post-filtering)
    so scoped reads never over-fetch before filtering."""
    student_ids = db.query(Student.student_id).filter(Student.class_id == class_id)
    q = db.query(Mark).filter(Mark.student_id.in_(student_ids))
    if subject_ids is not None:
        q = q.filter(Mark.subject_id.in_(subject_ids))
    if term is not None:
        q = q.filter(Mark.term == term)
    if published_only:
        q = q.filter(Mark.workflow_status == "published")
    if not include_withheld:
        q = q.filter(Mark.is_withheld.is_(False))
    return q.all()


def upsert_mark(
    db: Session,
    student_id: int,
    subject_id: int,
    term: str,
    score: int,
    updated_by: int | None,
    updated_by_user: int | None = None,
) -> Mark:
    """Legacy term-scoped write. Behavior preserved exactly: the row is
    immediately visible (published/present, marks format, max 100), matching
    what parents saw before Phase 4. New examination-scoped writes use
    create_session_mark() instead and start as drafts."""
    values = dict(
        student_id=student_id, subject_id=subject_id, term=term,
        score=score, max_marks=100, grade_level_id=None,
        result_format="marks", workflow_status="published",
        assessment_status="present", is_withheld=False,
        examination_session_id=None,
        updated_by=updated_by, updated_by_user=updated_by_user,
    )
    stmt = pg_insert(Mark).values(**values).on_conflict_do_update(
        index_elements=["student_id", "subject_id", "term"],
        index_where=Mark.examination_session_id.is_(None),
        set_={
            k: v for k, v in values.items()
            if k not in ("student_id", "subject_id", "term")
        } | {"updated_at": func.now()},
    )
    db.execute(stmt)
    db.commit()
    # Scope the read-back to legacy rows: session rows may share the same
    # (student, subject, term), and returning one would break the legacy
    # response contract (and show the wrong score).
    return db.query(Mark).filter(
        Mark.student_id == student_id, Mark.subject_id == subject_id,
        Mark.term == term, Mark.examination_session_id.is_(None),
    ).first()


# ---- Session marks lifecycle (Phase 4) ----
# Session-scoped marks start as drafts and move draft -> submitted ->
# published. Legacy term-scoped writes (upsert_mark above) keep their
# immediately-visible behavior and never touch this flow.


def teacher_assigned(
    db: Session,
    staff_id: int,
    class_id: int,
    subject_id: int,
    *,
    academic_year_id: int | None = None,
    on_date: date | None = None,
) -> bool:
    """Class-level version of teacher_can_grade for session operations.

    Assignments must still be active and in force for the session's year/date.
    Legacy NULL-year rows remain unscoped, matching teacher_scope.
    """
    return bool(
        teacher_scope.teaching_assignments(
            db, staff_id,
            class_id=class_id, subject_id=subject_id,
            academic_year_id=academic_year_id, on_date=on_date,
        )
    )


def student_enrolled_for_session(
    db: Session, student_id: int, subject_id: int, year_id: int
) -> bool:
    """Opt-in enrollment gate (Phase 5): students with NO rows for the year
    pass (school hasn't adopted enrollment); students with rows need an
    enrolled row for the subject. A non-enrolled student is therefore never
    recorded as zero or missing — entry refuses them outright."""
    any_rows = (
        db.query(StudentSubject)
        .filter(
            StudentSubject.student_id == student_id,
            StudentSubject.academic_year_id == year_id,
        )
        .first()
    )
    if any_rows is None:
        return True
    return (
        db.query(StudentSubject)
        .filter(
            StudentSubject.student_id == student_id,
            StudentSubject.subject_id == subject_id,
            StudentSubject.academic_year_id == year_id,
            StudentSubject.state == "enrolled",
        )
        .first()
        is not None
    )


def get_session_with_exam(db: Session, session_id: int):
    """A session plus its examination, or (None, None)."""
    session = (
        db.query(ExaminationSession)
        .filter(ExaminationSession.session_id == session_id)
        .first()
    )
    if session is None:
        return None, None
    exam = db.query(Examination).filter(Examination.exam_id == session.exam_id).first()
    return session, exam


def resolve_grade_level(db: Session, scale_id: int, label: str):
    return (
        db.query(GradeLevel)
        .filter(GradeLevel.scale_id == scale_id, GradeLevel.label == label)
        .first()
    )


def default_term_for_exam(db: Session, exam) -> str | None:
    """The examination's linked academic period name, or no default.

    Session-less legacy writes name their term explicitly. Inventing "Term 1"
    here would attach a mark to a period the school never configured.
    """
    if exam.period_id is None:
        return None
    period = (
        db.query(AcademicPeriod)
        .filter(AcademicPeriod.period_id == exam.period_id)
        .first()
    )
    return period.name if period is not None else None


def validate_session_payload(db: Session, session, exam, payload: dict) -> dict:
    """Normalize one entry into mark columns. Raises 400/422, never guesses.

    - present + marks format: score required, 0 <= score <= session max.
    - present + grade format: grade label required, must belong to the
      examination's pinned scale; no score accepted.
    - absent/missing/exempt: score and grade must both be absent (422
      otherwise) so a zero can never masquerade as an absence.
    """
    status = payload.get("assessment_status", "present")
    want_marks = exam.result_format_expectation == "marks"
    score = payload.get("score")
    grade_label = payload.get("grade_label")
    if status != "present":
        if score is not None or grade_label is not None:
            raise AppError(
                f"A '{status}' assessment must not carry a score or grade",
                status_code=422,
            )
        return {"assessment_status": status, "score": None, "grade_level_id": None,
                "max_marks": None, "result_format": exam.result_format_expectation}
    if want_marks:
        if grade_label is not None:
            raise AppError("A marks-wise entry must not carry a grade", status_code=400)
        if score is None:
            raise AppError("A present marks-wise entry requires a score", status_code=400)
        try:
            score = int(score)
        except (TypeError, ValueError):
            raise AppError("Score must be a whole number", status_code=400)
        if score < 0 or score > session.max_marks:
            raise AppError(
                f"Score must be between 0 and {session.max_marks}", status_code=400
            )
        return {"assessment_status": "present", "score": score,
                "grade_level_id": None, "max_marks": session.max_marks,
                "result_format": "marks"}
    if score is not None:
        raise AppError("A grade-wise entry must not carry a score", status_code=400)
    if not grade_label:
        raise AppError("A present grade-wise entry requires a grade", status_code=400)
    level = resolve_grade_level(db, exam.grade_scale_id, str(grade_label).strip())
    if level is None:
        raise AppError(f"Grade '{grade_label}' is not in this examination's scale", status_code=400)
    return {"assessment_status": "present", "score": None,
            "grade_level_id": level.level_id, "max_marks": None,
            "result_format": "grade"}


def create_session_mark(
    db: Session, session, exam, student_id: int, subject_id: int,
    payload: dict, user_id: int | None,
):
    if subject_id != session.subject_id:
        raise AppError("Subject does not match the examination session", status_code=400)
    student = db.query(Student).filter(Student.student_id == student_id).first()
    if student is None or student.class_id != session.class_id:
        raise AppError("Student is not in the session's class", status_code=400)
    if not student_enrolled_for_session(db, student_id, subject_id, exam.year_id):
        raise AppError(
            "Student is not enrolled in this subject for the academic year",
            status_code=400,
        )
    if (
        db.query(Mark)
        .filter(Mark.examination_session_id == session.session_id, Mark.student_id == student_id)
        .first()
        is not None
    ):
        raise ConflictError("A mark already exists for this student and session")
    # With no linked period, use the examination's own configured name rather
    # than inventing a "Term 1" label. Explicit payload terms still win.
    term = payload.get("term") or default_term_for_exam(db, exam) or exam.name
    mark = Mark(
        student_id=student_id,
        subject_id=subject_id,
        term=term,
        examination_session_id=session.session_id,
        workflow_status="draft",
        is_withheld=False,
        updated_by_user=user_id,
        **validate_session_payload(db, session, exam, payload),
    )
    db.add(mark)
    db.commit()
    db.refresh(mark)
    return mark


def update_session_mark(db: Session, mark, payload: dict):
    """Edit a draft freely. Editing a submitted mark returns it to draft so
    it passes review again. Published rows move only via correct_mark."""
    if mark.workflow_status == "published":
        raise ConflictError("Published marks change only through the correction flow")
    session, exam = get_session_with_exam(db, mark.examination_session_id)
    if session is None or exam is None:
        raise NotFoundError("Examination session not found")
    if "subject_id" in payload and payload["subject_id"] != mark.subject_id:
        raise AppError("Subject does not match the examination session", status_code=400)
    term = payload.get("term", mark.term)
    cols = validate_session_payload(db, session, exam, {**payload, "term": term})
    mark.term = term
    for k, v in cols.items():
        setattr(mark, k, v)
    if mark.workflow_status == "submitted":
        mark.workflow_status = "draft"
    db.commit()
    db.refresh(mark)
    return mark


def submit_session_marks(db: Session, session):
    """Draft -> submitted for one session. Students without rows are
    reported as missing, never invented: the response names them."""
    drafts = (
        db.query(Mark)
        .filter(
            Mark.examination_session_id == session.session_id,
            Mark.workflow_status == "draft",
        )
        .all()
    )
    for mark in drafts:
        mark.workflow_status = "submitted"
    marked_ids = {
        m.student_id
        for m in db.query(Mark.student_id)
        .filter(Mark.examination_session_id == session.session_id)
        .all()
    }
    missing = [
        s.student_id
        for s in db.query(Student.student_id)
        .filter(Student.class_id == session.class_id, Student.is_active.is_(True))
        .all()
        if s.student_id not in marked_ids
    ]
    db.commit()
    return {"submitted": len(drafts), "missing_student_ids": missing}


def publish_session_marks(db: Session, session, *, commit: bool = True):
    """Submitted -> published. Drafts stay drafts; callers re-submit first.

    API callers that also create parent notifications pass ``commit=False`` so
    the status change and every notification commit together. Existing callers
    keep the old commit-on-return behaviour.
    """
    rows = (
        db.query(Mark)
        .filter(
            Mark.examination_session_id == session.session_id,
            Mark.workflow_status == "submitted",
        )
        .all()
    )
    for mark in rows:
        mark.workflow_status = "published"
    if commit:
        db.commit()
    return {"published": len(rows)}


def withhold_marks(db: Session, mark_ids: list[int], reason: str, user_id: int | None):
    rows = (
        db.query(Mark)
        .filter(Mark.mark_id.in_(mark_ids), Mark.workflow_status == "published")
        .all()
    )
    for mark in rows:
        mark.is_withheld = True
        mark.withheld_reason = reason
        mark.withheld_by = user_id
    db.commit()
    return {"withheld": len(rows)}


def unwithhold_marks(db: Session, mark_ids: list[int]):
    rows = (
        db.query(Mark)
        .filter(Mark.mark_id.in_(mark_ids), Mark.is_withheld.is_(True))
        .all()
    )
    for mark in rows:
        mark.is_withheld = False
        mark.withheld_reason = None
        mark.withheld_by = None
        mark.withheld_at = None
    db.commit()
    return {"unwithheld": len(rows)}


def _apply_mark_correction(
    db: Session, mark, payload: dict, reason: str, user_id: int | None
):
    """Validate and stage a published-mark change without committing."""
    if mark.workflow_status != "published":
        raise ConflictError("Only published marks use the correction flow")
    session, exam = get_session_with_exam(db, mark.examination_session_id)
    if session is None or exam is None:
        raise NotFoundError("Examination session not found")
    cols = validate_session_payload(db, session, exam, payload)
    correction = MarkCorrection(
        mark_id=mark.mark_id,
        old_score=mark.score,
        old_grade_level_id=mark.grade_level_id,
        new_score=cols["score"],
        new_grade_level_id=cols["grade_level_id"],
        reason=reason,
        corrected_by=user_id,
        approved_at=func.now(),
        approved_by=user_id,
    )
    db.add(correction)
    for k, v in cols.items():
        setattr(mark, k, v)
    if "term" in payload and payload["term"]:
        mark.term = payload["term"]
    return mark, correction


def correct_mark(
    db: Session, mark, payload: dict, reason: str, user_id: int | None
):
    """The only way a published mark changes: append a correction row with
    both sides, then move the mark. The original stays auditable here."""
    mark, correction = _apply_mark_correction(db, mark, payload, reason, user_id)
    db.commit()
    db.refresh(mark)
    return mark, correction


# ---- Teacher-requested / admin-approved mark corrections ---------------------
def create_mark_correction_request(
    db: Session,
    *,
    school_id: int,
    mark,
    payload: dict,
    reason: str,
    user_id: int,
    staff_id: int,
) -> MarkCorrectionRequest:
    """Stage a teacher's proposed correction without touching the mark.

    Assignment is checked against the examination session's class + subject,
    so a Class Teacher who only coordinates the class cannot request (or
    indirectly approve) changes to another Subject Teacher's marks.
    """
    if mark.examination_session_id is None:
        raise ForbiddenError("Term marks use PUT /marks/{student_id}/{subject_id}")
    if mark.workflow_status != "published":
        raise ConflictError("Only published marks can be corrected")
    session, exam = get_session_with_exam(db, mark.examination_session_id)
    if session is None or exam is None:
        raise NotFoundError("Examination session not found")
    if not teacher_assigned(
        db, staff_id, session.class_id, session.subject_id,
        academic_year_id=exam.year_id, on_date=session.date,
    ):
        raise ForbiddenError("You don't teach this examination session")

    pending = db.query(MarkCorrectionRequest).filter(
        MarkCorrectionRequest.school_id == school_id,
        MarkCorrectionRequest.mark_id == mark.mark_id,
        MarkCorrectionRequest.status == "pending",
    ).first()
    if pending is not None:
        raise ConflictError("A correction request is already pending for this mark")

    # Validate the proposed values against the same session rules the eventual
    # write uses, so an invalid request never reaches an admin's queue.
    cols = validate_session_payload(db, session, exam, payload)
    row = MarkCorrectionRequest(
        school_id=school_id,
        mark_id=mark.mark_id,
        requested_score=cols.get("score"),
        requested_grade_level_id=cols.get("grade_level_id"),
        requested_assessment_status=cols.get("assessment_status"),
        reason=reason,
        requested_by=user_id,
        requested_by_staff=staff_id,
    )
    db.add(row)
    try:
        # The partial unique index enforces one pending request per mark even
        # when two teachers submit concurrently.
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError("A correction request is already pending for this mark") from exc
    db.refresh(row)
    return row


def list_mark_correction_requests(
    db: Session,
    school_id: int,
    status: str | None = None,
    requested_by: int | None = None,
) -> list[MarkCorrectionRequest]:
    q = db.query(MarkCorrectionRequest).filter(
        MarkCorrectionRequest.school_id == school_id
    )
    if status is not None:
        q = q.filter(MarkCorrectionRequest.status == status)
    if requested_by is not None:
        q = q.filter(MarkCorrectionRequest.requested_by == requested_by)
    return q.order_by(MarkCorrectionRequest.created_at.desc()).all()


def decide_mark_correction_request(
    db: Session,
    *,
    school_id: int,
    request_id: int,
    approve: bool,
    user_id: int,
    decision_note: str | None,
) -> MarkCorrectionRequest:
    row = (
        db.query(MarkCorrectionRequest)
        .filter(
            MarkCorrectionRequest.request_id == request_id,
            MarkCorrectionRequest.school_id == school_id,
        )
        .with_for_update()
        .first()
    )
    if row is None:
        raise NotFoundError("Mark correction request not found")
    if row.status != "pending":
        raise ConflictError("This correction request was already decided")

    if approve:
        mark = db.query(Mark).filter(
            Mark.mark_id == row.mark_id,
        ).join(Student, Student.student_id == Mark.student_id).filter(
            Student.school_id == school_id
        ).first()
        if mark is None:
            raise NotFoundError("Mark not found")
        payload = {
            "assessment_status": row.requested_assessment_status or "present"
        }
        if row.requested_score is not None:
            payload["score"] = row.requested_score
        if row.requested_grade_level_id is not None:
            label = db.query(GradeLevel.label).filter(
                GradeLevel.level_id == row.requested_grade_level_id
            ).scalar()
            if label is None:
                raise NotFoundError("Grade level not found")
            payload["grade_label"] = label
        _apply_mark_correction(db, mark, payload, row.reason, user_id)

    row.status = "approved" if approve else "rejected"
    row.decided_by = user_id
    row.decided_at = func.now()
    row.decision_note = decision_note
    # Stage the decision so the route can commit it together with the teacher
    # notification; a notification failure must not leave a decided request.
    db.flush()
    db.refresh(row)
    return row


def list_corrections(db: Session, mark_id: int) -> list[dict]:
    """Full audit trail for one mark: old/new score and grade, reason, who
    corrected it, who approved it (admin self-approval), and both server
    timestamps. Historical rows with NULL approved_at are returned as-is."""
    from common.models import User

    rows = (
        db.query(MarkCorrection)
        .filter(MarkCorrection.mark_id == mark_id)
        .order_by(MarkCorrection.correction_id)
        .all()
    )
    user_ids = sorted(
        {r for row in rows for r in (row.corrected_by, row.approved_by) if r is not None}
    )
    usernames = (
        {u.user_id: u.username for u in db.query(User).filter(User.user_id.in_(user_ids)).all()}
        if user_ids
        else {}
    )
    grade_ids = sorted(
        {g for row in rows for g in (row.old_grade_level_id, row.new_grade_level_id) if g is not None}
    )
    grade_labels = (
        {g.level_id: g.label for g in db.query(GradeLevel).filter(GradeLevel.level_id.in_(grade_ids)).all()}
        if grade_ids
        else {}
    )
    return [
        {
            "correction_id": row.correction_id,
            "old_score": row.old_score,
            "new_score": row.new_score,
            "old_grade": grade_labels.get(row.old_grade_level_id),
            "new_grade": grade_labels.get(row.new_grade_level_id),
            "reason": row.reason,
            "corrected_by": row.corrected_by,
            "corrected_by_name": usernames.get(row.corrected_by),
            "corrected_at": row.corrected_at,
            "approved_by": row.approved_by,
            "approved_by_name": usernames.get(row.approved_by),
            "approved_at": row.approved_at,
        }
        for row in rows
    ]


def session_max_entered_score(db: Session, session_id: int):
    """Highest present numeric score on a session, or None. Guards session
    maximum-mark reductions (academics service)."""
    return (
        db.query(func.max(Mark.score))
        .filter(
            Mark.examination_session_id == session_id,
            Mark.assessment_status == "present",
            Mark.score.is_not(None),
        )
        .scalar()
    )


def get_session_in_school(db: Session, school_id: int, session_id: int):
    """A session plus its examination, both constrained to one school."""
    row = (
        db.query(ExaminationSession, Examination)
        .join(Examination, Examination.exam_id == ExaminationSession.exam_id)
        .filter(
            ExaminationSession.session_id == session_id,
            Examination.school_id == school_id,
        )
        .first()
    )
    return row if row is not None else (None, None)


def get_mark_in_school(db: Session, school_id: int, mark_id: int):
    return (
        db.query(Mark)
        .join(Student, Student.student_id == Mark.student_id)
        .filter(Mark.mark_id == mark_id, Student.school_id == school_id)
        .first()
    )


def get_marks_in_school(db: Session, school_id: int, mark_ids: list[int]) -> list[Mark]:
    if not mark_ids:
        return []
    return (
        db.query(Mark)
        .join(Student, Student.student_id == Mark.student_id)
        .filter(Mark.mark_id.in_(mark_ids), Student.school_id == school_id)
        .all()
    )


# ---- Results aggregation (Phase 6) ----
# Published, non-withheld rows only. Marks-wise scopes sum each row's own
# captured maximum (mixed maxima are valid: 42/50 + 78/100 = 120/150, never
# averaged percentages). Grade-wise scopes count distributions and never
# invent numbers. Absent/missing/exempt rows are listed, excluded from
# totals, and raise the incomplete flag. Legacy session-less rows group by
# verbatim term string under "earlier terms" and never merge with year
# scopes, so double-counting is impossible by construction.


def _subject_names(db: Session, school_id: int) -> dict:
    from common.models import Subject as SubjectModel

    return {
        s.subject_id: s.name
        for s in db.query(SubjectModel)
        .filter(SubjectModel.school_id == school_id)
        .all()
    }


def _grade_for_percentage(db: Session, scale_id: int | None, percentage: float | None):
    """Thin compatibility wrapper around the shared grade-band policy."""
    return marks_policy.grade_view(
        marks_policy.grade_for_percentage(db, scale_id, percentage)
    )


def _resolve_row_grade(db: Session, exam, mark) -> dict | None:
    """One mark's grade straight from the school's configured scale."""
    return marks_policy.grade_view(
        marks_policy.resolve_mark_grade_level(db, exam, mark)
    )


def mark_read_views(db: Session, school_id: int | None, marks: list) -> list[dict]:
    """Flat mark list (student route) as dicts: subject names from the
    school catalog plus scale-resolved grades on every row."""
    names = _subject_names(db, school_id) if school_id is not None else {}
    views = []
    for mark in marks:
        view = _row_view(names, mark)
        view["updated_by"] = mark.updated_by
        view["updated_by_user"] = mark.updated_by_user
        views.append(view)
    return _attach_read_policy(db, views, marks)


def _visible_marks_query(
    db: Session, student_id: int, subject_ids: list[int] | None = None
):
    q = db.query(Mark).filter(
        Mark.student_id == student_id,
        Mark.workflow_status == "published",
        Mark.is_withheld.is_(False),
    )
    if subject_ids is not None:
        q = q.filter(Mark.subject_id.in_(subject_ids))
    return q


def _exam_context(db: Session, exam, sessions):
    from common.models import ExaminationType as TypeModel

    type_row = db.query(TypeModel).filter(TypeModel.type_id == exam.type_id).first()
    dates = sorted(s.date for s in sessions if s.date is not None)
    return {
        "exam_id": exam.exam_id,
        "name": exam.name,
        "start_date": dates[0].isoformat() if dates else None,
        "end_date": dates[-1].isoformat() if dates else None,
        "result_format": exam.result_format_expectation,
        "type_name": type_row.name if type_row else None,
        "status": exam.status,
    }


def _row_view(subject_names: dict, mark) -> dict:
    return {
        "mark_id": mark.mark_id,
        "student_id": mark.student_id,
        "subject_id": mark.subject_id,
        "subject_name": subject_names.get(mark.subject_id, f"Subject #{mark.subject_id}"),
        "score": mark.score,
        "max_marks": mark.max_marks,
        "grade_level_id": mark.grade_level_id,
        "grade": None,
        "assessment_status": mark.assessment_status,
        "result_status": None,
        "workflow_status": mark.workflow_status,
        "is_withheld": mark.is_withheld,
        "term": mark.term,
        "examination_session_id": mark.examination_session_id,
    }


def _attach_read_policy(
    db: Session, views: list[dict], marks: list, exams: dict[int, object] | None = None,
    sessions: dict[int, object] | None = None,
) -> list[dict]:
    """Populate shared grade/pass-fail metadata on flat mark views."""
    for view, mark in zip(views, marks):
        exam = None
        session = None
        if mark.examination_session_id is not None:
            if sessions is not None:
                session = sessions.get(mark.examination_session_id)
            if session is None:
                session, exam = get_session_with_exam(db, mark.examination_session_id)
            elif exam is None and exams is not None:
                exam = exams.get(session.exam_id)
        elif exams is not None:
            exam = exams.get(getattr(mark, "exam_id", None))
        level = marks_policy.resolve_mark_grade_level(db, exam, mark)
        view["grade"] = marks_policy.grade_view(level)
        view["result_status"] = marks_policy.result_status_for_mark(
            db, mark, exam=exam, session=session, level=level,
        )
    return views


def _summarize_marks_rows(rows: list) -> dict:
    """Totals over present numeric rows; incomplete when anything else lurks.

    Incomplete means an assessment was not sat (absent/missing/exempt) or
    there is nothing to count at all — it is not a property of the format:
    a fully-graded grade-format exam is complete, while a marks exam with
    one absent row is not. Percentages are always over papers sat.
    """
    present = [m for m in rows if m.assessment_status == "present" and m.score is not None]
    obtained = sum(m.score for m in present)
    possible = sum(m.max_marks for m in present if m.max_marks)
    incomplete = (not rows) or any(m.assessment_status != "present" for m in rows)
    percentage = marks_policy.round_percentage(obtained, possible)
    return {
        "obtained": obtained,
        "possible": possible,
        "percentage": percentage,
        "incomplete": incomplete,
        "subjects_counted": len(present),
        "subjects_total": len(rows),
    }


def student_results(db: Session, school_id: int, student_id: int,
                    year_id: int | None = None, exam_id: int | None = None,
                    period_id: int | None = None,
                    subject_ids: list[int] | None = None) -> dict:
    from common.models import Examination as ExamModel

    names = _subject_names(db, school_id)
    session_rows = (
        _visible_marks_query(db, student_id, subject_ids)
        .filter(Mark.examination_session_id.is_not(None))
        .all()
    )
    legacy_rows = (
        _visible_marks_query(db, student_id, subject_ids)
        .filter(Mark.examination_session_id.is_(None))
        .order_by(Mark.term)
        .all()
    )
    examinations, aggregate_rows = [], []
    seen_exams: dict[int, dict] = {}
    sessions_by_exam: dict[int, list] = {}
    for mark in session_rows:
        session, exam = get_session_with_exam(db, mark.examination_session_id)
        if session is None or exam is None:
            continue
        if exam.school_id != school_id:
            continue
        if year_id is not None and exam.year_id != year_id:
            continue
        if exam_id is not None and exam.exam_id != exam_id:
            continue
        if period_id is not None and exam.period_id != period_id:
            continue
        key = exam.exam_id
        if key not in seen_exams:
            seen_exams[key] = {"exam": exam, "sessions": [], "subjects": []}
            examinations.append(seen_exams[key])
        seen_exams[key]["sessions"].append(session)
        view = _row_view(names, mark)
        level = marks_policy.resolve_mark_grade_level(db, exam, mark)
        view["grade"] = marks_policy.grade_view(level)
        view["result_status"] = marks_policy.result_status_for_mark(
            db, mark, exam=exam, session=session, level=level,
        )
        seen_exams[key]["subjects"].append(view)
        aggregate_rows.append(mark)
    final_examinations = []
    for holder in examinations:
        exam = holder["exam"]
        entry = _exam_context(db, exam, holder["sessions"])
        entry["subjects"] = holder["subjects"]
        final_examinations.append(entry)
    examinations = final_examinations
    by_exam_marks: dict[int, list] = {}
    for mark in aggregate_rows:
        by_exam_marks.setdefault(mark.examination_session_id, []).append(mark)
    exam_of_session = {}
    for holder in seen_exams.values():
        for s in holder["sessions"]:
            exam_of_session[s.session_id] = holder["exam"].exam_id
    marks_by_exam: dict[int, list] = {}
    for mark in aggregate_rows:
        marks_by_exam.setdefault(exam_of_session[mark.examination_session_id], []).append(mark)
    for entry in examinations:
        summary = _summarize_marks_rows(marks_by_exam.get(entry["exam_id"], []))
        entry.update(summary)
        if entry["result_format"] == "marks" and summary["percentage"] is not None:
            exam = db.query(ExamModel).filter(ExamModel.exam_id == entry["exam_id"]).first()
            grade = _grade_for_percentage(
                db, exam.grade_scale_id if exam else None, summary["percentage"])
            if grade:
                entry["grade"] = grade
        if entry["result_format"] == "grade":
            dist: dict[str, int] = {}
            for v in entry["subjects"]:
                if v["assessment_status"] == "present":
                    level = db.query(GradeLevel).filter(
                        GradeLevel.level_id == v["grade_level_id"]).first()
                    label = level.label if level else "Ungraded"
                    dist[label] = dist.get(label, 0) + 1
            entry["grade_distribution"] = dist
            # Grade scopes carry no numbers: drop the numeric summary keys
            # so callers cannot mistake them for computed totals.
            for numeric_key in ("obtained", "possible", "percentage", "subjects_counted"):
                entry.pop(numeric_key, None)
    legacy_terms = []
    by_term: dict[str, list] = {}
    for mark in legacy_rows:
        by_term.setdefault(mark.term, []).append(mark)
    for term, rows in sorted(by_term.items()):
        views = [_row_view(names, m) for m in rows]
        _attach_read_policy(db, views, rows)
        legacy_terms.append({"term": term, "subjects": views, **_summarize_marks_rows(rows)})
    aggregate = None
    marks_rows = [m for m in aggregate_rows if m.result_format == "marks"]
    if marks_rows:
        aggregate = _summarize_marks_rows(marks_rows)
        aggregate["scope"] = (
            "term" if period_id is not None
            else "year" if year_id is not None
            else "all examinations"
        )
    elif aggregate_rows:
        aggregate = {"scope": "grade-only", "note": "Not applicable for grade-based assessment"}
    return {
        "student_id": student_id,
        "examinations": examinations,
        "legacy_terms": legacy_terms,
        "aggregate": aggregate,
    }


def examination_results(db: Session, school_id: int, exam, view: str = "published",
                        entry_session_ids: set[int] | None = None) -> dict:
    """One examination's results per student, plus the missing list.

    view="published" (default): published, non-withheld rows only — what
    parents and result consumers see. view="entry": every workflow state
    (draft/submitted/published), including withheld rows, so staff entry
    grids show work in progress instead of hiding it; "missing" then means
    no row of any kind for a class student. Both views are staff-gated at
    the router; parents never reach this endpoint.

    entry_session_ids restricts an entry view to specific sessions (the
    teacher case): only those sessions contribute rows and the missing
    list, so a teacher never receives other classes' drafts. None (admins,
    masters) keeps the whole examination.
    """
    if view not in ("published", "entry"):
        raise AppError("view must be 'published' or 'entry'", status_code=400)
    entry_view = view == "entry"
    session_q = db.query(ExaminationSession).filter(
        ExaminationSession.exam_id == exam.exam_id
    )
    if entry_session_ids is not None:
        session_q = session_q.filter(
            ExaminationSession.session_id.in_(entry_session_ids)
        )
    sessions = session_q.all()
    names = _subject_names(db, school_id)
    students: dict[int, dict] = {}
    for session in sessions:
        row_q = db.query(Mark).filter(
            Mark.examination_session_id == session.session_id,
        )
        if not entry_view:
            row_q = row_q.filter(
                Mark.workflow_status == "published",
                Mark.is_withheld.is_(False),
            )
        for mark in row_q.all():
            entry = students.setdefault(mark.student_id, {"student_id": mark.student_id, "subjects": []})
            row_view = _row_view(names, mark)
            row_view["result_status"] = marks_policy.result_status_for_mark(
                db, mark, exam=exam, session=session,
            )
            entry["subjects"].append(row_view)
    class_ids = sorted({s.class_id for s in sessions})
    session_ids = {s.session_id for s in sessions}
    missing = []
    # Fetch student details for all relevant students
    student_details = {}
    if class_ids:
        students_q = db.query(Student, SchoolClass).join(
            SchoolClass, Student.class_id == SchoolClass.class_id
        ).filter(
            Student.class_id.in_(class_ids),
            Student.is_active.is_(True)
        ).all()
        for student, cls in students_q:
            student_details[student.student_id] = {
                "admission_no": student.admission_no,
                "name": student.name,
                "class_id": student.class_id,
                "class_name": cls.name,
            }
        seen_q = db.query(Mark.student_id).filter(
            Mark.examination_session_id.in_(session_ids),
        )
        if not entry_view:
            seen_q = seen_q.filter(
                Mark.workflow_status == "published",
                Mark.is_withheld.is_(False),
            )
        seen_here = {m.student_id for m in seen_q.all()}
        for student_id, details in student_details.items():
            if student_id not in seen_here:
                missing.append(student_id)
    results = []
    for student_id, entry in sorted(students.items()):
        marks_q = db.query(Mark).filter(
            Mark.student_id == student_id,
            Mark.examination_session_id.in_(session_ids),
        )
        if not entry_view:
            marks_q = marks_q.filter(
                Mark.workflow_status == "published",
                Mark.is_withheld.is_(False),
            )
        entry.update(_summarize_marks_rows(marks_q.all()))
        # Add student details to the result
        if student_id in student_details:
            entry.update(student_details[student_id])
        results.append(entry)
    return {
        "exam_id": exam.exam_id,
        "name": exam.name,
        "status": exam.status,
        "results": results,
        "missing_student_ids": sorted(missing),
    }


def teacher_session_ids_for_exam(db: Session, staff_id: int, exam_id: int) -> set[int]:
    """Session slots within an exam that this teacher teaches — usually a
    subset of the exam's sessions. Scopes the teacher entry view so another
    class's in-flight drafts never leave the server for a co-teacher."""
    from common.models import ExaminationSession as SessionModel

    triples = {
        (c, s)
        for c, s in db.query(
            TeacherClassSubject.class_id, TeacherClassSubject.subject_id
        ).filter(TeacherClassSubject.staff_id == staff_id).all()
    }
    if not triples:
        return set()
    return {
        sl.session_id
        for sl in db.query(SessionModel).filter(SessionModel.exam_id == exam_id).all()
        if (sl.class_id, sl.subject_id) in triples
    }


def teacher_examinations(
    db: Session,
    school_id: int,
    staff_id: int,
    *,
    year_id: int | None = None,
    period_id: int | None = None,
    type_id: int | None = None,
    class_id: int | None = None,
    subject_id: int | None = None,
    status: str | None = None,
) -> dict:
    """Examinations a teacher may see, scoped by live responsibility.

    A live class+subject assignment for the examination's year grants entry.
    When no such assignment exists, a live class-teacher responsibility exposes
    the session as read-only (``can_enter=False``). School ownership comes from
    the JWT-derived ``school_id`` on every query; no client-supplied identity
    can widen the result.
    """
    exams_q = db.query(Examination).filter(Examination.school_id == school_id)
    if year_id is not None:
        exams_q = exams_q.filter(Examination.year_id == year_id)
    if period_id is not None:
        exams_q = exams_q.filter(Examination.period_id == period_id)
    if type_id is not None:
        exams_q = exams_q.filter(Examination.type_id == type_id)
    if status is not None:
        exams_q = exams_q.filter(Examination.status == status)

    class_names = {
        row.class_id: row.name
        for row in db.query(SchoolClass).filter(SchoolClass.school_id == school_id).all()
    }
    subject_names = {
        row.subject_id: row.name
        for row in db.query(Subject).filter(Subject.school_id == school_id).all()
    }
    year_names = {
        row.year_id: row.name
        for row in db.query(AcademicYear).filter(AcademicYear.school_id == school_id).all()
    }
    period_names = {
        row.period_id: row.name
        for row in db.query(AcademicPeriod)
        .filter(AcademicPeriod.year_id.in_(list(year_names)))
        .all()
    }
    type_names = {
        row.type_id: row.name
        for row in db.query(ExaminationType).filter(ExaminationType.school_id == school_id).all()
    }

    result_exams = []
    summary = {
        "total_examinations": 0,
        "upcoming": 0,
        "active": 0,
        "pending_marks": 0,
        "drafts": 0,
        "submitted": 0,
        "published": 0,
        "pending_corrections": 0,
    }

    for exam in exams_q.order_by(Examination.name).all():
        sessions_q = db.query(ExaminationSession).filter(
            ExaminationSession.exam_id == exam.exam_id,
            ExaminationSession.status != "cancelled",
        )
        if class_id is not None:
            sessions_q = sessions_q.filter(ExaminationSession.class_id == class_id)
        if subject_id is not None:
            sessions_q = sessions_q.filter(ExaminationSession.subject_id == subject_id)

        scoped_sessions = []
        for session in sessions_q.order_by(ExaminationSession.date).all():
            if session.class_id not in class_names or session.subject_id not in subject_names:
                continue
            assigned = teacher_assigned(
                db, staff_id, session.class_id, session.subject_id,
                academic_year_id=exam.year_id, on_date=session.date,
            )
            if not assigned and not teacher_scope.has_class_teacher_responsibility(
                db, staff_id, session.class_id, school_id,
                academic_year_id=exam.year_id, on_date=session.date,
            ):
                continue

            marks = db.query(Mark).filter(
                Mark.examination_session_id == session.session_id
            ).all()

            student_rows, _, _ = _get_class_students(
                db, school_id, exam, sessions=[session]
            )
            student_ids = [row.student_id for row in student_rows]
            # Counts must agree with session_roster: a student with subject
            # enrollment rows for this year is expected only in sessions for
            # subjects where they are enrolled. Students with no rows at all
            # keep the legacy class-wide fallback.
            enrollment_by_student = _load_enrollment_by_student(
                db, exam, student_ids
            )

            eligible_student_ids = set()
            for student_id in student_ids:
                enrollment = enrollment_by_student.get(student_id)
                if (
                    enrollment is None
                    or not enrollment[0]
                    or session.subject_id in enrollment[1]
                ):
                    eligible_student_ids.add(student_id)
            marks = [m for m in marks if m.student_id in eligible_student_ids]
            total_students = len(eligible_student_ids)
            entered = len(marks)
            missing = max(total_students - entered, 0)

            draft = sum(1 for m in marks if m.workflow_status == "draft")
            submitted = sum(1 for m in marks if m.workflow_status == "submitted")
            published = sum(1 for m in marks if m.workflow_status == "published")
            if draft:
                workflow_status = "draft"
            elif submitted:
                workflow_status = "submitted"
            elif published:
                workflow_status = "published"
            else:
                workflow_status = "not_started"

            scoped_sessions.append({
                "session_id": session.session_id,
                "class_id": session.class_id,
                "class_name": class_names.get(session.class_id),
                "subject_id": session.subject_id,
                "subject_name": subject_names.get(session.subject_id),
                "date": session.date.isoformat() if session.date else None,
                "exam_date": session.date.isoformat() if session.date else None,
                "start_time": session.start_time.isoformat() if session.start_time else None,
                "end_time": session.end_time.isoformat() if session.end_time else None,
                "max_marks": session.max_marks,
                "passing_marks": getattr(session, "passing_marks", None),
                "status": session.status,
                "workflow_status": workflow_status,
                "can_enter": assigned,
                "total_students": total_students,
                "entered": entered,
                "missing": missing,
                "draft": draft,
                "submitted": submitted,
                "published": published,
                "pending_corrections": 0,
            })
            summary["drafts"] += draft
            summary["submitted"] += submitted
            summary["published"] += published
            summary["pending_marks"] += missing

        if not scoped_sessions:
            continue

        session_ids = [s["session_id"] for s in scoped_sessions]
        pending_by_session = dict(
            db.query(
                Mark.examination_session_id,
                func.count(MarkCorrectionRequest.request_id),
            )
            .join(MarkCorrectionRequest, Mark.mark_id == MarkCorrectionRequest.mark_id)
            .filter(
                MarkCorrectionRequest.school_id == school_id,
                MarkCorrectionRequest.status == "pending",
                Mark.examination_session_id.in_(session_ids),
            )
            .group_by(Mark.examination_session_id)
            .all()
        )
        for view in scoped_sessions:
            view["pending_corrections"] = pending_by_session.get(view["session_id"], 0)
        pending = sum(view["pending_corrections"] for view in scoped_sessions)
        summary["pending_corrections"] += pending

        dates = [s["date"] for s in scoped_sessions if s["date"]]
        result_exams.append({
            "exam_id": exam.exam_id,
            "name": exam.name,
            "exam_type": type_names.get(exam.type_id),
            "academic_year": year_names.get(exam.year_id),
            "academic_period": period_names.get(exam.period_id) if exam.period_id else None,
            "exam_date": dates[0] if dates else None,
            "status": exam.status,
            "result_format": exam.result_format_expectation,
            "grade_scale_id": exam.grade_scale_id,
            "sessions": scoped_sessions,
            "pending_corrections": pending,
        })
        if exam.status != "cancelled" and all(
            s["workflow_status"] == "not_started" for s in scoped_sessions
        ):
            summary["upcoming"] += 1
        if any(s["workflow_status"] in ("draft", "submitted") for s in scoped_sessions):
            summary["active"] += 1

    summary["total_examinations"] = len(result_exams)
    return {"examinations": result_exams, "summary": summary}


def teacher_in_exam(db: Session, staff_id: int, exam_id: int) -> bool:
    """True when the teacher is assigned to at least one session slot."""
    return bool(teacher_session_ids_for_exam(db, staff_id, exam_id))


def session_roster(db: Session, session, exam):
    """Return the full student roster for a marks entry session.

    This is the single source of truth for the dense grid: every active
    student in the session's class for the exam's academic year, their
    current mark state (or lack thereof), and whole-set summary counts
    for the toolbar legend.
    """

    # Grade scale for this examination (may be None). Resolve grades from
    # the pinned scale only; never invent thresholds.
    scale_id = exam.grade_scale_id

    # --- Bulk-load grade levels for this scale (if any) ---
    grade_levels_by_id = {}
    grade_levels_by_band = {}
    if scale_id is not None:
        levels = (
            db.query(GradeLevel)
            .filter(GradeLevel.scale_id == scale_id)
            .order_by(GradeLevel.rank)
            .all()
        )
        for level in levels:
            grade_levels_by_id[level.level_id] = level
            # Map by percentage band for marks->grade lookup
            if level.min_score is not None and level.max_score is not None:
                grade_levels_by_band[(level.min_score, level.max_score)] = level

    # --- Students enrolled in this class for this academic year ---
    # Use ClassEnrollment to get historical class membership (handles promotion).
    # Fallback: if no enrollment rows exist for the year, use current Student.class_id.
    class_enrollments = (
        db.query(ClassEnrollment.student_id, ClassEnrollment.class_id)
        .filter(
            ClassEnrollment.academic_year_id == exam.year_id,
            ClassEnrollment.class_id == session.class_id,
            ClassEnrollment.status.in_(["enrolled", "promoted", "retained", "new"]),
        )
        .all()
    )
    enrolled_student_ids = {e.student_id for e in class_enrollments}

    if enrolled_student_ids:
        students = (
            db.query(Student)
            .filter(
                Student.student_id.in_(enrolled_student_ids),
                Student.is_active.is_(True),
                Student.school_id == exam.school_id,
            )
            .order_by(Student.admission_no)
            .all()
        )
    else:
        # Legacy fallback: no enrollment records for this year
        students = (
            db.query(Student)
            .filter(
                Student.class_id == session.class_id,
                Student.is_active.is_(True),
                Student.school_id == exam.school_id,
            )
            .order_by(Student.admission_no)
            .all()
        )

    student_ids = [s.student_id for s in students]

    # --- Bulk-load StudentSubject enrollment for this subject/year ---
    # Opt-in gate (per student): if a student has NO rows for the year,
    # they pass (school hasn't adopted enrollment for them).
    # If they have rows, they need state="enrolled" for THIS subject.
    enrollment_rows = (
        db.query(StudentSubject.student_id, StudentSubject.state, StudentSubject.subject_id)
        .filter(
            StudentSubject.student_id.in_(student_ids),
            StudentSubject.academic_year_id == exam.year_id,
        )
        .all()
    )
    # enrollment_by_student: for each student, map subject_id -> state
    enrollment_by_student = {}
    for e in enrollment_rows:
        if e.student_id not in enrollment_by_student:
            enrollment_by_student[e.student_id] = {}
        enrollment_by_student[e.student_id][e.subject_id] = e.state

    def enrollment_ok(student_id):
        """Opt-in enrollment gate (Phase 5): students with NO rows for the
        year pass (school hasn't adopted enrollment for them); students with
        rows need an enrolled row for the subject."""
        student_enrollments = enrollment_by_student.get(student_id)
        if not student_enrollments:
            # Student has no enrollment rows for the year at all -> pass
            return True
        # Student has enrollment rows -> check if enrolled in this subject
        return student_enrollments.get(session.subject_id) == "enrolled"

    # --- Existing marks for this session ---
    marks = (
        db.query(Mark)
        .filter(Mark.examination_session_id == session.session_id)
        .all()
    )
    marks_by_student = {m.student_id: m for m in marks}

    def resolve_grade(mark):
        # Grade-format: grade_level_id is set directly
        if mark.grade_level_id is not None:
            return grade_levels_by_id.get(mark.grade_level_id)
        # Marks-format: compute percentage and map via scale bands
        if (
            mark.assessment_status == "present"
            and mark.score is not None
            and mark.max_marks
            and scale_id is not None
        ):
            pct = marks_policy.round_percentage(mark.score, mark.max_marks)
            for (min_s, max_s), level in grade_levels_by_band.items():
                if min_s <= pct <= max_s:
                    return level
        return None

    # Build student rows
    roster_students = []
    for student in students:
        # Enrollment gate: non-enrolled students never appear in the grid.
        if not enrollment_ok(student.student_id):
            continue

        mark = marks_by_student.get(student.student_id)
        if mark:
            attendance = mark.assessment_status
            # Status logic: handle both marks-format and grade-format
            if attendance == "present":
                has_score = mark.score is not None
                has_grade = mark.grade_level_id is not None
                if has_score or has_grade:
                    status = "valid"
                else:
                    # Present but no score/grade yet — missing, never an invented zero.
                    status = "missing"
            elif attendance == "absent":
                # Absent counts as "entered" for summary purposes: the
                # student has a row with a deliberate state.
                status = "absent"
            elif attendance == "exempt":
                status = "exempt"
            elif attendance == "withheld":
                status = "withheld"
            else:
                status = "missing"

            level = resolve_grade(mark)
            grade = level.label if level is not None else None
            percentage = marks_policy.round_percentage(mark.score, mark.max_marks)
            result_status = marks_policy.result_status_for_mark(
                db, mark, exam=exam, session=session, level=level,
            )
            # Use mark's captured max_marks for consistency with percentage
            max_marks = mark.max_marks
        else:
            # No mark row at all: the student is present with missing marks.
            attendance = "present"
            status = "missing"
            grade = None
            percentage = None
            result_status = None
            max_marks = session.max_marks

        roster_students.append(
            {
                "student_id": student.student_id,
                "admission_no": student.admission_no,
                "name": student.name,
                "mark_id": mark.mark_id if mark else None,
                "score": mark.score if mark else None,
                "max_marks": max_marks,
                "percentage": percentage,
                "grade": grade,
                "assessment_status": attendance,
                "result_status": result_status,
                "workflow_status": mark.workflow_status if mark else "draft",
                "is_withheld": mark.is_withheld if mark else False,
                "attendance": attendance,
                "status": status,
            }
        )

    # Summary counts over the full result set (not the current page).
    total = len(roster_students)
    missing = sum(1 for s in roster_students if s["status"] == "missing")
    absent = sum(1 for s in roster_students if s["status"] == "absent")
    exempt = sum(1 for s in roster_students if s["status"] == "exempt")
    entered = total - missing

    # Last saved timestamp: most recent updated_at among this session's marks
    # (draft/submitted/published all count — the grid shows "last activity").
    last_saved = None
    if marks:
        latest = max((m.updated_at for m in marks if m.updated_at), default=None)
        last_saved = latest

    return {
        "session_id": session.session_id,
        "class_id": session.class_id,
        "subject_id": session.subject_id,
        "max_marks": session.max_marks,
        "result_format": exam.result_format_expectation,
        "grade_scale_id": exam.grade_scale_id,
        "students": roster_students,
        "summary": {
            "total": total,
            "entered": entered,
            "missing": missing,
            "absent": absent,
            "exempt": exempt,
            "entered_pct": round(entered / total * 100, 1) if total else 0.0,
            "missing_pct": round(missing / total * 100, 1) if total else 0.0,
        },
        "last_saved": last_saved,
    }


# ---- Exam Results Dashboard (Phase 7) ----

def _get_exam_sessions(db: Session, exam_id: int, class_id: int | None = None):
    """Get the sessions for an examination, excluding cancelled ones.

    ``class_id`` limits the result to sessions for one class (used when the
    expected-subject set is computed per student). Cancelled sessions never
    contribute to a student's expected subjects.
    """
    from common.models import ExaminationSession as SessionModel
    q = db.query(SessionModel).filter(
        SessionModel.exam_id == exam_id,
        SessionModel.status != "cancelled",
    )
    if class_id is not None:
        q = q.filter(SessionModel.class_id == class_id)
    return q.all()


def _get_class_students(db: Session, school_id: int, exam, class_id: int | None = None, sessions: list | None = None):
    """Get students enrolled in the exam's academic year, limited to classes that have sessions in the examination.

    When ``sessions`` is provided, only students whose exam-year class appears in the session set are returned.
    This prevents unrelated students from appearing as "missing" in the overview, listing, and export.

    The legacy fallback is applied **per session class**: a class that has no
    ``ClassEnrollment`` rows for the exam's year falls back to students whose
    current ``Student.class_id`` is that class, exactly like ``session_roster``.
    Classes that *do* have enrollment rows are not affected by the fallback, so
    a mix of reconciled and unreconciled classes both show their students.

    Returns a tuple ``(student_rows, student_class_map, student_class_name_map)``:
      * ``student_rows`` — active ``Student`` objects ordered by admission no.
      * ``student_class_map`` — student_id -> exam-year class_id.
      * ``student_class_name_map`` — student_id -> exam-year class name.
    """
    from common.models import ClassEnrollment, SchoolClass, Student

    # Determine the set of class IDs that have sessions in this exam
    session_class_ids: set[int] | None = None
    if sessions is not None:
        session_class_ids = {s.class_id for s in sessions}
        # If an explicit class filter is also provided, intersect with it
        if class_id is not None:
            session_class_ids = session_class_ids & {class_id}

    # --- ClassEnrollment rows for the exam's year, grouped by class ---
    enroll_q = db.query(
        ClassEnrollment.student_id, ClassEnrollment.class_id
    ).filter(
        ClassEnrollment.academic_year_id == exam.year_id,
        ClassEnrollment.status.in_(["enrolled", "promoted", "retained", "new"]),
    )
    if session_class_ids is not None:
        enroll_q = enroll_q.filter(ClassEnrollment.class_id.in_(session_class_ids))
    elif class_id is not None:
        enroll_q = enroll_q.filter(ClassEnrollment.class_id == class_id)

    student_class_map: dict[int, int] = {}
    classes_with_enrollment: set[int] = set()
    for e in enroll_q.all():
        student_class_map[e.student_id] = e.class_id
        classes_with_enrollment.add(e.class_id)

    # --- Per-class legacy fallback for classes without enrollment rows ---
    # Classes that should be considered at all.
    if session_class_ids is not None:
        candidate_class_ids = session_class_ids
    elif class_id is not None:
        candidate_class_ids = {class_id}
    else:
        candidate_class_ids = set(classes_with_enrollment)

    fallback_class_ids = candidate_class_ids - classes_with_enrollment
    if fallback_class_ids:
        fallback_rows = db.query(Student.student_id, Student.class_id).filter(
            Student.class_id.in_(fallback_class_ids),
            Student.is_active.is_(True),
            Student.school_id == school_id,
        ).all()
        for fr in fallback_rows:
            # Do not clobber an enrollment-based mapping if present.
            student_class_map.setdefault(fr.student_id, fr.class_id)

    if not student_class_map:
        return [], {}, {}

    # --- Resolve student rows (active, this school) ---
    student_rows = db.query(Student).filter(
        Student.student_id.in_(list(student_class_map.keys())),
        Student.is_active.is_(True),
        Student.school_id == school_id,
    ).order_by(Student.admission_no).all()

    # --- Resolve exam-year class names (bulk) ---
    exam_class_ids = set(student_class_map.values())
    class_name_by_id: dict[int, str] = {}
    if exam_class_ids:
        for rc in db.query(SchoolClass.class_id, SchoolClass.name).filter(
            SchoolClass.class_id.in_(exam_class_ids)
        ).all():
            class_name_by_id[rc.class_id] = rc.name

    student_class_name_map: dict[int, str] = {
        sid: class_name_by_id.get(cid, "") for sid, cid in student_class_map.items()
    }

    return student_rows, student_class_map, student_class_name_map


def _expected_subjects_by_class(db: Session, exam, sessions: list) -> dict[int, set[int]]:
    """Map each class_id to the set of subject ids its sessions cover.

    Only non-cancelled sessions of the examination are considered. This is the
    expected subject set for students in that class.
    """
    result: dict[int, set[int]] = {}
    for session in sessions:
        result.setdefault(session.class_id, set()).add(session.subject_id)
    return result


def _load_enrollment_by_student(
    db: Session, exam, student_ids: list[int]
) -> dict[int, tuple[bool, set[int]]]:
    """Load ``StudentSubject`` enrollment for the exam's academic year.

    Returns a dict mapping student_id -> ``(has_rows, enrolled_subject_ids)``:

    * ``has_rows`` — True when the student has **any** ``StudentSubject`` row
      for the year (including dropped/withdrawn rows).
    * ``enrolled_subject_ids`` — the set of subject_ids whose row state is
      ``"enrolled"``.

    This mirrors the opt-in gate ``session_roster`` uses: a student with rows
    is expected only in their enrolled subjects; a student with no rows at all
    keeps the full class-wide set. A student whose rows are all dropped gets an
    empty enrolled set — distinct from having no rows.
    """
    from common.models import StudentSubject

    result: dict[int, tuple[bool, set[int]]] = {}
    if not student_ids:
        return result
    for ss in db.query(
        StudentSubject.student_id, StudentSubject.subject_id, StudentSubject.state
    ).filter(
        StudentSubject.student_id.in_(student_ids),
        StudentSubject.academic_year_id == exam.year_id,
    ).all():
        has_rows, enrolled = result.get(ss.student_id, (False, set()))
        if ss.state == "enrolled":
            enrolled = enrolled | {ss.subject_id}
        result[ss.student_id] = (True, enrolled)
    return result


def _expected_subjects_for_student(
    exam_class_id: int,
    expected_subjects_by_class: dict[int, set[int]],
    has_rows: bool | None,
    enrolled_subject_ids: set[int] | None,
) -> set[int]:
    """Resolve the set of subjects a student is expected to be marked in.

    ``expected_subjects_by_class`` is the class-wide subject set (from the
    exam's sessions). The expectation follows the opt-in gate ``session_roster``
    uses:

    * Student has **no** ``StudentSubject`` rows for the year (``has_rows`` is
      falsy) → keep the full class-wide set.
    * Student **has** rows (``has_rows`` truthy) → narrow to the intersection
      with their enrolled subjects. A student whose rows are all dropped gets
      an empty expectation, distinct from having no rows.
    """
    expected = expected_subjects_by_class.get(exam_class_id)
    if not expected:
        return set()
    if not has_rows:
        return set(expected)
    return expected & (enrolled_subject_ids or set())


def _has_missing_expected_subject(
    exam_class_id: int,
    student_marks: list,
    expected_subjects_by_class: dict[int, set[int]],
    has_rows: bool | None = None,
    enrolled_subject_ids: set[int] | None = None,
) -> bool:
    """True when any expected subject for the student's exam-year class lacks a
    visible published mark in ``student_marks``.

    Honours the opt-in ``StudentSubject`` rule: students with enrollment rows
    are expected only in their enrolled subjects; students with no rows keep
    the full class-wide set. A student whose rows are all dropped has an empty
    expectation (not the class-wide set).
    """
    expected = _expected_subjects_for_student(
        exam_class_id, expected_subjects_by_class, has_rows, enrolled_subject_ids
    )
    if not expected:
        return False
    marked = {m.subject_id for m in student_marks}
    return not expected.issubset(marked)


def _build_student_results_for_exam(
    db: Session, school_id: int, exam, students: list, sessions: list,
    student_class_map: dict[int, int],
    student_class_name_map: dict[int, str] | None = None,
    subject_id: int | None = None, search: str | None = None,
    result_status: str | None = None,
    expected_subjects_by_class: dict[int, set[int]] | None = None,
) -> list[dict]:
    """Build student result rows for the listing.

    ``student_class_map`` maps student_id to their exam-year class_id.
    ``student_class_name_map`` (optional) maps student_id to their exam-year
    class name, so historical results show the class the student was in for
    that exam rather than the (possibly promoted) current class.
    ``expected_subjects_by_class`` (when provided) is used to mark a result as
    ``incomplete`` when any expected subject for the student's class lacks a
    visible published mark. The expectation honours per-student
    ``StudentSubject`` enrollment when present.
    """
    from common.models import Mark, Subject as SubjectModel

    session_ids = {s.session_id for s in sessions}
    subject_names = {s.subject_id: s.name for s in db.query(SubjectModel).filter(SubjectModel.school_id == school_id).all()}

    student_ids = [s.student_id for s in students]

    # Bulk-load StudentSubject enrollment for the exam's year (opt-in gate).
    # Tracks both "has any rows" and "enrolled subject ids" so that students
    # with only dropped rows are distinguished from students with no rows.
    enrollment_by_student = _load_enrollment_by_student(db, exam, student_ids)

    # Get all published marks for these students in these sessions
    marks_q = db.query(Mark).filter(
        Mark.student_id.in_(student_ids),
        Mark.examination_session_id.in_(session_ids),
        Mark.workflow_status == "published",
        Mark.is_withheld.is_(False),
    )
    if subject_id is not None:
        marks_q = marks_q.filter(Mark.subject_id == subject_id)
    marks = marks_q.all()

    # Group marks by student
    marks_by_student = {}
    for mark in marks:
        marks_by_student.setdefault(mark.student_id, []).append(mark)

    results = []
    for student in students:
        exam_class_id = student_class_map.get(student.student_id, student.class_id)
        class_name = (
            student_class_name_map.get(student.student_id)
            if student_class_name_map is not None else None
        )
        if class_name is None:
            # Fall back to a live lookup for callers that don't pass the map.
            from common.models import SchoolClass
            rc = db.query(SchoolClass.name).filter(
                SchoolClass.class_id == exam_class_id
            ).first()
            class_name = rc.name if rc else ""

        student_marks = marks_by_student.get(student.student_id, [])

        # Filter by subject if specified
        if subject_id is not None:
            student_marks = [m for m in student_marks if m.subject_id == subject_id]

        # Calculate summary
        summary = _summarize_marks_rows(student_marks)

        # Determine result status: check for missing expected subjects.
        # Skip the expected-subject check when subject_id is set (subject-level
        # completeness is in summary).
        student_enrollment = enrollment_by_student.get(student.student_id)
        if not student_marks:
            status = "missing"
        elif summary["incomplete"] or (
            subject_id is None and expected_subjects_by_class and _has_missing_expected_subject(
                exam_class_id, student_marks, expected_subjects_by_class,
                student_enrollment[0] if student_enrollment else False,
                student_enrollment[1] if student_enrollment else set(),
            )
        ):
            status = "incomplete"
        else:
            status = "published"

        # Apply result_status filter
        if result_status and status != result_status:
            continue

        # Apply search filter
        if search:
            search_lower = search.lower()
            if (search_lower not in (student.name or "").lower() and
                search_lower not in (student.admission_no or "").lower()):
                continue

        # Resolve grade from percentage using exam's grade scale
        grade = None
        if summary["percentage"] is not None and exam.grade_scale_id is not None:
            grade_obj = _grade_for_percentage(db, exam.grade_scale_id, summary["percentage"])
            if grade_obj:
                grade = grade_obj["label"]

        results.append({
            "student_id": student.student_id,
            "admission_no": student.admission_no,
            "name": student.name,
            "class_id": exam_class_id,
            "class_name": class_name,
            "marks_obtained": summary["obtained"] if summary["obtained"] > 0 else None,
            "maximum_marks": summary["possible"] if summary["possible"] > 0 else None,
            "percentage": summary["percentage"],
            "grade": grade,
            "result_status": status,
            "is_withheld": False,  # Already filtered out
        })

    return results


def _sort_results(results: list[dict], sort_by: str, sort_order: str) -> list[dict]:
    """Sort results by the given field and order, placing rows with ``None`` values
    for the sort key at the end for both ascending and descending sorts.
    """
    reverse = sort_order == "desc"
    
    # Map frontend sort fields to actual keys
    sort_key_map = {
        "admission_no": "admission_no",
        "name": "name",
        "class_name": "class_name",
        "marks_obtained": "marks_obtained",
        "maximum_marks": "maximum_marks",
        "percentage": "percentage",
        "grade": "grade",
        "result_status": "result_status",
    }
    
    key = sort_key_map.get(sort_by, "admission_no")
    # Separate rows with a concrete value from those where the key is None.
    present = [r for r in results if r.get(key) is not None]
    absent = [r for r in results if r.get(key) is None]
    # Sort present rows normally; ``reverse`` applies to the whole ordering.
    present_sorted = sorted(present, key=lambda r: r[key], reverse=reverse)
    # Append the ``None`` rows last, preserving their original order.
    return present_sorted + absent


def exam_results_overview(db: Session, school_id: int, exam) -> dict:
    """Get KPI overview for an examination.

    A result is counted as ``published`` only when every expected session for
    the student's exam-year class has a visible published mark. Students with
    no marks at all are counted as missing (not published/incomplete).
    """
    sessions = _get_exam_sessions(db, exam.exam_id)
    session_ids = {s.session_id for s in sessions}
    
    # Get all students in the exam's academic year, limited to classes with sessions
    students, student_class_map, _student_class_name_map = _get_class_students(db, school_id, exam, sessions=sessions)
    total_students = len(students)
    
    # Get published marks
    from common.models import Mark
    marks = db.query(Mark).filter(
        Mark.examination_session_id.in_(session_ids),
        Mark.workflow_status == "published",
        Mark.is_withheld.is_(False),
    ).all()
    
    # Group by student
    marks_by_student = {}
    for mark in marks:
        marks_by_student.setdefault(mark.student_id, []).append(mark)
    
    # Expected subject set per class: the subjects of that class's sessions
    expected_subjects_by_class = _expected_subjects_by_class(db, exam, sessions)
    
    # Bulk-load StudentSubject enrollment for the opt-in gate (same rule as
    # listing/detail): students with rows are expected only in enrolled
    # subjects; students with no rows keep the full class-wide set.
    enrollment_by_student = _load_enrollment_by_student(
        db, exam, [s.student_id for s in students]
    )
    
    results_published = 0
    incomplete_results = 0
    percentages = []
    
    for student in students:
        student_marks = marks_by_student.get(student.student_id, [])
        student_enrollment = enrollment_by_student.get(student.student_id)
        if student_enrollment and student_enrollment[0]:
            student_marks = [
                mark for mark in student_marks
                if mark.subject_id in student_enrollment[1]
            ]
        exam_class_id = student_class_map.get(student.student_id, student.class_id)
        
        if not student_marks:
            continue  # missing, not counted in published/incomplete
        
        summary = _summarize_marks_rows(student_marks)
        if summary["incomplete"] or _has_missing_expected_subject(
            exam_class_id, student_marks, expected_subjects_by_class,
            student_enrollment[0] if student_enrollment else False,
            student_enrollment[1] if student_enrollment else set(),
        ):
            incomplete_results += 1
        else:
            results_published += 1
        
        if summary["percentage"] is not None:
            percentages.append(summary["percentage"])
    
    class_average = round(sum(percentages) / len(percentages), 2) if percentages else None
    highest_score = round(max(percentages), 2) if percentages else None
    
    return {
        "exam_id": exam.exam_id,
        "exam_name": exam.name,
        "exam_status": exam.status,
        "total_students": total_students,
        "results_published": results_published,
        "incomplete_results": incomplete_results,
        "class_average": class_average,
        "highest_score": highest_score,
    }


def exam_results_listing(
    db: Session, school_id: int, exam,
    page: int = 1, page_size: int = 20,
    sort_by: str = "admission_no", sort_order: str = "asc",
    class_id: int | None = None,
    subject_id: int | None = None,
    search: str | None = None,
    result_status: str | None = None,
) -> dict:
    """Get paginated, filtered, sorted student results for an examination."""
    sessions = _get_exam_sessions(db, exam.exam_id)
    students, student_class_map, student_class_name_map = _get_class_students(db, school_id, exam, class_id, sessions=sessions)
    
    expected_subjects_by_class = _expected_subjects_by_class(db, exam, sessions)
    
    # Build all results (unpaginated for total count)
    all_results = _build_student_results_for_exam(
        db, school_id, exam, students, sessions, student_class_map,
        student_class_name_map=student_class_name_map,
        subject_id=subject_id, search=search, result_status=result_status,
        expected_subjects_by_class=expected_subjects_by_class,
    )
    
    # Sort
    all_results = _sort_results(all_results, sort_by, sort_order)
    
    # Paginate
    total = len(all_results)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(max(1, page), total_pages)
    start = (page - 1) * page_size
    end = start + page_size
    items = all_results[start:end]
    
    return {
        "exam_id": exam.exam_id,
        "exam_name": exam.name,
        "exam_status": exam.status,
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def exam_results_student_detail(db: Session, school_id: int, exam, student_id: int) -> dict | None:
    """Get individual student result with subject-wise breakdown.

    The class shown is resolved from the student's ClassEnrollment for the
    examination's academic year, falling back to the current ``Student.class_id``
    for legacy records. Only sessions matching the student's exam-year class are
    used so that other classes' subjects never appear as missing.
    """
    from common.models import Student, SchoolClass, Mark, Subject as SubjectModel, ClassEnrollment
    
    # Get student
    student = db.query(Student).filter(
        Student.student_id == student_id,
        Student.school_id == school_id,
        Student.is_active.is_(True),
    ).first()
    if not student:
        return None
    
    # Resolve the student's class for this exam's academic year via enrollment
    enrollment = (
        db.query(ClassEnrollment).filter(
            ClassEnrollment.student_id == student_id,
            ClassEnrollment.academic_year_id == exam.year_id,
            ClassEnrollment.status.in_(["enrolled", "promoted", "retained", "new"]),
        ).first()
    )
    class_id = enrollment.class_id if enrollment else student.class_id
    cls = db.query(SchoolClass).filter(SchoolClass.class_id == class_id).first()
    
    # Get sessions for the student's own class (excludes cancelled sessions)
    sessions = _get_exam_sessions(db, exam.exam_id, class_id=class_id)
    session_ids = {s.session_id for s in sessions}
    
    # Get all published marks for this student in these sessions
    marks = db.query(Mark).filter(
        Mark.student_id == student_id,
        Mark.examination_session_id.in_(session_ids),
        Mark.workflow_status == "published",
        Mark.is_withheld.is_(False),
    ).all()
    
    enrollment_by_student = _load_enrollment_by_student(db, exam, [student_id])
    enrollment = enrollment_by_student.get(student_id)
    has_rows = enrollment[0] if enrollment else False
    enrolled_subject_ids = enrollment[1] if enrollment else set()
    if has_rows:
        marks = [mark for mark in marks if mark.subject_id in enrolled_subject_ids]

    # Build subject-wise results
    subject_names = {s.subject_id: s.name for s in db.query(SubjectModel).filter(SubjectModel.school_id == school_id).all()}
    session_subject_map = {s.session_id: s.subject_id for s in sessions}
    sessions_by_id = {s.session_id: s for s in sessions}

    subjects = []
    for mark in marks:
        subject_id = mark.subject_id
        level = marks_policy.resolve_mark_grade_level(db, exam, mark)
        grade = marks_policy.grade_view(level)
        result_status = marks_policy.result_status_for_mark(
            db, mark, exam=exam,
            session=sessions_by_id.get(mark.examination_session_id),
            level=level,
        )
        subjects.append({
            "subject_id": subject_id,
            "subject_name": subject_names.get(subject_id, f"Subject #{subject_id}"),
            "max_marks": mark.max_marks,
            "score": mark.score,
            "percentage": marks_policy.round_percentage(mark.score, mark.max_marks),
            "grade": grade["label"] if grade else None,
            "assessment_status": mark.assessment_status,
            "result_status": result_status,
            "workflow_status": mark.workflow_status,
            "is_withheld": mark.is_withheld,
        })
    
    # Also include subjects with no marks (missing) — only from the student's class
    # and only subjects the student is expected to have been marked in (honours
    # the StudentSubject opt-in gate: students with rows are expected only in
    # enrolled subjects; students with no rows keep the full class-wide set).
    session_subject_ids = set(session_subject_map.values())
    marked_subject_ids = {m.subject_id for m in marks}
    if has_rows:
        # Narrow the expected set to the intersection with enrolled subjects.
        expected_subject_ids = session_subject_ids & enrolled_subject_ids
    else:
        # No StudentSubject rows — expect all class subjects.
        expected_subject_ids = set(session_subject_ids)
    missing_subject_ids = expected_subject_ids - marked_subject_ids
    
    for subj_id in missing_subject_ids:
        subjects.append({
            "subject_id": subj_id,
            "subject_name": subject_names.get(subj_id, f"Subject #{subj_id}"),
            "max_marks": None,
            "score": None,
            "percentage": None,
            "grade": None,
            "assessment_status": "missing",
            "result_status": None,
            "workflow_status": "none",
            "is_withheld": False,
        })
    
    # Sort subjects by name
    subjects.sort(key=lambda x: x["subject_name"])
    
    # Calculate overall
    summary = _summarize_marks_rows(marks)
    grade = None
    if summary["percentage"] is not None and exam.grade_scale_id is not None:
        grade_obj = _grade_for_percentage(db, exam.grade_scale_id, summary["percentage"])
        if grade_obj:
            grade = grade_obj["label"]
    
    overall = {
        "obtained": summary["obtained"],
        "possible": summary["possible"],
        "percentage": summary["percentage"],
        "grade": grade,
        "incomplete": summary["incomplete"] or bool(missing_subject_ids),
        "subjects_counted": summary["subjects_counted"],
        "subjects_total": len(subjects),
    }
    
    return {
        "exam_id": exam.exam_id,
        "exam_name": exam.name,
        "exam_status": exam.status,
        "student_id": student.student_id,
        "admission_no": student.admission_no,
        "name": student.name,
        "class_id": class_id,
        "class_name": cls.name if cls else "",
        "subjects": subjects,
        "overall": overall,
        "remarks": None,  # Could be added from a remarks field later
    }


def exam_results_history(db: Session, school_id: int, student_id: int) -> dict | None:
    """Get historical examination results for a student."""
    from common.models import (
        AcademicPeriod, AcademicYear, Student, SchoolClass,
        Examination as ExamModel, ExaminationSession as SessionModel, Mark,
    )
    
    # Get student
    student_row = db.query(Student, SchoolClass).join(
        SchoolClass, Student.class_id == SchoolClass.class_id
    ).filter(
        Student.student_id == student_id,
        Student.school_id == school_id,
        Student.is_active.is_(True),
    ).first()
    
    if not student_row:
        return None
    
    student, cls = student_row
    
    # Get all published examinations for this school, newest year first.
    # Examination has no own date column; the academic year does.
    exams = db.query(ExamModel).join(
        AcademicYear, AcademicYear.year_id == ExamModel.year_id
    ).filter(
        ExamModel.school_id == school_id,
        ExamModel.status == "published",
    ).order_by(
        AcademicYear.start_date.desc(),
        ExamModel.year_id.desc(),
        ExamModel.exam_id.desc(),
    ).all()
    
    history = []
    for exam in exams:
        sessions = db.query(SessionModel).filter(SessionModel.exam_id == exam.exam_id).all()
        session_ids = {s.session_id for s in sessions}
        
        marks = db.query(Mark).filter(
            Mark.student_id == student_id,
            Mark.examination_session_id.in_(session_ids),
            Mark.workflow_status == "published",
            Mark.is_withheld.is_(False),
        ).all()
        
        if not marks:
            # Student wasn't in this exam or has no results
            continue
        
        summary = _summarize_marks_rows(marks)
        grade = None
        if summary["percentage"] is not None and exam.grade_scale_id is not None:
            grade_obj = _grade_for_percentage(db, exam.grade_scale_id, summary["percentage"])
            if grade_obj:
                grade = grade_obj["label"]
        
        # Get academic year and period names
        year = db.query(AcademicYear).filter(AcademicYear.year_id == exam.year_id).first()
        period = db.query(AcademicPeriod).filter(AcademicPeriod.period_id == exam.period_id).first() if exam.period_id else None
        
        result_status = "published" if not summary["incomplete"] else "incomplete"
        
        history.append({
            "exam_id": exam.exam_id,
            "exam_name": exam.name,
            "exam_status": exam.status,
            "academic_year": year.name if year else f"Year #{exam.year_id}",
            "period": period.name if period else None,
            "overall_percentage": summary["percentage"],
            "overall_grade": grade,
            "result_status": result_status,
        })
    
    return {
        "student_id": student.student_id,
        "admission_no": student.admission_no,
        "name": student.name,
        "class_id": student.class_id,
        "class_name": cls.name,
        "history": history,
    }


def _sanitize_cell(value) -> str:
    """Escape spreadsheet formula injection.

    CSV/Excel/PDF exports are opened in spreadsheet editors that treat a cell
    starting with ``=``, ``+``, ``-``, or ``@`` as a formula. Prepend a single
    apostrophe so the value is stored as text.
    """
    if value is None:
        return ""
    s = str(value)
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def exam_results_export(
    db: Session, school_id: int, exam,
    format: str = "csv",
    class_id: int | None = None,
    subject_id: int | None = None,
    result_status: str | None = None,
    search: str | None = None,
) -> str | bytes:
    """Export examination results in CSV, Excel, or PDF format."""
    sessions = _get_exam_sessions(db, exam.exam_id)
    students, student_class_map, student_class_name_map = _get_class_students(db, school_id, exam, class_id, sessions=sessions)
    
    expected_subjects_by_class = _expected_subjects_by_class(db, exam, sessions)
    
    all_results = _build_student_results_for_exam(
        db, school_id, exam, students, sessions, student_class_map,
        student_class_name_map=student_class_name_map,
        subject_id=subject_id, search=search, result_status=result_status,
        expected_subjects_by_class=expected_subjects_by_class,
    )
    
    if format == "csv":
        import csv
        from io import StringIO
        output = StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "Student ID", "Admission No", "Name", "Class",
            "Marks Obtained", "Maximum Marks", "Percentage", "Grade", "Result Status"
        ])
        for row in all_results:
            writer.writerow([
                row["student_id"],
                _sanitize_cell(row["admission_no"]),
                _sanitize_cell(row["name"]),
                _sanitize_cell(row["class_name"]),
                row["marks_obtained"] or "",
                row["maximum_marks"] or "",
                f"{row['percentage']:.2f}" if row["percentage"] is not None else "",
                _sanitize_cell(row["grade"]),
                _sanitize_cell(row["result_status"]),
            ])
        return output.getvalue()
    
    elif format == "excel":
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, Border, Side
        from io import BytesIO
        
        wb = Workbook()
        ws = wb.active
        ws.title = "Exam Results"
        
        headers = [
            "Student ID", "Admission No", "Name", "Class",
            "Marks Obtained", "Maximum Marks", "Percentage", "Grade", "Result Status"
        ]
        
        header_font = Font(bold=True)
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin')
        )
        
        for col, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=header)
            cell.font = header_font
            cell.border = thin_border
            cell.alignment = Alignment(horizontal='center')
        
        for row_idx, row in enumerate(all_results, 2):
            data = [
                row["student_id"],
                _sanitize_cell(row["admission_no"]),
                _sanitize_cell(row["name"]),
                _sanitize_cell(row["class_name"]),
                row["marks_obtained"],
                row["maximum_marks"],
                round(row["percentage"], 2) if row["percentage"] is not None else None,
                _sanitize_cell(row["grade"]),
                _sanitize_cell(row["result_status"]),
            ]
            for col_idx, value in enumerate(data, 1):
                cell = ws.cell(row=row_idx, column=col_idx, value=value)
                cell.border = thin_border
                if col_idx in (5, 6, 7):
                    cell.alignment = Alignment(horizontal='center')
        
        # Auto-fit columns
        for col in ws.columns:
            max_length = 0
            column = col[0].column_letter
            for cell in col:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = min(max_length + 2, 30)
            ws.column_dimensions[column].width = adjusted_width
        
        output = BytesIO()
        wb.save(output)
        return output.getvalue()
    
    elif format == "pdf":
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib.units import inch
        from io import BytesIO
        
        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30)
        elements = []
        styles = getSampleStyleSheet()
        
        # Title
        title = Paragraph(f"{exam.name} - Results", styles['Title'])
        elements.append(title)
        elements.append(Spacer(1, 12))
        
        # Table data
        data = [["Student ID", "Admission No", "Name", "Class", "Marks Obtained", "Maximum Marks", "Percentage", "Grade", "Result Status"]]
        for row in all_results:
            data.append([
                str(row["student_id"]),
                row["admission_no"],
                row["name"],
                row["class_name"],
                str(row["marks_obtained"]) if row["marks_obtained"] is not None else "",
                str(row["maximum_marks"]) if row["maximum_marks"] is not None else "",
                f"{row['percentage']:.2f}" if row["percentage"] is not None else "",
                row["grade"] or "",
                row["result_status"],
            ])
        
        table = Table(data, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#104863')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 10),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
            ('BACKGROUND', (0, 1), (-1, -1), colors.white),
            ('TEXTCOLOR', (0, 1), (-1, -1), colors.black),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 9),
            ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f4f9fa')]),
        ]))
        
        elements.append(table)
        doc.build(elements)
        return buffer.getvalue()
    
    else:
        raise ValueError(f"Unsupported export format: {format}")


def exam_results_report_card(db: Session, school_id: int, exam, student_id: int) -> dict | None:
    """Get report card data for a student.

    The rank cohort is built from students enrolled in the same class for the
    examination's academic year (via ClassEnrollment), so a historical report
    card ranks the student against the classmates who took that paper.
    """
    detail = exam_results_student_detail(db, school_id, exam, student_id)
    if not detail:
        return None
    
    # Calculate class rank and stats
    sessions = _get_exam_sessions(db, exam.exam_id)
    session_ids = {s.session_id for s in sessions}
    
    # Get all students enrolled in the same class for this exam's academic year
    from common.models import Student, Mark, ClassEnrollment
    cohort = (
        db.query(ClassEnrollment.student_id)
        .join(Student, Student.student_id == ClassEnrollment.student_id)
        .filter(
            ClassEnrollment.academic_year_id == exam.year_id,
            ClassEnrollment.class_id == detail["class_id"],
            ClassEnrollment.status.in_(["enrolled", "promoted", "retained", "new"]),
            Student.is_active.is_(True),
            Student.school_id == school_id,
        )
        .all()
    )
    cohort_student_ids = {r.student_id for r in cohort}

    # Legacy fallback: run while the set is still empty so it actually executes.
    # A class with no enrollment rows ranks the student against the whole
    # current class, not just themselves.
    if not cohort_student_ids:
        cohort_student_ids = {
            s.student_id for s in db.query(Student.student_id)
            .filter(
                Student.class_id == detail["class_id"],
                Student.is_active.is_(True),
                Student.school_id == school_id,
            ).all()
        }
    # Ensure the student themselves is in the cohort even without an enrollment row.
    cohort_student_ids.add(detail["student_id"])
    
    # Calculate percentages for all students in cohort
    enrollment_by_student = _load_enrollment_by_student(
        db, exam, list(cohort_student_ids)
    )
    class_percentages = []
    
    for stu_id in cohort_student_ids:
        marks = db.query(Mark).filter(
            Mark.student_id == stu_id,
            Mark.examination_session_id.in_(session_ids),
            Mark.workflow_status == "published",
            Mark.is_withheld.is_(False),
        ).all()
        
        student_enrollment = enrollment_by_student.get(stu_id)
        if student_enrollment and student_enrollment[0]:
            marks = [
                mark for mark in marks
                if mark.subject_id in student_enrollment[1]
            ]

        if marks:
            summary = _summarize_marks_rows(marks)
            if summary["percentage"] is not None:
                class_percentages.append(summary["percentage"])
    
    class_average = round(sum(class_percentages) / len(class_percentages), 2) if class_percentages else None
    highest_in_class = round(max(class_percentages), 2) if class_percentages else None
    
    # Calculate rank (count-based, avoids .index ValueError when student isn't in cohort).
    # Incomplete cohort results still contribute to the ranking.
    student_pct = detail["overall"]["percentage"]
    rank = None
    if student_pct is not None:
        rank = 1 + sum(p > student_pct for p in class_percentages)
    
    return {
        **detail,
        "academic_year": "",  # Will be filled by caller
        "period": None,
        "class_average": class_average,
        "highest_in_class": highest_in_class,
        "rank": rank,
        "total_students_in_class": len(cohort_student_ids),
    }


def exam_results_report_card_pdf(db: Session, school_id: int, exam, student_id: int) -> bytes | None:
    """Render a printable PDF report card for a student in an examination."""
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    data = exam_results_report_card(db, school_id, exam, student_id)
    if not data:
        return None

    from common.models import AcademicPeriod, AcademicYear
    year = db.query(AcademicYear).filter(AcademicYear.year_id == exam.year_id).first()
    period = db.query(AcademicPeriod).filter(AcademicPeriod.period_id == exam.period_id).first() if exam.period_id else None

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "ReportTitle", parent=styles["Title"], fontSize=16, spaceAfter=2,
    )
    subtitle_style = ParagraphStyle(
        "ReportSubtitle", parent=styles["Normal"], fontSize=9,
        textColor=colors.HexColor("#55677a"),
    )
    body_style = ParagraphStyle(
        "ReportBody", parent=styles["Normal"], fontSize=9,
    )

    elements = []
    elements.append(Paragraph(f"{exam.name} — Report Card", title_style))
    elements.append(Spacer(1, 2))
    elements.append(Paragraph(
        f"Academic year: {year.name if year else '—'} · Period: {period.name if period else '—'}",
        subtitle_style,
    ))
    elements.append(Spacer(1, 10))

    header_rows = [
        ["Student", data["name"], "Admission No", data["admission_no"]],
        ["Class", data["class_name"] or "—", "Exam status", data["exam_status"]],
    ]
    header_table = Table(header_rows, colWidths=[30 * mm, 65 * mm, 30 * mm, 60 * mm])
    header_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (2, 0), (2, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
    ]))
    elements.append(header_table)
    elements.append(Spacer(1, 12))

    overall = data.get("overall") or {}
    elements.append(Paragraph("Subject-wise results", body_style))
    elements.append(Spacer(1, 4))

    subjects = data.get("subjects") or []
    table_data = [["#", "Subject", "Score", "Max", "%", "Grade", "Status"]]
    for idx, subj in enumerate(subjects, 1):
        score = subj.get("score")
        max_marks = subj.get("max_marks")
        percentage = subj.get("percentage")
        table_data.append([
            str(idx),
            subj.get("subject_name") or "—",
            str(score) if score is not None else "—",
            str(max_marks) if max_marks is not None else "—",
            f"{percentage:.2f}%" if percentage is not None else "—",
            subj.get("grade") or "—",
            subj.get("assessment_status") or "—",
        ])

    subject_table = Table(table_data, colWidths=[10 * mm, 55 * mm, 20 * mm, 20 * mm, 22 * mm, 18 * mm, 40 * mm], repeatRows=1)
    subject_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#05637b")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c8d5de")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f7fa")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    elements.append(subject_table)
    elements.append(Spacer(1, 14))

    grade = overall.get("grade")
    percentage = overall.get("percentage")
    obtained = overall.get("obtained")
    possible = overall.get("possible")
    summary_lines = [
        ["Overall", f"{obtained} / {possible}" if obtained is not None and possible is not None else "—",
         f"{percentage:.2f}%" if percentage is not None else "—", grade or "—"],
        ["Class average", f"{data.get('class_average'):.2f}%" if data.get("class_average") is not None else "—", "", ""],
        ["Highest in class", f"{data.get('highest_in_class'):.2f}%" if data.get("highest_in_class") is not None else "—", "", ""],
        ["Class rank", f"{data.get('rank')}" if data.get("rank") is not None else "—",
         f"of {data.get('total_students_in_class') or '—'}", ""],
    ]
    summary_table = Table(summary_lines, colWidths=[40 * mm, 50 * mm, 30 * mm, 65 * mm])
    summary_table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c8d5de")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6fdff")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    elements.append(summary_table)

    doc.build(elements)
    return buffer.getvalue()
