"""Authentication + role-based authorization.

Every protected route depends on `get_current_user`, which verifies the bearer
JWT and re-loads the account from the DB (so deactivation and permission changes
take effect immediately — we never trust stale token claims for authorization).

Roles (handoff §4): staff have a PERMISSION_LEVEL — ADMIN > TRIPS_AND_BOOKINGS >
BOOKINGS_ONLY; passengers are a separate account type. All checks are server-side.
"""
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header, HTTPException, status

from utilities import db, security

# Staff permission hierarchy (higher number = more access).
PERMISSION_RANK = {
    "BOOKINGS_ONLY": 1,
    "TRIPS_AND_BOOKINGS": 2,
    "ADMIN": 3,
}


@dataclass
class CurrentUser:
    account_id: int
    username: str
    account_type: str            # 'STAFF' | 'PASSENGER'
    permission_level: str | None  # staff only
    must_change_password: bool

    def has_permission(self, minimum: str) -> bool:
        if self.account_type != "STAFF" or self.permission_level is None:
            return False
        return PERMISSION_RANK.get(self.permission_level, 0) >= PERMISSION_RANK[minimum]


def _unauthorized(detail: str):
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def get_current_user(authorization: str | None = Header(default=None)) -> CurrentUser:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise _unauthorized("Missing bearer token")
    token = authorization.split(" ", 1)[1].strip()
    try:
        payload = security.decode_token(token)
    except jwt.PyJWTError:
        raise _unauthorized("Invalid or expired token")

    row = db.query_one(
        """
        SELECT u.ACCOUNT_ID, u.USERNAME, u.ACCOUNT_TYPE, u.IS_ACTIVE,
               u.MUST_CHANGE_PASSWORD, s.PERMISSION_LEVEL
        FROM AK_USER_ACCOUNT u
        LEFT JOIN AK_STAFF_ACCOUNT s ON s.ACCOUNT_ID = u.ACCOUNT_ID
        WHERE u.ACCOUNT_ID = %s
        """,
        (payload.get("sub"),),
    )
    if not row:
        raise _unauthorized("Account not found")
    if row["IS_ACTIVE"] != "T":
        raise _unauthorized("Account is inactive")

    return CurrentUser(
        account_id=row["ACCOUNT_ID"],
        username=row["USERNAME"],
        account_type=row["ACCOUNT_TYPE"],
        permission_level=row["PERMISSION_LEVEL"],
        must_change_password=row["MUST_CHANGE_PASSWORD"] == "T",
    )


def _assert_password_current(user: CurrentUser) -> None:
    """Block an account that still owes a forced password change from doing real work.
    The authorization gates below call this, but `get_current_user` itself does not — so
    /auth/me and /auth/change-password stay reachable for the account to clear the flag."""
    if user.must_change_password:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="You must change your password before using the app.",
        )


def require_staff(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if user.account_type != "STAFF":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Staff access required")
    _assert_password_current(user)
    return user


def require_passenger(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
    if user.account_type != "PASSENGER":
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Passenger access required")
    _assert_password_current(user)
    return user


def require_permission(minimum: str):
    """Dependency factory: require a staff permission level >= `minimum`."""

    def dependency(user: CurrentUser = Depends(get_current_user)) -> CurrentUser:
        if not user.has_permission(minimum):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail=f"Requires permission level {minimum} or higher",
            )
        _assert_password_current(user)
        return user

    return dependency
