from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, UploadFile
from fastapi.responses import PlainTextResponse, Response
from sqlalchemy.orm import Session

from common.database import get_db
from common.authz import is_master_like, is_school_admin
from common.dependencies import (
    require_role, require_school_scope, require_examinations_enabled, CurrentUser,
)
from common.exceptions import AppError, ForbiddenError, NotFoundError
from common.models import Mark, Student
from common.parent_notifications import notify_parents_for_student, schedule_deliveries
from common import teacher_scope
from common.teacher_notifications import notify_teacher
import bulk
import repository as repo

from urllib.parse import quote


def _sanitize_filename(name: str) -> str:
    """Strip characters that break ``Content-Disposition`` headers.

    Removes C0 controls (0x00-0x1F), C1 controls (0x80-0x9F including
    embedded line breaks), backslashes, and double quotes. Whitespace other
    than spaces is replaced with spaces so the ASCII fallback stays safe.
    """
    cleaned = []
    for ch in name:
        code = ord(ch)
        if ch == "\\":
            continue
        if ch == '"':
            continue
        if code < 0x20 or code == 0x7f or (0x80 <= code <= 0x9f):
            continue
        if ch.isspace():
            cleaned.append(" ")
        else:
            cleaned.append(ch)
    return "".join(cleaned)


def _content_disposition(kind: str, name: str, suffix: str) -> str:
    base = f"{_sanitize_filename(name).replace(' ', '_')}_{suffix}"
    ascii_name = base.encode("ascii", "ignore").decode().replace('"', "") or "download"
    return f'{kind}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(base, safe="")}'
from schemas import (
    MarkUpsert, MarkRead, SessionMarkCreate, SessionMarkUpdate,
    WithholdPayload, UnwithholdPayload, CorrectMarkPayload, MarkReadV2,
    MarkCorrectionRequestCreate, MarkCorrectionRequestDecision,
    MarkCorrectionRequestRead,
    StudentResultsRead, ExaminationResultsRead, CorrectionRead,
    SessionRosterRead,
    ExamResultsOverviewRead, ExamResultsListingRead,
    ExamResultsStudentDetailRead, ExamResultsHistoryRead,
    ExamResultsExportParams, ReportCardRead,
    TeacherExaminationsRead,
)

router = APIRouter(prefix="/marks", tags=["marks"])


def _master_scope(current_user: CurrentUser, school_id: int | None) -> int:
    """Master has no implicit school: every read must name one explicitly.

    Reads leave no audit trail anywhere in the system (audit covers writes
    via modified_by/at), so the explicit school_id parameter is the control:
    it forces the scope into the request instead of an ambient default.
    """
    if school_id is None:
        raise ForbiddenError("Master access requires an explicit school_id")
    return school_id


def _teacher_student_subject_scope(
    db: Session, actor: int, student: Student, school_id: int | None
) -> list[int] | None:
    """None means a Class Teacher's whole-class read; otherwise owned subjects.

    A subject teacher never receives the student's other subjects. A Class
    Teacher keeps the established cross-subject monitoring view, including
    when they also teach one of those subjects.
    """
    if teacher_scope.has_class_teacher_responsibility(
        db, actor, student.class_id, school_id
    ):
        return None
    subject_ids = repo.get_subject_ids_for_class(db, actor, student.class_id)
    if not subject_ids:
        raise ForbiddenError("You can only view marks for students you teach")
    return subject_ids


@router.get("/teacher/examinations", response_model=TeacherExaminationsRead)
def get_teacher_examinations(
    year_id: int | None = None,
    period_id: int | None = None,
    type_id: int | None = None,
    class_id: int | None = None,
    subject_id: int | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """Teacher-facing examination list, scoped to live assignments.

    The rollout flag is checked first; the school id always comes from the
    token, and the actor id from the linked staff record — never the query
    string.
    """
    require_examinations_enabled(db, current_user.school_id)
    actor = teacher_scope.require_teacher_actor(current_user)
    return repo.teacher_examinations(
        db, current_user.school_id, actor,
        year_id=year_id, period_id=period_id, type_id=type_id,
        class_id=class_id, subject_id=subject_id, status=status,
    )


@router.get("/student/{student_id}", response_model=list[MarkRead])
def get_student_marks(
    student_id: int,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "master")),
):
    # Phase 0 existence-oracle fix: no unscoped existence probe runs before
    # these checks. Parent/teacher linkage checks are uniform (False for
    # unknown ids too → Forbidden); admin/master school checks return a
    # uniform NotFoundError for unknown and out-of-school ids alike, so
    # callers cannot distinguish "missing" from "another school's".
    # Non-master callers' school_id argument, if supplied, is ignored: the
    # token's school always wins.
    scope = current_user.school_id
    teacher_subject_ids: list[int] | None = None
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
        if not repo.student_in_school(db, student_id, scope):
            raise NotFoundError("Student not found")
    elif current_user.role == "parent":
        if not current_user.linked_person_id or not repo.is_parent_of(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view marks for your own children")
    elif current_user.role == "teacher":
        actor = teacher_scope.require_teacher_actor(current_user)
        student = db.query(Student).filter(
            Student.student_id == student_id,
            Student.school_id == current_user.school_id,
        ).first()
        if student is None or not repo.teacher_teaches_student(db, actor, student_id):
            raise ForbiddenError("You can only view marks for students you teach")
        teacher_subject_ids = _teacher_student_subject_scope(
            db, actor, student, scope
        )
    elif not repo.student_in_school(db, student_id, current_user.school_id):
        raise NotFoundError("Student not found")

    # Legacy teacher reads now fail closed when the school has not opted in.
    # The gate sits after the existing authorization checks so unknown or
    # untaught student ids keep their established uniform messages.
    if current_user.role == "teacher":
        require_examinations_enabled(db, current_user.school_id)

    # Parents see published results only, never drafts and never withheld
    # rows; staff views keep everything so drafts carry visible badges.
    if current_user.role == "parent":
        rows = repo.get_for_student(db, student_id, published_only=True, include_withheld=False)
    else:
        rows = repo.get_for_student(db, student_id, subject_ids=teacher_subject_ids)
    # Read-side metadata (subject names, scale-resolved grades) rides the
    # same rows; authorization above is untouched.
    return repo.mark_read_views(db, scope, rows)


@router.get("/class/{class_id}", response_model=list[MarkRead])
def get_class_marks(
    class_id: int,
    term: str | None = None,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "master")),
):
    # The class must belong to the caller's school before any marks are read.
    # Master names the school explicitly; everyone else is bound to the token.
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
        if not repo.class_in_school(db, class_id, scope):
            raise NotFoundError("Class not found")
    elif current_user.school_id is not None and not repo.class_in_school(
        db, class_id, current_user.school_id
    ):
        raise NotFoundError("Class not found")

    # A teacher normally sees marks for the subjects they teach in this class.
    # A Class Teacher may instead see the whole class read-only: subject
    # teachers own their marks, but the coordinator needs a monitoring view.
    # This is deliberately read-only — every write endpoint below still checks
    # the teacher's own subject assignment before changing a mark.
    subject_ids = None
    if current_user.role == "teacher":
        actor = teacher_scope.require_teacher_actor(current_user)
        subject_ids = repo.get_subject_ids_for_class(db, actor, class_id)
        # A Class Teacher gets the whole class even when also teaching a
        # subject here; a Subject Teacher stays limited to their own subjects.
        if teacher_scope.is_class_teacher(db, actor, class_id):
            subject_ids = None
        require_examinations_enabled(db, current_user.school_id)
    return repo.get_for_class(db, class_id, subject_ids, term)


@router.put("/{student_id}/{subject_id}", response_model=MarkRead)
def upsert_mark(
    student_id: int,
    subject_id: int,
    payload: MarkUpsert,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    # Phase 0 existence-oracle fix: the old unscoped student_exists probe is
    # gone. The subject check below is school-scoped (uniform 404 for unknown
    # and out-of-school subjects alike); the teacher linkage check is uniform
    # (False for unknown students too → Forbidden); the admin school check
    # returns a uniform NotFoundError. Master keeps no write access (403).
    if not repo.subject_exists(db, subject_id, current_user.school_id):
        raise NotFoundError("Subject not found")

    # Admin can grade anything in their own school; a teacher only what
    # they're assigned to teach.
    if current_user.role == "teacher":
        if not current_user.linked_person_id:
            raise ForbiddenError("This teacher account isn't linked to a teacher record")
        if not repo.teacher_can_grade(db, current_user.linked_person_id, student_id, subject_id):
            raise ForbiddenError("You don't teach this subject in this student's class")
    elif not repo.student_in_school(db, student_id, current_user.school_id):
        raise NotFoundError("Student not found")
    if current_user.role == "teacher":
        require_examinations_enabled(db, current_user.school_id)
    updated_by = current_user.linked_person_id if current_user.role == "teacher" else None
    return repo.upsert_mark(
        db, student_id, subject_id, payload.term, payload.score,
        updated_by, updated_by_user=current_user.user_id,
    )


# ---- Session marks lifecycle (Phase 4) ----


def _session_and_exam(db: Session, school_id: int, session_id: int):
    session, exam = repo.get_session_in_school(db, school_id, session_id)
    if session is None or exam is None:
        raise NotFoundError("Examination session not found")
    return session, exam


def _require_session_grader(db: Session, current_user: CurrentUser, session) -> None:
    """Teacher assigned to the session's class+subject, or own-school admin."""
    if current_user.role == "teacher":
        full_session, exam = repo.get_session_with_exam(db, session.session_id)
        if full_session is None or exam is None:
            raise NotFoundError("Examination session not found")
        if not current_user.linked_person_id or not repo.teacher_assigned(
            db, current_user.linked_person_id,
            full_session.class_id, full_session.subject_id,
            academic_year_id=exam.year_id, on_date=full_session.date,
        ):
            raise ForbiddenError("You don't teach this examination session")


@router.post("/session-marks", response_model=MarkReadV2, status_code=201)
def create_session_mark(
    payload: SessionMarkCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    require_examinations_enabled(db, current_user.school_id)
    session, exam = _session_and_exam(db, current_user.school_id, payload.session_id)
    _require_session_grader(db, current_user, session)
    return repo.create_session_mark(
        db, session, exam, payload.student_id, payload.subject_id,
        payload.model_dump(exclude_unset=True), current_user.user_id,
    )


@router.patch("/{mark_id}", response_model=MarkReadV2)
def update_mark(
    mark_id: int,
    payload: SessionMarkUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    require_examinations_enabled(db, current_user.school_id)
    mark = repo.get_mark_in_school(db, current_user.school_id, mark_id)
    if mark is None:
        raise NotFoundError("Mark not found")
    if mark.examination_session_id is None:
        raise ForbiddenError("Term marks use PUT /marks/{student_id}/{subject_id}")
    session, _ = _session_and_exam(db, current_user.school_id, mark.examination_session_id)
    _require_session_grader(db, current_user, session)
    return repo.update_session_mark(db, mark, payload.model_dump(exclude_unset=True))


@router.post("/sessions/{session_id}/submit")
def submit_session_marks(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    require_examinations_enabled(db, current_user.school_id)
    session, _ = _session_and_exam(db, current_user.school_id, session_id)
    _require_session_grader(db, current_user, session)
    return repo.submit_session_marks(db, session)


@router.post("/sessions/{session_id}/publish")
def publish_session_marks(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
    background_tasks: BackgroundTasks = None,
):
    # Publishing is admin-only; require_school_scope is folded into the
    # session lookup so cross-school ids are a uniform 404.
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    session, exam = _session_and_exam(db, current_user.school_id, session_id)

    # Capture the students whose marks are about to become visible before the
    # repository flips their workflow status. Publication and notification
    # creation commit together below, so a notification failure cannot leave
    # results published with no way to retry those notifications.
    student_ids = [
        row[0]
        for row in db.query(Mark.student_id)
        .filter(
            Mark.examination_session_id == session.session_id,
            Mark.workflow_status == "submitted",
        )
        .distinct()
        .all()
    ]
    result = repo.publish_session_marks(db, session, commit=False)

    created = []
    for student_id in student_ids:
        created.extend(
            notify_parents_for_student(
                db,
                student_id,
                category="academics",
                title=f"Results published: {exam.name}",
                message=(
                    f"Examination results for {exam.name} are now available in "
                    "the Parent Portal."
                ),
                source_module="marks",
                source_type="exam_results",
                source_event_key=(
                    f"exam:{exam.exam_id}:session:{session.session_id}:"
                    f"student:{student_id}:published"
                ),
                priority="important",
                deep_link=f"/parent/marks?studentId={student_id}",
            )
        )
    # Always commit: no recipients is still a successful publication. A raised
    # notification error leaves this uncommitted, so the session stays submitted
    # and the retry can rebuild the notifications.
    db.commit()
    if created:
        schedule_deliveries(background_tasks, created)
    return result


@router.get("/sessions/{session_id}/roster", response_model=SessionRosterRead)
def get_session_roster(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Dense grid payload for the Marks Entry page.

    Returns every active student in the session's class with their current
    entry state (draft/submitted/published), plus whole-set summary counts
    for the toolbar legend. Teachers only see sessions they teach; admins
    see all sessions in their school.
    """
    require_examinations_enabled(db, current_user.school_id)
    session, exam = _session_and_exam(db, current_user.school_id, session_id)
    _require_session_grader(db, current_user, session)
    return repo.session_roster(db, session, exam)


@router.post("/withhold")
def withhold_marks(
    payload: WithholdPayload,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    rows = repo.get_marks_in_school(db, current_user.school_id, payload.mark_ids)
    if len(rows) != len(set(payload.mark_ids)):
        raise NotFoundError("Mark not found")
    return repo.withhold_marks(db, [m.mark_id for m in rows], payload.reason, current_user.user_id)


@router.post("/unwithhold")
def unwithhold_marks(
    payload: UnwithholdPayload,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    rows = repo.get_marks_in_school(db, current_user.school_id, payload.mark_ids)
    if len(rows) != len(set(payload.mark_ids)):
        raise NotFoundError("Mark not found")
    return repo.unwithhold_marks(db, [m.mark_id for m in rows])


# ---- Teacher-requested / admin-approved mark corrections --------------------
@router.post("/correction-requests", status_code=201, response_model=MarkCorrectionRequestRead)
def create_mark_correction_request(
    payload: MarkCorrectionRequestCreate,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher")),
):
    """A teacher proposes a published-mark change; the mark is not modified."""
    require_examinations_enabled(db, current_user.school_id)
    actor = teacher_scope.require_teacher_actor(current_user)
    mark = repo.get_mark_in_school(db, school_id, payload.mark_id)
    if mark is None:
        raise NotFoundError("Mark not found")

    row = repo.create_mark_correction_request(
        db,
        school_id=school_id,
        mark=mark,
        payload=payload.model_dump(exclude_unset=True),
        reason=payload.reason,
        user_id=current_user.user_id,
        staff_id=actor,
    )
    notify_teacher(
        db,
        school_id=school_id,
        recipient_user_id=current_user.user_id,
        category="marks",
        title="Mark correction requested",
        message=f"Your correction request #{row.request_id} is awaiting approval.",
        source_module="marks",
        source_type="mark_correction_request",
        source_event_key=f"marks:correction:{row.request_id}:requested",
        deep_link="/teacher/academics/marks",
    )
    db.commit()
    return row


@router.get("/correction-requests", response_model=list[MarkCorrectionRequestRead])
def list_mark_correction_requests(
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Admins see the school queue; teachers see only their own requests."""
    require_examinations_enabled(db, current_user.school_id)
    requested_by = None if is_school_admin(current_user.role) else current_user.user_id
    return repo.list_mark_correction_requests(db, school_id, status, requested_by)


@router.post(
    "/correction-requests/{request_id}/decide",
    response_model=MarkCorrectionRequestRead,
)
def decide_mark_correction_request(
    request_id: int,
    payload: MarkCorrectionRequestDecision,
    db: Session = Depends(get_db),
    school_id: int = Depends(require_school_scope),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Approval is the only path that writes the requested mark value."""
    require_examinations_enabled(db, current_user.school_id)
    row = repo.decide_mark_correction_request(
        db,
        school_id=school_id,
        request_id=request_id,
        approve=payload.approve,
        user_id=current_user.user_id,
        decision_note=payload.decision_note,
    )
    if row.requested_by is not None:
        notify_teacher(
            db,
            school_id=school_id,
            recipient_user_id=row.requested_by,
            category="marks",
            title=f"Mark correction {row.status}",
            message=f"Your mark correction request #{row.request_id} was {row.status}.",
            source_module="marks",
            source_type="mark_correction_request",
            source_event_key=f"marks:correction:{row.request_id}:{row.status}",
            deep_link="/teacher/academics/marks",
        )
    # The repository now only flushes so the notification and the decision
    # commit together. Commit even when there is no teacher to notify.
    db.commit()
    return row


@router.post("/{mark_id}/correct", response_model=MarkReadV2)
def correct_mark(
    mark_id: int,
    payload: CorrectMarkPayload,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    mark = repo.get_mark_in_school(db, current_user.school_id, mark_id)
    if mark is None:
        raise NotFoundError("Mark not found")
    if mark.examination_session_id is None:
        raise ForbiddenError("Term marks use PUT /marks/{student_id}/{subject_id}")
    data = payload.model_dump(exclude_unset=True)
    mark, _ = repo.correct_mark(db, mark, data, payload.reason, current_user.user_id)
    return mark


@router.get("/{mark_id}/corrections", response_model=list[CorrectionRead])
def list_mark_corrections(
    mark_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """Audit trail for one mark: old/new values, reason, correcting admin,
    approval timestamp. Admin-only and school-scoped — same audience as
    the correction action itself (self-approval model, unchanged)."""
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    mark = repo.get_mark_in_school(db, current_user.school_id, mark_id)
    if mark is None:
        raise NotFoundError("Mark not found")
    return repo.list_corrections(db, mark.mark_id)


# ---- Bulk CSV import/export (Phase 4) ----


@router.get("/import/template", response_class=PlainTextResponse)
def import_template(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Starter CSV for a session: one row per active class student."""
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    session, _ = _session_and_exam(db, current_user.school_id, session_id)
    _require_session_grader(db, current_user, session)
    return PlainTextResponse(
        bulk.render_template(db, session),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=marks-session-{session_id}.csv"},
    )


@router.post("/import")
def preview_import(
    session_id: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Validate a spreadsheet, write a preview batch, commit nothing."""
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    session, exam = _session_and_exam(db, current_user.school_id, session_id)
    _require_session_grader(db, current_user, session)
    batch, receipt = bulk.preview_upload(
        db, current_user.school_id, session, exam,
        file.filename or "upload.csv", file.file.read(), current_user.user_id,
    )
    return {
        "batch_id": batch.batch_id,
        "status": batch.status,
        "rows": receipt,
        "summary": {
            verdict: sum(1 for r in receipt if r["verdict"] == verdict)
            for verdict in ("valid", "invalid", "warning")
        },
    }


@router.post("/import/{batch_id}/commit")
def commit_import(
    batch_id: int,
    apply_partial: bool = False,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Commit a previewed batch. All-or-nothing unless an admin explicitly
    opts into partial application; invalid rows never write either way."""
    batch = (
        db.query(bulk.MarkImportBatch)
        .filter(bulk.MarkImportBatch.batch_id == batch_id)
        .first()
    )
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    if batch is None or batch.school_id != current_user.school_id:
        raise NotFoundError("Import batch not found")
    require_examinations_enabled(db, batch.school_id)
    session, _ = _session_and_exam(db, batch.school_id, batch.session_id)
    _require_session_grader(db, current_user, session)
    return bulk.commit_batch(
        db, batch, apply_partial, is_admin=is_school_admin(current_user.role)
    )


@router.get("/export", response_class=PlainTextResponse)
def export_marks(
    session_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin")),
):
    """Authorized CSV export for one session, formula-injection guarded."""
    require_examinations_enabled(db, current_user.school_id)
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    session, _ = _session_and_exam(db, current_user.school_id, session_id)
    _require_session_grader(db, current_user, session)
    rows = repo.get_for_class(db, session.class_id)
    rows = [m for m in rows if m.examination_session_id == session_id]
    return PlainTextResponse(
        bulk.export_session_csv(db, session, rows),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=marks-session-{session_id}.csv"},
    )


# ---- Results aggregation (Phase 6) ----


@router.get("/results/student/{student_id}", response_model=StudentResultsRead)
def get_student_results(
    student_id: int,
    year_id: int | None = None,
    exam_id: int | None = None,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "master")),
    period_id: int | None = None,
):
    """Published, non-withheld results grouped by examination, plus legacy
    terms and a year aggregate. Scoping mirrors the marks reads; parents
    and students never see drafts, withheld rows, or other families."""
    teacher_subject_ids: list[int] | None = None
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
        if not repo.student_in_school(db, student_id, scope):
            raise NotFoundError("Student not found")
    elif current_user.role == "parent":
        if not current_user.linked_person_id or not repo.is_parent_of(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view results for your own children")
        scope = current_user.school_id
    elif current_user.role == "teacher":
        actor = teacher_scope.require_teacher_actor(current_user)
        student = db.query(Student).filter(
            Student.student_id == student_id,
            Student.school_id == current_user.school_id,
        ).first()
        if student is None or not repo.teacher_teaches_student(db, actor, student_id):
            raise ForbiddenError("You can only view results for students you teach")
        scope = current_user.school_id
        teacher_subject_ids = _teacher_student_subject_scope(
            db, actor, student, scope
        )
    elif not repo.student_in_school(db, student_id, current_user.school_id):
        raise NotFoundError("Student not found")
    else:
        scope = current_user.school_id
    require_examinations_enabled(db, scope)
    # period_id sits after current_user so existing direct-call sites keep
    # their positional order; FastAPI reads it as an ordinary query param.
    return repo.student_results(
        db, scope, student_id, year_id, exam_id, period_id=period_id,
        subject_ids=teacher_subject_ids,
    )


@router.get("/results/examination/{exam_id}", response_model=ExaminationResultsRead)
def get_examination_results(
    exam_id: int,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "master")),
    view: str = "published",
):
    """One examination's results per student plus the missing list.
    view=published (default): published, non-withheld rows. view=entry:
    every workflow state incl. withheld — staff entry grids only. Teachers
    see examinations they teach in; parents use the student view instead."""
    from common.models import Examination as ExamModel

    if view not in ("published", "entry"):
        raise AppError("view must be 'published' or 'entry'", status_code=400)
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
    else:
        scope = current_user.school_id
    require_examinations_enabled(db, scope)
    exam = db.query(ExamModel).filter(
        ExamModel.exam_id == exam_id, ExamModel.school_id == scope).first()
    if exam is None:
        raise NotFoundError("Examination not found")
    if current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_in_exam(
            db, current_user.linked_person_id, exam_id
        ):
            raise ForbiddenError("You don't teach in this examination")
    # Teachers only ever receive entry-view rows for sessions they teach;
    # admins and masters see the whole examination.
    entry_session_ids = None
    if view == "entry" and current_user.role == "teacher":
        entry_session_ids = repo.teacher_session_ids_for_exam(
            db, current_user.linked_person_id, exam_id
        )
    return repo.examination_results(
        db, scope, exam, view=view, entry_session_ids=entry_session_ids
    )


# ---- Exam Results Dashboard (Phase 7) ----

@router.get("/exam-results/overview/{exam_id}", response_model=ExamResultsOverviewRead)
def get_exam_results_overview(
    exam_id: int,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "master")),
):
    """KPI overview for an examination: total students, published, incomplete, average, highest."""
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
    else:
        scope = current_user.school_id
    require_examinations_enabled(db, scope)
    
    from common.models import Examination as ExamModel
    exam = db.query(ExamModel).filter(
        ExamModel.exam_id == exam_id, ExamModel.school_id == scope
    ).first()
    if exam is None:
        raise NotFoundError("Examination not found")
    
    if current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_in_exam(
            db, current_user.linked_person_id, exam_id
        ):
            raise ForbiddenError("You don't teach in this examination")
    
    return repo.exam_results_overview(db, scope, exam)


@router.get("/exam-results/{exam_id}", response_model=ExamResultsListingRead)
def get_exam_results_listing(
    exam_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    sort_by: str = Query(default="admission_no"),
    sort_order: str = Query(default="asc", pattern="^(asc|desc)$"),
    class_id: int | None = Query(default=None),
    subject_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    result_status: str | None = Query(default=None),
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "master")),
):
    """Paginated, filtered, sorted student results for an examination."""
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
    else:
        scope = current_user.school_id
    require_examinations_enabled(db, scope)
    
    from common.models import Examination as ExamModel
    exam = db.query(ExamModel).filter(
        ExamModel.exam_id == exam_id, ExamModel.school_id == scope
    ).first()
    if exam is None:
        raise NotFoundError("Examination not found")
    
    if current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_in_exam(
            db, current_user.linked_person_id, exam_id
        ):
            raise ForbiddenError("You don't teach in this examination")
    
    return repo.exam_results_listing(
        db, scope, exam,
        page=page, page_size=page_size,
        sort_by=sort_by, sort_order=sort_order,
        class_id=class_id, subject_id=subject_id,
        search=search, result_status=result_status,
    )


@router.get("/exam-results/{exam_id}/student/{student_id}", response_model=ExamResultsStudentDetailRead)
def get_exam_results_student_detail(
    exam_id: int,
    student_id: int,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "master")),
):
    """Individual student result with subject-wise breakdown and summary."""
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
        if not repo.student_in_school(db, student_id, scope):
            raise NotFoundError("Student not found")
    elif current_user.role == "parent":
        if not current_user.linked_person_id or not repo.is_parent_of(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view results for your own children")
        scope = current_user.school_id
    elif current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_teaches_student(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view results for students you teach")
        scope = current_user.school_id
    else:
        if not repo.student_in_school(db, student_id, current_user.school_id):
            raise NotFoundError("Student not found")
        scope = current_user.school_id
    
    require_examinations_enabled(db, scope)
    
    from common.models import Examination as ExamModel
    exam = db.query(ExamModel).filter(
        ExamModel.exam_id == exam_id, ExamModel.school_id == scope
    ).first()
    if exam is None:
        raise NotFoundError("Examination not found")
    
    if current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_in_exam(
            db, current_user.linked_person_id, exam_id
        ):
            raise ForbiddenError("You don't teach in this examination")
    
    result = repo.exam_results_student_detail(db, scope, exam, student_id)
    if result is None:
        raise NotFoundError("Student result not found")
    return result


@router.get("/exam-results/student/{student_id}/history", response_model=ExamResultsHistoryRead)
def get_exam_results_history(
    student_id: int,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("parent", "teacher", "admin", "master")),
):
    """Historical examination results for a student across all published exams."""
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
        if not repo.student_in_school(db, student_id, scope):
            raise NotFoundError("Student not found")
    elif current_user.role == "parent":
        if not current_user.linked_person_id or not repo.is_parent_of(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view results for your own children")
        scope = current_user.school_id
    elif current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_teaches_student(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You can only view results for students you teach")
        scope = current_user.school_id
    else:
        if not repo.student_in_school(db, student_id, current_user.school_id):
            raise NotFoundError("Student not found")
        scope = current_user.school_id
    
    require_examinations_enabled(db, scope)
    
    result = repo.exam_results_history(db, scope, student_id)
    if result is None:
        raise NotFoundError("Student not found")
    return result


@router.get("/exam-results/{exam_id}/export")
def export_exam_results(
    exam_id: int,
    format: str = Query(default="csv", pattern="^(csv|excel|pdf)$"),
    class_id: int | None = Query(default=None),
    subject_id: int | None = Query(default=None),
    result_status: str | None = Query(default=None),
    search: str | None = Query(default=None),
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "master")),
):
    """Export examination results as CSV, Excel, or PDF."""
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
    else:
        scope = current_user.school_id
    require_examinations_enabled(db, scope)
    
    from common.models import Examination as ExamModel
    exam = db.query(ExamModel).filter(
        ExamModel.exam_id == exam_id, ExamModel.school_id == scope
    ).first()
    if exam is None:
        raise NotFoundError("Examination not found")
    
    if current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_in_exam(
            db, current_user.linked_person_id, exam_id
        ):
            raise ForbiddenError("You don't teach in this examination")
    
    content = repo.exam_results_export(
        db, scope, exam,
        format=format,
        class_id=class_id,
        subject_id=subject_id,
        result_status=result_status,
        search=search,
    )
    
    from fastapi.responses import Response
    media_types = {
        "csv": "text/csv",
        "excel": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pdf": "application/pdf",
    }
    ext = {"csv": "csv", "excel": "xlsx", "pdf": "pdf"}[format]
    return Response(
        content=content,
        media_type=media_types[format],
        headers={"Content-Disposition": _content_disposition("attachment", exam.name, f"results.{ext}")},
    )


@router.get("/exam-results/{exam_id}/student/{student_id}/report-card", response_class=Response)
def get_exam_results_report_card(
    exam_id: int,
    student_id: int,
    school_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_role("teacher", "admin", "master")),
):
    """Report card as a PDF for printing and downloading.

    The endpoint returns a binary PDF blob (not the ReportCardRead JSON),
    so the frontend can open it in a print window or trigger a download.
    """
    if is_master_like(current_user.role):
        scope = _master_scope(current_user, school_id)
    else:
        scope = current_user.school_id
    require_examinations_enabled(db, scope)

    from common.models import Examination as ExamModel
    exam = db.query(ExamModel).filter(
        ExamModel.exam_id == exam_id, ExamModel.school_id == scope
    ).first()
    if exam is None:
        raise NotFoundError("Examination not found")

    if current_user.role == "teacher":
        if not current_user.linked_person_id or not repo.teacher_in_exam(
            db, current_user.linked_person_id, exam_id
        ):
            raise ForbiddenError("You don't teach in this examination")
        if not repo.teacher_teaches_student(
            db, current_user.linked_person_id, student_id
        ):
            raise ForbiddenError("You don't teach this student")

    pdf_bytes = repo.exam_results_report_card_pdf(db, scope, exam, student_id)
    if pdf_bytes is None:
        raise NotFoundError("Student not found")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": _content_disposition("inline", exam.name, "report-card.pdf")},
    )
