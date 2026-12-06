from collections import defaultdict
import time

from fastapi import APIRouter, Depends, File, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from common.database import get_db
from common.dependencies import get_current_user, require_master_only, CurrentUser
from common.models import School, User
from common.exceptions import AppError, NotFoundError, UnauthorizedError
from common.storage import (
    AVATAR_MAX_BYTES,
    media_type_for_filename,
    resolve_avatar_path,
)
import service
from schemas import (
    LoginRequest, TokenResponse, RefreshRequest, RefreshResponse,
    ForgotPasswordRequest, ForgotPasswordVerifyRequest,
    ForgotPasswordResetRequest, ForgotPasswordResponse,
    ChangePasswordRequest, ChangePasswordResponse,
    MyProfileRead, MyProfileUpdate, MyProfileAvatarRead,
    PrivilegedAccountCreate, PrivilegedAccountCreateResponse,
    PrivilegedAccountRead, PrivilegedAccountUpdate,
)

router = APIRouter(prefix="/auth", tags=["auth"])

# Identical for every caller so the responses can never be used to learn
# whether a username or email is registered. The reset code is delivered by
# email, never returned in the response.
REQUEST_MESSAGE = "If the username or email is registered, a one-time 6-digit reset code has been emailed to it."
RESET_MESSAGE = "Your password has been reset. You can now log in."

# Best-effort in-memory throttling of the anonymous reset endpoints so a caller
# cannot flood token delivery or continually invalidate a legitimate user's
# token. Limits are per process; a multi-worker production deployment should
# back these with shared storage.
_RESET_ATTEMPT_LIMIT = 5
_RESET_ATTEMPT_WINDOW_SECONDS = 15 * 60
_RESET_ISSUE_COOLDOWN_SECONDS = 60
_attempts: dict[str, list[float]] = defaultdict(list)  # key -> timestamps
_last_issue: dict[str, float] = {}  # identifier -> last token issue time


def _rate_limited(key: str, limit: int = _RESET_ATTEMPT_LIMIT, window: float = _RESET_ATTEMPT_WINDOW_SECONDS) -> bool:
    now = time.monotonic()
    recent = [t for t in _attempts[key] if now - t < window]
    _attempts[key] = recent
    if len(recent) >= limit:
        return True
    _attempts[key].append(now)
    return False


def _cooldown_active(identifier: str) -> bool:
    last = _last_issue.get(identifier)
    return last is not None and (time.monotonic() - last) < _RESET_ISSUE_COOLDOWN_SECONDS


def _record_issue(identifier: str) -> None:
    _last_issue[identifier] = time.monotonic()


def _forgot_password_response(message: str) -> dict:
    """Build a uniform response that never reveals whether an identifier is
    registered: the account fields and the reset code stay blank whether or not
    a user exists (the code is emailed out of band)."""
    return {
        "message": message,
        "reset_token": None,
        "reset_expires_at": None,
        "user_id": None,
        "identifier": None,
        "email": None,
    }


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    user = service.authenticate(db, payload.username, payload.password)
    return service.issue_tokens(user)


@router.post("/refresh", response_model=RefreshResponse)
def refresh(payload: RefreshRequest, db: Session = Depends(get_db)):
    access_token = service.refresh_access_token(db, payload.refresh_token)
    return {"access_token": access_token}


@router.post("/forgot-password", response_model=ForgotPasswordResponse)
def forgot_password(payload: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """
    Step 1 — submit a username or email address.

    The response is identical whether the identifier is registered or not.
    When it is, a short-lived one-time 6-digit OTP is issued and emailed to
    the account's address on file; it is never returned in this response.
    """
    if _rate_limited(payload.identifier.lower()):
        raise AppError("Too many reset requests. Try again later.", 429)
    if _cooldown_active(payload.identifier.lower()):
        return _forgot_password_response(REQUEST_MESSAGE)
    raw_token, _ = service.forgot_password_request(db, payload.identifier)
    if raw_token is not None:
        _record_issue(payload.identifier.lower())
    return _forgot_password_response(REQUEST_MESSAGE)


@router.post("/forgot-password/verify", response_model=ForgotPasswordResponse)
def forgot_password_verify(payload: ForgotPasswordVerifyRequest, db: Session = Depends(get_db)):
    """
    Step 2 — re-confirm the username or email before allowing a reset.
    Re-issues a fresh OTP (emailed out of band) for the account, with the
    same uniform response.
    """
    if _rate_limited(payload.identifier.lower()):
        raise AppError("Too many reset requests. Try again later.", 429)
    if _cooldown_active(payload.identifier.lower()):
        return _forgot_password_response(REQUEST_MESSAGE)
    raw_token, _ = service.forgot_password_request(db, payload.identifier)
    if raw_token is not None:
        _record_issue(payload.identifier.lower())
    return _forgot_password_response(REQUEST_MESSAGE)


@router.post("/forgot-password/reset", response_model=ForgotPasswordResponse)
def forgot_password_reset(payload: ForgotPasswordResetRequest, db: Session = Depends(get_db)):
    """
    Step 3 — set a new password using the OTP emailed at step 1.

    Requires the one-time 6-digit OTP; simply knowing a username or email is
    no longer enough to take over an account.
    """
    if _rate_limited(payload.identifier.lower(), limit=10):
        raise AppError("Too many reset attempts. Try again later.", 429)
    service.forgot_password_reset(db, payload.identifier, payload.otp, payload.new_password)
    return _forgot_password_response(RESET_MESSAGE)


@router.get("/me")
def me(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Identity plus the caller's school name and logo.

    Every role needs its own school's name and logo in the sidebar, but
    GET /schools is master-only and GET /schools/{id} is master/admin-only,
    so a teacher, pilot or parent cannot read it there. This is the one
    endpoint every authenticated role can reach, so the branding travels
    with the session instead of forcing a widened permission.

    It also carries the caller's own username, email and display name, which
    is what the profile page shows. Those come from the session's user_id
    rather than from any request parameter, so a caller cannot read anyone
    else's account details here.
    """
    school_name = None
    school_logo_url = None
    school = None
    if current_user.school_id is not None:
        school = db.query(School).filter(School.school_id == current_user.school_id).first()
        if school is not None:
            school_name = school.name
            school_logo_url = school.logo_url

    # A teacher's dashboard must not guess whether examinations are enabled or
    # which marking system the school uses. Those are school facts, but the
    # feature endpoint is master/admin-only, so the one endpoint every
    # authenticated role can reach carries the small teacher-safe subset.
    # The full feature set stays behind /schools/{id}/features.
    features = None
    marking_system = None
    if school is not None and current_user.role == "teacher":
        features = {"examinations_enabled": school.examinations_enabled}
        marking_system = school.marking_system

    username = None
    email = None
    display_name = None
    user = db.query(User).filter(User.user_id == current_user.user_id).first()
    if user is not None:
        username = user.username
        email = service.account_email_address(db, user)
        display_name = service.display_name_for(db, user.role, user.linked_person_id)

    return {
        "user_id": current_user.user_id,
        "role": current_user.role,
        "school_id": current_user.school_id,
        "linked_person_id": current_user.linked_person_id,
        "school_name": school_name,
        "school_logo_url": school_logo_url,
        "username": username,
        "email": email,
        "display_name": display_name or username,
        "features": features,
        "marking_system": marking_system,
    }


@router.post("/change-password", response_model=ChangePasswordResponse)
def change_password(
    payload: ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Let a signed-in user rotate their own password.

    Separate from the anonymous forgot-password flow: this one requires both a
    valid access token and the current password, so a leaked token alone cannot
    change the credential.
    """
    user = db.query(User).filter(User.user_id == current_user.user_id).first()
    if user is None:
        raise UnauthorizedError("User no longer exists")
    service.change_password(db, user, payload.current_password, payload.new_password)
    return {"message": "Your password has been changed."}


@router.get("/me/profile", response_model=MyProfileRead)
def my_profile(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """The caller's own profile, assembled from the records each role owns.

    There is no user-id path or query parameter: the account is resolved from
    the access token, so this endpoint can never be pointed at someone else.
    Fields no table backs are omitted rather than invented.
    """
    return service.get_my_profile(db, current_user)


@router.patch("/me/profile", response_model=MyProfileRead)
def update_my_profile(
    payload: MyProfileUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Edit the caller's own profile within the role's field allowlist.

    Unknown keys are rejected by the schema; known keys outside the role's
    allowlist are rejected by the service with 403. Role, school, username,
    email and activation state are not part of the payload at all.
    """
    return service.update_my_profile(db, current_user, payload)


@router.post("/me/avatar", response_model=MyProfileAvatarRead, status_code=201)
def upload_my_avatar(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Upload or replace the caller's profile photo (JPEG/PNG/WebP, <= 2 MB).

    Synchronous on purpose: validation, hashing, the file write and the database
    commit all block. A ``def`` handler runs on FastAPI's threadpool, so one
    upload cannot stall the single-worker auth event loop. The bytes are
    validated against the declared type server-side, stored under a UUID
    filename, and served from an unguessable URL. The old file is only removed
    after the new reference is saved.
    """
    data = file.file.read(AVATAR_MAX_BYTES + 1)
    try:
        return service.set_my_avatar(
            db, current_user, data, file.content_type or ""
        )
    except ValueError as exc:
        raise AppError(str(exc)) from None


@router.delete("/me/avatar", status_code=204)
def delete_my_avatar(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Remove the caller's profile photo; the UI falls back to their initials."""
    service.remove_my_avatar(db, current_user)
    return Response(status_code=204)


@router.get("/avatars/{filename}")
def serve_avatar(filename: str):
    """Serve an avatar by its minted UUID filename.

    The filename is validated against the exact pattern the upload path mints,
    which rejects traversal and guesses before touching the filesystem. The
    URL is unguessable and the bytes immutable, so it is cheap to cache.
    """
    try:
        path = resolve_avatar_path(filename)
    except FileNotFoundError:
        raise NotFoundError("Profile photo not found") from None
    return FileResponse(
        path,
        media_type=media_type_for_filename(filename),
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


# ---- Sub-Master accounts: Master-only lifecycle ----
#
# Every endpoint below uses the strict require_master_only dependency rather
# than the operational require_role("master"): Sub-Masters inherit the whole
# master operational surface, but privileged-account management — the roster,
# creation, updates, password rotation and deactivation — must never be
# reachable by a Sub-Master. The guards double up on purpose: the dependency
# keeps non-Masters out entirely, and service-level
# assert_can_manage_privileged confines Master actors to Sub-Master targets,
# so there is no path by which even a Master row gets mutated here.


@router.get("/privileged-accounts", response_model=list[PrivilegedAccountRead])
def list_privileged_accounts(
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_master_only),
):
    """Master-only: every Master and Sub-Master account, for the roster."""
    return service.list_privileged_accounts(db)


@router.post("/privileged-accounts", response_model=PrivilegedAccountCreateResponse, status_code=201)
def create_privileged_account(
    payload: PrivilegedAccountCreate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_master_only),
):
    """Create a Sub-Master account; the role is fixed server-side.

    The payload has no role field, so this can never mint a Master. The
    plaintext password in the response is the only time it is ever returned.
    """
    return service.create_submaster(db, payload)


@router.patch("/privileged-accounts/{user_id}", response_model=PrivilegedAccountRead)
def update_privileged_account(
    user_id: int,
    payload: PrivilegedAccountUpdate,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_master_only),
):
    """Update a Sub-Master: email, activation state, or password rotation.

    Master targets are refused with the same generic 403 as any
    non-privileged target — Master rows have no mutation API at all.
    """
    return service.update_submaster(db, current_user, user_id, payload)


@router.delete("/privileged-accounts/{user_id}", status_code=204)
def delete_privileged_account(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: CurrentUser = Depends(require_master_only),
):
    """Deactivate a Sub-Master (soft-delete; reversible via PATCH is_active)."""
    service.deactivate_submaster(db, current_user, user_id)
    return Response(status_code=204)
