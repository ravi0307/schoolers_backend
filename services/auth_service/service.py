import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from jose import JWTError
from sqlalchemy.orm import Session
from sqlalchemy import exists, func, or_

import common.email
from common.authz import (
    ADMIN_ROLE, PRIVILEGED_ROLES, SUBMASTER_ROLE, assert_can_manage_privileged,
)
from common.config import settings
from common.email_templates import platform_signature, platform_subject, render_email
from common.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError, UnauthorizedError
from common.security import (
    verify_password, create_access_token, create_refresh_token, decode_token,
    generate_temp_password, hash_password,
)
from common.models import User, Staff, Parent, School
from common.storage import delete_avatar_file, save_avatar

logger = logging.getLogger(__name__)

RESET_TOKEN_TTL_MINUTES = 30
_GENERIC_INVALID_RESET_MESSAGE = "Invalid or expired reset token."


def authenticate(db: Session, username: str, password: str) -> User:
    # Use password recovery's normalized username/email lookup. Staff can sign in
    # with the email address maintained on their linked staff row.
    user = find_user_by_identifier(db, username)
    if not user or not verify_password(password, user.password_hash):
        raise UnauthorizedError("Invalid username or password")
    if user.role in ("teacher", "staff", "subadmin", "pilot"):
        person = (
            db.query(Staff)
            .filter(
                Staff.staff_id == user.linked_person_id,
                Staff.school_id == user.school_id,
                Staff.is_active.is_(True),
            )
            .first()
        )
        if not person:
            raise UnauthorizedError("Invalid username or password")
    user.last_login = datetime.now(timezone.utc)
    db.commit()
    return user


def issue_tokens(user: User) -> dict:
    return {
        "access_token": create_access_token(user.user_id, user.role, user.school_id, user.linked_person_id),
        "refresh_token": create_refresh_token(user.user_id),
        "role": user.role,
        "school_id": user.school_id,
        "user_id": user.user_id,
        "linked_person_id": user.linked_person_id,
    }


def refresh_access_token(db: Session, refresh_token: str) -> str:
    try:
        payload = decode_token(refresh_token)
    except JWTError:
        raise UnauthorizedError("Invalid or expired refresh token")
    if payload.get("type") != "refresh":
        raise UnauthorizedError("Not a refresh token")
    user = db.query(User).filter(User.user_id == int(payload["sub"]), User.is_active.is_(True)).first()
    if not user:
        raise UnauthorizedError("User no longer exists")
    return create_access_token(user.user_id, user.role, user.school_id, user.linked_person_id)


def find_user_by_identifier(db: Session, identifier: str) -> User | None:
    """Return one active account matching a username or account email.

    Linked person emails remain supported for older records, but the account's
    own email is canonical when it is present. Shared email addresses are
    treated as ambiguous rather than selecting an arbitrary account.
    """
    normalized_identifier = identifier.strip().lower()

    # Usernames exist directly on the users table, including admin and master
    # accounts which may not have a linked person record or email address.
    user = (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            func.lower(User.username) == normalized_identifier,
        )
        .first()
    )
    if user:
        return user

    # The account email is the address password recovery delivers to. Linked
    # person emails remain supported for older records, but all sources are
    # collected in one bounded query so ambiguity never selects an arbitrary
    # account or loads an unbounded shared-email result set.
    staff_email_match = exists().where(
        Staff.staff_id == User.linked_person_id,
        User.role.in_(("teacher", "staff", "admin", "subadmin", "pilot")),
        func.lower(Staff.email) == normalized_identifier,
    )
    parent_email_match = exists().where(
        Parent.parent_id == User.linked_person_id,
        User.role == "parent",
        func.lower(Parent.email) == normalized_identifier,
    )
    matches = (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            or_(
                func.lower(User.email) == normalized_identifier,
                staff_email_match,
                parent_email_match,
            ),
        )
        .limit(2)
        .all()
    )
    if len(matches) != 1:
        return None
    return matches[0]


def display_name_for(db: Session, role: str, linked_person_id: int | None) -> str | None:
    """The human name of whoever holds an account, or None.

    The users table stores no name of its own, so it is resolved from the
    linked person row. Which table that is depends on the role, and
    linked_person_id is only unique within its own table, so the role decides
    the lookup. Students have no accounts and masters have no linked person, so
    both fall through to None and the caller falls back to the username.
    """
    if linked_person_id is None:
        return None
    if role in ("teacher", "staff", "admin", "subadmin", "pilot"):
        person = db.query(Staff).filter(Staff.staff_id == linked_person_id).first()
        return person.name if person else None
    if role == "parent":
        person = db.query(Parent).filter(Parent.parent_id == linked_person_id).first()
        return person.name if person else None
    return None


def account_email_address(db: Session, user: User) -> str | None:
    """Return the canonical deliverable address for an account.

    A user row may carry its own email, but staff and parent rows also hold
    one, and some accounts are created without a users.email. Prefer the one
    on the account itself so the profile shows what the account actually uses,
    then fall back to the linked person. Admin accounts without an account
    email resolve to their school's primary email.
    """
    if user.email:
        return user.email
    if user.role == "admin":
        school = db.query(School).filter(School.school_id == user.school_id).first()
        return school.primary_email if school else None
    if user.role in ("teacher", "staff", "pilot", "subadmin"):
        person = db.query(Staff).filter(Staff.staff_id == user.linked_person_id).first()
        return person.email if person else None
    if user.role == "parent":
        person = db.query(Parent).filter(Parent.parent_id == user.linked_person_id).first()
        return person.email if person else None
    return None


def change_password(db: Session, user: User, current_password: str, new_password: str) -> None:
    """Replace a signed-in user's own password.

    The current password must verify first, so possession of a valid access
    token alone is not enough to rotate the credential. Any outstanding reset
    OTP is cleared at the same time, otherwise a code issued before the change
    could still be redeemed afterwards.
    """
    if not verify_password(current_password, user.password_hash):
        raise UnauthorizedError("Current password is incorrect")
    user.password_hash = hash_password(new_password)
    user.password_reset_token = None
    user.password_reset_token_expires_at = None
    db.add(user)
    db.commit()


# ---- My Profile: identity from the session, fields from the owning record ----
#
# Name resolution is role-driven: a teacher/pilot/subadmin/staff name lives on
# the staff row, a parent name on the parents row, and an admin name on the
# school row (admins are provisioned without a staff record). Masters and
# Sub-Masters have no person row at all, so their username is their name.
#
# The editable set is a server-side allowlist. The same tuple feeds the read
# (`editable_fields`) and the write guard, so the form can never offer a field
# the API would reject, and no payload can reach a field it omits.

_STAFF_PROFILE_FIELDS = (
    "full_name",
    "phone",
    "date_of_birth",
    "gender",
    "marital_status",
    "present_address",
    "permanent_address",
    "emergency_number",
)
_PARENT_PROFILE_FIELDS = ("full_name", "address", "emergency_number")
_AVATAR_URL_PREFIX = "/api/v1/auth/avatars/"


def editable_profile_fields(db: Session | None, role: str, linked_person_id: int | None) -> tuple[str, ...]:
    """The profile fields a role may change on its own record.

    Admins, Sub-Admins, Masters and Sub-Masters own no self-editable personal
    row. An admin's name/phone belong to the school record; a Sub-Admin's staff
    row is a privileged account that ``assert_can_manage_school_account`` keeps
    even a Sub-Admin from editing, so self-service must not bypass that guard;
    and the platform accounts have no person row in wave 1. Returning an empty
    tuple is what makes every field on those profiles read-only.

    Parents may not edit ``phone``: it is the enrolment matching key
    (``match_parent_by_phone``), so letting a caller rewrite it could redirect
    another household's future enrolment onto their account. Contact-phone
    changes stay with the school.

    For pilot/teacher/staff roles: if the linked staff record is a Sub-Admin
    (``person_type == "admin"`` or has an active ``subadmin`` login), no fields
    are editable — the Sub-Admin guard must not be bypassed through a lingering
    pilot login. Ordinary pilot profiles remain editable.
    """
    if role in ("teacher", "staff", "pilot"):
        if db is not None and linked_person_id is not None:
            staff = db.query(Staff).filter(Staff.staff_id == linked_person_id).first()
            if staff is not None:
                # Sub-Admin staff records have person_type == "admin" (set when
                # the role label is "Sub-Admin") or a linked subadmin login.
                if staff.person_type == "admin":
                    return ()
                # Also check for any subadmin login linked to this staff record
                subadmin_login = (
                    db.query(User)
                    .filter(
                        User.linked_person_id == linked_person_id,
                        User.role == "subadmin",
                    )
                    .first()
                )
                if subadmin_login is not None:
                    return ()
        return _STAFF_PROFILE_FIELDS
    if role == "parent":
        return _PARENT_PROFILE_FIELDS
    return ()


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _profile_person(db: Session, user: User):
    """The staff or parent row behind an account, or None when there is none."""
    if user.role in ("teacher", "staff", "subadmin", "pilot"):
        if user.linked_person_id is None:
            return None
        return db.query(Staff).filter(Staff.staff_id == user.linked_person_id).first()
    if user.role == "parent":
        if user.linked_person_id is None:
            return None
        return db.query(Parent).filter(Parent.parent_id == user.linked_person_id).first()
    return None


def _avatar_filename(avatar_url: str | None) -> str | None:
    """Extract the minted filename from a stored avatar URL, or None."""
    if not avatar_url or not avatar_url.startswith(_AVATAR_URL_PREFIX):
        return None
    return avatar_url[len(_AVATAR_URL_PREFIX):]


def _locked_user(db: Session, current_user) -> User:
    """Load the caller's row under a row lock for a read-modify-write.

    The auth dependency has already loaded this user into the session, so
    ``populate_existing`` is required: without it SQLAlchemy would return the
    cached instance and we would read a stale ``avatar_url`` instead of the
    committed value the lock protects. SQLite (used by the tests) ignores
    ``FOR UPDATE``; its writes are already serialized.
    """
    user = (
        db.query(User)
        .filter(User.user_id == current_user.user_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if user is None:
        raise UnauthorizedError("User no longer exists")
    return user


def _build_my_profile(db: Session, user: User) -> dict:
    school = None
    if user.school_id is not None:
        school = db.query(School).filter(School.school_id == user.school_id).first()

    profile = {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role,
        "school_id": user.school_id,
        "school_name": school.name if school else None,
        "school_logo_url": school.logo_url if school else None,
        "email": account_email_address(db, user),
        "display_name": user.username,
        "avatar_url": user.avatar_url,
        "is_active": bool(user.is_active),
        "account_status": "Active" if user.is_active else "Inactive",
        "account_created_at": user.created_at,
        "joined_on": None,
        "phone": None,
        "date_of_birth": None,
        "gender": None,
        "marital_status": None,
        "present_address": None,
        "permanent_address": None,
        "address": None,
        "emergency_number": None,
        "designation": None,
        "person_type": None,
        "editable_fields": list(editable_profile_fields(db, user.role, user.linked_person_id)),
    }

    if user.role == ADMIN_ROLE:
        # Admins are provisioned from the school's first/last name and have no
        # staff row. Their phone and address are the school's contact details,
        # shown read-only; nothing here is self-editable.
        if school is not None:
            full_name = " ".join(
                part for part in (school.first_name, school.last_name) if part
            ).strip()
            if full_name:
                profile["display_name"] = full_name
            profile["phone"] = school.primary_contact
            profile["address"] = school.address
        return profile

    if user.role in PRIVILEGED_ROLES:
        # Master/Sub-Master accounts carry only the login row: username, email,
        # status and creation date. No person fields are invented.
        return profile

    person = _profile_person(db, user)
    if person is None:
        return profile

    profile["display_name"] = person.name or user.username
    profile["joined_on"] = person.created_at
    profile["phone"] = person.phone
    profile["emergency_number"] = person.emergency_number
    if user.role == "parent":
        profile["address"] = person.address
    else:
        profile["date_of_birth"] = person.date_of_birth
        profile["gender"] = person.gender
        profile["marital_status"] = person.marital_status
        profile["present_address"] = person.present_address
        profile["permanent_address"] = person.permanent_address
        profile["designation"] = person.role_title or person.role
        profile["person_type"] = person.person_type
    return profile


def get_my_profile(db: Session, current_user) -> dict:
    """The signed-in user's own profile. Identity comes from the session only."""
    user = db.query(User).filter(User.user_id == current_user.user_id).first()
    if user is None:
        raise UnauthorizedError("User no longer exists")
    return _build_my_profile(db, user)


def update_my_profile(db: Session, current_user, payload) -> dict:
    """Apply a field-whitelisted self-service edit and return the new profile.

    The caller's role is read from the database row, not from the access-token
    claim: the token is an 8-hour snapshot, and a role change must take effect
    immediately for writes. Any field outside the role's allowlist is refused
    with 403 rather than silently ignored, so a client can never believe a
    restricted edit succeeded.
    """
    user = db.query(User).filter(User.user_id == current_user.user_id).first()
    if user is None:
        raise UnauthorizedError("User no longer exists")

    supplied = payload.model_dump(exclude_unset=True)
    if not supplied:
        raise AppError("No profile changes were submitted.", 400)

    editable = editable_profile_fields(db, user.role, user.linked_person_id)
    denied = sorted(set(supplied) - set(editable))
    if denied:
        raise ForbiddenError(
            "This profile cannot change: " + ", ".join(denied)
        )

    person = _profile_person(db, user)
    if person is None:
        raise NotFoundError("Your profile record could not be found")

    if "full_name" in supplied and not _text(supplied["full_name"]):
        raise AppError("Full name cannot be empty.", 400)

    if "full_name" in supplied:
        person.name = _text(supplied["full_name"])
    if "phone" in supplied:
        person.phone = _text(supplied["phone"])
    if "date_of_birth" in supplied:
        person.date_of_birth = supplied["date_of_birth"]
    if "gender" in supplied:
        person.gender = _text(supplied["gender"])
    if "marital_status" in supplied:
        person.marital_status = _text(supplied["marital_status"])
    if "present_address" in supplied:
        person.present_address = _text(supplied["present_address"])
    if "permanent_address" in supplied:
        person.permanent_address = _text(supplied["permanent_address"])
    if "address" in supplied:
        person.address = _text(supplied["address"])
    if "emergency_number" in supplied:
        person.emergency_number = _text(supplied["emergency_number"])

    db.add(person)
    db.commit()
    db.refresh(user)
    return _build_my_profile(db, user)


def set_my_avatar(db: Session, current_user, file_bytes: bytes, content_type: str) -> dict:
    """Replace the caller's avatar and return the new public URL.

    The file is written first, then the account row is locked for the
    read-replace-commit so two concurrent uploads cannot both delete the same
    previous file and orphan one another's writes. The old file is removed only
    after the new URL commits; if the commit definitely fails, the new file is
    deleted and the previous photo stays intact.
    """
    filename = save_avatar(file_bytes, content_type)
    new_url = f"{_AVATAR_URL_PREFIX}{filename}"
    try:
        user = _locked_user(db, current_user)
        previous = _avatar_filename(user.avatar_url)
        user.avatar_url = new_url
        db.add(user)
        db.commit()
    except Exception:
        db.rollback()
        # A failed commit normally means the URL never landed, but a transport
        # error can leave the result ambiguous. Only delete the file when the
        # database definitely does not reference it.
        stored = None
        try:
            stored = (
                db.query(User.avatar_url)
                .filter(User.user_id == current_user.user_id)
                .scalar()
            )
        except Exception:
            # Query failed (e.g., transport error). Commit may have succeeded.
            # Retain the new file; a future reconciliation can clean up if needed.
            stored = new_url
        if stored != new_url:
            delete_avatar_file(filename)
        raise
    if previous and previous != filename:
        delete_avatar_file(previous)
    return {"avatar_url": new_url}


def remove_my_avatar(db: Session, current_user) -> None:
    """Clear the caller's avatar; the UI falls back to their initials.

    The row is locked before reading the stored URL so an overlapping upload
    cannot be cleared by a stale read. The file is removed only after the NULL
    commits.
    """
    user = _locked_user(db, current_user)
    previous = _avatar_filename(user.avatar_url)
    user.avatar_url = None
    db.add(user)
    db.commit()
    if previous:
        delete_avatar_file(previous)


def user_email_address(db: Session, user: User) -> str | None:
    """Resolve the legacy role-based email address for an account, or None.

    This helper remains for callers that explicitly need the linked person or
    school address. Password recovery uses account_email_address() instead so
    it can honor the account's own delivery address first.
    """
    if user.role == "submaster":
        return user.email or None
    if user.role == "admin":
        school = db.query(School).filter(School.school_id == user.school_id).first()
        return school.primary_email if school else None
    if user.role in ("teacher", "staff", "pilot", "subadmin"):
        person = db.query(Staff).filter(Staff.staff_id == user.linked_person_id).first()
        return person.email if person else None
    if user.role == "parent":
        person = db.query(Parent).filter(Parent.parent_id == user.linked_person_id).first()
        return person.email if person else None
    return None


def _deliver_reset_token(email: str, raw_token: str, expires_minutes: int = RESET_TOKEN_TTL_MINUTES) -> None:
    """Email the one-time 6-digit reset OTP out of band. Best-effort: a
    delivery failure is logged and swallowed so it can never reveal whether
    the identifier is registered. Sent directly (not via the outbox) so the
    raw OTP is never persisted to the database at rest.

    When SMTP is unconfigured in development, the OTP is also written to the
    console log so the forgot-password flow is testable end-to-end without
    real email credentials. This path is dev-only and never reaches production
    (SMTP_HOST/SMTP_FROM are required there).
    """
    subject = platform_subject("Password Reset Request")
    text, html = render_email(
        greeting="Hello,",
        paragraphs=[
            "A password reset was requested for your Schoolers account.",
        ],
        details=[
            f"Your one-time 6-digit code is: {raw_token}",
            f"The code expires in {expires_minutes} minutes and can only be used once.",
        ],
        steps=[
            'Open the Schoolers sign-in page and click "Forgot password?".',
            "Enter your username or the email on file.",
            "Enter this code and set a new password.",
        ],
        closing="If you did not request this, you can safely ignore this email.",
        signature=platform_signature(),
    )
    sent = common.email.try_send_email([email], subject, text, html=html)
    if not sent and settings.ENV == "development":
        # SMTP unconfigured or down: surface the OTP in the dev logs so the
        # reset flow can be exercised without a mail relay. Never do this in
        # production — the OTP must only travel by email there.
        logger.warning(
            "DEV: password-reset OTP for %s (expires in %s minutes): %s",
            email,
            expires_minutes,
            raw_token,
        )


def _reset_token_digest(raw_token: str) -> str:
    """One-way digest so a leaked users row cannot be used to reset logins."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utcnow_naive() -> datetime:
    """`users.password_reset_token_expires_at` is a timezone-naive column, so
    compare against naive UTC consistently (Postgres and SQLite both return
    naive datetimes for it)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _issue_reset_token(db: Session, user: User) -> tuple[str, datetime]:
    """Issue a fresh one-time 6-digit reset OTP and return (raw_otp, expires_at)."""
    raw_token = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = _utcnow_naive() + timedelta(minutes=RESET_TOKEN_TTL_MINUTES)
    user.password_reset_token = _reset_token_digest(raw_token)
    user.password_reset_token_expires_at = expires_at
    db.add(user)
    db.commit()
    return raw_token, expires_at


def forgot_password_request(db: Session, identifier: str) -> tuple[str | None, datetime | None]:
    """
    Step 1: Verify that *identifier* is a username or email in the system.

    An anonymous caller can never tell registered accounts apart: the message
    is identical either way. When the account exists a one-time, short-lived
    6-digit reset OTP is issued and emailed to the account's address on file.
    The raw OTP is never returned in an API response — it is delivered out of
    band so merely knowing the identifier is not enough to take over the
    account.
    """
    user = find_user_by_identifier(db, identifier)
    if user is None:
        return None, None
    raw_token, expires_at = _issue_reset_token(db, user)
    email = account_email_address(db, user)
    if email:
        _deliver_reset_token(email, raw_token)
    return raw_token, expires_at


def _consume_reset_token(db: Session, user: User, raw_token: str) -> None:
    """Validate the supplied raw token against the stored digest and expiry."""
    if (
        not user.password_reset_token
        or not user.password_reset_token_expires_at
        or user.password_reset_token_expires_at < _utcnow_naive()
    ):
        raise UnauthorizedError(_GENERIC_INVALID_RESET_MESSAGE)
    expected = _reset_token_digest(raw_token)
    if not secrets.compare_digest(expected, user.password_reset_token):
        raise UnauthorizedError(_GENERIC_INVALID_RESET_MESSAGE)


def forgot_password_reset(db: Session, identifier: str, reset_token: str, new_password: str) -> User:
    """
    Step 3: Reset the password for the account matching *identifier*, but only
    when the caller also holds the one-time token issued at step 1. The failure
    and blank responses are identical whether the identifier is known or not.
    """
    user = find_user_by_identifier(db, identifier)
    if user is None:
        raise UnauthorizedError(_GENERIC_INVALID_RESET_MESSAGE)
    _consume_reset_token(db, user, reset_token)
    user.password_hash = hash_password(new_password)
    user.password_reset_token = None
    user.password_reset_token_expires_at = None
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ---- Sub-Master accounts: the Master-managed lifecycle ----


def _account_dict(user: User) -> dict:
    return {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role,
        "email": user.email,
        "is_active": user.is_active,
        "created_at": user.created_at,
    }


def list_privileged_accounts(db: Session) -> list[dict]:
    """Every Master and Sub-Master account, for the Master-facing roster."""
    rows = (
        db.query(User)
        .filter(User.role.in_(PRIVILEGED_ROLES))
        .order_by(User.role, User.username)
        .all()
    )
    return [_account_dict(user) for user in rows]


def create_submaster(db: Session, payload) -> dict:
    """Create a Sub-Master (router already restricted to Master callers).

    The role is assigned here and never read from the payload, so the
    endpoint cannot mint a Master or any other role no matter what a client
    sends. The password — supplied or generated — is returned exactly once
    with the creation response; only its bcrypt hash is persisted.
    """
    if (
        db.query(User.user_id)
        .filter(func.lower(User.username) == payload.username.lower())
        .first()
    ):
        raise ConflictError("Username is already taken")
    password = payload.password or generate_temp_password()
    user = User(
        school_id=None,
        role=SUBMASTER_ROLE,
        username=payload.username,
        email=payload.email or None,
        password_hash=hash_password(password),
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {**_account_dict(user), "password": password}


def _target_submaster(db: Session, current_user, user_id: int, action: str) -> User:
    """Fetch the target account and enforce the management rule.

    Unknown ids are 404. A Master target, an account of any other role, or a
    non-Master actor are all the same generic 403 from
    assert_can_manage_privileged — the response never describes what the id
    points at. Master accounts have no mutation API at all: even a Master
    actor may only mutate Sub-Master rows here.
    """
    user = db.query(User).filter(User.user_id == user_id).first()
    if user is None:
        raise NotFoundError("Account not found")
    assert_can_manage_privileged(current_user, user.role, action)
    return user


def update_submaster(db: Session, current_user, user_id: int, payload) -> dict:
    """Apply a partial update to a Sub-Master: email, activation, password."""
    user = _target_submaster(db, current_user, user_id, "update")
    if payload.email is not None:
        user.email = payload.email.strip() or None
    if payload.is_active is not None:
        user.is_active = payload.is_active
    if payload.password is not None:
        user.password_hash = hash_password(payload.password)
        user.password_reset_token = None
        user.password_reset_token_expires_at = None
    db.add(user)
    db.commit()
    db.refresh(user)
    return _account_dict(user)


def deactivate_submaster(db: Session, current_user, user_id: int) -> None:
    """Deactivate a Sub-Master — the system's soft-delete for users.

    Rows are never destroyed (a deactivated account keeps its audit trail and
    can be reactivated with PATCH is_active=true); deactivation immediately
    blocks new logins because identifier lookup only matches active rows.
    """
    user = _target_submaster(db, current_user, user_id, "delete")
    user.is_active = False
    db.add(user)
    db.commit()
