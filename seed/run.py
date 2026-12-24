"""CLI for the Schoolers reset + seed workflow.

    python -m seed.run reset --dry-run
    ALLOW_DB_RESET=true python -m seed.run reset
    ALLOW_DB_RESET=true python -m seed.run seed
    ALLOW_DB_RESET=true python -m seed.run all

A real (writing) reset is refused unless ALLOW_DB_RESET=true and the target
database looks local/development.
"""
from __future__ import annotations

import argparse
import datetime
import os
import shutil
import subprocess
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent
BACKUP_ROOT = ROOT / "backups"

LIKELY_PG_DUMPS = [
    "/Applications/Postgres.app/Contents/Versions/17/bin/pg_dump",
    "/opt/homebrew/opt/postgresql@17/bin/pg_dump",
    "/usr/local/opt/postgresql@17/bin/pg_dump",
]


def database_url() -> str:
    sys.path.insert(0, str(ROOT))
    from common.config import settings
    return settings.DATABASE_URL


def _verify_fixture(fixture_mod, **kwargs) -> None:
    if fixture_mod.verify(**kwargs) is False:
        raise SystemExit(1)


def find_pg_dump() -> str | None:
    for candidate in LIKELY_PG_DUMPS:
        if Path(candidate).exists():
            return candidate
    return shutil.which("pg_dump")


def guard_local(url_str: str) -> None:
    url = make_url(url_str)
    host = url.host or "localhost"
    from common.config import settings
    if (
        os.environ.get("NODE_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or settings.ENV.lower() == "production"
    ):
        sys.exit("Refusing: environment reports production.")
    if host not in {"localhost", "127.0.0.1", "::1"}:
        sys.exit(f"Refusing: database host {host!r} is not local.")


def require_reset_gate() -> None:
    if os.environ.get("ALLOW_DB_RESET") != "true":
        sys.exit(
            "Refusing to write. Set ALLOW_DB_RESET=true to confirm a local reset."
        )


def backup(url_str: str) -> Path | None:
    pg_dump = find_pg_dump()
    if not pg_dump:
        print("WARN: no pg_dump found; skipping automatic backup.")
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = BACKUP_ROOT / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "schoolersdb.sql"
    url = make_url(url_str)
    cmd = [pg_dump, "-h", url.host or "localhost", "-p", str(url.port or 5432),
           "-U", url.username or "ravi", "-d", url.database, "-f", str(out_file)]
    env = {**os.environ, "PGPASSWORD": url.password or ""}
    print(f"Backing up to {out_file} via {pg_dump}")
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"WARN: pg_dump failed ({proc.returncode}): {proc.stderr.strip()}")
        return None
    (BACKUP_ROOT / ".last_backup").write_text(stamp)
    print(f"Backup ok ({out_file.stat().st_size} bytes)")
    return out_file


def cmd_reset(args) -> None:
    from seed import reset as reset_mod

    url_str = database_url()
    guard_local(url_str)
    engine = reset_mod.make_engine(url_str)
    if args.dry_run:
        result = reset_mod.reset(engine, dry_run=True)
        _print_counts("Rows that WOULD be deleted (dry run)", result["before"])
        print("Dry run only; nothing was written.")
        return
    require_reset_gate()
    if not args.no_backup:
        backup(url_str)
    result = reset_mod.reset(engine, dry_run=False)
    _print_counts("Rows deleted", [
        reset_mod.TableCount(t, n) for t, n in result["deleted"].items()
    ])
    _print_counts("Rows remaining", result["after"])
    print(f"Sequences reset: {len(result['sequences'])}")


def _print_counts(title: str, rows) -> None:
    print(f"\n{title}:")
    for row in rows:
        print(f"  {row.table:<28} {row.rows}")


def cmd_seed(args) -> None:
    from seed import seed as seed_mod
    seed_mod.run(dry_run=args.dry_run)


def cmd_exam_fixtures(args) -> None:
    from seed import exams as exams_mod

    url_str = database_url()
    guard_local(url_str)
    exams_mod.run(dry_run=args.dry_run, database_url=url_str)


def cmd_timetable(args) -> None:
    from seed import timetable as timetable_mod

    url_str = database_url()
    guard_local(url_str)
    if args.verify:
        if not timetable_mod.verify(database_url=url_str):
            raise SystemExit(1)
    else:
        timetable_mod.run(dry_run=args.dry_run, database_url=url_str)


def cmd_timetable_teresa(args) -> None:
    from seed import timetable_teresa as timetable_teresa_mod

    url_str = database_url()
    guard_local(url_str)
    if args.verify:
        if not timetable_teresa_mod.verify(database_url=url_str):
            raise SystemExit(1)
    else:
        timetable_teresa_mod.run(dry_run=args.dry_run, database_url=url_str)


def cmd_exam_teresa(args) -> None:
    """Seed Teresa Convent examination fixtures (Phase 3+)."""
    from seed import exams_teresa as exams_teresa_mod

    url_str = database_url()
    guard_local(url_str)
    if args.verify:
        if not exams_teresa_mod.verify(database_url=url_str):
            raise SystemExit(1)
    else:
        exams_teresa_mod.run(dry_run=args.dry_run, database_url=url_str)


def cmd_attendance_marks(args) -> None:
    """Seed/verify/clean Teresa Convent attendance + marks fixtures."""
    from seed import attendance_marks as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_transport_trips(args) -> None:
    """Seed/verify/clean Teresa Convent six-month trip-history fixtures."""
    from seed import transport_trips as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str, school_name=args.school)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_holidays(args) -> None:
    """Seed/verify/clean Teresa Convent 2026-2027 holiday calendar fixtures."""
    from seed import holidays as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str, school_name=args.school)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_leave_management(args) -> None:
    """Seed/verify/clean Teresa Convent six-month leave fixtures."""
    from seed import leave_management as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str, school_name=args.school)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_school_notifications(args) -> None:
    """Seed/verify/clean Teresa Convent admin school notifications."""
    from seed import school_notifications as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str, school_name=args.school)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_notification_variety(args) -> None:
    """Seed/verify/clean Teresa Convent parent-notification lifecycle variety."""
    from seed import notification_variety as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str, school_name=args.school)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_broadcast(args) -> None:
    """Seed/verify/clean Teresa Convent broadcast fixtures (historical + advance drafts)."""
    from seed import broadcast as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        _verify_fixture(fixture_mod, database_url=url_str, school_name=args.school)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_gallery_images(args) -> None:
    """Seed/verify/clean Teresa Convent gallery images."""
    from seed import gallery_images as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        ok = fixture_mod.verify(database_url=url_str)
        if not ok:
            raise SystemExit(1)
        return
    fixture_mod.run(dry_run=args.dry_run, database_url=url_str)


def cmd_accounts(args) -> None:
    """Seed/verify/clean Teresa Convent staff salaries and student fees."""
    from seed import accounts as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        ok = fixture_mod.verify(database_url=url_str, school_name=args.school)
        if not ok:
            raise SystemExit(1)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_support_tickets(args) -> None:
    """Seed/verify/clean Teresa Convent support tickets and conversations."""
    from seed import support_tickets as fixture_mod

    url_str = database_url()
    guard_local(url_str)
    if args.cleanup is not None:
        fixture_mod.cleanup(args.cleanup, database_url=url_str)
        return
    if args.verify:
        ok = fixture_mod.verify(database_url=url_str, school_name=args.school)
        if not ok:
            raise SystemExit(1)
        return
    fixture_mod.run(
        dry_run=args.dry_run,
        school_name=args.school,
        database_url=url_str,
    )


def cmd_verify(args) -> None:
    from seed import verify as verify_mod
    verify_mod.run()


def cmd_all(args) -> None:
    cmd_reset(args)
    cmd_seed(args)
    if not args.dry_run:
        cmd_verify(args)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    p_reset = sub.add_parser("reset", help="remove all tenant data")
    p_reset.add_argument("--dry-run", action="store_true")
    p_reset.add_argument("--no-backup", action="store_true")
    p_reset.set_defaults(func=cmd_reset)

    p_seed = sub.add_parser("seed", help="create the two schools via the real API")
    p_seed.add_argument("--dry-run", action="store_true")
    p_seed.set_defaults(func=cmd_seed)

    p_exams = sub.add_parser(
        "exam-fixtures",
        help="idempotent Blue Horizon examination fixtures (dev only)",
    )
    p_exams.add_argument("--dry-run", action="store_true")
    p_exams.set_defaults(func=cmd_exam_fixtures)

    p_timetable = sub.add_parser(
        "timetable",
        help="idempotent Blue Horizon timetable fixtures (dev only)",
    )
    p_timetable.add_argument("--dry-run", action="store_true")
    p_timetable.add_argument("--verify", action="store_true", help="Run verification only")
    p_timetable.set_defaults(func=cmd_timetable)

    p_timetable_teresa = sub.add_parser(
        "timetable-teresa",
        help="idempotent Teresa Convent timetable fixtures (dev only)",
    )
    p_timetable_teresa.add_argument("--dry-run", action="store_true")
    p_timetable_teresa.add_argument("--verify", action="store_true", help="Run verification only")
    p_timetable_teresa.set_defaults(func=cmd_timetable_teresa)

    p_exam_teresa = sub.add_parser(
        "exam-teresa",
        help="idempotent Teresa Convent examination fixtures (Phase 3+, dev only)",
    )
    p_exam_teresa.add_argument("--dry-run", action="store_true")
    p_exam_teresa.add_argument("--verify", action="store_true", help="Run verification only")
    p_exam_teresa.set_defaults(func=cmd_exam_teresa)

    p_attendance_marks = sub.add_parser(
        "attendance-marks",
        help="idempotent Teresa Convent attendance + marks fixtures (dev only)",
    )
    p_attendance_marks.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    am_mode = p_attendance_marks.add_mutually_exclusive_group()
    am_mode.add_argument("--dry-run", action="store_true")
    am_mode.add_argument("--verify", action="store_true", help="Run verification only")
    am_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only rows owned by the given run manifest",
    )
    p_attendance_marks.set_defaults(func=cmd_attendance_marks)

    p_transport_trips = sub.add_parser(
        "transport-trips",
        help="idempotent Teresa Convent trip-history fixtures (dev only)",
    )
    p_transport_trips.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    tt_mode = p_transport_trips.add_mutually_exclusive_group()
    tt_mode.add_argument("--dry-run", action="store_true")
    tt_mode.add_argument("--verify", action="store_true", help="Run verification only")
    tt_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only rows owned by the given run manifest",
    )
    p_transport_trips.set_defaults(func=cmd_transport_trips)

    p_holidays = sub.add_parser(
        "holidays",
        help="idempotent Teresa Convent 2026-2027 holiday calendar fixtures (dev only)",
    )
    p_holidays.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    hd_mode = p_holidays.add_mutually_exclusive_group()
    hd_mode.add_argument("--dry-run", action="store_true")
    hd_mode.add_argument("--verify", action="store_true", help="Run verification only")
    hd_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only rows owned by the given run manifest",
    )
    p_holidays.set_defaults(func=cmd_holidays)

    p_leave_management = sub.add_parser(
        "leave-management",
        help="idempotent Teresa Convent six-month leave-management fixtures (dev only)",
    )
    p_leave_management.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    lv_mode = p_leave_management.add_mutually_exclusive_group()
    lv_mode.add_argument("--dry-run", action="store_true")
    lv_mode.add_argument("--verify", action="store_true", help="Run verification only")
    lv_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only rows owned by the given run manifest",
    )
    p_leave_management.set_defaults(func=cmd_leave_management)

    p_broadcast = sub.add_parser(
        "broadcast",
        help="idempotent Teresa Convent broadcast fixtures (historical + advance drafts, dev only)",
    )
    p_broadcast.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    bc_mode = p_broadcast.add_mutually_exclusive_group()
    bc_mode.add_argument("--dry-run", action="store_true")
    bc_mode.add_argument("--verify", action="store_true", help="Run verification only")
    bc_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only rows owned by the given run manifest",
    )
    p_broadcast.set_defaults(func=cmd_broadcast)

    p_gallery = sub.add_parser(
        "gallery-images",
        help="idempotent Teresa Convent gallery images seeding (dev only)",
    )
    g_mode = p_gallery.add_mutually_exclusive_group()
    g_mode.add_argument("--dry-run", action="store_true")
    g_mode.add_argument("--verify", action="store_true", help="Run verification only")
    g_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove gallery images for the given run manifest",
    )
    p_gallery.set_defaults(func=cmd_gallery_images)

    p_school_notifications = sub.add_parser(
        "school-notifications",
        help="idempotent Teresa Convent admin school notifications (dev only)",
    )
    p_school_notifications.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    sn_mode = p_school_notifications.add_mutually_exclusive_group()
    sn_mode.add_argument("--dry-run", action="store_true")
    sn_mode.add_argument("--verify", action="store_true", help="Run verification only")
    sn_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only rows for the given run manifest",
    )
    p_school_notifications.set_defaults(func=cmd_school_notifications)

    p_notification_variety = sub.add_parser(
        "notification-variety",
        help="idempotent Teresa Convent parent-notification lifecycle variety (dev only)",
    )
    p_notification_variety.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    nv_mode = p_notification_variety.add_mutually_exclusive_group()
    nv_mode.add_argument("--dry-run", action="store_true")
    nv_mode.add_argument("--verify", action="store_true", help="Run verification only")
    nv_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Restore the baseline columns for the given run manifest",
    )
    p_notification_variety.set_defaults(func=cmd_notification_variety)

    p_accounts = sub.add_parser(
        "accounts",
        help="idempotent Teresa Convent staff salaries and student fees (dev only)",
    )
    p_accounts.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    ac_mode = p_accounts.add_mutually_exclusive_group()
    ac_mode.add_argument("--dry-run", action="store_true")
    ac_mode.add_argument("--verify", action="store_true", help="Run verification only")
    ac_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only salary/fee rows owned by the given run manifest",
    )
    p_accounts.set_defaults(func=cmd_accounts)

    p_support_tickets = sub.add_parser(
        "support-tickets",
        help="idempotent Teresa Convent contact-support tickets (dev only)",
    )
    p_support_tickets.add_argument(
        "--school",
        default="Teresa convent School",
        help="Target school name (default: Teresa convent School)",
    )
    st_mode = p_support_tickets.add_mutually_exclusive_group()
    st_mode.add_argument("--dry-run", action="store_true")
    st_mode.add_argument("--verify", action="store_true", help="Run verification only")
    st_mode.add_argument(
        "--cleanup",
        metavar="RUN_ID",
        help="Remove only tickets owned by the given run manifest",
    )
    p_support_tickets.set_defaults(func=cmd_support_tickets)

    p_verify = sub.add_parser("verify", help="assert the seeded state")
    p_verify.set_defaults(func=cmd_verify)

    p_all = sub.add_parser("all", help="reset then seed then verify")
    p_all.add_argument("--dry-run", action="store_true")
    p_all.add_argument("--no-backup", action="store_true")
    p_all.set_defaults(func=cmd_all)

    return ap


def main(argv=None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
