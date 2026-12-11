"""Trip planner (handoff §5.3): trips, itinerary segments, per-trip cabin pricing.

Managing trips needs TRIPS_AND_BOOKINGS (or ADMIN); any staff may read, because the
booking desk (BOOKINGS_ONLY) needs trip + price data.

A trip stores only its ship + name. Its dates are DERIVED from the itinerary
(§8): start = embarkation departure, end = final arrival, nights = their day span.
Rules enforced here: §7 no two trips on the same ship with overlapping dates; a
cabin priced for a trip must belong to the trip's ship. (Creating the first trip
also locks the ship's structure — honored by ship_service.)

CONCURRENCY NOTE: the overlap check reads other trips then writes. This read-modify-write
is made correct under concurrency by a pessimistic lock (checklist 1.7): set_itinerary
opens a transaction and `SELECT ... FOR UPDATE`s the ship's trip rows before the overlap
check, so two planners editing itineraries on the same ship serialize.
"""
from datetime import datetime

import pymysql
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from utilities import db
from utilities.db_errors import signal_http
from utilities.rbac import CurrentUser, require_permission, require_staff

router = APIRouter(prefix="/trips", tags=["trips"])
require_trips = require_permission("TRIPS_AND_BOOKINGS")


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


# Reads the derived trip facts (start/end datetime, nights, start/end port, segment &
# cabin counts) from the AK_V_TRIP_SUMMARY view (§8) instead of recomputing them here.
_TRIP_SELECT = """
    SELECT v.TRIP_ID, v.SHIP_ID, v.SHIP_NAME, v.TRIP_NAME,
           v.START_DT AS start_dt, v.END_DT AS end_dt, v.NIGHTS AS nights,
           v.SEGMENT_COUNT AS segment_count,
           v.START_PORT_NAME AS start_port, v.END_PORT_NAME AS end_port,
           v.PRICED_CABIN_COUNT AS priced_cabin_count,
           v.BOOKED_CABIN_COUNT AS booked_cabin_count
    FROM AK_V_TRIP_SUMMARY v
"""


# =========================================================================== #
# Trips
# =========================================================================== #
class TripIn(BaseModel):
    ship_id: int
    trip_name: str = Field(min_length=1, max_length=100)


@router.get("")
def list_trips(_: CurrentUser = Depends(require_staff)):
    rows = db.query(_TRIP_SELECT + " ORDER BY start_dt IS NULL, start_dt, v.TRIP_NAME")
    return {"success": True, "data": rows}


@router.post("", status_code=201)
def create_trip(body: TripIn, _: CurrentUser = Depends(require_trips)):
    ship = _get_or_404("SELECT SHIP_ID, IS_LOCKED FROM AK_SHIP WHERE SHIP_ID = %s", (body.ship_id,), "Ship")
    # A trip can only be scheduled on a ship whose layout is locked (U8): the operator commits the
    # structure first, then plans sailings on it.
    if ship["IS_LOCKED"] != "T":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="This ship's layout is not locked yet. Lock the ship before scheduling a trip on it.",
        )
    new_id = db.insert(
        "INSERT INTO AK_TRIP (SHIP_ID, TRIP_NAME) VALUES (%s, %s)", (body.ship_id, body.trip_name)
    )
    return {"success": True, "trip_id": new_id}


@router.get("/{trip_id}")
def get_trip(trip_id: int, _: CurrentUser = Depends(require_staff)):
    trip = _get_or_404(_TRIP_SELECT + " WHERE v.TRIP_ID = %s", (trip_id,), "Trip")
    return {"success": True, "data": trip}


class TripRenameIn(BaseModel):
    trip_name: str = Field(min_length=1, max_length=100)


@router.put("/{trip_id}")
def rename_trip(trip_id: int, body: TripRenameIn, _: CurrentUser = Depends(require_trips)):
    """Rename a trip. The ship is fixed at creation (changing it would invalidate the
    itinerary's structure lock and the per-trip cabin pricing), so only the name is editable."""
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    db.execute("UPDATE AK_TRIP SET TRIP_NAME = %s WHERE TRIP_ID = %s", (body.trip_name, trip_id))
    return {"success": True}


@router.delete("/{trip_id}")
def delete_trip(trip_id: int, _: CurrentUser = Depends(require_trips)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    try:
        # Segments and pricing are owned by the trip; remove them, then the trip.
        with db.transaction() as cur:
            cur.execute("DELETE FROM AK_TRIP_SEGMENT WHERE TRIP_ID = %s", (trip_id,))
            cur.execute("DELETE FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s", (trip_id,))
            cur.execute("DELETE FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,))
    except pymysql.err.IntegrityError:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Trip is still referenced by bookings, groups, packages or reservations; remove those first.",
        )
    return {"success": True}


# =========================================================================== #
# Itinerary (AK_TRIP_SEGMENT) — set the whole ordered itinerary at once
# =========================================================================== #
class SegmentIn(BaseModel):
    port_id: int
    arrival_datetime: datetime | None = None
    departure_datetime: datetime | None = None


class ItineraryIn(BaseModel):
    segments: list[SegmentIn] = Field(min_length=2)


def _validate_itinerary(segments: list[SegmentIn]) -> None:
    """Embarkation has departure only; final has arrival only; middles have both;
    all datetimes strictly increasing along the route."""
    first, last = segments[0], segments[-1]
    if first.arrival_datetime is not None or first.departure_datetime is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            detail="Embarkation segment must have a departure and no arrival")
    if last.departure_datetime is not None or last.arrival_datetime is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            detail="Final segment must have an arrival and no departure")
    for i, seg in enumerate(segments[1:-1], start=2):
        if seg.arrival_datetime is None or seg.departure_datetime is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                detail=f"Segment {i} must have both an arrival and a departure")

    timeline: list[datetime] = []
    for seg in segments:
        if seg.arrival_datetime is not None:
            timeline.append(seg.arrival_datetime)
        if seg.departure_datetime is not None:
            timeline.append(seg.departure_datetime)
    for a, b in zip(timeline, timeline[1:]):
        if b <= a:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                detail="Itinerary datetimes must strictly increase along the route")


@router.get("/{trip_id}/segments")
def list_segments(trip_id: int, _: CurrentUser = Depends(require_staff)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    rows = db.query(
        """
        SELECT seg.TRIP_ID, seg.SEGMENT_SEQUENCE, seg.PORT_ID, p.PORT_NAME,
               seg.ARRIVAL_DATETIME, seg.DEPARTURE_DATETIME
        FROM AK_TRIP_SEGMENT seg
        JOIN AK_PORT p ON p.PORT_ID = seg.PORT_ID
        WHERE seg.TRIP_ID = %s
        ORDER BY seg.SEGMENT_SEQUENCE
        """,
        (trip_id,),
    )
    return {"success": True, "data": rows}


@router.put("/{trip_id}/segments")
@db.retry_on_deadlock()
def set_itinerary(trip_id: int, body: ItineraryIn, _: CurrentUser = Depends(require_trips)):
    trip = _get_or_404("SELECT TRIP_ID, SHIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    _validate_itinerary(body.segments)

    new_start = body.segments[0].departure_datetime
    new_end = body.segments[-1].arrival_datetime

    try:
        with db.transaction() as cur:
            # ⭑ Pessimistic lock (1.7): lock every trip row on this ship so two planners
            # can't both pass the overlap check and then both commit overlapping
            # itineraries. Concurrent set_itinerary calls for the same ship serialize on
            # these rows; different ships lock disjoint rows (no false contention), and
            # the rows are always taken in PK order, so there is no deadlock between them.
            cur.execute("SELECT TRIP_ID FROM AK_TRIP WHERE SHIP_ID = %s FOR UPDATE", (trip["SHIP_ID"],))
            # §7: no overlapping-date trips on the same ship (re-read under the lock).
            cur.execute(
                """
                SELECT t.TRIP_ID, t.TRIP_NAME,
                       (SELECT MIN(s.DEPARTURE_DATETIME) FROM AK_TRIP_SEGMENT s WHERE s.TRIP_ID = t.TRIP_ID) AS start_dt,
                       (SELECT MAX(s.ARRIVAL_DATETIME)   FROM AK_TRIP_SEGMENT s WHERE s.TRIP_ID = t.TRIP_ID) AS end_dt
                FROM AK_TRIP t
                WHERE t.SHIP_ID = %s AND t.TRIP_ID <> %s
                """,
                (trip["SHIP_ID"], trip_id),
            )
            for o in cur.fetchall():
                if o["start_dt"] and o["end_dt"] and new_start < o["end_dt"] and o["start_dt"] < new_end:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        detail=f"Dates overlap trip '{o['TRIP_NAME']}' on the same ship",
                    )
            cur.execute("DELETE FROM AK_TRIP_SEGMENT WHERE TRIP_ID = %s", (trip_id,))
            for seq, seg in enumerate(body.segments, start=1):
                cur.execute(
                    """
                    INSERT INTO AK_TRIP_SEGMENT
                        (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (trip_id, seq, seg.port_id, seg.arrival_datetime, seg.departure_datetime),
                )
    except pymysql.err.IntegrityError as e:
        raise _integrity_http(e)
    return {"success": True, "segment_count": len(body.segments)}


# =========================================================================== #
# Per-trip cabin pricing (AK_TRIP_STATEROOM)
# =========================================================================== #
class PricingIn(BaseModel):
    price_per_night_usd: float = Field(ge=0)
    extra_price_per_pax_night: float | None = Field(default=None, ge=0)


@router.get("/{trip_id}/pricing")
def list_pricing(trip_id: int, _: CurrentUser = Depends(require_staff)):
    _get_or_404("SELECT TRIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    rows = db.query(
        """
        SELECT ts.TRIP_ID, ts.STATEROOM_ID, r.CABIN_NUMBER, r.LOCATION, r.DECK_NUMBER,
               rt.TYPE_NAME, ts.PRICE_PER_NIGHT_USD, ts.EXTRA_PRICE_PER_PAX_NIGHT
        FROM AK_TRIP_STATEROOM ts
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = ts.STATEROOM_ID
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        WHERE ts.TRIP_ID = %s
        ORDER BY r.DECK_NUMBER, r.CABIN_NUMBER
        """,
        (trip_id,),
    )
    return {"success": True, "data": rows}


@router.put("/{trip_id}/pricing/{stateroom_id}")
def set_pricing(trip_id: int, stateroom_id: int, body: PricingIn, _: CurrentUser = Depends(require_trips)):
    trip = _get_or_404("SELECT TRIP_ID, SHIP_ID FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,), "Trip")
    cabin = _get_or_404(
        "SELECT STATEROOM_ID, SHIP_ID FROM AK_STATEROOM WHERE STATEROOM_ID = %s", (stateroom_id,), "Cabin"
    )
    # §7: a cabin priced for a trip must belong to the trip's ship.
    if cabin["SHIP_ID"] != trip["SHIP_ID"]:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Cabin belongs to a different ship than this trip",
        )
    db.execute(
        """
        INSERT INTO AK_TRIP_STATEROOM (TRIP_ID, STATEROOM_ID, PRICE_PER_NIGHT_USD, EXTRA_PRICE_PER_PAX_NIGHT)
        VALUES (%s, %s, %s, %s)
        ON DUPLICATE KEY UPDATE
            PRICE_PER_NIGHT_USD = VALUES(PRICE_PER_NIGHT_USD),
            EXTRA_PRICE_PER_PAX_NIGHT = VALUES(EXTRA_PRICE_PER_PAX_NIGHT)
        """,
        (trip_id, stateroom_id, body.price_per_night_usd, body.extra_price_per_pax_night),
    )
    return {"success": True}


@router.delete("/{trip_id}/pricing/{stateroom_id}")
def delete_pricing(trip_id: int, stateroom_id: int, _: CurrentUser = Depends(require_trips)):
    affected = db.execute(
        "DELETE FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s AND STATEROOM_ID = %s", (trip_id, stateroom_id)
    )
    if affected == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Trip pricing row not found")
    return {"success": True}
