"""Read model for the staff web app: the whole dataset in one call.

The staff UI mirrors the database in memory and runs its rule checks locally, so it loads everything once
here and refetches after a write. Every write still goes through the per-domain endpoints, which enforce the
rules server-side; this endpoint is read-only. Staff-only, and the password hash is never included.

Keys match the frontend's table names (src/mock/data.ts); each value is the raw rows (UPPER_SNAKE columns),
which the client maps to its camelCase types.
"""
from fastapi import APIRouter, Depends

from utilities import db
from utilities.rbac import CurrentUser, require_staff

router = APIRouter(tags=["snapshot"])

# frontend array name -> table. AK_USER_ACCOUNT is handled separately to drop PASSWORD_HASH.
TABLES = {
    "ships": "AK_SHIP",
    "ports": "AK_PORT",
    "stateroomTypes": "AK_STATEROOM_TYPE",
    "entertainment": "AK_ENTERTAINMENT",
    "packages": "AK_PACKAGE",
    "staterooms": "AK_STATEROOM",
    "entertainmentUnits": "AK_ENTERTAINMENT_UNIT",
    "restaurants": "AK_RESTAURANT",
    "trips": "AK_TRIP",
    "tripSegments": "AK_TRIP_SEGMENT",
    "tripStaterooms": "AK_TRIP_STATEROOM",
    "passengers": "AK_PASSENGER",
    "staffAccounts": "AK_STAFF_ACCOUNT",
    "passengerAccounts": "AK_PASSENGER_ACCOUNT",
    "guestGroups": "AK_GUEST_GROUP",
    "groupMembers": "AK_GROUP_MEMBER",
    "stateroomBookings": "AK_STATEROOM_BOOKING",
    "cabinOccupancy": "AK_CABIN_OCCUPANCY",
    "passengerPackages": "AK_PASSENGER_PACKAGE",
    "entReservations": "AK_ENT_RESERVATION",
    "entReservationGuests": "AK_ENT_RESERVATION_GUEST",
    "payments": "AK_PAYMENT",
}


@router.get("/snapshot")
def snapshot(user: CurrentUser = Depends(require_staff)):
    # The staff/user account tables back admin-only screens (Staff Accounts, Passenger Logins,
    # the admin dashboard); a non-admin agent's screens never read them, and otherwise the rows
    # sit in the browser for any staff level. So they are withheld below ADMIN — returned as
    # empty arrays (the client maps every key, so the keys must still be present).
    # passengerAccounts stays for all staff: the booking desk shows whether a guest has a portal
    # login, and those rows carry only ACCOUNT_ID + PASSENGER_ID (no secrets).
    is_admin = user.permission_level == "ADMIN"
    skip = set() if is_admin else {"AK_STAFF_ACCOUNT"}
    data = {key: db.query(f"SELECT * FROM {table}") for key, table in TABLES.items() if table not in skip}
    if not is_admin:
        data["staffAccounts"] = []
    data["userAccounts"] = db.query(
        "SELECT ACCOUNT_ID, USERNAME, IS_ACTIVE, MUST_CHANGE_PASSWORD, CREATED_DATE, CREATED_BY, ACCOUNT_TYPE "
        "FROM AK_USER_ACCOUNT"
    ) if is_admin else []
    return {"success": True, "data": data}
