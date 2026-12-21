"""Idempotent 2026-2027 school holiday calendar for Teresa Convent School.

Adds a curated Indian school holiday calendar for calendar years 2026 and 2027
on top of the school's existing holiday rows.  Existing holidays are never
updated or removed: if a planned date is already taken the seed leaves it alone
and records it in the run manifest.  Writes go through the same validation and
repository path as `POST /holidays` (`HolidayCreate` +
`academics_repo.create_holiday_range`).

CLI (registered in seed/run.py):
    python -m seed.run holidays --school "Teresa convent School" --dry-run
    ALLOW_HOLIDAY_SEED=true python -m seed.run holidays --school "Teresa convent School"
    python -m seed.run holidays --school "Teresa convent School" --verify
    ALLOW_HOLIDAY_SEED=true python -m seed.run holidays --cleanup <run_id>

Ownership is tracked in a JSON manifest under seed/manifests/ so cleanup only
removes rows created by that run.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.exceptions import ConflictError  # noqa: E402
from common.holidays import expand_holiday_range  # noqa: E402
from common.models import Holiday, School  # noqa: E402
from services.academics_service import repository as academics_repo  # noqa: E402
from services.academics_service.schemas import (  # noqa: E402
    HOLIDAY_CATEGORIES,
    HolidayCreate,
)

SCHOOL_NAME = "Teresa convent School"
TARGET_YEARS = (2026, 2027)
DATE_START = dt.date(2026, 1, 1)
DATE_END = dt.date(2027, 12, 31)
SEED_DESCRIPTION = "Seeded 2026-2027 holiday calendar"
MANIFEST_DIR = ROOT / "seed" / "manifests"

# Curated Indian school calendar for 2026 and 2027.  National and religious
# holidays sit alongside school vacations; dates already occupied by the
# school's existing holidays are skipped automatically at run time.  Exam
# sessions (Feb 2026, Oct 2026, Dec 2026, Mar 2027) are deliberately avoided.
# Each entry is (occasion, start_date, end_date_or_None, category).
HOLIDAY_SPECS = [
    # ---- 2026 ----
    ("Makar Sankranti / Pongal", dt.date(2026, 1, 14), None, "religious"),
    ("Maha Shivaratri", dt.date(2026, 2, 15), None, "religious"),
    ("Eid-ul-Fitr", dt.date(2026, 3, 21), None, "religious"),
    ("Ram Navami", dt.date(2026, 3, 26), None, "religious"),
    ("Good Friday", dt.date(2026, 4, 3), None, "religious"),
    ("Dr. B. R. Ambedkar Jayanti", dt.date(2026, 4, 14), None, "national"),
    ("Labour Day", dt.date(2026, 5, 1), None, "national"),
    ("Summer Vacation", dt.date(2026, 5, 16), dt.date(2026, 6, 14), "vacation"),
    ("Independence Day", dt.date(2026, 8, 15), None, "national"),
    ("Raksha Bandhan", dt.date(2026, 8, 28), None, "religious"),
    ("Krishna Janmashtami", dt.date(2026, 9, 4), None, "religious"),
    ("Ganesh Chaturthi", dt.date(2026, 9, 14), None, "religious"),
    ("Dussehra", dt.date(2026, 10, 20), None, "religious"),
    ("Diwali Balipratipada", dt.date(2026, 11, 10), None, "religious"),
    ("Guru Nanak Jayanti", dt.date(2026, 11, 24), None, "religious"),
    ("Winter Break", dt.date(2026, 12, 26), dt.date(2027, 1, 2), "vacation"),
    # ---- 2027 ----
    ("Makar Sankranti / Pongal", dt.date(2027, 1, 14), None, "religious"),
    ("Holi (Dhulandi)", dt.date(2027, 3, 22), None, "religious"),
    ("Spring Break", dt.date(2027, 3, 23), dt.date(2027, 3, 25), "vacation"),
    ("Good Friday", dt.date(2027, 3, 26), None, "religious"),
    ("Dr. B. R. Ambedkar Jayanti", dt.date(2027, 4, 14), None, "national"),
    ("Labour Day", dt.date(2027, 5, 1), None, "national"),
    ("Summer Vacation", dt.date(2027, 5, 17), dt.date(2027, 6, 13), "vacation"),
    ("Independence Day", dt.date(2027, 8, 15), None, "national"),
    ("Gandhi Jayanti", dt.date(2027, 10, 2), None, "national"),
    ("Dussehra", dt.date(2027, 10, 9), None, "religious"),
    ("Diwali", dt.date(2027, 10, 29), None, "religious"),
    ("Diwali Balipratipada", dt.date(2027, 10, 31), None, "religious"),
    ("Guru Nanak Jayanti", dt.date(2027, 11, 14), None, "religious"),
    ("Christmas", dt.date(2027, 12, 25), None, "religious"),
    ("Winter Break", dt.date(2027, 12, 27), dt.date(2027, 12, 31), "vacation"),
]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[holiday-seed] {msg}", flush=True)


def _require_seed_gate() -> None:
    from common.config import settings
    if (
        os.environ.get("NODE_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or settings.ENV.lower() == "production"
    ):
        raise SystemExit("Refusing: environment reports production.")
    if os.environ.get("ALLOW_HOLIDAY_SEED") != "true":
        raise SystemExit(
            "Refusing to write. Set ALLOW_HOLIDAY_SEED=true to confirm this "
            "local/development seed run."
        )


def manifest_path(run_id: str) -> Path:
    if not re.match(r"^hd-[A-Za-z0-9-]+$", run_id or ""):
        raise SystemExit(f"Invalid run_id: {run_id!r}")
    return MANIFEST_DIR / f"{run_id}.json"


def _new_run_id(school_id: int, stamp: dt.datetime) -> str:
    digest = hashlib.sha256(
        f"{school_id}:{stamp.isoformat()}:{os.getpid()}".encode()
    ).hexdigest()[:6]
    return f"hd-{stamp.strftime('%Y%m%d-%H%M%S')}-{digest}"


def _make_engine(url: str):
    parsed = make_url(url)
    if parsed.get_backend_name() == "postgresql":
        query = dict(parsed.query)
        options = query.get("options", "").strip()
        if "timezone=" not in options:
            options = f"{options} -c timezone=UTC".strip()
        query["options"] = options
        parsed = parsed.set(query=query)
    return create_engine(parsed, pool_pre_ping=True, future=True)


def _resolve_school(db, school_name: str) -> School:
    school = (
        db.query(School)
        .filter(School.name == school_name, School.is_active.is_(True))
        .order_by(School.school_id)
        .first()
    )
    if school is None:
        raise SystemExit(f"Active school not found: {school_name!r}")
    return school


def _expand_specs() -> list[dict]:
    """Expand HOLIDAY_SPECS into one entry per date, validating each spec."""
    days: list[dict] = []
    seen: dict[dt.date, str] = {}
    for occasion, start, end, category in HOLIDAY_SPECS:
        if category not in HOLIDAY_CATEGORIES:
            raise SystemExit(f"Unknown holiday category {category!r} for {occasion!r}")
        if start < DATE_START or (end or start) > DATE_END:
            raise SystemExit(
                f"Holiday {occasion!r} ({start}..{end or start}) falls outside "
                f"{DATE_START}..{DATE_END}"
            )
        try:
            HolidayCreate(
                occasion=occasion,
                holiday_date=start,
                end_date=end,
                category=category,
                description=SEED_DESCRIPTION,
            )
        except ValidationError as error:
            raise SystemExit(f"Invalid holiday spec {occasion!r}: {error}") from error
        for day in expand_holiday_range(start, end):
            if day in seen:
                raise SystemExit(
                    f"Duplicate planned date {day}: {seen[day]!r} and {occasion!r}"
                )
            seen[day] = occasion
            days.append(
                {
                    "occasion": occasion,
                    "holiday_date": day,
                    "category": category,
                    "description": SEED_DESCRIPTION,
                }
            )
    days.sort(key=lambda row: row["holiday_date"])
    return days


def _plan(existing_by_date: dict[dt.date, Holiday]) -> dict:
    """Split the curated calendar into new dates, already-seeded dates and
    dates owned by existing holidays the seed must not touch."""
    planned_days = _expand_specs()
    new_days: list[dict] = []
    already_seeded: list[dict] = []
    skipped_existing: list[dict] = []

    for day in planned_days:
        date = day["holiday_date"]
        existing = existing_by_date.get(date)
        if existing is None:
            new_days.append(day)
            continue
        matches_seed = (
            existing.description == SEED_DESCRIPTION
            and existing.occasion == day["occasion"]
            and (existing.category or "other") == day["category"]
        )
        if matches_seed:
            already_seeded.append(
                {
                    "holiday_id": existing.holiday_id,
                    "holiday_date": date.isoformat(),
                    "occasion": existing.occasion,
                    "category": existing.category,
                    "description": existing.description,
                }
            )
            continue
        reason = (
            "existing seeded row differs"
            if existing.description == SEED_DESCRIPTION
            else "date already has a non-seed holiday"
        )
        skipped_existing.append(
            {
                "holiday_date": date.isoformat(),
                "planned_occasion": day["occasion"],
                "existing_holiday_id": existing.holiday_id,
                "existing_occasion": existing.occasion,
                "existing_category": existing.category,
                "existing_description": existing.description,
                "reason": reason,
            }
        )

    runs: list[dict] = []
    for day in new_days:
        previous = runs[-1] if runs else None
        if (
            previous is not None
            and previous["occasion"] == day["occasion"]
            and previous["category"] == day["category"]
            and day["holiday_date"] == previous["end"] + dt.timedelta(days=1)
        ):
            previous["end"] = day["holiday_date"]
            previous["days"].append(day)
        else:
            runs.append(
                {
                    "occasion": day["occasion"],
                    "category": day["category"],
                    "description": day["description"],
                    "start": day["holiday_date"],
                    "end": day["holiday_date"],
                    "days": [day],
                }
            )

    return {
        "planned_days": planned_days,
        "new_days": new_days,
        "runs": runs,
        "already_seeded": already_seeded,
        "skipped_existing": skipped_existing,
    }


def _snapshot_holiday(row: Holiday) -> dict:
    return {
        "holiday_id": row.holiday_id,
        "school_id": row.school_id,
        "occasion": row.occasion,
        "holiday_date": row.holiday_date.isoformat(),
        "category": row.category,
        "description": row.description,
    }


def _log_plan(school: School, plan: dict) -> None:
    category_counts = Counter(day["category"] for day in plan["new_days"])
    year_counts = Counter(day["holiday_date"].year for day in plan["new_days"])
    log(f"School: {school.name} (school_id={school.school_id})")
    log(
        f"Target years: {TARGET_YEARS[0]}-{TARGET_YEARS[1]} "
        f"({DATE_START}..{DATE_END}), specs={len(HOLIDAY_SPECS)}, "
        f"planned_days={len(plan['planned_days'])}"
    )
    log(
        f"Plan: new_days={len(plan['new_days'])} runs={len(plan['runs'])} "
        f"already_seeded={len(plan['already_seeded'])} "
        f"skipped_existing={len(plan['skipped_existing'])} "
        f"new_by_year={dict(sorted(year_counts.items()))} "
        f"new_by_category={dict(sorted(category_counts.items()))}"
    )
    for skipped in plan["skipped_existing"]:
        log(
            f"  skip {skipped['holiday_date']} {skipped['planned_occasion']!r}: "
            f"{skipped['reason']} "
            f"(existing id={skipped['existing_holiday_id']} "
            f"{skipped['existing_occasion']!r})"
        )


# ---------------------------------------------------------------------------
# seed run
# ---------------------------------------------------------------------------

def run(
    dry_run: bool = False,
    school_name: str = SCHOOL_NAME,
    database_url: str | None = None,
) -> dict:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)

    with SessionLocal() as db:
        school = _resolve_school(db, school_name)
        school_id = school.school_id
        existing_rows = (
            db.query(Holiday)
            .filter(
                Holiday.school_id == school_id,
                Holiday.holiday_date >= DATE_START,
                Holiday.holiday_date <= DATE_END,
            )
            .order_by(Holiday.holiday_date)
            .all()
        )
        existing_by_date = {row.holiday_date: row for row in existing_rows}
        plan = _plan(existing_by_date)
        _log_plan(school, plan)

        if dry_run:
            log("DRY RUN: nothing written.")
            return {
                "dry_run": True,
                "school_id": school_id,
                "planned_days": len(plan["planned_days"]),
                "planned_runs": len(plan["runs"]),
                "planned_new_days": len(plan["new_days"]),
                "already_seeded": len(plan["already_seeded"]),
                "skipped_existing": len(plan["skipped_existing"]),
            }

        _require_seed_gate()
        preexisting_snapshot = [
            _snapshot_holiday(row)
            for row in (
                db.query(Holiday)
                .filter(
                    Holiday.school_id == school_id,
                    # Never include rows created by an earlier seed run in the
                    # "preserve existing" baseline; only genuine pre-existing rows.
                    (Holiday.description.is_(None))
                    | (Holiday.description != SEED_DESCRIPTION),
                )
                .order_by(Holiday.holiday_date)
                .all()
            )
        ]
        stamp = dt.datetime.now()
        run_id = _new_run_id(school_id, stamp)
        manifest = {
            "run_id": run_id,
            "school_id": school_id,
            "school_name": school.name,
            "executed_at": stamp.isoformat(timespec="seconds"),
            "target_years": list(TARGET_YEARS),
            "date_range": [DATE_START.isoformat(), DATE_END.isoformat()],
            "seed_description": SEED_DESCRIPTION,
            "planned": {
                "specs": len(HOLIDAY_SPECS),
                "days": len(plan["planned_days"]),
                "runs": len(plan["runs"]),
                "new_days": len(plan["new_days"]),
            },
            "created": {"holiday_ids": [], "count": 0, "items": []},
            "already_seeded": plan["already_seeded"],
            "skipped_existing": plan["skipped_existing"],
            "preexisting_holidays": preexisting_snapshot,
        }
        MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
        path = manifest_path(run_id)
        path.write_text(json.dumps(manifest, indent=2, default=str))

        created_items: list[dict] = []
        try:
            for spec in plan["runs"]:
                payload = HolidayCreate(
                    occasion=spec["occasion"],
                    holiday_date=spec["start"],
                    end_date=spec["end"],
                    category=spec["category"],
                    description=spec["description"],
                )
                try:
                    rows = academics_repo.create_holiday_range(
                        db,
                        school_id,
                        payload.occasion,
                        payload.holiday_date,
                        payload.end_date,
                        payload.category,
                        payload.description,
                    )
                except ConflictError as error:
                    raise SystemExit(
                        f"Conflict creating {spec['occasion']!r} "
                        f"{spec['start']}..{spec['end']}: {error}"
                    ) from error
                for row in rows:
                    created_items.append(_snapshot_holiday(row))
                manifest["created"] = {
                    "holiday_ids": [item["holiday_id"] for item in created_items],
                    "count": len(created_items),
                    "items": created_items,
                }
                # Persist ownership after every committed range so a later
                # failure still leaves a manifest that can clean up cleanly.
                path.write_text(json.dumps(manifest, indent=2, default=str))
        except BaseException as error:
            manifest["error"] = f"{type(error).__name__}: {error}"
            path.write_text(json.dumps(manifest, indent=2, default=str))
            raise

        manifest["created"] = {
            "holiday_ids": [item["holiday_id"] for item in created_items],
            "count": len(created_items),
            "items": created_items,
        }
        total_school_holidays = (
            db.query(func.count(Holiday.holiday_id))
            .filter(Holiday.school_id == school_id)
            .scalar()
            or 0
        )
        manifest["summary"] = {
            "created": len(created_items),
            "groups": len(plan["runs"]),
            "already_seeded": len(plan["already_seeded"]),
            "skipped_existing": len(plan["skipped_existing"]),
            "school_holidays_after": total_school_holidays,
        }
        path.write_text(json.dumps(manifest, indent=2, default=str))

    log(
        f"Run {run_id}: created={len(created_items)} "
        f"({len(plan['runs'])} ranges), already_seeded={len(plan['already_seeded'])}, "
        f"skipped_existing={len(plan['skipped_existing'])}"
    )
    log(f"Manifest: {path}")
    log(f"Summary: {json.dumps(manifest['summary'], default=str)}")
    log(f"Cleanup: ALLOW_HOLIDAY_SEED=true python -m seed.run holidays --cleanup {run_id}")
    return manifest


# ---------------------------------------------------------------------------
# verification
# ---------------------------------------------------------------------------

def _latest_manifest(school_id: int | None = None) -> dict:
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    candidates = []
    for path in MANIFEST_DIR.glob("hd-*.json"):
        try:
            data = json.loads(path.read_text())
        except Exception:
            continue
        if school_id is not None and data.get("school_id") != school_id:
            continue
        if data.get("cleaned_at"):
            continue
        if not data.get("created", {}).get("holiday_ids"):
            continue
        candidates.append((data.get("executed_at", ""), str(path), data))
    if not candidates:
        raise SystemExit("No active holiday seed manifest found.")
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def verify(database_url: str | None = None, school_name: str = SCHOOL_NAME) -> bool:
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)

    with SessionLocal() as db:
        school = _resolve_school(db, school_name)
        school_id = school.school_id
        manifest = _latest_manifest(school_id)
        results: list[tuple[str, bool, str]] = []

        def check(name: str, condition: bool, detail: str = "") -> None:
            results.append((name, bool(condition), detail))

        created_ids = manifest.get("created", {}).get("holiday_ids", [])
        created_items = manifest.get("created", {}).get("items", [])
        items_by_id = {item["holiday_id"]: item for item in created_items}
        created_rows = (
            db.query(Holiday).filter(Holiday.holiday_id.in_(created_ids)).all()
            if created_ids
            else []
        )
        rows_by_id = {row.holiday_id: row for row in created_rows}

        check(
            "created holidays exist",
            len(created_rows) == len(created_ids),
            f"{len(created_rows)}/{len(created_ids)}",
        )
        wrong_school = [
            row.holiday_id for row in created_rows if row.school_id != school_id
        ]
        check("created holidays belong to school", not wrong_school, f"{len(wrong_school)} foreign")

        mismatched = []
        for holiday_id in created_ids:
            row = rows_by_id.get(holiday_id)
            item = items_by_id.get(holiday_id)
            if row is None or item is None:
                mismatched.append(holiday_id)
                continue
            expected = _snapshot_holiday(row)
            if (
                item.get("occasion") != expected["occasion"]
                or item.get("holiday_date") != expected["holiday_date"]
                or item.get("category") != expected["category"]
                or item.get("description") != expected["description"]
            ):
                mismatched.append(holiday_id)
        check("created rows match manifest", not mismatched, f"{len(mismatched)} mismatched")

        duplicate_dates = db.execute(
            select(Holiday.holiday_date, func.count())
            .where(Holiday.school_id == school_id)
            .group_by(Holiday.holiday_date)
            .having(func.count() > 1)
        ).all()
        check("no duplicate holiday dates", not duplicate_dates, f"{len(duplicate_dates)} duplicates")

        bad_categories = [
            row.holiday_id
            for row in created_rows
            if (row.category or "other") not in HOLIDAY_CATEGORIES
        ]
        check("created categories valid", not bad_categories, f"{len(bad_categories)} invalid")

        preexisting = manifest.get("preexisting_holidays", [])
        preexisting_ids = [row["holiday_id"] for row in preexisting]
        preexisting_rows = (
            db.query(Holiday).filter(Holiday.holiday_id.in_(preexisting_ids)).all()
            if preexisting_ids
            else []
        )
        preexisting_by_id = {row.holiday_id: row for row in preexisting_rows}
        changed_preexisting = []
        for item in preexisting:
            row = preexisting_by_id.get(item["holiday_id"])
            if row is None:
                changed_preexisting.append(item["holiday_id"])
                continue
            current = _snapshot_holiday(row)
            if (
                current["school_id"] != item.get("school_id")
                or current["occasion"] != item.get("occasion")
                or current["holiday_date"] != item.get("holiday_date")
                or current["category"] != item.get("category")
                or current["description"] != item.get("description")
            ):
                changed_preexisting.append(item["holiday_id"])
        check(
            "preexisting holidays preserved unchanged",
            not changed_preexisting,
            f"{len(preexisting) - len(changed_preexisting)}/{len(preexisting)} intact",
        )

        # Every curated date is accounted for in the database: newly seeded
        # rows carry the seed description/occasion, and dates skipped because
        # of an existing holiday still belong to that existing row.
        planned_days = _expand_specs()
        skipped_by_date = {
            row["holiday_date"]: row for row in manifest.get("skipped_existing", [])
        }
        range_rows = {
            row.holiday_date: row
            for row in db.query(Holiday)
            .filter(
                Holiday.school_id == school_id,
                Holiday.holiday_date >= DATE_START,
                Holiday.holiday_date <= DATE_END,
            )
            .all()
        }
        coverage_issues = []
        for day in planned_days:
            iso = day["holiday_date"].isoformat()
            row = range_rows.get(day["holiday_date"])
            if row is None:
                coverage_issues.append(f"{iso} missing")
                continue
            if iso in skipped_by_date:
                if row.holiday_id != skipped_by_date[iso]["existing_holiday_id"]:
                    coverage_issues.append(f"{iso} skipped row changed")
                continue
            if (
                row.occasion != day["occasion"]
                or (row.category or "other") != day["category"]
                or row.description != SEED_DESCRIPTION
            ):
                coverage_issues.append(f"{iso} content mismatch")
        check(
            "all planned 2026-2027 dates covered",
            not coverage_issues,
            f"{len(planned_days)} dates, {len(coverage_issues)} issues: {coverage_issues[:3]}",
        )

        year_counts = Counter(row.holiday_date.year for row in range_rows.values())
        check(
            "holidays present in both 2026 and 2027",
            year_counts.get(2026, 0) > 0 and year_counts.get(2027, 0) > 0,
            f"2026={year_counts.get(2026, 0)} 2027={year_counts.get(2027, 0)}",
        )

        total_school_holidays = (
            db.query(func.count(Holiday.holiday_id))
            .filter(Holiday.school_id == school_id)
            .scalar()
            or 0
        )
        check(
            "total school holidays = preexisting + created",
            total_school_holidays == len(preexisting) + len(created_ids),
            f"{total_school_holidays} = {len(preexisting)} + {len(created_ids)}",
        )

    width = max(len(name) for name, _, _ in results)
    failed = 0
    for name, ok, detail in results:
        if not ok:
            failed += 1
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:<{width}} {detail}")
    print(
        f"Holiday verify: {len(results) - failed}/{len(results)} passed; "
        f"manifest={manifest['run_id']}"
    )
    if failed:
        raise SystemExit(1)
    return True


# ---------------------------------------------------------------------------
# cleanup (scoped to one run manifest)
# ---------------------------------------------------------------------------

def cleanup(run_id: str, database_url: str | None = None) -> dict:
    _require_seed_gate()
    path = manifest_path(run_id)
    if not path.exists():
        raise SystemExit(f"Manifest not found for run_id={run_id}: {path}")
    manifest = json.loads(path.read_text())
    if manifest.get("cleaned_at"):
        raise SystemExit(
            f"Run {run_id} was already cleaned at {manifest['cleaned_at']}; nothing to do."
        )
    url = database_url or os.environ.get("DATABASE_URL")
    if not url:
        from common.config import settings

        url = settings.DATABASE_URL
    engine = _make_engine(url)
    SessionLocal = sessionmaker(bind=engine)
    school_id = manifest["school_id"]
    holiday_ids = manifest.get("created", {}).get("holiday_ids", [])
    summary = {
        "run_id": run_id,
        "deleted": {"holidays": 0},
        "already_missing": [],
        "kept": [],
        "warnings": [],
    }

    with SessionLocal() as db:
        school = db.query(School).filter(School.school_id == school_id).first()
        if school is None:
            raise SystemExit(f"School {school_id} not found; aborting cleanup.")
        log(f"Cleaning run {run_id} for {school.name!r} (school_id={school_id})")
        rows = (
            db.query(Holiday).filter(Holiday.holiday_id.in_(holiday_ids)).all()
            if holiday_ids
            else []
        )
        foreign = [row.holiday_id for row in rows if row.school_id != school_id]
        if foreign:
            raise SystemExit("Manifest contains holiday ids from another school; aborting.")
        rows_by_id = {row.holiday_id: row for row in rows}
        to_delete = []
        for holiday_id in holiday_ids:
            row = rows_by_id.get(holiday_id)
            if row is None:
                summary["already_missing"].append(holiday_id)
                continue
            if row.description != SEED_DESCRIPTION:
                reason = f"description changed to {row.description!r}"
                summary["kept"].append({"holiday_id": holiday_id, "reason": reason})
                summary["warnings"].append(f"holiday {holiday_id} changed after seed; left as-is")
                continue
            to_delete.append(holiday_id)
        if to_delete:
            deleted = (
                db.query(Holiday)
                .filter(
                    Holiday.holiday_id.in_(to_delete),
                    Holiday.school_id == school_id,
                    Holiday.description == SEED_DESCRIPTION,
                )
                .delete(synchronize_session=False)
            )
            summary["deleted"]["holidays"] = deleted
            db.commit()
        else:
            db.commit()

    summary["cleaned_at"] = dt.datetime.now().replace(microsecond=0).isoformat(timespec="seconds")
    manifest["cleaned_at"] = summary["cleaned_at"]
    manifest["cleanup_summary"] = summary
    path.write_text(json.dumps(manifest, indent=2, default=str))
    log(f"Cleanup summary: {json.dumps(summary, default=str)}")
    return summary
