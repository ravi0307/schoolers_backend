"""Accounts: staff salaries and student fees, read as a month grid.

Both sheets are "every active person of the school x the last N months". They
load people and grouped payments separately, streaming both query results;
payments are folded directly into the response rows instead of materializing
several intermediate maps. People with no payments in the window still appear,
with an empty `amounts` map -- the admin needs to see who has not been paid,
which is the whole point of the page.
"""
from datetime import date

from sqlalchemy import func
from sqlalchemy.orm import Session

from common.exceptions import AppError, NotFoundError
from common.models import SchoolClass, Staff, StaffSalary, Student, StudentFee

DEFAULT_MONTHS = 6

# Fee plans, in months. A parent hands over one amount for a period, and the
# period is what gets recorded, so the plan is a length rather than a flag.
# `monthly` is here so the same dialog covers the single-month case instead of
# needing a second code path for "one month at a time".
FEE_PLANS = {
    "monthly": 1,
    "quarterly": 3,
    "half_yearly": 6,
    "yearly": 12,
}

FEE_PLAN_LABELS = {
    "monthly": "Monthly",
    "quarterly": "Quarterly",
    "half_yearly": "Half yearly",
    "yearly": "Yearly",
}


def month_window(count: int = DEFAULT_MONTHS, end: str | None = None) -> list[str]:
    """`count` calendar months ending at `end` ('YYYY-MM'), oldest first.

    `end` defaults to the current month, which is what the admin grid shows on
    first load. Passing it explicitly is what lets the month selector page
    backwards: without an anchor the API could only ever answer "the last six
    months", and there would be no previous page to show.

    The window is computed here rather than in each caller so the API, the
    seed script and the grid columns can never disagree about which six months
    "the last six months" means.
    """
    if end:
        year, month = int(end[:4]), int(end[5:7])
    else:
        today = date.today()
        year, month = today.year, today.month

    months = []
    for _ in range(count):
        months.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(months))


def recent_months(count: int = DEFAULT_MONTHS, today: date | None = None) -> list[str]:
    """The last `count` calendar months ending today, oldest first.

    For 2026-09 with count=6 this is 2026-04 .. 2026-09. Kept as the unanchored
    form the seed script and most tests want; month_window is the general case.
    """
    if today is None:
        return month_window(count)
    return month_window(count, f"{today.year:04d}-{today.month:02d}")


def _amount(value) -> float:
    return float(value) if value is not None else 0.0


def shift_month(month: str, delta: int) -> str:
    """`month` moved by `delta` months, rolling across year boundaries.

    The forward-only twin of the window arithmetic: a deposit needs the months
    *after* its start, and `month_window` only ever answers for the months
    before an end.
    """
    year, mon = int(month[:4]), int(month[5:7])
    index = year * 12 + (mon - 1) + delta
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def plan_months(start: str, plan: str) -> list[str]:
    """The `plan`'s worth of months beginning at `start`, oldest first.

    Forward from the start month, because a deposit pays for the period it is
    handed in for: a quarterly deposit taken in September covers September,
    October and November, not the three months that have already gone. A
    deposit for last term is a correction to one of those months, which the
    grid already does in place.
    """
    if plan not in FEE_PLANS:
        raise AppError(
            f"Unknown fee plan {plan!r}. Use one of: {', '.join(FEE_PLANS)}."
        )
    count = FEE_PLANS[plan]
    return month_window(count, shift_month(start, count - 1))


def split_total(total: float, months: int) -> list[float]:
    """`total` shared over `months` entries that add back up to it exactly.

    Done in whole paise, so the parts never drift from the amount the parent
    actually handed over by a fraction of a rupee. A total that does not divide
    evenly puts the remainder on the FIRST month rather than spreading it
    around: one month carries the odd paise and the rest stay clean round
    figures, which is what a fee register reads like.
    """
    paise = int(round(_amount(total) * 100))
    base, extra = divmod(paise, months)
    return [round((base + (extra if i == 0 else 0)) / 100, 2) for i in range(months)]


def salary_sheet(db: Session, school_id: int, months: list[str]) -> dict:
    staff_query = (
        db.query(Staff)
        .filter(Staff.school_id == school_id, Staff.is_active.is_(True))
        .order_by(Staff.name)
        .yield_per(100)
    )
    rows = []
    rows_by_staff: dict[int, dict] = {}
    for staff in staff_query:
        row = {
            "staff_id": staff.staff_id,
            "staff_name": staff.name,
            "designation": staff.role_title or staff.role,
            "amounts": {},
            "paid_on": {},
            "notes": {},
        }
        rows.append(row)
        rows_by_staff[staff.staff_id] = row

    payments = (
        db.query(
            StaffSalary.staff_id,
            StaffSalary.month,
            func.sum(StaffSalary.amount).label("amount"),
            func.max(StaffSalary.paid_on).label("paid_on"),
            func.max(StaffSalary.note).label("note"),
        )
        .filter(StaffSalary.school_id == school_id, StaffSalary.month.in_(months))
        .group_by(StaffSalary.staff_id, StaffSalary.month)
        .yield_per(100)
    )
    total_paid_paise = 0
    for staff_id, month, amount, paid_on, note in payments:
        total_paid_paise += int(amount * 100)
        row = rows_by_staff.get(staff_id)
        if row is not None:
            row["amounts"][month] = _amount(amount)
            row["paid_on"][month] = paid_on.isoformat() if paid_on else None
            row["notes"][month] = note

    return {
        "months": months,
        "rows": rows,
        "total_paid": total_paid_paise / 100.0,
        # A month is outstanding for a person when nothing was recorded for it.
        "total_outstanding_months": sum(
            len(months) - len(r["amounts"]) for r in rows
        ),
    }


def fee_sheet(db: Session, school_id: int, months: list[str]) -> dict:
    students_query = (
        db.query(Student, SchoolClass)
        .outerjoin(SchoolClass, SchoolClass.class_id == Student.class_id)
        .filter(Student.school_id == school_id, Student.is_active.is_(True))
        .order_by(Student.name)
        .yield_per(100)
    )
    rows = []
    rows_by_student: dict[int, dict] = {}
    for student, klass in students_query:
        row = {
            "student_id": student.student_id,
            "student_name": student.name,
            "admission_no": student.admission_no,
            "class_name": klass.name if klass else None,
            "amounts": {},
            "paid_on": {},
            "notes": {},
        }
        rows.append(row)
        rows_by_student[student.student_id] = row

    payments = (
        db.query(
            StudentFee.student_id,
            StudentFee.month,
            func.sum(StudentFee.amount).label("amount"),
            func.max(StudentFee.paid_on).label("paid_on"),
            func.max(StudentFee.note).label("note"),
        )
        .filter(StudentFee.school_id == school_id, StudentFee.month.in_(months))
        .group_by(StudentFee.student_id, StudentFee.month)
        .yield_per(100)
    )
    total_collected_paise = 0
    for student_id, month, amount, paid_on, note in payments:
        total_collected_paise += int(amount * 100)
        row = rows_by_student.get(student_id)
        if row is not None:
            row["amounts"][month] = _amount(amount)
            row["paid_on"][month] = paid_on.isoformat() if paid_on else None
            row["notes"][month] = note

    return {
        "months": months,
        "rows": rows,
        "total_collected": total_collected_paise / 100.0,
        "outstanding_count": sum(
            1 for r in rows if len(r["amounts"]) < len(months)
        ),
    }


def _owned_staff(db: Session, school_id: int, staff_id: int) -> Staff:
    staff = (
        db.query(Staff)
        .filter(
            Staff.staff_id == staff_id,
            Staff.school_id == school_id,
            Staff.is_active.is_(True),
        )
        .first()
    )
    if not staff:
        # 404 rather than 403: do not confirm that another school's staff
        # record exists. Same reasoning as the transport scoping fix.
        # Inactive staff are rejected for the same reason -- the salary sheet
        # only lists active staff, so a payment against one would be recorded
        # but never shown, which is worse than refusing it.
        raise NotFoundError("Staff not found")
    return staff


def _owned_student(db: Session, school_id: int, student_id: int) -> Student:
    student = (
        db.query(Student)
        .filter(Student.student_id == student_id, Student.school_id == school_id)
        .first()
    )
    if not student:
        raise NotFoundError("Student not found")
    return student


def record_salary(db: Session, school_id: int, data: dict) -> dict:
    """Record (or overwrite) one staff member's salary for one month.

    The unique constraint is on (staff_id, month), so a second payment for the
    same month replaces the first rather than adding a row -- one figure per
    grid cell. school_id is re-asserted on write so a row can never end up
    holding a school that disagrees with the person it pays.
    """
    staff = _owned_staff(db, school_id, data["staff_id"])
    existing = (
        db.query(StaffSalary)
        .filter(StaffSalary.staff_id == staff.staff_id, StaffSalary.month == data["month"])
        .first()
    )
    if existing:
        existing.amount = data["amount"]
        # Breakdown keys are only touched when the payload carries them, so an
        # older caller that knows nothing about payslip detail cannot erase it.
        for key in ("basic_salary", "allowances", "deductions", "gross_salary"):
            if key in data:
                setattr(existing, key, data.get(key))
        # Editing the figure is not a second payment, so the paid date is kept
        # unless one is explicitly sent.
        if data.get("paid_on") is not None:
            existing.paid_on = data["paid_on"]
        # The remark is only touched when the payload actually carries one. A
        # caller correcting a figure who knows nothing about remarks must not
        # delete the sentence explaining it; clearing is explicit (note: null).
        if "note" in data:
            existing.note = data["note"]
        existing.school_id = school_id
        row = existing
    else:
        row = StaffSalary(
            school_id=school_id,
            staff_id=staff.staff_id,
            month=data["month"],
            amount=data["amount"],
            basic_salary=data.get("basic_salary"),
            allowances=data.get("allowances"),
            deductions=data.get("deductions"),
            gross_salary=data.get("gross_salary"),
            # Recording a payment without a date means it was paid today.
            paid_on=data.get("paid_on") or date.today(),
            note=data.get("note"),
        )
        db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "staff_id": row.staff_id,
        "month": row.month,
        "amount": _amount(row.amount),
        "basic_salary": _amount(row.basic_salary) if row.basic_salary is not None else None,
        "allowances": _amount(row.allowances) if row.allowances is not None else None,
        "deductions": _amount(row.deductions) if row.deductions is not None else None,
        "gross_salary": _amount(row.gross_salary) if row.gross_salary is not None else None,
        "paid_on": row.paid_on,
        "note": row.note,
    }



def student_fee_history(db: Session, school_id: int, student_id: int) -> list[dict]:
    """One student's recorded deposits, scoped to the caller's school."""
    student = _owned_student(db, school_id, student_id)
    rows = (
        db.query(StudentFee)
        .filter(StudentFee.school_id == school_id, StudentFee.student_id == student.student_id)
        .order_by(StudentFee.month.desc())
        .all()
    )
    return [
        {
            "student_id": row.student_id,
            "month": row.month,
            "amount": _amount(row.amount),
            "paid_on": row.paid_on,
            "note": row.note,
        }
        for row in rows
    ]

def record_fee(db: Session, school_id: int, data: dict) -> dict:
    """Record (or overwrite) one student's fee for one month."""
    student = _owned_student(db, school_id, data["student_id"])
    existing = (
        db.query(StudentFee)
        .filter(
            StudentFee.student_id == student.student_id,
            StudentFee.month == data["month"],
        )
        .first()
    )
    if existing:
        existing.amount = data["amount"]
        if data.get("paid_on") is not None:
            existing.paid_on = data["paid_on"]
        # As with salaries: a remark survives a correction that says nothing
        # about remarks, and is only cleared when the payload says so.
        if "note" in data:
            existing.note = data["note"]
        existing.school_id = school_id
        row = existing
    else:
        row = StudentFee(
            school_id=school_id,
            student_id=student.student_id,
            month=data["month"],
            amount=data["amount"],
            paid_on=data.get("paid_on") or date.today(),
            note=data.get("note"),
        )
        db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "student_id": row.student_id,
        "month": row.month,
        "amount": _amount(row.amount),
        "paid_on": row.paid_on,
        "note": row.note,
    }


def plan_fee_deposit(db: Session, school_id: int, data: dict) -> dict:
    """What a deposit would write, without writing it.

    The dialog shows this before the admin commits, because a yearly deposit
    touches twelve months of a fee register and "I typed 36,000" does not by
    itself say which twelve. `replaced` is the part that most needs showing: a
    deposit lands on months that may already carry an entry, and overwriting
    one has to be the admin's decision rather than a surprise.
    """
    student = _owned_student(db, school_id, data["student_id"])
    months = plan_months(data["start_month"], data["plan"])
    parts = split_total(data["amount"], len(months))
    taken = {
        row.month
        for row in db.query(StudentFee)
        .filter(
            StudentFee.student_id == student.student_id,
            StudentFee.month.in_(months),
        )
        .all()
    }
    return {
        "student_id": student.student_id,
        "start_month": months[0],
        "plan": data["plan"],
        "total": _amount(data["amount"]),
        "months": [
            {"month": m, "amount": a, "replaced": m in taken}
            for m, a in zip(months, parts)
        ],
        "created": len(months) - len(taken),
        "replaced": len(taken),
    }


def deposit_fee(db: Session, school_id: int, data: dict) -> dict:
    """Record one fee deposit across the months its plan covers.

    A deposit is not a new kind of record: it is the ordinary per-month fee
    row, written once per covered month. That is deliberate. The grid reads a
    month at a time, the outstanding count counts months with no entry, and a
    report has to be able to say what a month cost. Spreading the payment over
    months keeps all three answering correctly without a second code path, and
    leaves the split visible instead of hiding it behind a lump sum.

    Months that already have an entry are replaced, the same as correcting one
    by hand. A month keeps its own remark unless the deposit carries one, so
    recording a yearly payment never silently erases what someone wrote about
    a particular month.
    """
    plan = plan_fee_deposit(db, school_id, data)
    student_id = plan["student_id"]
    # A remark belongs to the payment, so a deposit that carries one writes it
    # to every month it covers. Without one, each month keeps whatever was
    # written about that month already: a yearly payment is a statement about
    # the period, not a licence to erase a sentence about one month inside it.
    note = data["note"] if "note" in data else None
    # One date for the whole deposit: the money moved once, so every covered
    # month shows the day it was actually handed over.
    paid_on = data.get("paid_on") or date.today()

    rows = []
    for entry in plan["months"]:
        existing = (
            db.query(StudentFee)
            .filter(
                StudentFee.student_id == student_id,
                StudentFee.month == entry["month"],
            )
            .first()
        )
        if existing:
            existing.amount = entry["amount"]
            existing.school_id = school_id
            if note:
                existing.note = note
            row = existing
        else:
            row = StudentFee(
                school_id=school_id,
                student_id=student_id,
                month=entry["month"],
                amount=entry["amount"],
                paid_on=paid_on,
                note=note,
            )
            db.add(row)
        rows.append(row)
    db.commit()
    for row in rows:
        db.refresh(row)
    return plan


def delete_salary(db: Session, school_id: int, staff_id: int, month: str) -> None:
    row = (
        db.query(StaffSalary)
        .filter(
            StaffSalary.school_id == school_id,
            StaffSalary.staff_id == staff_id,
            StaffSalary.month == month,
        )
        .first()
    )
    if row:
        db.delete(row)
        db.commit()


def delete_fee(db: Session, school_id: int, student_id: int, month: str) -> None:
    row = (
        db.query(StudentFee)
        .filter(
            StudentFee.school_id == school_id,
            StudentFee.student_id == student_id,
            StudentFee.month == month,
        )
        .first()
    )
    if row:
        db.delete(row)
        db.commit()
