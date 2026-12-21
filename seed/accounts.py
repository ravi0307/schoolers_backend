"""Idempotent staff salary and student fee fixtures for Teresa Convent School.

Scope: Teresa Convent School only (school_id=4). Writes the two tables the
Accounts module and reports actually use:

    staff_salaries   one row per active staff member per month
    student_fees     one row per active student per month

Coverage (as of 20 Dec 2026):
  * Months: 2025-04 .. 2026-12 (21 months) -- the complete 2025-26 financial
    year plus the 2026-27 year through the current month. Future months are
    never written.
  * Staff: every active Teresa Convent staff member (35: 22 teaching and 13
    non-teaching), paid for every month. Salary rows carry the optional
    payslip breakdown the reports understand:
        gross = basic + allowances
        net (amount) = gross - deductions
  * Students: every active Teresa Convent student (330 across 11 sections),
    with class-based monthly tuition and realistic history:
        history months (2025-04 .. 2026-11): 95% full, 2% part payment, 3% gap
        current month (2026-12):             88% full, 4% part payment, 8% gap
    Part payments are a smaller recorded amount with a remark naming the full
    amount; gaps have no row, so the Accounts grid reports them as unrecorded
    rather than as zero.

Only records the implementation supports are created. There is no expected
fee/salary table, no payment method, no receipt reference and no balance
column, so none of those are fabricated. Existing rows are reused untouched;
re-running is a no-op. Ownership is tracked in a JSON manifest under
seed/manifests/ so cleanup deletes only rows this process created.

CLI (registered in seed/run.py):
    python -m seed.run accounts --dry-run
    ALLOW_ACCOUNTS_SEED=true python -m seed.run accounts
    python -m seed.run accounts --verify
    ALLOW_ACCOUNTS_SEED=true python -m seed.run accounts --cleanup <run_id>
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import sys
import time
import uuid
from pathlib import Path

from sqlalchemy import delete, func
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.models import (  # noqa: E402
    School,
    SchoolClass,
    Staff,
    StaffSalary,
    Student,
    StudentFee,
)
from seed.db import make_engine  # noqa: E402

SCHOOL_NAME = "Teresa convent School"
SCHOOL_ID = 4
SEED = 20261220
RUN_PREFIX = "acc-"
MANIFEST_DIR = ROOT / "seed" / "manifests"

# Fixed "today" for the fixture window. No payment date is after this day.
NOW_DATE = dt.date(2026, 12, 20)
CURRENT_MONTH = "2026-12"
MONTHS = [
    f"{year:04d}-{month:02d}"
    for year, month in (
        (y, m)
        for y in (2025, 2026)
        for m in range(1, 13)
        if (y, m) >= (2025, 4) and (y, m) <= (2026, 12)
    )
]
HISTORY_MONTHS = [month for month in MONTHS if month != CURRENT_MONTH]

# Existing rows in the other schools must survive untouched.
OTHER_SCHOOL_BASELINE = {
    "salaries": {1: 65, 2: 63},
    "fees": {1: 288, 2: 240},
}

TEACHING_KEYWORDS = ("teacher", "tutor")

# Monthly gross salary by role title, in INR. Every role title present in the
# school is listed explicitly so the fixture cannot silently fall back to a
# made-up figure for a new role.
SALARY_GROSS = {
    # Teaching
    "Mathematics Teacher": 52000.0,
    "Science Teacher": 50000.0,
    "English Teacher": 48000.0,
    "Computer Science Teacher": 48000.0,
    "Social Science Teacher": 45000.0,
    "Hindi Teacher": 42000.0,
    "Hindi Literature Teacher": 42000.0,
    "Environmental Science Teacher": 42000.0,
    "Sanskrit Teacher": 40000.0,
    "Physical Education Teacher": 38000.0,
    "Art and Craft Teacher": 36000.0,
    "Music Teacher": 36000.0,
    "Math Tutor": 30000.0,
    "Hindi Tutor": 28000.0,
    # Non-teaching
    "Sub-Admin": 40000.0,
    "Accountant": 38000.0,
    "Library Officer": 30000.0,
    "Maintenance Supervisor": 28000.0,
    "Transport Pilot": 24000.0,
    "Pilot": 24000.0,
    "Lab Assistant": 24000.0,
    "Library Assistant": 22000.0,
    "Receptionist": 22000.0,
    "Transport Assistant": 20000.0,
    "Security Guard": 18000.0,
}

# Monthly tuition by class band, in INR. The amount is the one recorded per
# student per month; no fee-head split exists in the schema.
CLASS_FEE_BANDS = (
    (3, 3200.0),
    (5, 3800.0),
    (8, 4600.0),
    (10, 5800.0),
)

# Deterministic collection mix. History months are mostly settled; the
# current month still has a meaningful set of families yet to pay.
HISTORY_FULL_RATE = 0.95
HISTORY_PARTIAL_RATE = 0.02
CURRENT_FULL_RATE = 0.88
CURRENT_PARTIAL_RATE = 0.04


def log(msg: str) -> None:
    print(f"[accounts-seed] {msg}", flush=True)


def _require_seed_gate(url: str) -> None:
    from common.config import settings
    if (
        os.environ.get("NODE_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or settings.ENV.lower() == "production"
    ):
        raise SystemExit("Refusing: environment reports production.")
    parsed = make_url(url)
    host = parsed.host or "localhost"
    if host not in {"localhost", "127.0.0.1", "::1"}:
        raise SystemExit(f"Refusing: database host {host!r} is not local.")
    if os.environ.get("ALLOW_ACCOUNTS_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_ACCOUNTS_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^acc-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _write_manifest(path: Path, manifest: dict) -> None:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    with path.open("x") as handle:
        handle.write(json.dumps(manifest, indent=2, default=str))


def _update_manifest(path: Path, manifest: dict) -> None:
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temp_path.write_text(json.dumps(manifest, indent=2, default=str))
    temp_path.replace(path)


def _latest_active_manifest() -> dict:
    manifests = []
    for path in MANIFEST_DIR.glob(f"{RUN_PREFIX}*.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not data.get("cleaned_at"):
            manifests.append(data)
    return max(manifests, key=lambda item: item.get("generated_at", ""), default={})


def _normalize_baseline(baseline: dict | None) -> dict:
    baseline = baseline or OTHER_SCHOOL_BASELINE
    return {
        table: {int(school_id): count for school_id, count in baseline.get(table, {}).items()}
        for table in ("salaries", "fees")
    }


def _load_manifest(run_id: str) -> dict:
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found: {path}")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise SystemExit(f"Invalid manifest {path}: {error}")


def is_teaching(title: str | None) -> bool:
    value = (title or "").lower()
    return any(keyword in value for keyword in TEACHING_KEYWORDS)


def class_monthly_fee(class_name: str | None) -> float:
    match = re.search(r"(\d+)", class_name or "")
    number = int(match.group(1)) if match else 1
    for upper, amount in CLASS_FEE_BANDS:
        if number <= upper:
            return amount
    return CLASS_FEE_BANDS[-1][1]


def _validate_school(session, school_name: str) -> School:
    school = session.query(School).filter(School.school_id == SCHOOL_ID).first()
    if school is None:
        raise SystemExit(f"School {SCHOOL_ID} not found")
    if school_name.lower() not in school.name.lower():
        raise SystemExit(
            f"School name mismatch: expected {school_name!r}, found {school.name!r}"
        )
    return school


def _load_roster(session):
    staff_rows = (
        session.query(Staff)
        .filter(Staff.school_id == SCHOOL_ID, Staff.is_active.is_(True))
        .order_by(Staff.staff_id)
        .all()
    )
    if not staff_rows:
        raise SystemExit("No active staff found for the school")
    staff = [
        {
            "staff_id": row.staff_id,
            "name": row.name,
            "title": row.role_title or row.role or "Staff",
            "teaching": is_teaching(row.role_title or row.role),
        }
        for row in staff_rows
    ]
    missing_titles = sorted({s["title"] for s in staff if s["title"] not in SALARY_GROSS})
    if missing_titles:
        raise SystemExit(
            "No salary band configured for staff role(s): " + ", ".join(missing_titles)
        )

    student_rows = (
        session.query(Student, SchoolClass)
        .outerjoin(SchoolClass, SchoolClass.class_id == Student.class_id)
        .filter(Student.school_id == SCHOOL_ID, Student.is_active.is_(True))
        .order_by(Student.student_id)
        .all()
    )
    if not student_rows:
        raise SystemExit("No active students found for the school")
    students = [
        {
            "student_id": student.student_id,
            "name": student.name,
            "admission_no": student.admission_no,
            "class_name": klass.name if klass else None,
            "monthly_fee": class_monthly_fee(klass.name if klass else None),
        }
        for student, klass in student_rows
    ]
    return staff, students


def _salary_paid_on(month: str) -> dt.date:
    year, mon = int(month[:4]), int(month[5:7])
    # Current month is paid a couple of days before the fixed "today"; every
    # completed month keeps the school's normal 28th payday.
    day = 18 if month == CURRENT_MONTH else 28
    return dt.date(year, mon, day)


def _salary_row(staff: dict, month: str) -> dict:
    gross = SALARY_GROSS[staff["title"]]
    basic = round(gross * 0.60, 2)
    allowances = round(gross - basic, 2)
    deductions = round(gross * 0.12, 2)
    net = round(gross - deductions, 2)
    return {
        "school_id": SCHOOL_ID,
        "staff_id": staff["staff_id"],
        "month": month,
        "amount": net,
        "basic_salary": basic,
        "allowances": allowances,
        "deductions": deductions,
        "gross_salary": gross,
        "paid_on": _salary_paid_on(month),
        "note": f"Monthly salary {month}",
    }


def build_plan(session, school_name: str = SCHOOL_NAME) -> dict:
    """Build the deterministic salary and fee plan (no writes)."""
    _validate_school(session, school_name)
    staff, students = _load_roster(session)

    salaries: list[dict] = []
    for member in staff:
        for month in MONTHS:
            salaries.append(_salary_row(member, month))

    rng = random.Random(SEED + 101)
    fees: list[dict] = []
    for student in students:
        base = student["monthly_fee"]
        for month in MONTHS:
            current = month == CURRENT_MONTH
            full_rate = CURRENT_FULL_RATE if current else HISTORY_FULL_RATE
            partial_rate = CURRENT_PARTIAL_RATE if current else HISTORY_PARTIAL_RATE
            roll = rng.random()
            if roll >= full_rate + partial_rate:
                continue  # unrecorded gap
            if roll < full_rate:
                amount = base
                note = f"Tuition fee {month}"
            else:
                factor = rng.uniform(0.4, 0.8)
                amount = max(500.0, round(base * factor / 50.0) * 50.0)
                if amount >= base:
                    amount = round(base * 0.5 / 50.0) * 50.0
                note = f"Part payment of Rs {int(base)} for {month}"
            year, mon = int(month[:4]), int(month[5:7])
            day = rng.randint(1, 18 if current else 15)
            fees.append(
                {
                    "school_id": SCHOOL_ID,
                    "student_id": student["student_id"],
                    "month": month,
                    "amount": amount,
                    "paid_on": dt.date(year, mon, day),
                    "note": note,
                    "partial": amount < base,
                    "current": current,
                }
            )

    return {
        "school_name": school_name,
        "months": list(MONTHS),
        "current_month": CURRENT_MONTH,
        "staff": staff,
        "students": students,
        "salaries": salaries,
        "fees": fees,
    }


def _summarize_plan(plan: dict) -> dict:
    staff = plan["staff"]
    salaries = plan["salaries"]
    fees = plan["fees"]
    teaching = [s for s in staff if s["teaching"]]
    non_teaching = [s for s in staff if not s["teaching"]]

    salary_by_month: dict[str, dict] = {}
    for row in salaries:
        bucket = salary_by_month.setdefault(
            row["month"], {"count": 0, "amount": 0.0, "teaching": 0, "non_teaching": 0}
        )
        bucket["count"] += 1
        bucket["amount"] = round(bucket["amount"] + row["amount"], 2)
        if next(s["teaching"] for s in staff if s["staff_id"] == row["staff_id"]):
            bucket["teaching"] += 1
        else:
            bucket["non_teaching"] += 1

    fee_by_month: dict[str, dict] = {}
    for row in fees:
        bucket = fee_by_month.setdefault(
            row["month"], {"count": 0, "amount": 0.0, "partial": 0, "gap": 0}
        )
        bucket["count"] += 1
        bucket["amount"] = round(bucket["amount"] + row["amount"], 2)
        if row["partial"]:
            bucket["partial"] += 1

    for month in MONTHS:
        bucket = fee_by_month.setdefault(
            month, {"count": 0, "amount": 0.0, "partial": 0, "gap": 0}
        )
        bucket["gap"] = len(plan["students"]) - bucket["count"]

    fee_keys = {(row["student_id"], row["month"]) for row in fees}
    per_student = {
        student["student_id"]: sum(
            1 for month in MONTHS if (student["student_id"], month) in fee_keys
        )
        for student in plan["students"]
    }

    return {
        "months": len(MONTHS),
        "month_range": f"{MONTHS[0]}..{MONTHS[-1]}",
        "current_month": CURRENT_MONTH,
        "staff": {
            "active": len(staff),
            "teaching": len(teaching),
            "non_teaching": len(non_teaching),
            "months_per_staff": len(MONTHS),
        },
        "students": {
            "active": len(plan["students"]),
            "months": len(MONTHS),
            "min_entries": min(per_student.values()) if per_student else 0,
            "max_entries": max(per_student.values()) if per_student else 0,
        },
        "salaries": {
            "rows": len(salaries),
            "total": round(sum(row["amount"] for row in salaries), 2),
            "by_month": salary_by_month,
        },
        "fees": {
            "rows": len(fees),
            "total": round(sum(row["amount"] for row in fees), 2),
            "history_rows": sum(1 for row in fees if not row["current"]),
            "current_rows": sum(1 for row in fees if row["current"]),
            "partials": sum(1 for row in fees if row["partial"]),
            "by_month": fee_by_month,
        },
    }


def _counts(session) -> dict:
    salary_rows = (
        session.query(StaffSalary.school_id, func.count(StaffSalary.salary_id))
        .group_by(StaffSalary.school_id)
        .all()
    )
    fee_rows = (
        session.query(StudentFee.school_id, func.count(StudentFee.fee_id))
        .group_by(StudentFee.school_id)
        .all()
    )
    return {
        "salaries": {int(school_id): int(count) for school_id, count in salary_rows},
        "fees": {int(school_id): int(count) for school_id, count in fee_rows},
    }


def _existing_keys(session):
    salary_keys = {
        (row.staff_id, row.month)
        for row in session.query(StaffSalary.staff_id, StaffSalary.month)
        .filter(StaffSalary.school_id == SCHOOL_ID)
        .all()
    }
    fee_keys = {
        (row.student_id, row.month)
        for row in session.query(StudentFee.student_id, StudentFee.month)
        .filter(StudentFee.school_id == SCHOOL_ID)
        .all()
    }
    return salary_keys, fee_keys


def run(
    dry_run: bool = False,
    school_name: str = SCHOOL_NAME,
    database_url: str | None = None,
) -> dict | None:
    start = time.time()
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    if not dry_run:
        _require_seed_gate(url)

    engine = make_engine(url)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    session = Session()
    try:
        plan = build_plan(session, school_name)
        summary = _summarize_plan(plan)
        log(
            f"Plan: {summary['staff']['active']} active staff "
            f"({summary['staff']['teaching']} teaching + "
            f"{summary['staff']['non_teaching']} non-teaching), "
            f"{summary['students']['active']} active students, "
            f"{summary['months']} months ({summary['month_range']})"
        )
        log(
            f"  salaries: {summary['salaries']['rows']} rows, "
            f"total Rs {summary['salaries']['total']:,.2f}"
        )
        log(
            f"  fees:     {summary['fees']['rows']} rows "
            f"({summary['fees']['history_rows']} history + "
            f"{summary['fees']['current_rows']} current), "
            f"{summary['fees']['partials']} part payments, "
            f"total Rs {summary['fees']['total']:,.2f}"
        )
        log(
            f"  current month {CURRENT_MONTH}: salary Rs "
            f"{summary['salaries']['by_month'][CURRENT_MONTH]['amount']:,.2f}; "
            f"fees Rs {summary['fees']['by_month'][CURRENT_MONTH]['amount']:,.2f} "
            f"from {summary['fees']['by_month'][CURRENT_MONTH]['count']} students"
        )

        if dry_run:
            for row in plan["salaries"][:3]:
                log(
                    f"  sample salary: {row['month']} staff {row['staff_id']} "
                    f"gross={row['gross_salary']:.0f} net={row['amount']:.0f} "
                    f"paid_on={row['paid_on']}"
                )
            for row in plan["fees"][:3]:
                log(
                    f"  sample fee:    {row['month']} student {row['student_id']} "
                    f"amount={row['amount']:.0f} paid_on={row['paid_on']} "
                    f"{row['note']}"
                )
            log("Dry run only; nothing was written.")
            return None

        baseline = _counts(session)
        salary_keys, fee_keys = _existing_keys(session)

        new_salaries: list[StaffSalary] = []
        reused_salaries = 0
        for row in plan["salaries"]:
            key = (row["staff_id"], row["month"])
            if key in salary_keys:
                reused_salaries += 1
                continue
            new_salaries.append(
                StaffSalary(
                    school_id=row["school_id"],
                    staff_id=row["staff_id"],
                    month=row["month"],
                    amount=row["amount"],
                    basic_salary=row["basic_salary"],
                    allowances=row["allowances"],
                    deductions=row["deductions"],
                    gross_salary=row["gross_salary"],
                    paid_on=row["paid_on"],
                    note=row["note"],
                )
            )

        new_fees: list[StudentFee] = []
        reused_fees = 0
        for row in plan["fees"]:
            key = (row["student_id"], row["month"])
            if key in fee_keys:
                reused_fees += 1
                continue
            new_fees.append(
                StudentFee(
                    school_id=row["school_id"],
                    student_id=row["student_id"],
                    month=row["month"],
                    amount=row["amount"],
                    paid_on=row["paid_on"],
                    note=row["note"],
                )
            )

        try:
            if new_salaries:
                session.add_all(new_salaries)
            if new_fees:
                session.add_all(new_fees)
            session.flush()
            created_salary_ids = [row.salary_id for row in new_salaries]
            created_fee_ids = [row.fee_id for row in new_fees]
        except Exception as error:  # noqa: BLE001 - surface and roll back cleanly
            session.rollback()
            log(f"FAILED: {type(error).__name__}: {error}")
            raise

        after = _counts(session)

        run_id = f"{RUN_PREFIX}{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:10]}"
        manifest = {
            "run_id": run_id,
            "school_id": SCHOOL_ID,
            "school_name": school_name,
            "seed": SEED,
            "generated_at": dt.datetime.now(dt.timezone.utc)
            .replace(tzinfo=None)
            .isoformat(timespec="seconds"),
            "months": list(MONTHS),
            "current_month": CURRENT_MONTH,
            "baseline": baseline,
            "planned": summary,
            "created": {
                "salary_ids": created_salary_ids,
                "fee_ids": created_fee_ids,
                "salaries": len(created_salary_ids),
                "fees": len(created_fee_ids),
            },
            "reused": {
                "salaries": reused_salaries,
                "fees": reused_fees,
            },
            "failed": [],
            "summary": {
                "created_salaries": len(created_salary_ids),
                "created_fees": len(created_fee_ids),
                "reused_salaries": reused_salaries,
                "reused_fees": reused_fees,
                "school4_salaries_after": after["salaries"].get(SCHOOL_ID, 0),
                "school4_fees_after": after["fees"].get(SCHOOL_ID, 0),
            },
        }
        path = manifest_path(run_id)
        _write_manifest(path, manifest)
        session.commit()
        log(
            f"Run {run_id}: created salaries={len(created_salary_ids)}, "
            f"fees={len(created_fee_ids)}; reused salaries={reused_salaries}, "
            f"fees={reused_fees}; school4 salaries_after="
            f"{after['salaries'].get(SCHOOL_ID, 0)}, fees_after="
            f"{after['fees'].get(SCHOOL_ID, 0)}"
        )
        log(f"Manifest: {path}")
        log(
            "Cleanup: ALLOW_ACCOUNTS_SEED=true python -m seed.run accounts "
            f"--cleanup {run_id}"
        )
        log(f"done in {time.time() - start:.2f}s")
        return manifest
    finally:
        session.close()


def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    """Verify the seeded salary and fee state against the deterministic plan."""
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    engine = make_engine(url)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    session = Session()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, bool(ok), detail))

    try:
        plan = build_plan(session, school_name)
        summary = _summarize_plan(plan)
        log(
            f"Expected plan: {summary['salaries']['rows']} salary rows, "
            f"{summary['fees']['rows']} fee rows over {summary['months']} months"
        )

        counts = _counts(session)
        salary_by_key = {
            (row.staff_id, row.month): row
            for row in session.query(StaffSalary)
            .filter(StaffSalary.school_id == SCHOOL_ID)
            .all()
        }
        fee_by_key = {
            (row.student_id, row.month): row
            for row in session.query(StudentFee)
            .filter(StudentFee.school_id == SCHOOL_ID)
            .all()
        }

        check(
            "school 4 salary count equals plan",
            len(salary_by_key) == summary["salaries"]["rows"],
            f"db={len(salary_by_key)} plan={summary['salaries']['rows']}",
        )
        check(
            "school 4 fee count equals plan",
            len(fee_by_key) == summary["fees"]["rows"],
            f"db={len(fee_by_key)} plan={summary['fees']['rows']}",
        )

        # Other schools must remain exactly as they were.
        baseline = _normalize_baseline(_latest_active_manifest().get("baseline"))
        other_ok = all(
            counts[table].get(school_id, 0) == baseline.get(table, {}).get(school_id, 0)
            for table in ("salaries", "fees")
            for school_id in (1, 2)
        )
        check(
            "other schools' salaries/fees untouched",
            other_ok,
            f"salaries={counts['salaries']} fees={counts['fees']}",
        )

        # Planned rows must exist and match the planned values.
        missing_salary = missing_fee = 0
        salary_mismatch = fee_mismatch = 0
        for row in plan["salaries"]:
            actual = salary_by_key.get((row["staff_id"], row["month"]))
            if actual is None:
                missing_salary += 1
                continue
            if (
                actual.school_id != SCHOOL_ID
                or float(actual.amount) != row["amount"]
                or float(actual.basic_salary or 0) != row["basic_salary"]
                or float(actual.allowances or 0) != row["allowances"]
                or float(actual.deductions or 0) != row["deductions"]
                or float(actual.gross_salary or 0) != row["gross_salary"]
                or actual.paid_on != row["paid_on"]
                or actual.note != row["note"]
            ):
                salary_mismatch += 1
        for row in plan["fees"]:
            actual = fee_by_key.get((row["student_id"], row["month"]))
            if actual is None:
                missing_fee += 1
                continue
            if (
                actual.school_id != SCHOOL_ID
                or float(actual.amount) != row["amount"]
                or actual.paid_on != row["paid_on"]
                or actual.note != row["note"]
            ):
                fee_mismatch += 1
        check("no planned salary missing", missing_salary == 0, f"missing={missing_salary}")
        check("no planned fee missing", missing_fee == 0, f"missing={missing_fee}")
        check(
            "salary rows match plan",
            salary_mismatch == 0,
            f"mismatched={salary_mismatch}",
        )
        check("fee rows match plan", fee_mismatch == 0, f"mismatched={fee_mismatch}")

        # Teaching + non-teaching coverage: every active staff member is paid
        # for every month in the window.
        active_staff = plan["staff"]
        teaching_ids = {s["staff_id"] for s in active_staff if s["teaching"]}
        non_teaching_ids = {s["staff_id"] for s in active_staff if not s["teaching"]}
        salary_counts_by_staff = dict(
            session.query(StaffSalary.staff_id, func.count(StaffSalary.salary_id))
            .filter(StaffSalary.school_id == SCHOOL_ID)
            .group_by(StaffSalary.staff_id)
            .all()
        )
        teaching_full = all(
            salary_counts_by_staff.get(staff_id) == len(MONTHS)
            for staff_id in teaching_ids
        )
        non_teaching_full = all(
            salary_counts_by_staff.get(staff_id) == len(MONTHS)
            for staff_id in non_teaching_ids
        )
        check(
            "all teaching staff paid every month",
            teaching_full and len(teaching_ids) == summary["staff"]["teaching"],
            f"teaching={len(teaching_ids)} months={len(MONTHS)}",
        )
        check(
            "all non-teaching staff paid every month",
            non_teaching_full and len(non_teaching_ids) == summary["staff"]["non_teaching"],
            f"non_teaching={len(non_teaching_ids)} months={len(MONTHS)}",
        )
        current_salary_count = sum(
            1 for (_, month) in salary_by_key if month == CURRENT_MONTH
        )
        check(
            "current month salary paid for every active staff member",
            current_salary_count == len(active_staff),
            f"db={current_salary_count} expected={len(active_staff)}",
        )

        # Salary arithmetic and payment dates.
        breakdown_bad = 0
        future_bad = 0
        for row in salary_by_key.values():
            if (
                row.basic_salary is None
                or row.allowances is None
                or row.deductions is None
                or row.gross_salary is None
                or round(float(row.basic_salary) + float(row.allowances), 2)
                != round(float(row.gross_salary), 2)
                or round(float(row.gross_salary) - float(row.deductions), 2)
                != round(float(row.amount), 2)
            ):
                breakdown_bad += 1
            if row.paid_on is None or row.paid_on > NOW_DATE:
                future_bad += 1
        check("salary breakdown arithmetic consistent", breakdown_bad == 0, f"bad={breakdown_bad}")
        check("no future salary payment dates", future_bad == 0, f"bad={future_bad}")

        fee_future_bad = sum(
            1
            for row in fee_by_key.values()
            if row.paid_on is None or row.paid_on > NOW_DATE
        )
        fee_amount_bad = sum(
            1
            for row in fee_by_key.values()
            if row.amount is None or float(row.amount) <= 0
        )
        check("no future fee payment dates", fee_future_bad == 0, f"bad={fee_future_bad}")
        check("all fee amounts positive", fee_amount_bad == 0, f"bad={fee_amount_bad}")

        # Fee coverage: current month present, history present for every
        # student, and each student has a real multi-month history.
        current_fee_count = sum(1 for (_, month) in fee_by_key if month == CURRENT_MONTH)
        history_fee_count = sum(1 for (_, month) in fee_by_key if month != CURRENT_MONTH)
        expected_current = summary["fees"]["by_month"][CURRENT_MONTH]["count"]
        expected_history = summary["fees"]["history_rows"]
        check(
            "current month student fees match plan",
            current_fee_count == expected_current,
            f"db={current_fee_count} expected={expected_current}",
        )
        check(
            "history student fees match plan",
            history_fee_count == expected_history,
            f"db={history_fee_count} expected={expected_history}",
        )

        student_ids = {s["student_id"] for s in plan["students"]}
        fee_counts_by_student = dict(
            session.query(StudentFee.student_id, func.count(StudentFee.fee_id))
            .filter(StudentFee.school_id == SCHOOL_ID)
            .group_by(StudentFee.student_id)
            .all()
        )
        min_entries = min(
            (fee_counts_by_student.get(student_id, 0) for student_id in student_ids),
            default=0,
        )
        all_students_have_history = all(
            fee_counts_by_student.get(student_id, 0) >= 12
            for student_id in student_ids
        )
        check(
            "every active student has 12+ fee history entries",
            all_students_have_history,
            f"min_entries={min_entries} students={len(student_ids)}",
        )

        # No unexpected rows on other schools and no orphaned person ids.
        active_staff_ids = {s["staff_id"] for s in active_staff}
        extra_salary_staff = {
            staff_id for (staff_id, _) in salary_by_key if staff_id not in active_staff_ids
        }
        extra_fee_students = {
            student_id for (student_id, _) in fee_by_key if student_id not in student_ids
        }
        check(
            "all school 4 salary rows belong to active staff",
            not extra_salary_staff,
            f"unexpected={len(extra_salary_staff)}",
        )
        check(
            "all school 4 fee rows belong to active students",
            not extra_fee_students,
            f"unexpected={len(extra_fee_students)}",
        )

        for name, ok, detail in checks:
            marker = "PASS" if ok else "FAIL"
            log(f"  [{marker}] {name}" + (f" ({detail})" if detail else ""))

        actual_salary_total = round(
            sum(float(row.amount) for row in salary_by_key.values()), 2
        )
        actual_fee_total = round(
            sum(float(row.amount) for row in fee_by_key.values()), 2
        )
        log(
            f"Actual totals: salaries Rs {actual_salary_total:,.2f} "
            f"({len(salary_by_key)} rows); fees Rs {actual_fee_total:,.2f} "
            f"({len(fee_by_key)} rows; {current_fee_count} current, "
            f"{history_fee_count} history)"
        )
        return all(ok for _, ok, _ in checks)
    finally:
        session.close()


def cleanup(run_id: str, database_url: str | None = None) -> dict:
    """Delete only rows recorded in one run manifest."""
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings
        url = settings.DATABASE_URL
    _require_seed_gate(url)
    manifest = _load_manifest(run_id)
    salary_ids = [
        int(value) for value in manifest.get("created", {}).get("salary_ids", [])
    ]
    fee_ids = [int(value) for value in manifest.get("created", {}).get("fee_ids", [])]

    engine = make_engine(url)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    session = Session()
    try:
        deleted_salaries = 0
        deleted_fees = 0
        for start in range(0, len(salary_ids), 1000):
            chunk = salary_ids[start:start + 1000]
            result = session.execute(
                delete(StaffSalary).where(
                    StaffSalary.salary_id.in_(chunk),
                    StaffSalary.school_id == manifest.get("school_id", SCHOOL_ID),
                )
            )
            deleted_salaries += result.rowcount or 0
        for start in range(0, len(fee_ids), 1000):
            chunk = fee_ids[start:start + 1000]
            result = session.execute(
                delete(StudentFee).where(
                    StudentFee.fee_id.in_(chunk),
                    StudentFee.school_id == manifest.get("school_id", SCHOOL_ID),
                )
            )
            deleted_fees += result.rowcount or 0
        session.commit()
        after = _counts(session)

        manifest["cleaned_at"] = (
            dt.datetime.now(dt.timezone.utc)
            .replace(tzinfo=None)
            .isoformat(timespec="seconds")
        )
        manifest["cleanup_summary"] = {
            "deleted_salaries": deleted_salaries,
            "deleted_fees": deleted_fees,
            "school4_salaries_after": after["salaries"].get(SCHOOL_ID, 0),
            "school4_fees_after": after["fees"].get(SCHOOL_ID, 0),
        }
        _update_manifest(manifest_path(run_id), manifest)
        log(
            f"Cleanup {run_id}: deleted_salaries={deleted_salaries}, "
            f"deleted_fees={deleted_fees}, school4_salaries_after="
            f"{after['salaries'].get(SCHOOL_ID, 0)}, school4_fees_after="
            f"{after['fees'].get(SCHOOL_ID, 0)}"
        )
        return manifest
    finally:
        session.close()


if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--verify" in argv:
        raise SystemExit(0 if verify() else 1)
    if "--cleanup" in argv:
        index = argv.index("--cleanup")
        raise SystemExit(cleanup(argv[index + 1]))
    run(dry_run="--dry-run" in argv)
