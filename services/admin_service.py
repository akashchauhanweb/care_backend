"""Admin console (handoff §5.1 + §4): global catalogs and staff accounts.

All routes require PERMISSION_LEVEL = ADMIN. Catalogs are global reference data
reused across ships/trips (ports, stateroom types, entertainment, packages).
Enum/range validation happens here (clean 422s) on top of the DB CHECK constraints.
"""
from enum import Enum

import pymysql
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from utilities import audit, db, security
from utilities.security import Password
from utilities.rbac import CurrentUser, require_permission

router = APIRouter(prefix="/admin", tags=["admin"])

# Every admin route depends on this.
require_admin = require_permission("ADMIN")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _get_or_404(sql: str, params: tuple, label: str) -> dict:
    row = db.query_one(sql, params)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"{label} not found")
    return row


def _in_use_409(label: str):
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail=f"{label} is referenced by other records and cannot be deleted",
    )


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #
class PackageCategory(str, Enum):
    BEVERAGE = "BEVERAGE"
    INTERNET = "INTERNET"
    DINING = "DINING"


class PricingUnit(str, Enum):
    PER_NIGHT = "PER_NIGHT"
    PER_TRIP = "PER_TRIP"


class PermissionLevel(str, Enum):
    ADMIN = "ADMIN"
    TRIPS_AND_BOOKINGS = "TRIPS_AND_BOOKINGS"
    BOOKINGS_ONLY = "BOOKINGS_ONLY"


# =========================================================================== #
# Ports
# =========================================================================== #
class PortIn(BaseModel):
    port_name: str = Field(min_length=1, max_length=100)
    street_address: str = Field(min_length=1, max_length=150)
    city: str = Field(min_length=1, max_length=60)
    state: str | None = Field(default=None, max_length=60)
    country: str = Field(min_length=1, max_length=60)
    postal_code: str | None = Field(default=None, max_length=12)
    nearest_airport_name: str = Field(min_length=1, max_length=100)
    num_parking_spots: int = Field(ge=0)


@router.get("/ports")
def list_ports(_: CurrentUser = Depends(require_admin)):
    return {"success": True, "data": db.query("SELECT * FROM AK_PORT ORDER BY PORT_NAME")}


@router.post("/ports", status_code=201)
def create_port(body: PortIn, _: CurrentUser = Depends(require_admin)):
    new_id = db.insert(
        """
        INSERT INTO AK_PORT
            (PORT_NAME, STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE,
             NEAREST_AIRPORT_NAME, NUM_PARKING_SPOTS)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (body.port_name, body.street_address, body.city, body.state, body.country,
         body.postal_code, body.nearest_airport_name, body.num_parking_spots),
    )
    return {"success": True, "port_id": new_id}


@router.put("/ports/{port_id}")
def update_port(port_id: int, body: PortIn, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT PORT_ID FROM AK_PORT WHERE PORT_ID = %s", (port_id,), "Port")
    db.execute(
        """
        UPDATE AK_PORT SET PORT_NAME=%s, STREET_ADDRESS=%s, CITY=%s, STATE=%s,
            COUNTRY=%s, POSTAL_CODE=%s, NEAREST_AIRPORT_NAME=%s, NUM_PARKING_SPOTS=%s
        WHERE PORT_ID=%s
        """,
        (body.port_name, body.street_address, body.city, body.state, body.country,
         body.postal_code, body.nearest_airport_name, body.num_parking_spots, port_id),
    )
    return {"success": True}


@router.delete("/ports/{port_id}")
def delete_port(port_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT PORT_ID FROM AK_PORT WHERE PORT_ID = %s", (port_id,), "Port")
    try:
        db.execute("DELETE FROM AK_PORT WHERE PORT_ID = %s", (port_id,))
    except pymysql.err.IntegrityError:
        raise _in_use_409("Port")
    return {"success": True}


# =========================================================================== #
# Stateroom types
# =========================================================================== #
class StateroomTypeIn(BaseModel):
    type_name: str = Field(min_length=1, max_length=60)
    size_sqft: int = Field(gt=0)
    num_beds: int = Field(gt=0)
    num_bathrooms: float = Field(gt=0)
    num_balconies: int = Field(ge=0)


@router.get("/stateroom-types")
def list_stateroom_types(_: CurrentUser = Depends(require_admin)):
    return {"success": True, "data": db.query("SELECT * FROM AK_STATEROOM_TYPE ORDER BY SIZE_SQFT DESC")}


@router.post("/stateroom-types", status_code=201)
def create_stateroom_type(body: StateroomTypeIn, _: CurrentUser = Depends(require_admin)):
    new_id = db.insert(
        """
        INSERT INTO AK_STATEROOM_TYPE (TYPE_NAME, SIZE_SQFT, NUM_BEDS, NUM_BATHROOMS, NUM_BALCONIES)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (body.type_name, body.size_sqft, body.num_beds, body.num_bathrooms, body.num_balconies),
    )
    return {"success": True, "stateroom_type_id": new_id}


@router.put("/stateroom-types/{type_id}")
def update_stateroom_type(type_id: int, body: StateroomTypeIn, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT STATEROOM_TYPE_ID FROM AK_STATEROOM_TYPE WHERE STATEROOM_TYPE_ID=%s", (type_id,), "Stateroom type")
    db.execute(
        """
        UPDATE AK_STATEROOM_TYPE SET TYPE_NAME=%s, SIZE_SQFT=%s, NUM_BEDS=%s,
            NUM_BATHROOMS=%s, NUM_BALCONIES=%s WHERE STATEROOM_TYPE_ID=%s
        """,
        (body.type_name, body.size_sqft, body.num_beds, body.num_bathrooms, body.num_balconies, type_id),
    )
    return {"success": True}


@router.delete("/stateroom-types/{type_id}")
def delete_stateroom_type(type_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT STATEROOM_TYPE_ID FROM AK_STATEROOM_TYPE WHERE STATEROOM_TYPE_ID=%s", (type_id,), "Stateroom type")
    try:
        db.execute("DELETE FROM AK_STATEROOM_TYPE WHERE STATEROOM_TYPE_ID=%s", (type_id,))
    except pymysql.err.IntegrityError:
        raise _in_use_409("Stateroom type")
    return {"success": True}


# =========================================================================== #
# Entertainment
# =========================================================================== #
class EntertainmentIn(BaseModel):
    entertainment_name: str = Field(min_length=1, max_length=60)
    fee_usd: float = Field(ge=0, default=0)
    min_age: int | None = Field(default=None, ge=0)


@router.get("/entertainment")
def list_entertainment(_: CurrentUser = Depends(require_admin)):
    return {"success": True, "data": db.query("SELECT * FROM AK_ENTERTAINMENT ORDER BY ENTERTAINMENT_NAME")}


@router.post("/entertainment", status_code=201)
def create_entertainment(body: EntertainmentIn, _: CurrentUser = Depends(require_admin)):
    new_id = db.insert(
        "INSERT INTO AK_ENTERTAINMENT (ENTERTAINMENT_NAME, FEE_USD, MIN_AGE) VALUES (%s, %s, %s)",
        (body.entertainment_name, body.fee_usd, body.min_age),
    )
    return {"success": True, "entertainment_id": new_id}


@router.put("/entertainment/{ent_id}")
def update_entertainment(ent_id: int, body: EntertainmentIn, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT ENTERTAINMENT_ID FROM AK_ENTERTAINMENT WHERE ENTERTAINMENT_ID=%s", (ent_id,), "Entertainment")
    db.execute(
        "UPDATE AK_ENTERTAINMENT SET ENTERTAINMENT_NAME=%s, FEE_USD=%s, MIN_AGE=%s WHERE ENTERTAINMENT_ID=%s",
        (body.entertainment_name, body.fee_usd, body.min_age, ent_id),
    )
    return {"success": True}


@router.delete("/entertainment/{ent_id}")
def delete_entertainment(ent_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT ENTERTAINMENT_ID FROM AK_ENTERTAINMENT WHERE ENTERTAINMENT_ID=%s", (ent_id,), "Entertainment")
    try:
        db.execute("DELETE FROM AK_ENTERTAINMENT WHERE ENTERTAINMENT_ID=%s", (ent_id,))
    except pymysql.err.IntegrityError:
        raise _in_use_409("Entertainment")
    return {"success": True}


# =========================================================================== #
# Packages
# =========================================================================== #
class PackageIn(BaseModel):
    package_name: str = Field(min_length=1, max_length=80)
    package_category: PackageCategory
    pricing_unit: PricingUnit
    price_usd: float = Field(ge=0)
    min_age: int | None = Field(default=None, ge=0)


@router.get("/packages")
def list_packages(_: CurrentUser = Depends(require_admin)):
    return {"success": True, "data": db.query("SELECT * FROM AK_PACKAGE ORDER BY PACKAGE_CATEGORY, PACKAGE_NAME")}


@router.post("/packages", status_code=201)
def create_package(body: PackageIn, _: CurrentUser = Depends(require_admin)):
    new_id = db.insert(
        """
        INSERT INTO AK_PACKAGE (PACKAGE_NAME, PACKAGE_CATEGORY, PRICING_UNIT, PRICE_USD, MIN_AGE)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (body.package_name, body.package_category.value, body.pricing_unit.value, body.price_usd, body.min_age),
    )
    return {"success": True, "package_id": new_id}


@router.put("/packages/{package_id}")
def update_package(package_id: int, body: PackageIn, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT PACKAGE_ID FROM AK_PACKAGE WHERE PACKAGE_ID=%s", (package_id,), "Package")
    db.execute(
        """
        UPDATE AK_PACKAGE SET PACKAGE_NAME=%s, PACKAGE_CATEGORY=%s, PRICING_UNIT=%s,
            PRICE_USD=%s, MIN_AGE=%s WHERE PACKAGE_ID=%s
        """,
        (body.package_name, body.package_category.value, body.pricing_unit.value, body.price_usd, body.min_age, package_id),
    )
    return {"success": True}


@router.delete("/packages/{package_id}")
def delete_package(package_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT PACKAGE_ID FROM AK_PACKAGE WHERE PACKAGE_ID=%s", (package_id,), "Package")
    try:
        db.execute("DELETE FROM AK_PACKAGE WHERE PACKAGE_ID=%s", (package_id,))
    except pymysql.err.IntegrityError:
        raise _in_use_409("Package")
    return {"success": True}


# =========================================================================== #
# Staff accounts
# =========================================================================== #
class StaffCreateIn(BaseModel):
    username: str = Field(min_length=3, max_length=120)
    password: Password
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    permission_level: PermissionLevel


class StaffUpdateIn(BaseModel):
    first_name: str | None = Field(default=None, min_length=1, max_length=60)
    last_name: str | None = Field(default=None, min_length=1, max_length=60)
    username: str | None = Field(default=None, min_length=3, max_length=120)
    permission_level: PermissionLevel | None = None
    is_active: bool | None = None


@router.get("/staff")
def list_staff(_: CurrentUser = Depends(require_admin)):
    rows = db.query(
        """
        SELECT u.ACCOUNT_ID, u.USERNAME, u.IS_ACTIVE, u.MUST_CHANGE_PASSWORD,
               u.CREATED_DATE, u.CREATED_BY, s.FIRST_NAME, s.LAST_NAME, s.PERMISSION_LEVEL
        FROM AK_USER_ACCOUNT u
        JOIN AK_STAFF_ACCOUNT s ON s.ACCOUNT_ID = u.ACCOUNT_ID
        ORDER BY u.ACCOUNT_ID
        """
    )
    return {"success": True, "data": rows}


@router.post("/staff", status_code=201)
def create_staff(body: StaffCreateIn, admin: CurrentUser = Depends(require_admin)):
    if db.query_one("SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = %s", (body.username,)):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Username already exists")

    password_hash = security.hash_password(body.password)
    with db.transaction() as cur:
        audit.set_actor(admin, cur)  # the admin creating this account (AK_USER_ACCOUNT audit trigger)
        cur.execute(
            """
            INSERT INTO AK_USER_ACCOUNT
                (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, CREATED_DATE, CREATED_BY, ACCOUNT_TYPE)
            VALUES (%s, %s, 'T', 'T', NOW(), %s, 'STAFF')
            """,
            (body.username, password_hash, admin.account_id),
        )
        account_id = cur.lastrowid
        cur.execute(
            "INSERT INTO AK_STAFF_ACCOUNT (ACCOUNT_ID, FIRST_NAME, LAST_NAME, PERMISSION_LEVEL) VALUES (%s, %s, %s, %s)",
            (account_id, body.first_name, body.last_name, body.permission_level.value),
        )
    # New staff must reset their password on first login.
    return {"success": True, "account_id": account_id, "must_change_password": True}


@router.put("/staff/{account_id}")
def update_staff(account_id: int, body: StaffUpdateIn, admin: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT ACCOUNT_ID FROM AK_STAFF_ACCOUNT WHERE ACCOUNT_ID = %s", (account_id,), "Staff account")

    # Guard against an admin locking themselves out.
    if account_id == admin.account_id:
        if body.is_active is False:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="You cannot deactivate your own account")
        if body.permission_level is not None and body.permission_level != PermissionLevel.ADMIN:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="You cannot demote your own admin account")

    new_username = body.username.strip() if body.username is not None else None
    if new_username is not None and db.query_one(
        "SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = %s AND ACCOUNT_ID <> %s",
        (new_username, account_id),
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Username already exists")

    with db.transaction() as cur:
        audit.set_actor(admin, cur)  # the admin editing this account (AK_USER_ACCOUNT audit trigger)
        if body.first_name is not None or body.last_name is not None or body.permission_level is not None:
            sets, vals = [], []
            if body.first_name is not None:
                sets.append("FIRST_NAME = %s"); vals.append(body.first_name.strip())
            if body.last_name is not None:
                sets.append("LAST_NAME = %s"); vals.append(body.last_name.strip())
            if body.permission_level is not None:
                sets.append("PERMISSION_LEVEL = %s"); vals.append(body.permission_level.value)
            vals.append(account_id)
            cur.execute(f"UPDATE AK_STAFF_ACCOUNT SET {', '.join(sets)} WHERE ACCOUNT_ID = %s", tuple(vals))
        if new_username is not None or body.is_active is not None:
            sets, vals = [], []
            if new_username is not None:
                sets.append("USERNAME = %s"); vals.append(new_username)
            if body.is_active is not None:
                sets.append("IS_ACTIVE = %s"); vals.append("T" if body.is_active else "F")
            vals.append(account_id)
            cur.execute(f"UPDATE AK_USER_ACCOUNT SET {', '.join(sets)} WHERE ACCOUNT_ID = %s", tuple(vals))
    return {"success": True}


# A short, readable temporary password: two words + 4 digits (e.g. Harbor-Anchor-4821).
# Stored hashed; the holder must change it at first sign-in.
_PW_WORDS = ("Harbor", "Anchor", "Compass", "Mooring", "Beacon", "Tiller", "Galley", "Rudder")


def _temp_password() -> str:
    import secrets

    return f"{secrets.choice(_PW_WORDS)}-{secrets.choice(_PW_WORDS)}-{secrets.randbelow(9000) + 1000}"


@router.post("/staff/{account_id}/reset-password")
def reset_staff_password(account_id: int, admin: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT ACCOUNT_ID FROM AK_STAFF_ACCOUNT WHERE ACCOUNT_ID = %s", (account_id,), "Staff account")
    if account_id == admin.account_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Change your own password from the account menu instead",
        )
    temp = _temp_password()
    audit.set_actor(admin)  # the admin resetting this account's password (audit trigger)
    db.execute(
        "UPDATE AK_USER_ACCOUNT SET PASSWORD_HASH = %s, MUST_CHANGE_PASSWORD = 'T' WHERE ACCOUNT_ID = %s",
        (security.hash_password(temp), account_id),
    )
    return {"success": True, "temp_password": temp}


# =========================================================================== #
# Passenger portal logins
# =========================================================================== #
class PassengerLoginCreateIn(BaseModel):
    passenger_id: int


class PassengerLoginUpdateIn(BaseModel):
    is_active: bool


@router.post("/passenger-logins", status_code=201)
def create_passenger_login(body: PassengerLoginCreateIn, admin: CurrentUser = Depends(require_admin)):
    """Give a directory passenger a portal login: username = email, first password = DOB (DDMMYYYY)."""
    passenger = _get_or_404(
        "SELECT PASSENGER_ID, EMAIL, DATE_OF_BIRTH FROM AK_PASSENGER WHERE PASSENGER_ID = %s",
        (body.passenger_id,),
        "Passenger",
    )
    if not passenger["EMAIL"]:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="This passenger has no email to use as a username")
    if db.query_one(
        "SELECT ACCOUNT_ID FROM AK_PASSENGER_ACCOUNT WHERE PASSENGER_ID = %s", (body.passenger_id,)
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="This passenger already has a login")
    if db.query_one("SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = %s", (passenger["EMAIL"],)):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="That email is already a username")

    initial_password = passenger["DATE_OF_BIRTH"].strftime("%d%m%Y")
    with db.transaction() as cur:
        audit.set_actor(admin, cur)  # the admin creating this login (AK_USER_ACCOUNT audit trigger)
        cur.execute(
            """
            INSERT INTO AK_USER_ACCOUNT
                (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, CREATED_DATE, CREATED_BY, ACCOUNT_TYPE)
            VALUES (%s, %s, 'T', 'T', NOW(), %s, 'PASSENGER')
            """,
            (passenger["EMAIL"], security.hash_password(initial_password), admin.account_id),
        )
        account_id = cur.lastrowid
        cur.execute(
            "INSERT INTO AK_PASSENGER_ACCOUNT (ACCOUNT_ID, PASSENGER_ID) VALUES (%s, %s)",
            (account_id, body.passenger_id),
        )
    return {"success": True, "account_id": account_id, "must_change_password": True}


def _passenger_account_or_404(account_id: int) -> dict:
    return _get_or_404(
        """
        SELECT pa.ACCOUNT_ID, p.DATE_OF_BIRTH
        FROM AK_PASSENGER_ACCOUNT pa JOIN AK_PASSENGER p ON p.PASSENGER_ID = pa.PASSENGER_ID
        WHERE pa.ACCOUNT_ID = %s
        """,
        (account_id,),
        "Passenger login",
    )


@router.post("/passenger-logins/{account_id}/reset")
def reset_passenger_login(account_id: int, admin: CurrentUser = Depends(require_admin)):
    """Reset a passenger's portal password back to their date of birth (DDMMYYYY)."""
    row = _passenger_account_or_404(account_id)
    audit.set_actor(admin)  # the admin resetting this login (audit trigger)
    db.execute(
        "UPDATE AK_USER_ACCOUNT SET PASSWORD_HASH = %s, MUST_CHANGE_PASSWORD = 'T' WHERE ACCOUNT_ID = %s",
        (security.hash_password(row["DATE_OF_BIRTH"].strftime("%d%m%Y")), account_id),
    )
    return {"success": True}


@router.put("/passenger-logins/{account_id}")
def update_passenger_login(account_id: int, body: PassengerLoginUpdateIn, admin: CurrentUser = Depends(require_admin)):
    """Turn a passenger's portal login on or off."""
    _passenger_account_or_404(account_id)
    audit.set_actor(admin)  # the admin toggling this login (audit trigger)
    db.execute(
        "UPDATE AK_USER_ACCOUNT SET IS_ACTIVE = %s WHERE ACCOUNT_ID = %s",
        ("T" if body.is_active else "F", account_id),
    )
    return {"success": True}


# =========================================================================== #
# Audit log (security hardening, bonus tier — D-044)
# Read surface for AK_AUDIT_LOG, the APP + TRIGGER append-only trail. Admin-only,
# so it sits beside the other admin consoles under Analytics in the SPA.
# =========================================================================== #
_AUDIT_COLS = (
    "AUDIT_ID, OCCURRED_AT, SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, "
    "TARGET_TYPE, TARGET_ID, DETAILS"
)


@router.get("/audit")
def list_audit(
    _: CurrentUser = Depends(require_admin),
    source: str | None = None,
    action: str | None = None,
    actor: str | None = None,
    target_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
    offset: int = 0,
):
    """Filterable, paged view of the audit trail. actor matches an account id (exact) or a
    username (contains); date_from/date_to are inclusive YYYY-MM-DD days."""
    where: list[str] = []
    params: list = []
    if source in ("APP", "TRIGGER"):
        where.append("SOURCE = %s"); params.append(source)
    if action:
        where.append("ACTION = %s"); params.append(action)
    if target_type:
        where.append("TARGET_TYPE = %s"); params.append(target_type)
    if actor:
        if actor.isdigit():
            where.append("ACTOR_ACCOUNT_ID = %s"); params.append(int(actor))
        else:
            where.append("ACTOR_USERNAME LIKE %s"); params.append(f"%{actor}%")
    if date_from:
        where.append("OCCURRED_AT >= %s"); params.append(date_from)
    if date_to:
        where.append("OCCURRED_AT < DATE_ADD(%s, INTERVAL 1 DAY)"); params.append(date_to)

    clause = (" WHERE " + " AND ".join(where)) if where else ""
    limit = max(1, min(limit, 200))
    offset = max(0, offset)

    total = db.query_one(f"SELECT COUNT(*) AS c FROM AK_AUDIT_LOG{clause}", tuple(params))["c"]
    rows = db.query(
        f"SELECT {_AUDIT_COLS} FROM AK_AUDIT_LOG{clause} ORDER BY AUDIT_ID DESC LIMIT %s OFFSET %s",
        tuple(params) + (limit, offset),
    )
    # Small, bounded facet lists for the filter dropdowns (the table is append-only and
    # indexed on ACTION; these DISTINCTs are cheap).
    actions = [r["ACTION"] for r in db.query("SELECT DISTINCT ACTION FROM AK_AUDIT_LOG ORDER BY ACTION")]
    targets = [r["TARGET_TYPE"] for r in db.query(
        "SELECT DISTINCT TARGET_TYPE FROM AK_AUDIT_LOG WHERE TARGET_TYPE IS NOT NULL ORDER BY TARGET_TYPE")]
    return {
        "success": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "facets": {"sources": ["APP", "TRIGGER"], "actions": actions, "target_types": targets},
        "data": [
            {
                "audit_id": r["AUDIT_ID"],
                "occurred_at": r["OCCURRED_AT"],
                "source": r["SOURCE"],
                "action": r["ACTION"],
                "actor_account_id": r["ACTOR_ACCOUNT_ID"],
                "actor_username": r["ACTOR_USERNAME"],
                "target_type": r["TARGET_TYPE"],
                "target_id": r["TARGET_ID"],
                "details": r["DETAILS"],
            }
            for r in rows
        ],
    }
