"""Ship builder (handoff §5.2): ships and their physical structure.

ADMIN-only. A ship's structure (cabins, entertainment units, restaurants) is an
editable starting point UNTIL the ship has a trip — then it is frozen
(§7.5 structure-lock). Every structure mutation here first asserts the ship is
unlocked.
"""
from enum import Enum

import pymysql
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from utilities import db
from utilities.db_errors import signal_http
from utilities.rbac import CurrentUser, require_permission

router = APIRouter(prefix="/admin", tags=["admin: ships"])
require_admin = require_permission("ADMIN")

TIME_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d:[0-5]\d$"  # HH:MM:SS, 24h


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _get_or_404(sql: str, params: tuple, label: str) -> dict:
    row = db.query_one(sql, params)
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"{label} not found")
    return row


def _integrity_http(e: pymysql.err.IntegrityError) -> HTTPException:
    sig = signal_http(e)  # a §7 trigger SIGNAL -> its carried 4xx + message
    if sig:
        return sig
    code = e.args[0] if e.args else None
    if code == 1062:
        return HTTPException(status.HTTP_409_CONFLICT, detail="Already exists (duplicate key)")
    if code == 1452:
        return HTTPException(status.HTTP_400_BAD_REQUEST, detail="References a record that does not exist")
    if code == 1451:
        return HTTPException(status.HTTP_409_CONFLICT, detail="Referenced by other records; cannot delete")
    return HTTPException(status.HTTP_409_CONFLICT, detail="Database integrity error")


def _assert_ship_unlocked(ship_id: int) -> None:
    """Ship must exist and be unlocked. Locking is now explicit (U8): the structure is editable
    while IS_LOCKED = 'F' and read-only once an admin locks it. A ship with trips is always locked
    (a trip can only be scheduled on a locked ship, and unlock refuses a ship that has trips)."""
    ship = _get_or_404("SELECT IS_LOCKED FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    if ship["IS_LOCKED"] == "T":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Ship structure is locked. Unlock the ship to change its layout.",
        )


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #
class Location(str, Enum):
    FORWARD = "FORWARD"
    AFTER = "AFTER"
    LEFT = "LEFT"
    RIGHT = "RIGHT"


class RestaurantCategory(str, Enum):
    BUFFET = "BUFFET"
    SPECIALTY = "SPECIALTY"
    CAFE = "CAFE"
    BAR = "BAR"


# =========================================================================== #
# Ships
# =========================================================================== #
class ShipIn(BaseModel):
    ship_name: str = Field(min_length=1, max_length=80)


@router.get("/ships")
def list_ships(_: CurrentUser = Depends(require_admin)):
    rows = db.query(
        """
        SELECT s.SHIP_ID, s.SHIP_NAME, s.IS_LOCKED,
               (SELECT COUNT(*) FROM AK_TRIP t WHERE t.SHIP_ID = s.SHIP_ID) AS trip_count,
               (SELECT COUNT(*) FROM AK_STATEROOM r WHERE r.SHIP_ID = s.SHIP_ID) AS cabin_count
        FROM AK_SHIP s ORDER BY s.SHIP_NAME
        """
    )
    for r in rows:
        r["structure_locked"] = r["IS_LOCKED"] == "T"
    return {"success": True, "data": rows}


@router.post("/ships", status_code=201)
def create_ship(body: ShipIn, _: CurrentUser = Depends(require_admin)):
    new_id = db.insert("INSERT INTO AK_SHIP (SHIP_NAME) VALUES (%s)", (body.ship_name,))
    return {"success": True, "ship_id": new_id}


@router.get("/ships/{ship_id}")
def get_ship(ship_id: int, _: CurrentUser = Depends(require_admin)):
    ship = _get_or_404("SELECT SHIP_ID, SHIP_NAME, IS_LOCKED FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    ship["structure_locked"] = ship["IS_LOCKED"] == "T"
    return {"success": True, "data": ship}


@router.post("/ships/{ship_id}/lock")
def lock_ship(ship_id: int, _: CurrentUser = Depends(require_admin)):
    """Lock a ship's structure (U8). A locked ship is read-only and is the only kind the trip
    planner will schedule. Requires at least one cabin — an empty ship can't host a bookable trip."""
    _get_or_404("SELECT SHIP_ID FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    if not db.query_one("SELECT 1 AS x FROM AK_STATEROOM WHERE SHIP_ID = %s LIMIT 1", (ship_id,)):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Add at least one cabin before locking the ship.",
        )
    db.execute("UPDATE AK_SHIP SET IS_LOCKED = 'T' WHERE SHIP_ID = %s", (ship_id,))
    return {"success": True}


@router.post("/ships/{ship_id}/unlock")
def unlock_ship(ship_id: int, _: CurrentUser = Depends(require_admin)):
    """Unlock a ship so its structure can be edited again. Refused once the ship has trips —
    bookings depend on a fixed layout."""
    _get_or_404("SELECT SHIP_ID FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    if db.query_one("SELECT 1 AS x FROM AK_TRIP WHERE SHIP_ID = %s LIMIT 1", (ship_id,)):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Ship has trips scheduled; it cannot be unlocked.",
        )
    db.execute("UPDATE AK_SHIP SET IS_LOCKED = 'F' WHERE SHIP_ID = %s", (ship_id,))
    return {"success": True}


@router.delete("/ships/{ship_id}")
def delete_ship(ship_id: int, _: CurrentUser = Depends(require_admin)):
    """Delete a ship and its physical structure (cabins, entertainment units,
    restaurants) in one transaction. Refuses a ship that has any trip — its
    structure is locked and bookings depend on it."""
    _get_or_404("SELECT SHIP_ID FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    if db.query_one("SELECT 1 AS x FROM AK_TRIP WHERE SHIP_ID = %s LIMIT 1", (ship_id,)):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Ship has trips scheduled; delete those trips first",
        )
    with db.transaction() as cur:
        cur.execute("DELETE FROM AK_RESTAURANT WHERE SHIP_ID = %s", (ship_id,))
        cur.execute("DELETE FROM AK_ENTERTAINMENT_UNIT WHERE SHIP_ID = %s", (ship_id,))
        cur.execute("DELETE FROM AK_STATEROOM WHERE SHIP_ID = %s", (ship_id,))
        cur.execute("DELETE FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,))
    return {"success": True}


class DefaultLayoutIn(BaseModel):
    # Which existing ship's layout to copy. Restricted to a locked ship (IS_LOCKED='T')
    # with a layout — a configuration the operator has signed off. Omitted (legacy
    # clients) falls back to the largest ship.
    source_ship_id: int | None = None


@router.post("/ships/{ship_id}/default-layout", status_code=201)
def seed_default_layout(
    ship_id: int,
    body: DefaultLayoutIn | None = None,
    _: CurrentUser = Depends(require_admin),
):
    """Build a new ship by copying the layout (cabins, entertainment units and
    restaurants) of an existing ship in one transaction. The caller picks the
    source: any locked ship whose layout has been proven on real trips. Refuses
    if the target already has structure or a trip. With no source given, falls
    back to the largest existing ship (legacy behaviour).
    """
    _assert_ship_unlocked(ship_id)
    if db.query_one("SELECT 1 AS x FROM AK_STATEROOM WHERE SHIP_ID = %s LIMIT 1", (ship_id,)):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Ship already has cabins; the default layout only applies to an empty ship",
        )
    source_id = body.source_ship_id if body else None
    if source_id is not None:
        if source_id == ship_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A ship cannot copy its own layout")
        chosen = db.query_one(
            """
            SELECT s.SHIP_ID
            FROM AK_SHIP s
            WHERE s.SHIP_ID = %s
              AND s.IS_LOCKED = 'T'
              AND EXISTS (SELECT 1 FROM AK_STATEROOM r WHERE r.SHIP_ID = s.SHIP_ID)
            """,
            (source_id,),
        )
        if not chosen:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="Choose a locked ship to copy a layout from",
            )
        src = chosen["SHIP_ID"]
    else:
        template = db.query_one(
            """
            SELECT s.SHIP_ID
            FROM AK_SHIP s
            WHERE s.SHIP_ID <> %s AND EXISTS (SELECT 1 FROM AK_STATEROOM r WHERE r.SHIP_ID = s.SHIP_ID)
            ORDER BY (SELECT COUNT(*) FROM AK_STATEROOM r WHERE r.SHIP_ID = s.SHIP_ID) DESC, s.SHIP_ID
            LIMIT 1
            """,
            (ship_id,),
        )
        if not template:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="No existing ship to copy a layout from; add cabins, units and restaurants manually",
            )
        src = template["SHIP_ID"]
    with db.transaction() as cur:
        cur.execute(
            "INSERT INTO AK_STATEROOM (SHIP_ID, STATEROOM_TYPE_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER) "
            "SELECT %s, STATEROOM_TYPE_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER "
            "FROM AK_STATEROOM WHERE SHIP_ID = %s",
            (ship_id, src),
        )
        cabins = cur.rowcount
        cur.execute(
            "INSERT INTO AK_ENTERTAINMENT_UNIT (SHIP_ID, ENTERTAINMENT_ID, UNIT_SEQ, FLOOR_NUMBER) "
            "SELECT %s, ENTERTAINMENT_ID, UNIT_SEQ, FLOOR_NUMBER "
            "FROM AK_ENTERTAINMENT_UNIT WHERE SHIP_ID = %s",
            (ship_id, src),
        )
        units = cur.rowcount
        cur.execute(
            "INSERT INTO AK_RESTAURANT "
            "(SHIP_ID, RESTAURANT_NAME, CATEGORY, CUISINE, FLOOR_NUMBER, OPEN_TIME, CLOSE_TIME, SERVES_DESC) "
            "SELECT %s, RESTAURANT_NAME, CATEGORY, CUISINE, FLOOR_NUMBER, OPEN_TIME, CLOSE_TIME, SERVES_DESC "
            "FROM AK_RESTAURANT WHERE SHIP_ID = %s",
            (ship_id, src),
        )
        restaurants = cur.rowcount
    return {"success": True, "cabins": cabins, "entertainment_units": units, "restaurants": restaurants}


# =========================================================================== #
# Cabins (AK_STATEROOM)
# =========================================================================== #
class CabinIn(BaseModel):
    stateroom_type_id: int
    location: Location
    deck_number: int = Field(gt=0)
    cabin_number: str = Field(min_length=1, max_length=10)


@router.get("/ships/{ship_id}/cabins")
def list_cabins(ship_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT SHIP_ID FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    rows = db.query(
        """
        SELECT r.STATEROOM_ID, r.SHIP_ID, r.STATEROOM_TYPE_ID, t.TYPE_NAME,
               r.LOCATION, r.DECK_NUMBER, r.CABIN_NUMBER
        FROM AK_STATEROOM r
        JOIN AK_STATEROOM_TYPE t ON t.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        WHERE r.SHIP_ID = %s
        ORDER BY r.DECK_NUMBER, r.CABIN_NUMBER
        """,
        (ship_id,),
    )
    return {"success": True, "data": rows}


@router.post("/ships/{ship_id}/cabins", status_code=201)
def create_cabin(ship_id: int, body: CabinIn, _: CurrentUser = Depends(require_admin)):
    _assert_ship_unlocked(ship_id)
    try:
        new_id = db.insert(
            """
            INSERT INTO AK_STATEROOM (SHIP_ID, STATEROOM_TYPE_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (ship_id, body.stateroom_type_id, body.location.value, body.deck_number, body.cabin_number),
        )
    except pymysql.err.IntegrityError as e:
        raise _integrity_http(e)
    return {"success": True, "stateroom_id": new_id}


@router.put("/cabins/{cabin_id}")
def update_cabin(cabin_id: int, body: CabinIn, _: CurrentUser = Depends(require_admin)):
    cabin = _get_or_404("SELECT SHIP_ID FROM AK_STATEROOM WHERE STATEROOM_ID = %s", (cabin_id,), "Cabin")
    _assert_ship_unlocked(cabin["SHIP_ID"])
    try:
        db.execute(
            """
            UPDATE AK_STATEROOM SET STATEROOM_TYPE_ID=%s, LOCATION=%s, DECK_NUMBER=%s, CABIN_NUMBER=%s
            WHERE STATEROOM_ID=%s
            """,
            (body.stateroom_type_id, body.location.value, body.deck_number, body.cabin_number, cabin_id),
        )
    except pymysql.err.IntegrityError as e:
        raise _integrity_http(e)
    return {"success": True}


@router.delete("/cabins/{cabin_id}")
def delete_cabin(cabin_id: int, _: CurrentUser = Depends(require_admin)):
    cabin = _get_or_404("SELECT SHIP_ID FROM AK_STATEROOM WHERE STATEROOM_ID = %s", (cabin_id,), "Cabin")
    _assert_ship_unlocked(cabin["SHIP_ID"])
    try:
        db.execute("DELETE FROM AK_STATEROOM WHERE STATEROOM_ID = %s", (cabin_id,))
    except pymysql.err.IntegrityError as e:
        raise _integrity_http(e)
    return {"success": True}


# =========================================================================== #
# Entertainment units (AK_ENTERTAINMENT_UNIT) — composite PK (ship, ent, seq)
# =========================================================================== #
class EntUnitIn(BaseModel):
    entertainment_id: int
    unit_seq: int = Field(gt=0)
    floor_number: int = Field(gt=0)


@router.get("/ships/{ship_id}/entertainment-units")
def list_entertainment_units(ship_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT SHIP_ID FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    rows = db.query(
        """
        SELECT u.SHIP_ID, u.ENTERTAINMENT_ID, e.ENTERTAINMENT_NAME, u.UNIT_SEQ, u.FLOOR_NUMBER
        FROM AK_ENTERTAINMENT_UNIT u
        JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = u.ENTERTAINMENT_ID
        WHERE u.SHIP_ID = %s
        ORDER BY e.ENTERTAINMENT_NAME, u.UNIT_SEQ
        """,
        (ship_id,),
    )
    return {"success": True, "data": rows}


@router.post("/ships/{ship_id}/entertainment-units", status_code=201)
def create_entertainment_unit(ship_id: int, body: EntUnitIn, _: CurrentUser = Depends(require_admin)):
    _assert_ship_unlocked(ship_id)
    try:
        db.execute(
            """
            INSERT INTO AK_ENTERTAINMENT_UNIT (SHIP_ID, ENTERTAINMENT_ID, UNIT_SEQ, FLOOR_NUMBER)
            VALUES (%s, %s, %s, %s)
            """,
            (ship_id, body.entertainment_id, body.unit_seq, body.floor_number),
        )
    except pymysql.err.IntegrityError as e:
        raise _integrity_http(e)
    return {"success": True}


class EntUnitFloorIn(BaseModel):
    floor_number: int = Field(gt=0)


@router.put("/ships/{ship_id}/entertainment-units/{entertainment_id}/{unit_seq}")
def update_entertainment_unit(
    ship_id: int, entertainment_id: int, unit_seq: int, body: EntUnitFloorIn,
    _: CurrentUser = Depends(require_admin),
):
    """Move a placed unit to another floor. The composite key (ship, activity, seq)
    is unchanged; only FLOOR_NUMBER is edited."""
    _assert_ship_unlocked(ship_id)
    _get_or_404(
        "SELECT 1 AS x FROM AK_ENTERTAINMENT_UNIT WHERE SHIP_ID=%s AND ENTERTAINMENT_ID=%s AND UNIT_SEQ=%s",
        (ship_id, entertainment_id, unit_seq),
        "Entertainment unit",
    )
    db.execute(
        "UPDATE AK_ENTERTAINMENT_UNIT SET FLOOR_NUMBER=%s "
        "WHERE SHIP_ID=%s AND ENTERTAINMENT_ID=%s AND UNIT_SEQ=%s",
        (body.floor_number, ship_id, entertainment_id, unit_seq),
    )
    return {"success": True}


@router.delete("/ships/{ship_id}/entertainment-units/{entertainment_id}/{unit_seq}")
def delete_entertainment_unit(
    ship_id: int, entertainment_id: int, unit_seq: int, _: CurrentUser = Depends(require_admin)
):
    _assert_ship_unlocked(ship_id)
    affected = db.execute(
        "DELETE FROM AK_ENTERTAINMENT_UNIT WHERE SHIP_ID=%s AND ENTERTAINMENT_ID=%s AND UNIT_SEQ=%s",
        (ship_id, entertainment_id, unit_seq),
    )
    if affected == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Entertainment unit not found")
    return {"success": True}


# =========================================================================== #
# Restaurants (AK_RESTAURANT)
# =========================================================================== #
class RestaurantIn(BaseModel):
    restaurant_name: str = Field(min_length=1, max_length=80)
    category: RestaurantCategory
    cuisine: str | None = Field(default=None, max_length=40)
    floor_number: int = Field(gt=0)
    open_time: str = Field(pattern=TIME_PATTERN)
    close_time: str = Field(pattern=TIME_PATTERN)
    serves_desc: str | None = Field(default=None, max_length=80)


@router.get("/ships/{ship_id}/restaurants")
def list_restaurants(ship_id: int, _: CurrentUser = Depends(require_admin)):
    _get_or_404("SELECT SHIP_ID FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,), "Ship")
    rows = db.query(
        "SELECT * FROM AK_RESTAURANT WHERE SHIP_ID = %s ORDER BY FLOOR_NUMBER, RESTAURANT_NAME",
        (ship_id,),
    )
    return {"success": True, "data": rows}


@router.post("/ships/{ship_id}/restaurants", status_code=201)
def create_restaurant(ship_id: int, body: RestaurantIn, _: CurrentUser = Depends(require_admin)):
    _assert_ship_unlocked(ship_id)
    new_id = db.insert(
        """
        INSERT INTO AK_RESTAURANT
            (SHIP_ID, RESTAURANT_NAME, CATEGORY, CUISINE, FLOOR_NUMBER, OPEN_TIME, CLOSE_TIME, SERVES_DESC)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (ship_id, body.restaurant_name, body.category.value, body.cuisine, body.floor_number,
         body.open_time, body.close_time, body.serves_desc),
    )
    return {"success": True, "restaurant_id": new_id}


@router.put("/restaurants/{restaurant_id}")
def update_restaurant(restaurant_id: int, body: RestaurantIn, _: CurrentUser = Depends(require_admin)):
    rest = _get_or_404("SELECT SHIP_ID FROM AK_RESTAURANT WHERE RESTAURANT_ID = %s", (restaurant_id,), "Restaurant")
    _assert_ship_unlocked(rest["SHIP_ID"])
    db.execute(
        """
        UPDATE AK_RESTAURANT SET RESTAURANT_NAME=%s, CATEGORY=%s, CUISINE=%s, FLOOR_NUMBER=%s,
            OPEN_TIME=%s, CLOSE_TIME=%s, SERVES_DESC=%s WHERE RESTAURANT_ID=%s
        """,
        (body.restaurant_name, body.category.value, body.cuisine, body.floor_number,
         body.open_time, body.close_time, body.serves_desc, restaurant_id),
    )
    return {"success": True}


@router.delete("/restaurants/{restaurant_id}")
def delete_restaurant(restaurant_id: int, _: CurrentUser = Depends(require_admin)):
    rest = _get_or_404("SELECT SHIP_ID FROM AK_RESTAURANT WHERE RESTAURANT_ID = %s", (restaurant_id,), "Restaurant")
    _assert_ship_unlocked(rest["SHIP_ID"])
    db.execute("DELETE FROM AK_RESTAURANT WHERE RESTAURANT_ID = %s", (restaurant_id,))
    return {"success": True}
