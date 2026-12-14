"""Shared marks policy helpers.

Percentage rounding, grade resolution, and pass/fail derivation live here so
marks entry, results, and reports cannot drift apart. The policy is strictly
configuration-driven: a grade or a pass/fail label is emitted only when the
school has configured the relevant grade band / passing threshold. Nothing
is inferred from a format name or a legacy "Term 1" convention.
"""
from sqlalchemy.orm import Session

from common.models import GradeLevel


PASS = "pass"
FAIL = "fail"


def round_percentage(
    numerator: int | float | None,
    denominator: int | float | None,
) -> float | None:
    """Percentage over the marks that were actually sat, to two decimals.

    ``None`` means there is no valid numerator or denominator (a missing
    score, a missing max, or no scored papers), never a confident zero. An
    explicit zero score with a positive maximum still rounds to ``0.0``.
    """
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return round(numerator / denominator * 100, 2)


def grade_for_percentage(db: Session, scale_id: int | None, percentage: float | None):
    """The pinned scale's band containing ``percentage``, or ``None``.

    Only ``GradeLevel`` rows with both numeric bounds count. No global grade
    thresholds are invented when a scale is absent or incomplete.
    """
    if scale_id is None or percentage is None:
        return None
    levels = (
        db.query(GradeLevel)
        .filter(
            GradeLevel.scale_id == scale_id,
            GradeLevel.min_score.is_not(None),
            GradeLevel.max_score.is_not(None),
        )
        .order_by(GradeLevel.rank)
        .all()
    )
    return next(
        (level for level in levels if level.min_score <= percentage <= level.max_score),
        None,
    )


def grade_view(level: GradeLevel | None) -> dict | None:
    """Read-side grade shape used by marks reads and result views."""
    if level is None:
        return None
    return {"label": level.label, "description": level.description}


def resolve_mark_grade_level(db: Session, exam, mark) -> GradeLevel | None:
    """The configured level for one mark: pinned, then numeric band."""
    if mark.grade_level_id is not None:
        return (
            db.query(GradeLevel)
            .filter(GradeLevel.level_id == mark.grade_level_id)
            .first()
        )
    if (
        mark.assessment_status == "present"
        and mark.score is not None
        and mark.max_marks
        and exam is not None
    ):
        return grade_for_percentage(
            db,
            exam.grade_scale_id,
            round_percentage(mark.score, mark.max_marks),
        )
    return None


def pass_fail_from_level(level: GradeLevel | None) -> str | None:
    """Pass/fail from a configured ``is_passing`` flag only.

    A NULL flag is undecided: absence of configuration must not be read as a
    failure (or a pass).
    """
    if level is None or level.is_passing is None:
        return None
    return PASS if level.is_passing else FAIL


def pass_fail_from_score(score: int | None, passing_marks: int | None) -> str | None:
    """Pass/fail from a configured session threshold only."""
    if score is None or passing_marks is None:
        return None
    return PASS if score >= passing_marks else FAIL


def result_status_for_mark(
    db: Session,
    mark,
    *,
    exam=None,
    session=None,
    level: GradeLevel | None = None,
) -> str | None:
    """Pass/fail for a present mark, or ``None`` when not configured.

    A session's configured ``passing_marks`` wins for numeric marks; grade
    rows use the matched grade level's configured ``is_passing``. Non-present
    assessments keep their distinct ``assessment_status`` and never acquire
    an invented pass/fail label.
    """
    if mark is None or mark.assessment_status != "present":
        return None
    threshold = getattr(session, "passing_marks", None) if session is not None else None
    # A grade-format row has no numeric score. Its pinned grade-level policy
    # must decide; the session threshold applies only to numeric marks.
    if threshold is not None and mark.score is not None:
        return pass_fail_from_score(mark.score, threshold)
    if level is None:
        level = resolve_mark_grade_level(db, exam, mark)
    return pass_fail_from_level(level)
