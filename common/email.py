"""SMTP email helpers shared across microservices.

All formatting comes from `common.email_templates`, so every message gets a
specific subject, a structured body (greeting, context, details/next steps,
closing) and the right signature — rendered as a plain-text/HTML pair.

Delivery modes:
- `dispatch_email(db, ...)` — outbox-backed: one row per logical message in
  `email_deliveries` with an explicit Pending/Sending/Sent/Failed state, stable identity
  (payload hash, or an explicit delivery key). Use for mail whose body is safe
  to persist. Parent notifications pass their delivery id and own their
  retries; the generic sweep never touches those rows.
- `enqueue_email(db, ...)` — persist a pending message in the caller's current
  transaction. A separate sender process delivers queued messages.
- Direct send (`db=None` helpers / `try_send_email`) — best-effort, never
  raises. Use for mail whose body carries live secrets (password-reset OTPs,
  temporary credentials) that must not be stored at rest.
"""
import hashlib
import logging
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from sqlalchemy import and_, or_

from common.config import settings
from common.email_templates import (
    collapse,
    platform_signature,
    platform_subject,
    render_email,
    school_signature,
    school_subject,
    truncate_words,
)
from common.models import EmailDelivery

logger = logging.getLogger(__name__)

MAX_DELIVERY_ATTEMPTS = 5
RETRY_MIN_AGE = timedelta(seconds=120)
DELIVERY_LEASE = timedelta(minutes=5)
IDEMPOTENCY_WINDOW = timedelta(minutes=10)

# Parent notifications own their retry loop, so their outbox rows are excluded
# from the generic stale sweep. The id itself is the stable identity: it stays
# the same across retries and differs for two deliveries with identical text.
PARENT_DELIVERY_KEY_PREFIX = "parent-delivery:"


def _parent_delivery_key(delivery_id: int) -> str:
    return f"{PARENT_DELIVERY_KEY_PREFIX}{delivery_id}"

# Fallback subject purposes when an announcement body has no usable first line.
_NOTIFICATION_PURPOSES = {
    "Dues": "Dues Reminder",
    "Activation": "Account Activation Notice",
    "General": "General Announcement",
}


def is_email_configured() -> bool:
    return bool(settings.SMTP_HOST and settings.SMTP_FROM)


def school_recipients(school) -> list[str]:
    recipients: list[str] = []
    if school.primary_email:
        recipients.append(school.primary_email.strip())
    alt = getattr(school, "alternative_email", None)
    if alt:
        recipients.append(alt.strip())
    return list(dict.fromkeys(addr for addr in recipients if addr))


def _from_header() -> str:
    """Consistent sender identity: '{SMTP_FROM_NAME} <SMTP_FROM>' unless the
    configured address already carries a display name."""
    address = settings.SMTP_FROM
    if "<" in address:
        return address
    name = collapse(getattr(settings, "SMTP_FROM_NAME", "") or "")
    return f"{name} <{address}>" if name else address


def send_email(to_addrs: list[str], subject: str, body: str, html: str | None = None) -> None:
    if not to_addrs:
        raise ValueError("No recipient email addresses")
    if not is_email_configured():
        raise RuntimeError(
            "Email is not configured. Set SMTP_HOST and SMTP_FROM in common/.env"
        )

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = _from_header()
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")

    if settings.SMTP_USE_TLS:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=30) as smtp:
            smtp.starttls()
            # RFC 3207 §4.2: re-issue EHLO after the TLS upgrade so the
            # capability set comes from the SECURED connection; smtplib does
            # not do this itself, and without it AUTH looks absent even on
            # servers that offer it (e.g. Gmail on :587).
            smtp.ehlo()
            # Only authenticate servers that actually offer AUTH (local/mock
            # SMTP sinks and some relays do not).
            if settings.SMTP_USER and smtp.esmtp_features.get("auth"):
                smtp.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=30) as smtp:
            smtp.ehlo()
            if settings.SMTP_USER and smtp.esmtp_features.get("auth"):
                smtp.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
            smtp.send_message(msg)

    # Subject and recipients only: bodies can contain OTPs or credentials.
    logger.info("Email sent to %s — %s", to_addrs, subject)


def send_school_notification_email(
    school_name: str,
    notif_type: str,
    message: str,
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
) -> bool:
    """School-context announcement email; subject derives from the message."""
    first_line = next((ln for ln in str(message).splitlines() if ln.strip()), "")
    if collapse(first_line):
        purpose = truncate_words(collapse(first_line))
    else:
        purpose = _NOTIFICATION_PURPOSES.get(notif_type, "School Announcement")
    subject = school_subject(school_name, purpose)
    paragraphs = [para.strip() for para in str(message).split("\n\n") if para.strip()]
    text, html = render_email(
        greeting="Hello,",
        paragraphs=[
            f"This is a {collapse(notif_type).lower()} message about "
            f"{collapse(school_name)}, sent through Schoolers.",
            *paragraphs,
        ],
        closing="You do not need to take any action unless the message above asks you to.",
        signature=school_signature(school_name, school_email, school_phone),
    )
    return _deliver(db, recipients, subject, text, html)


def send_parent_notification_email(
    school_name: str,
    title: str,
    message: str,
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
    delivery_id: int | None = None,
) -> bool:
    """Parent-inbox notification email, using the shared outbox when given a db.

    The outbox identity is the parent notification delivery id, not a payload
    hash: retries across time buckets reuse the same row, and two different
    notifications with identical content never collapse into one send. The
    parent-delivery worker is the only retry owner for these rows.
    """
    subject = school_subject(school_name, truncate_words(collapse(title)))
    paragraphs = [para.strip() for para in str(message).split("\n\n") if para.strip()]
    text, html = render_email(
        greeting="Hello,",
        paragraphs=[
            f"You have a new update from {collapse(school_name)}.",
            *paragraphs,
        ],
        closing="Sign in to the Parent Portal to view the full details or manage preferences.",
        signature=school_signature(school_name, school_email, school_phone),
    )
    return _deliver(
        db,
        recipients,
        subject,
        text,
        html,
        idempotency_key=_parent_delivery_key(delivery_id) if delivery_id is not None else None,
        retry_stale=False,
    )


def enqueue_billing_invoice_email(
    invoice_id: int,
    invoice_number: str,
    school_name: str,
    recipients: list[str],
    invoice_date,
    period_start,
    period_end,
    due_date,
    total_amount,
    *,
    db,
) -> bool:
    """Enqueue a school's invoice notice in the invoice transaction.

    The stable key makes the persisted invoice id the message identity. SMTP
    delivery is left to the background sender, so the API never waits on mail.
    """
    subject = platform_subject(f"Invoice {collapse(invoice_number)}")
    text, html = render_email(
        greeting="Hello,",
        paragraphs=[
            f"A new invoice has been generated for {collapse(school_name)}.",
        ],
        details=[
            f"Invoice number: {collapse(invoice_number)}",
            f"Invoice date: {invoice_date}",
            f"Billing period: {period_start} to {period_end}",
            f"Due date: {due_date}",
            f"Total payable: INR {total_amount}",
        ],
        closing="For a copy of this invoice, contact your Schoolers billing administrator.",
        signature=platform_signature(),
    )
    return enqueue_email(
        db,
        recipients,
        subject,
        text,
        html,
        idempotency_key=f"billing-invoice:{invoice_id}",
    )


def claim_next_billing_email(db, now: datetime | None = None) -> dict | None:
    """Atomically claim one due invoice email for the background sender.

    PostgreSQL's row lock with SKIP LOCKED ensures another worker cannot claim
    the same delivery. A stale Sending row is reclaimed after its lease expires
    if a worker crashed; attempts are bounded to avoid an endless retry loop.
    """
    moment = now or _now()
    retry_cutoff = moment - RETRY_MIN_AGE
    lease_cutoff = moment - DELIVERY_LEASE
    row = (
        db.query(EmailDelivery)
        .filter(EmailDelivery.idempotency_key.like("billing-invoice:%"))
        .filter(or_(
            EmailDelivery.state == "Pending",
            and_(EmailDelivery.state == "Failed",
                 EmailDelivery.updated_at < retry_cutoff),
            and_(EmailDelivery.state == "Sending",
                 EmailDelivery.updated_at < lease_cutoff),
        ))
        .order_by(EmailDelivery.updated_at, EmailDelivery.delivery_id)
        .with_for_update(skip_locked=True)
        .first()
    )
    if row is None:
        return None
    if row.attempts >= MAX_DELIVERY_ATTEMPTS:
        row.state = "Failed"
        row.last_error = "MaximumDeliveryAttemptsExceeded"
        row.updated_at = moment
        db.commit()
        return {"terminal": True}

    row.state = "Sending"
    row.attempts += 1
    row.updated_at = moment
    claim = {
        "delivery_id": row.delivery_id,
        "recipients": [addr.strip() for addr in row.recipients.split(",") if addr.strip()],
        "subject": row.subject,
        "body_text": row.body_text,
        "body_html": row.body_html,
    }
    # Release the row lock only after the Sending state is durable.
    db.commit()
    return claim


def deliver_one_billing_email(db, now: datetime | None = None) -> bool:
    """Send one claimed invoice email; return whether a row was processed."""
    claim = claim_next_billing_email(db, now=now)
    if claim is None:
        return False
    if claim.get("terminal"):
        return True

    row = db.query(EmailDelivery).filter_by(delivery_id=claim["delivery_id"]).one()
    try:
        send_email(claim["recipients"], claim["subject"], claim["body_text"],
                   html=claim["body_html"])
    except Exception as exc:  # noqa: BLE001 - worker records delivery state
        row.state = "Failed"
        row.last_error = _safe_error(exc)
        row.updated_at = _now()
        logger.exception("Invoice email delivery %s failed: %s", row.delivery_id, row.subject)
    else:
        row.state = "Sent"
        row.sent_at = _now()
        row.last_error = None
        row.updated_at = _now()
    db.commit()
    return True


# ---------------------------------------------------------------------------
# Account-lifecycle notifications (best-effort)
# ---------------------------------------------------------------------------


def _dedupe_recipients(recipients: list[str]) -> list[str]:
    return list(dict.fromkeys(addr.strip() for addr in recipients if addr and addr.strip()))


def _now() -> datetime:
    """Naive UTC, matching the TIMESTAMP columns of the outbox."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _safe_error(exc: Exception) -> str:
    """Outbox-visible error: type only — SMTP text can leak relay details."""
    return type(exc).__name__


def _payload_key(to_addrs: list[str], subject: str, body: str, now: datetime | None = None) -> str:
    """Idempotency key: payload hash bucketed to a 10-minute window.

    Re-dispatching the same logical message within the window (client retry,
    ambiguous failure) hits the same key and reuses the row, so a retry never
    sends twice. Outside the window a genuinely repeated message — the same
    announcement next term, a re-hired staff member — gets its own delivery.
    """
    payload = "\n".join((",".join(sorted(to_addrs)), subject, body))
    moment = now or _now()
    bucket = int(moment.timestamp() // IDEMPOTENCY_WINDOW.total_seconds())
    return hashlib.sha256(f"{payload}\x00{bucket}".encode("utf-8")).hexdigest()[:64]


def enqueue_email(
    db,
    to_addrs: list[str],
    subject: str,
    body: str,
    html: str | None = None,
    *,
    idempotency_key: str | None = None,
) -> bool:
    """Persist an email intent without committing or contacting SMTP.

    Callers can add this row to a business transaction so the event and its
    notification intent either both commit or both roll back.
    """
    recipients = _dedupe_recipients(to_addrs)
    if not recipients:
        logger.warning("Skipping email %r: no recipients", subject)
        return False
    key = idempotency_key or _payload_key(recipients, subject, body)
    row = db.query(EmailDelivery).filter(EmailDelivery.idempotency_key == key).first()
    if row is not None:
        return True
    db.add(EmailDelivery(
        idempotency_key=key,
        recipients=", ".join(recipients),
        subject=subject,
        body_text=body,
        body_html=html,
        state="Pending",
        attempts=0,
        updated_at=_now(),
    ))
    db.flush()
    return True


def _attempt_delivery(db, row) -> bool:
    """Try one send for an outbox row; always records an explicit state."""
    row.attempts += 1
    row.updated_at = _now()
    to_addrs = [addr.strip() for addr in row.recipients.split(",") if addr.strip()]
    try:
        send_email(to_addrs, row.subject, row.body_text, html=row.body_html)
    except Exception as exc:  # noqa: BLE001 - one delivery must not break the caller
        row.state = "Failed"
        row.last_error = _safe_error(exc)
        logger.exception(
            "Email delivery %s failed (attempt %s/%s): %s",
            row.delivery_id, row.attempts, MAX_DELIVERY_ATTEMPTS, row.subject,
        )
        db.commit()
        return False
    row.state = "Sent"
    row.sent_at = _now()
    row.last_error = None
    db.commit()
    return True


def _retry_stale_deliveries(db, limit: int = 2) -> None:
    """Opportunistic bounded retry of earlier Pending/Failed deliveries.

    Runs alongside a fresh dispatch so retries need no separate daemon: any
    later email in the same database sweeps the backlog. Rows already at the
    attempt cap are left as a visible Failed record. Parent notification rows
    are skipped here: their worker is the single retry owner.
    """
    cutoff = _now() - RETRY_MIN_AGE
    stale = (
        db.query(EmailDelivery)
        .filter(EmailDelivery.state.in_(["Pending", "Failed"]))
        .filter(EmailDelivery.attempts < MAX_DELIVERY_ATTEMPTS)
        .filter(EmailDelivery.updated_at < cutoff)
        .filter(EmailDelivery.idempotency_key.notlike(f"{PARENT_DELIVERY_KEY_PREFIX}%"))
        .filter(EmailDelivery.idempotency_key.notlike("billing-invoice:%"))
        .order_by(EmailDelivery.updated_at)
        .limit(limit)
        .all()
    )
    for row in stale:
        _attempt_delivery(db, row)


def dispatch_email(
    db,
    to_addrs: list[str],
    subject: str,
    body: str,
    html: str | None = None,
    *,
    idempotency_key: str | None = None,
    retry_stale: bool = True,
) -> bool:
    """Outbox-backed immediate delivery with stable identity.

    `idempotency_key` is for messages with a durable business identity (parent
    notification deliveries); omit it for ordinary payload dedupe. Callers that
    own their own retry loop pass `retry_stale=False`. New asynchronous flows
    should use `enqueue_email` and the background worker instead.
    """
    if not to_addrs:
        logger.warning("Skipping email %r: no recipients", subject)
        return False
    # Deliberately no configured-SMTP gate here: send_email performs that
    # check and raises, so an unconfigured server becomes a visible Failed
    # delivery row instead of a silent skip. (The notification flow
    # pre-checks configuration before creating its row, so it never reaches
    # this path unconfigured.)

    key = idempotency_key or _payload_key(to_addrs, subject, body)
    row = db.query(EmailDelivery).filter(EmailDelivery.idempotency_key == key).first()
    if row is not None and row.state == "Sent":
        logger.info("Email delivery %s already sent — duplicate skipped", row.delivery_id)
        return True
    if row is None:
        row = EmailDelivery(
            idempotency_key=key,
            recipients=", ".join(to_addrs),
            subject=subject,
            body_text=body,
            body_html=html,
            state="Pending",
            attempts=0,
            updated_at=_now(),
        )
        db.add(row)
        # Persist before attempting so a crash mid-send leaves a Pending row
        # instead of an unrecorded message.
        db.commit()
    ok = _attempt_delivery(db, row)
    if retry_stale:
        _retry_stale_deliveries(db)
    return ok


def try_send_email(recipients: list[str], subject: str, body: str, html: str | None = None) -> bool:
    """Dispatch an email without ever raising (direct, non-persisted path).

    Account-lifecycle notifications are side effects of a more important
    operation (creating a school, adding a student...) and must not break it
    when SMTP is unconfigured or down, so failures are logged and swallowed.
    Bodies carrying live secrets use this path so nothing is written to the
    outbox at rest.
    """
    to_addrs = _dedupe_recipients(recipients)
    if not to_addrs:
        logger.warning("Skipping email %r: no recipients", subject)
        return False
    try:
        send_email(to_addrs, subject, body, html=html)
        return True
    except Exception as exc:  # noqa: BLE001 - lifecycle mail must never raise
        logger.warning("Could not send %r to %s: %s", subject, to_addrs, _safe_error(exc))
        return False


def _deliver(
    db,
    recipients: list[str],
    subject: str,
    text: str,
    html: str | None = None,
    *,
    idempotency_key: str | None = None,
    retry_stale: bool = True,
) -> bool:
    """Route one composed message to the right delivery mode."""
    to_addrs = _dedupe_recipients(recipients)
    if not to_addrs:
        logger.warning("Skipping email %r: no recipients", subject)
        return False
    if db is None:
        return try_send_email(to_addrs, subject, text, html=html)
    return dispatch_email(
        db, to_addrs, subject, text, html,
        idempotency_key=idempotency_key, retry_stale=retry_stale,
    )


def send_school_registered_email(
    school_name: str,
    recipients: list[str],
    username: str | None = None,
    password: str | None = None,
) -> bool:
    paragraphs = [
        f"An administrator account for {collapse(school_name)} has been created "
        "on the Schoolers platform.",
        "Sign in to the Schoolers portal with your administrator credentials "
        "to set up students, staff, classes, and more.",
    ]
    details: list[str] = []
    steps: list[str] = []
    if username and password:
        details = [
            f"Username: {collapse(username)}",
            f"Temporary password: {collapse(password)}",
        ]
        steps = [
            "Go to the Schoolers sign-in page.",
            'Click "Forgot password?" and enter your username or the email on '
            "file — we will email a 6-digit OTP.",
            "Enter the OTP and set a new password.",
        ]
    text, html = render_email(
        greeting="Hello,",
        paragraphs=paragraphs,
        details=details,
        steps=steps,
        details_heading="Sign-in details",
        closing="If you did not create this school, please contact support.",
        signature=platform_signature(),
    )
    # Temporary credentials live in the body: direct send, never persisted.
    return _deliver(None, recipients, platform_subject(f"School Account Created: {school_name}"), text, html)


def send_school_removed_email(school_name: str, recipients: list[str], *, db=None) -> bool:
    text, html = render_email(
        greeting="Hello,",
        paragraphs=[
            f"Your school, {collapse(school_name)}, and its administrator "
            "account have been removed from the Schoolers platform.",
        ],
        closing="If this was unexpected, please contact support.",
        signature=platform_signature(),
    )
    return _deliver(db, recipients, platform_subject(f"School Account Removed: {school_name}"), text, html)


def send_staff_added_email(
    school_name: str,
    staff_name: str,
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
    username: str | None = None,
    password: str | None = None,
) -> bool:
    details: list[str] = []
    steps: list[str] = []
    if username and password:
        details = [
            f"Username: {collapse(username)}",
            f"Temporary password: {collapse(password)}",
        ]
        steps = [
            "Go to the Schoolers sign-in page.",
            "Sign in with the username and temporary password above.",
            'Use "Forgot password?" anytime to reset it by email.',
        ]
    text, html = render_email(
        greeting=f"Hello {collapse(staff_name)},",
        paragraphs=[
            f"You have been added as a staff member at {collapse(school_name)} "
            "on the Schoolers platform.",
        ],
        details=details,
        steps=steps,
        details_heading="Sign-in details",
        closing="If this was not expected, please contact your school administrator.",
        signature=school_signature(school_name, school_email, school_phone),
    )
    # Temporary credentials live in the body: direct send, never persisted.
    delivery_db = None if details else db
    return _deliver(
        delivery_db, recipients,
        school_subject(school_name, f"Staff Account Created: {staff_name}"),
        text, html,
    )


def send_staff_removed_email(
    school_name: str,
    staff_name: str,
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
) -> bool:
    text, html = render_email(
        greeting=f"Hello {collapse(staff_name)},",
        paragraphs=[
            f"Your staff access for {collapse(school_name)} on the Schoolers "
            "platform has been removed.",
        ],
        closing="If this was unexpected, please contact your school administrator.",
        signature=school_signature(school_name, school_email, school_phone),
    )
    return _deliver(
        db, recipients,
        school_subject(school_name, f"Staff Access Removed: {staff_name}"),
        text, html,
    )


def send_student_added_email(
    school_name: str,
    student_name: str,
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
    recipient_name: str | None = None,
    username: str | None = None,
    password: str | None = None,
    existing_account: bool = False,
) -> bool:
    """Enrolment welcome email for a child's parent/primary contact.

    Three variants:
    - First-time account (username + password present): carries the sign-in
      details generated at provisioning time. Direct-delivered so the temp
      password is never persisted in the outbox.
    - Existing account (existing_account=True): the parent already has a
      login (another child is enrolled) — no credentials are minted or sent,
      the email points at sign-in with existing credentials.
    - No known account (neither): the legacy best-effort enrolment notice.
    """
    sign_in_url = str(getattr(settings, "APP_URL", "") or "").strip()
    sign_in_page = (
        f"Sign in at {sign_in_url}" if sign_in_url else "Sign in on the Schoolers site"
    )
    greeting = f"Hello {collapse(recipient_name)}," if recipient_name else "Hello,"
    paragraphs = [
        f"{collapse(student_name)} has been enrolled at "
        f"{collapse(school_name)} on the Schoolers platform.",
        "You can follow their attendance, marks, and timetable from your "
        "Schoolers account.",
    ]
    details: list[str] = []
    steps: list[str] = []
    closing = "There is nothing you need to do for this enrolment."
    if username and password:
        details = [
            f"Username: {collapse(username)}",
            f"Temporary password: {collapse(password)}",
        ]
        steps = [
            f"{sign_in_page}.",
            "Sign in with the username and temporary password above.",
            "Your temporary password is shown once here; set a new password "
            'after signing in, or use "Forgot password?" anytime to reset it '
            "by email.",
        ]
        closing = "Welcome — this is the only time the temporary password is shown."
    elif existing_account:
        paragraphs.extend([
            "We found that you already have a parent account associated "
            "with another child enrolled at this school.",
            "Please sign in using your existing username and password to "
            "access your children's information from the same account. "
            "If you have forgotten your password, use the Forgot Password "
            "option on the sign-in page.",
        ])
        steps = [
            f"{sign_in_page} using your existing username and password.",
            'If you have forgotten your password, use the "Forgot password?" '
            "option on the sign-in page.",
        ]
        closing = ("No new account or password was created for this enrolment."
                   )
    text, html = render_email(
        greeting=greeting,
        paragraphs=paragraphs,
        details=details,
        steps=steps,
        details_heading="Sign-in details",
        closing=closing,
        signature=school_signature(school_name, school_email, school_phone),
    )
    # Temporary credentials live in the body: direct send, never persisted.
    delivery_db = None if details else db
    return _deliver(
        delivery_db, recipients,
        school_subject(school_name, f"Student Enrolled: {student_name}"),
        text, html,
    )


def send_student_removed_email(
    school_name: str,
    student_name: str,
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
    recipient_name: str | None = None,
) -> bool:
    greeting = f"Hello {collapse(recipient_name)}," if recipient_name else "Hello,"
    text, html = render_email(
        greeting=greeting,
        paragraphs=[
            f"{collapse(student_name)} has been withdrawn from "
            f"{collapse(school_name)} on the Schoolers platform.",
        ],
        closing="If this was unexpected, please contact the school.",
        signature=school_signature(school_name, school_email, school_phone),
    )
    return _deliver(
        db, recipients,
        school_subject(school_name, f"Student Withdrawn: {student_name}"),
        text, html,
    )


FIELD_LABELS: dict[str, str] = {
    "name": "Name",
    "admission_no": "Admission number",
    "class_id": "Class",
    "date_of_birth": "Date of birth",
    "gender": "Gender",
    "photo_url": "Photo",
    "aadhaar_number": "Aadhaar number",
    "birth_certificate_number": "Birth certificate number",
    "documents": "Documents",
    "parent_name": "Parent name",
    "parent_phone": "Parent phone",
    "parent_email": "Parent email",
    "parent_address": "Parent address",
    "parent_emergency_number": "Parent emergency number",
    "email": "Email",
    "email_id": "Email",
    "phone": "Phone",
    "mobile_number": "Mobile number",
    "role": "Role",
    "department": "Department",
    "date_of_joining": "Date of joining",
    "address": "Address",
    "present_address": "Present address",
    "permanent_address": "Permanent address",
    "emergency_number": "Emergency number",
    "marital_status": "Marital status",
    "qualification": "Qualification",
    "primary_email": "Primary email",
    "alternative_email": "Alternative email",
    "dob": "Date of birth",
}


def send_record_updated_email(
    record_type: str,
    record_name: str,
    school_name: str,
    changes: list[tuple[str, str, str]],
    recipients: list[str],
    *,
    db=None,
    school_email: str | None = None,
    school_phone: str | None = None,
) -> bool:
    """Notify the affected person(s) that a record was edited, listing the
    fields that changed with their old and new values (best-effort)."""
    where = f" at {collapse(school_name)}" if school_name != record_name else ""
    text, html = render_email(
        greeting="Hello,",
        paragraphs=[
            f'Your {collapse(record_type).lower()} record "{collapse(record_name)}"'
            f"{where} has been updated.",
        ],
        details=[f"{label}: {old} → {new}" for label, old, new in changes],
        closing="If this change was not made by you, please contact your school administrator.",
        signature=school_signature(school_name, school_email, school_phone),
    )
    return _deliver(
        db, recipients,
        school_subject(school_name, f"{record_type} Record Updated: {record_name}"),
        text, html,
    )
