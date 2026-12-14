"""Passenger self-service portal (handoff §6D + §4).

Every route requires a PASSENGER account and is strictly scoped to the caller's own
data: the portal resolves the logged-in account to its AK_PASSENGER_ACCOUNT ->
PASSENGER_ID and never accepts a passenger id from the client. A passenger sees only
the trips of groups they belong to; a trip they are not booked on is a 404.

  - GET /me/profile          own master record (contact details)
  - PUT /me/profile          update own contact details (phone + address; not email/name)
  - GET /me/trips            the passenger's trips/groups
  - GET /me/trips/{trip_id}  one trip: itinerary, their cabin + cabinmates, their packages,
                             their entertainment reservations, and the group account (§8)

Password change is handled by POST /auth/change-password (all roles). Email is the login
username and a unique key, and name is identity, so neither is self-service here; staff
or admin handle those. The group account is shared, so the whole group statement is shown.
"""
from datetime import datetime, timedelta

import pymysql
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from services.booking_service import (
    _age_on,
    _trip_nights,
    _trip_start_date,
    cancel_group_core,
    compute_group_statement,
)
from utilities import db
from utilities.rbac import CurrentUser, require_passenger

router = APIRouter(prefix="/me", tags=["portal"])

PHONE_PATTERN = r"^\+?[0-9 ()\-]{7,20}$"

# A guest may cancel their own booking only this many hours before departure; inside the
# window they are told to contact staff (staff can still cancel at any time).
CANCEL_CUTOFF_HOURS = 72


def _passenger_id(user: CurrentUser) -> int:
    row = db.query_one(
        "SELECT PASSENGER_ID FROM AK_PASSENGER_ACCOUNT WHERE ACCOUNT_ID = %s", (user.account_id,)
    )
    if not row:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="No passenger profile is linked to this account"
        )
    return row["PASSENGER_ID"]


def _my_group_on_trip(trip_id: int, passenger_id: int) -> dict:
    row = db.query_one(
        """
        SELECT g.GROUP_ID, g.GROUP_NAME, g.STATUS, gm.IS_LEAD
        FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        WHERE g.TRIP_ID = %s AND gm.PASSENGER_ID = %s
        """,
        (trip_id, passenger_id),
    )
    if not row:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="You are not booked on this trip")
    return row


# --------------------------------------------------------------------------- #
# Profile
# --------------------------------------------------------------------------- #
class ProfileUpdateIn(BaseModel):
    phone: str = Field(min_length=7, max_length=20, pattern=PHONE_PATTERN)
    street_address: str = Field(min_length=1, max_length=150)
    city: str = Field(min_length=1, max_length=60)
    state: str | None = Field(default=None, max_length=60)
    country: str = Field(min_length=1, max_length=60)
    postal_code: str | None = Field(default=None, max_length=12)


@router.get("/profile")
def get_profile(user: CurrentUser = Depends(require_passenger)):
    pid = _passenger_id(user)
    row = db.query_one(
        """
        SELECT PASSENGER_ID, FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER, NATIONALITY,
               EMAIL, PHONE, STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE
        FROM AK_PASSENGER WHERE PASSENGER_ID = %s
        """,
        (pid,),
    )
    if row is not None:
        acct = db.query_one(
            "SELECT USERNAME FROM AK_USER_ACCOUNT WHERE ACCOUNT_ID = %s", (user.account_id,)
        )
        row["USERNAME"] = acct["USERNAME"] if acct else None
    return {"success": True, "data": row}


@router.put("/profile")
def update_profile(body: ProfileUpdateIn, user: CurrentUser = Depends(require_passenger)):
    pid = _passenger_id(user)
    try:
        db.execute(
            """
            UPDATE AK_PASSENGER
            SET PHONE = %s, STREET_ADDRESS = %s, CITY = %s, STATE = %s, COUNTRY = %s, POSTAL_CODE = %s
            WHERE PASSENGER_ID = %s
            """,
            (body.phone, body.street_address, body.city, body.state, body.country, body.postal_code, pid),
        )
    except (pymysql.err.IntegrityError, pymysql.err.OperationalError) as e:
        code = e.args[0] if e.args else None
        if code == 1062:
            raise HTTPException(status.HTTP_409_CONFLICT, detail="That phone number is already in use")
        if code == 3819:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="A field failed a validation rule")
        raise
    return {"success": True}


# --------------------------------------------------------------------------- #
# Trips
# --------------------------------------------------------------------------- #
@router.get("/trips")
def my_trips(user: CurrentUser = Depends(require_passenger)):
    pid = _passenger_id(user)
    # Derived voyage facts (nights, start/end port, start/end datetime) come from the
    # AK_V_TRIP_SUMMARY view (§8), so the portal shows the same SQL-computed values as
    # every other surface rather than re-deriving them here.
    rows = db.query(
        """
        SELECT v.TRIP_ID, v.TRIP_NAME, v.SHIP_NAME, g.GROUP_ID, g.GROUP_NAME, g.STATUS, gm.IS_LEAD,
               v.START_DT AS start_dt, v.END_DT AS end_dt, v.NIGHTS AS nights,
               v.START_PORT_NAME AS start_port, v.END_PORT_NAME AS end_port
        FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        JOIN AK_V_TRIP_SUMMARY v ON v.TRIP_ID = g.TRIP_ID
        WHERE gm.PASSENGER_ID = %s
        ORDER BY v.START_DT IS NULL, v.START_DT, v.TRIP_NAME
        """,
        (pid,),
    )
    return {"success": True, "data": rows}


@router.get("/trips/{trip_id}")
def my_trip(trip_id: int, user: CurrentUser = Depends(require_passenger)):
    pid = _passenger_id(user)
    group = _my_group_on_trip(trip_id, pid)
    group_id = group["GROUP_ID"]
    nights = _trip_nights(trip_id)
    ref = _trip_start_date(trip_id)

    trip = db.query_one(
        """
        SELECT t.TRIP_ID, t.TRIP_NAME, t.SHIP_ID, sh.SHIP_NAME
        FROM AK_TRIP t JOIN AK_SHIP sh ON sh.SHIP_ID = t.SHIP_ID
        WHERE t.TRIP_ID = %s
        """,
        (trip_id,),
    )
    ship_id = trip["SHIP_ID"]
    guest_count = db.query_one(
        "SELECT COUNT(*) AS c FROM AK_GROUP_MEMBER WHERE GROUP_ID = %s", (group_id,)
    )["c"]
    lead = db.query_one(
        """
        SELECT p.FIRST_NAME, p.LAST_NAME
        FROM AK_GROUP_MEMBER gm JOIN AK_PASSENGER p ON p.PASSENGER_ID = gm.PASSENGER_ID
        WHERE gm.GROUP_ID = %s AND gm.IS_LEAD = 'T'
        """,
        (group_id,),
    )
    lead_name = f"{lead['FIRST_NAME']} {lead['LAST_NAME']}" if lead else None
    itinerary = db.query(
        """
        SELECT seg.SEGMENT_SEQUENCE, seg.PORT_ID, p.PORT_NAME, p.CITY, p.COUNTRY,
               seg.ARRIVAL_DATETIME, seg.DEPARTURE_DATETIME
        FROM AK_TRIP_SEGMENT seg
        JOIN AK_PORT p ON p.PORT_ID = seg.PORT_ID
        WHERE seg.TRIP_ID = %s
        ORDER BY seg.SEGMENT_SEQUENCE
        """,
        (trip_id,),
    )

    # The passenger's own cabin (if assigned) + who else is in it.
    cabin = db.query_one(
        """
        SELECT o.STATEROOM_ID, r.SHIP_ID, r.CABIN_NUMBER, r.LOCATION, r.DECK_NUMBER,
               r.STATEROOM_TYPE_ID, rt.TYPE_NAME, rt.NUM_BEDS, rt.SIZE_SQFT,
               rt.NUM_BALCONIES, rt.NUM_BATHROOMS
        FROM AK_CABIN_OCCUPANCY o
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = o.STATEROOM_ID
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        WHERE o.TRIP_ID = %s AND o.PASSENGER_ID = %s
        """,
        (trip_id, pid),
    )
    deck_cabins: list[dict] = []
    if cabin:
        mates = db.query(
            """
            SELECT o.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, p.DATE_OF_BIRTH
            FROM AK_CABIN_OCCUPANCY o
            JOIN AK_PASSENGER p ON p.PASSENGER_ID = o.PASSENGER_ID
            WHERE o.TRIP_ID = %s AND o.STATEROOM_ID = %s AND o.PASSENGER_ID <> %s
            ORDER BY p.LAST_NAME, p.FIRST_NAME
            """,
            (trip_id, cabin["STATEROOM_ID"], pid),
        )
        for m in mates:
            m["age"] = _age_on(m.pop("DATE_OF_BIRTH"), ref)
        cabin["cabinmates"] = mates
        # The whole deck, so the portal can draw "where you are" (cabin numbers only;
        # no occupant data for cabins outside the passenger's own group).
        deck_cabins = db.query(
            """
            SELECT r.STATEROOM_ID, r.SHIP_ID, r.STATEROOM_TYPE_ID, r.LOCATION, r.DECK_NUMBER,
                   r.CABIN_NUMBER, rt.TYPE_NAME
            FROM AK_STATEROOM r
            JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
            WHERE r.SHIP_ID = %s AND r.DECK_NUMBER = %s
            ORDER BY r.CABIN_NUMBER
            """,
            (ship_id, cabin["DECK_NUMBER"]),
        )

    # The group's other cabins on this trip + the first names in each (own group only).
    group_cabins = db.query(
        """
        SELECT r.STATEROOM_ID, r.CABIN_NUMBER, r.DECK_NUMBER
        FROM AK_STATEROOM_BOOKING b
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = b.STATEROOM_ID
        WHERE b.TRIP_ID = %s AND b.GROUP_ID = %s AND r.STATEROOM_ID <> %s
        ORDER BY r.CABIN_NUMBER
        """,
        (trip_id, group_id, cabin["STATEROOM_ID"] if cabin else -1),
    )
    for gc in group_cabins:
        occ = db.query(
            """
            SELECT p.FIRST_NAME
            FROM AK_CABIN_OCCUPANCY o
            JOIN AK_PASSENGER p ON p.PASSENGER_ID = o.PASSENGER_ID
            WHERE o.TRIP_ID = %s AND o.STATEROOM_ID = %s
            ORDER BY p.FIRST_NAME
            """,
            (trip_id, gc["STATEROOM_ID"]),
        )
        gc["occupants"] = [o["FIRST_NAME"] for o in occ]

    # The passenger's own packages (which double as venue/dining access).
    packages = db.query(
        """
        SELECT pk.PACKAGE_NAME, pk.PACKAGE_CATEGORY, pk.PRICING_UNIT, pk.PRICE_USD, pk.MIN_AGE,
               pp.PURCHASE_DATE
        FROM AK_PASSENGER_PACKAGE pp
        JOIN AK_PACKAGE pk ON pk.PACKAGE_ID = pp.PACKAGE_ID
        WHERE pp.TRIP_ID = %s AND pp.PASSENGER_ID = %s
        ORDER BY pk.PACKAGE_CATEGORY, pk.PACKAGE_NAME
        """,
        (trip_id, pid),
    )

    # Every restaurant on the ship (public layout; used for the dining list).
    restaurants = db.query(
        """
        SELECT RESTAURANT_ID, RESTAURANT_NAME, CATEGORY, CUISINE, SERVES_DESC,
               FLOOR_NUMBER, OPEN_TIME, CLOSE_TIME
        FROM AK_RESTAURANT WHERE SHIP_ID = %s
        ORDER BY FLOOR_NUMBER, RESTAURANT_NAME
        """,
        (ship_id,),
    )

    # Every entertainment reservation in the group (the portal marks which include the
    # passenger), with each reservation's guests and the activity's decks on this ship.
    reservations = db.query(
        """
        SELECT r.RESERVATION_ID, r.ENTERTAINMENT_ID, e.ENTERTAINMENT_NAME, e.FEE_USD,
               e.MIN_AGE, r.RESERVATION_DATETIME
        FROM AK_ENT_RESERVATION r
        JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = r.ENTERTAINMENT_ID
        WHERE r.GROUP_ID = %s
        ORDER BY r.RESERVATION_DATETIME IS NULL, r.RESERVATION_DATETIME, e.ENTERTAINMENT_NAME
        """,
        (group_id,),
    )
    for res in reservations:
        guests = db.query(
            """
            SELECT rg.PASSENGER_ID, p.FIRST_NAME, p.LAST_NAME, rg.CHECKED_IN_AT
            FROM AK_ENT_RESERVATION_GUEST rg
            JOIN AK_PASSENGER p ON p.PASSENGER_ID = rg.PASSENGER_ID
            WHERE rg.RESERVATION_ID = %s
            ORDER BY p.FIRST_NAME
            """,
            (res["RESERVATION_ID"],),
        )
        for g in guests:
            g["is_me"] = g["PASSENGER_ID"] == pid
        res["guests"] = guests
        decks = db.query(
            """
            SELECT DISTINCT FLOOR_NUMBER FROM AK_ENTERTAINMENT_UNIT
            WHERE SHIP_ID = %s AND ENTERTAINMENT_ID = %s
            ORDER BY FLOOR_NUMBER
            """,
            (ship_id, res["ENTERTAINMENT_ID"]),
        )
        res["decks"] = [d["FLOOR_NUMBER"] for d in decks]

    return {
        "success": True,
        "data": {
            "trip": trip,
            "nights": nights,
            "group": {
                "group_id": group_id,
                "group_name": group["GROUP_NAME"],
                "is_lead": group["IS_LEAD"] == "T",
                "status": group["STATUS"],
                "guest_count": guest_count,
                "lead_name": lead_name,
            },
            "itinerary": itinerary,
            "cabin": cabin,
            "deck_cabins": deck_cabins,
            "group_cabins": group_cabins,
            "packages": packages,
            "restaurants": restaurants,
            "reservations": reservations,
            "account": compute_group_statement(group_id),
        },
    }


@router.post("/trips/{trip_id}/cancel")
def cancel_my_trip(trip_id: int, user: CurrentUser = Depends(require_passenger)):
    """A guest cancels their own booking. Only the group lead may do this, and only more than
    72 hours before departure (inside that window they are told to contact staff). The full
    amount collected from the group is refunded to the lead's own wallet. Everything else works
    exactly like a staff cancel (cabins released, extras cleared, group kept as the record)."""
    pid = _passenger_id(user)
    group = _my_group_on_trip(trip_id, pid)
    if group["IS_LEAD"] != "T":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="Only the lead guest can cancel this booking.",
        )

    # 72-hour cut-off, measured from the voyage's first departure.
    start = db.query_one(
        "SELECT MIN(DEPARTURE_DATETIME) AS start_dt FROM AK_TRIP_SEGMENT WHERE TRIP_ID = %s",
        (trip_id,),
    )
    start_dt = start["start_dt"] if start else None
    if start_dt is not None and start_dt <= datetime.now() + timedelta(hours=CANCEL_CUTOFF_HOURS):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Bookings can't be cancelled within 72 hours of departure. Please contact staff.",
        )

    group_id = group["GROUP_ID"]
    from services import wallet_service  # lazy: wallet_service imports booking_service
    with db.transaction() as cur:
        collected = wallet_service.net_collected(cur, group_id)
        # Lead cancel always refunds the full collected amount to the lead's own wallet.
        return cancel_group_core(cur, group_id, user, pid, collected)
