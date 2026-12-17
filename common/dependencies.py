"""
FastAPI dependencies for authentication and tenancy scoping.
Every protected route depends on `get_current_user`, and most also apply
`require_role(...)`. School-scoped modules read `current_user.school_id`
from here rather than trusting a school_id in the request.
"""
from dataclasses import dataclass

from fastapi import Depends, Header
from jose import JWTError
from sqlalchemy.orm import Session

from common.audit import set_current_actor
from common.authz import MASTER_ROLE, is_master_like, role_allowed
from common.database import get_db
from common.security import decode_token
from common.exceptions import UnauthorizedError, ForbiddenError


@dataclass
class CurrentUser:
    user_id: int
    role: str
    school_id: int | None
    linked_person_id: int | None = None


# async on purpose: a sync dependency runs in a threadpool with a copied
# context, which would discard set_current_actor() below — as async it runs in
# the request's event-loop context so the audit listener sees the actor.
async def get_current_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> CurrentUser:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise UnauthorizedError("Missing or malformed Authorization header")
    token = authorization.split(" ", 1)[1]
    try:
        payload = decode_token(token)
    except JWTError:
        raise UnauthorizedError("Invalid or expired token")
    if payload.get("type") != "access":
        raise UnauthorizedError("Not an access token")
    user_id = int(payload["sub"])
    set_current_actor(user_id)
    return CurrentUser(
        user_id=user_id,
        role=payload["role"],
        school_id=payload.get("school_id"),
        linked_person_id=payload.get("linked_person_id"),
    )


def require_role(*allowed_roles: str):
    """Dependency factory: require_role("admin", "master") etc.

    Admission uses common.authz.role_allowed: a Sub-Master is admitted
    wherever a Master is and a Sub-Admin wherever an Admin is (operational
    inheritance), so guarded endpoints do not each need editing, while roles
    never granted to those tiers (e.g. parent/teacher for master guards, or
    master guards for Sub-Admin) still deny exactly as before.
    """
    def _checker(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not role_allowed(current_user.role, allowed_roles):
            raise ForbiddenError(f"Role '{current_user.role}' cannot access this endpoint")
        return current_user
    return _checker


def require_master_only(current_user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    """Dependency: exactly the Master role — the strictest guard.

    Use for endpoints a Sub-Master must never reach (privileged-account
    management and anything else reserved to Master). Ordinary operational
    endpoints keep require_role("master"), which now admits Sub-Master too.
    """
    if current_user.role != MASTER_ROLE:
        raise ForbiddenError(f"Role '{current_user.role}' cannot access this endpoint")
    return current_user


def require_active_account(
    current_user: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CurrentUser:
    """Dependency: reject a token whose account was deactivated after it was issued.

    Access tokens stay valid until they expire (eight hours by default), so a
    state-changing endpoint cannot rely on the role claim alone: the account is
    re-checked against the database before the write is allowed.
    """
    from common.models import User

    user = db.query(User).filter(User.user_id == current_user.user_id).first()
    if user is None or not user.is_active:
        raise UnauthorizedError("This account is no longer active")
    return current_user


def require_active_role(*allowed_roles: str):
    """Dependency factory: require_role plus a live account and live role check.

    Access tokens are hours-long snapshots: an account deactivated *or demoted*
    after its token was issued must lose write access immediately, not when the
    token expires. ``require_active_account`` covers the deactivated case; this
    checker additionally re-reads the account's current role from the database
    and re-applies the admission rule to it, so a token still carrying an old
    privileged role cannot act under it.
    """
    def _checker(
        current_user: CurrentUser = Depends(require_role(*allowed_roles)),
        _active: CurrentUser = Depends(require_active_account),
        db: Session = Depends(get_db),
    ) -> CurrentUser:
        from common.models import User

        user = db.query(User).filter(User.user_id == current_user.user_id).first()
        # The DB row is authoritative; the token role claim is not re-consulted.
        if user is None or not role_allowed(user.role, allowed_roles):
            raise ForbiddenError(
                f"Role '{current_user.role}' cannot access this endpoint"
            )
        return current_user
    return _checker


def require_active_master_only(
    current_user: CurrentUser = Depends(require_master_only),
    _active: CurrentUser = Depends(require_active_account),
) -> CurrentUser:
    """Dependency: exactly the Master role, on a currently active account."""
    return current_user


def require_school_scope(current_user: CurrentUser = Depends(get_current_user)) -> int:
    """For endpoints scoped to the caller's own school (everyone except master-like)."""
    if is_master_like(current_user.role):
        raise ForbiddenError("Master Admin must specify a school_id explicitly")
    if current_user.school_id is None:
        raise ForbiddenError("User is not associated with a school")
    return current_user.school_id


def require_examinations_enabled(db: Session, school_id: int) -> None:
    """B1 rollout gate: per-school opt-in for the examination framework.

    Call with the already-resolved school id on every NEW examination/marks
    endpoint (years through results, settings, promotions, import/export).
    Legacy paths never call this, so the flag cannot disable legacy marks
    by construction. Missing rows and False both deny (fail safe).
    """
    require_feature_enabled(db, school_id, "examinations_enabled")


# User-facing denial copy per enforced feature flag. Kept here so every
# endpoint that guards a feature returns the same message.
FEATURE_DENIALS = {
    "route_enabled": "Route management is not enabled for this school",
    "website_enabled": "School website is not enabled for this school",
    "fees_enabled": "Fee management is not enabled for this school",
    "salary_enabled": "Salary management is not enabled for this school",
    "examinations_enabled": "Examinations are not enabled for this school",
}


def require_feature_enabled(db: Session, school_id: int, feature: str) -> None:
    """Deny when a school's feature flag is off (fail safe on a missing row).

    The school id must already be resolved server-side; this never reads an id
    supplied by the client for a different school.
    """
    from common.models import School

    school = db.query(School).filter(School.school_id == school_id).first()
    if school is None or not getattr(school, feature, False):
        raise ForbiddenError(FEATURE_DENIALS.get(feature, "Feature is not enabled for this school"))


def require_feature(feature: str):
    """Dependency: resolve the caller's own school, then require one feature.

    Drop-in replacement for ``require_school_scope`` on an endpoint that only
    exists when the school has bought/been granted that feature.
    """
    def _checker(
        school_id: int = Depends(require_school_scope),
        db: Session = Depends(get_db),
    ) -> int:
        require_feature_enabled(db, school_id, feature)
        return school_id
    return _checker
