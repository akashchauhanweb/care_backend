"""Public voyage catalog — the read side of self-service booking.

These routes are deliberately UNauthenticated: a visitor browses voyages and cabins
*before* they sign up, exactly as the public landing page does (it reads a static
snapshot). They are READ-ONLY and surface only what the marketing landing already
shows — voyages open for booking, their itineraries, and each ship's deck plan with
per-cabin prices and whether a cabin is already taken. No passenger, group, payment
or other guest data is exposed. Every write (sign up, book, pay) lives behind auth.

"Bookable" mirrors the booking desk's own gate: a future departure on a ship whose
layout is LOCKED (U8), with a plotted itinerary and at least one priced cabin.
"""
from datetime import date

from fastapi import APIRouter, HTTPException, status

from utilities import db

router = APIRouter(prefix="/catalog", tags=["catalog"])


def _nights(start, end) -> int:
    return (end.date() - start.date()).days if start and end else 0


def _route(trip_id: int) -> list[dict]:
    """The ordered port calls (city + the time the ship is there) for the itinerary line."""
    rows = db.query(
        """
        SELECT p.CITY, sg.ARRIVAL_DATETIME arr, sg.DEPARTURE_DATETIME dep
        FROM AK_TRIP_SEGMENT sg JOIN AK_PORT p ON p.PORT_ID = sg.PORT_ID
        WHERE sg.TRIP_ID = %s ORDER BY sg.SEGMENT_SEQUENCE
        """,
        (trip_id,),
    )
    return [{"name": r["CITY"], "at": r["arr"] or r["dep"]} for r in rows]


@router.get("/voyages")
def list_voyages():
    """Every voyage a guest can book right now, soonest departure first."""
    rows = db.query(
        """
        SELECT t.TRIP_ID, t.TRIP_NAME, t.SHIP_ID, sh.SHIP_NAME,
               (SELECT MIN(g.DEPARTURE_DATETIME) FROM AK_TRIP_SEGMENT g WHERE g.TRIP_ID = t.TRIP_ID) AS sdt,
               (SELECT MAX(g.ARRIVAL_DATETIME)  FROM AK_TRIP_SEGMENT g WHERE g.TRIP_ID = t.TRIP_ID) AS edt,
               (SELECT COUNT(*) FROM AK_TRIP_SEGMENT g WHERE g.TRIP_ID = t.TRIP_ID) AS port_calls,
               (SELECT MIN(ts.PRICE_PER_NIGHT_USD) FROM AK_TRIP_STATEROOM ts WHERE ts.TRIP_ID = t.TRIP_ID) AS from_usd,
               (SELECT COUNT(*) FROM AK_TRIP_STATEROOM ts WHERE ts.TRIP_ID = t.TRIP_ID) AS priced,
               (SELECT COUNT(DISTINCT b.STATEROOM_ID) FROM AK_STATEROOM_BOOKING b WHERE b.TRIP_ID = t.TRIP_ID) AS booked
        FROM AK_TRIP t JOIN AK_SHIP sh ON sh.SHIP_ID = t.SHIP_ID
        WHERE sh.IS_LOCKED = 'T'
          AND EXISTS (SELECT 1 FROM AK_TRIP_SEGMENT g WHERE g.TRIP_ID = t.TRIP_ID)
          AND EXISTS (SELECT 1 FROM AK_TRIP_STATEROOM ts WHERE ts.TRIP_ID = t.TRIP_ID)
        """,
    )
    today = date.today()
    voyages = []
    for r in rows:
        if not r["sdt"] or r["sdt"].date() < today:  # only voyages that have not yet sailed
            continue
        voyages.append({
            "tripId": r["TRIP_ID"], "tripName": r["TRIP_NAME"],
            "shipId": r["SHIP_ID"], "shipName": r["SHIP_NAME"],
            "startDate": r["sdt"], "endDate": r["edt"],
            "nights": _nights(r["sdt"], r["edt"]), "portCalls": r["port_calls"],
            "fromUsd": r["from_usd"],
            "availableCabins": int(r["priced"]) - int(r["booked"]),
            "route": _route(r["TRIP_ID"]),
        })
    voyages.sort(key=lambda v: v["startDate"])
    return {"success": True, "data": voyages}


@router.get("/voyages/{trip_id}")
def get_voyage(trip_id: int):
    """One voyage in full: itinerary, the ship's stateroom types, and the deck plan with
    live per-cabin price + taken/free — everything the browse-and-pick-a-cabin page needs."""
    trip = db.query_one(
        """
        SELECT t.TRIP_ID, t.TRIP_NAME, t.SHIP_ID, sh.SHIP_NAME, sh.IS_LOCKED
        FROM AK_TRIP t JOIN AK_SHIP sh ON sh.SHIP_ID = t.SHIP_ID
        WHERE t.TRIP_ID = %s
        """,
        (trip_id,),
    )
    if not trip or trip["IS_LOCKED"] != "T":
        # Not a voyage the public can book (unknown, or on an unlocked/draft ship).
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Voyage not found")
    ship_id = trip["SHIP_ID"]

    segments = db.query(
        """
        SELECT sg.SEGMENT_SEQUENCE seq, p.CITY city, p.PORT_NAME portName, p.COUNTRY country,
               sg.ARRIVAL_DATETIME arrival, sg.DEPARTURE_DATETIME departure
        FROM AK_TRIP_SEGMENT sg JOIN AK_PORT p ON p.PORT_ID = sg.PORT_ID
        WHERE sg.TRIP_ID = %s ORDER BY sg.SEGMENT_SEQUENCE
        """,
        (trip_id,),
    )
    if not segments:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Voyage has no itinerary yet")
    start = segments[0]["departure"] or segments[0]["arrival"]
    end = segments[-1]["arrival"] or segments[-1]["departure"]
    decks = [r["d"] for r in db.query(
        "SELECT DISTINCT DECK_NUMBER d FROM AK_STATEROOM WHERE SHIP_ID = %s ORDER BY DECK_NUMBER", (ship_id,))]

    # Stateroom types present on this ship, each with its cheapest nightly price on THIS trip.
    room_types = db.query(
        """
        SELECT st.STATEROOM_TYPE_ID id, st.TYPE_NAME typeName, st.SIZE_SQFT sizeSqft,
               st.NUM_BEDS numBeds, st.NUM_BATHROOMS numBathrooms, st.NUM_BALCONIES numBalconies,
               MIN(ts.PRICE_PER_NIGHT_USD) fromUsd
        FROM AK_STATEROOM_TYPE st
        JOIN AK_STATEROOM r ON r.STATEROOM_TYPE_ID = st.STATEROOM_TYPE_ID AND r.SHIP_ID = %s
        JOIN AK_TRIP_STATEROOM ts ON ts.STATEROOM_ID = r.STATEROOM_ID AND ts.TRIP_ID = %s
        GROUP BY st.STATEROOM_TYPE_ID, st.TYPE_NAME, st.SIZE_SQFT, st.NUM_BEDS, st.NUM_BATHROOMS, st.NUM_BALCONIES
        ORDER BY st.SIZE_SQFT DESC
        """,
        (ship_id, trip_id),
    )

    # Packages are a fleet-wide catalog (any voyage can sell them); entertainment is placed
    # per ship (AK_ENTERTAINMENT_UNIT), so we show only what is actually aboard this ship.
    # Both are read-only marketing data — the same kind the landing page already shows — and
    # feed the self-service checkout's optional extras step.
    packages = db.query(
        """
        SELECT PACKAGE_ID packageId, PACKAGE_NAME packageName, PACKAGE_CATEGORY category,
               PRICING_UNIT pricingUnit, PRICE_USD priceUsd, MIN_AGE minAge
        FROM AK_PACKAGE ORDER BY PACKAGE_CATEGORY, PRICE_USD
        """,
    )
    entertainment = db.query(
        """
        SELECT DISTINCT e.ENTERTAINMENT_ID entertainmentId, e.ENTERTAINMENT_NAME entertainmentName,
               e.FEE_USD feeUsd, e.MIN_AGE minAge
        FROM AK_ENTERTAINMENT_UNIT u JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = u.ENTERTAINMENT_ID
        WHERE u.SHIP_ID = %s ORDER BY e.ENTERTAINMENT_NAME
        """,
        (ship_id,),
    )

    booked = {r["STATEROOM_ID"] for r in db.query(
        "SELECT DISTINCT STATEROOM_ID FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s", (trip_id,))}
    cabin_rows = db.query(
        """
        SELECT r.STATEROOM_ID, r.STATEROOM_TYPE_ID, r.LOCATION, r.DECK_NUMBER, r.CABIN_NUMBER,
               rt.TYPE_NAME, rt.NUM_BEDS, rt.SIZE_SQFT, rt.NUM_BALCONIES,
               ts.PRICE_PER_NIGHT_USD, ts.EXTRA_PRICE_PER_PAX_NIGHT
        FROM AK_STATEROOM r
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        LEFT JOIN AK_TRIP_STATEROOM ts ON ts.STATEROOM_ID = r.STATEROOM_ID AND ts.TRIP_ID = %s
        WHERE r.SHIP_ID = %s
        ORDER BY r.DECK_NUMBER, r.CABIN_NUMBER
        """,
        (trip_id, ship_id),
    )
    cabins = [{
        "stateroomId": c["STATEROOM_ID"], "stateroomTypeId": c["STATEROOM_TYPE_ID"],
        "location": c["LOCATION"], "deckNumber": c["DECK_NUMBER"], "cabinNumber": str(c["CABIN_NUMBER"]),
        "typeName": c["TYPE_NAME"], "beds": c["NUM_BEDS"], "sqft": c["SIZE_SQFT"], "balconies": c["NUM_BALCONIES"],
        "pricePerNightUsd": c["PRICE_PER_NIGHT_USD"],
        "extraPricePerPaxNight": c["EXTRA_PRICE_PER_PAX_NIGHT"],
        "booked": c["STATEROOM_ID"] in booked,
    } for c in cabin_rows]

    return {"success": True, "data": {
        "voyage": {
            "tripId": trip["TRIP_ID"], "tripName": trip["TRIP_NAME"],
            "shipId": ship_id, "shipName": trip["SHIP_NAME"],
            "startDate": start, "endDate": end, "nights": _nights(start, end),
            "portCalls": len(segments),
            "fromUsd": min((c["pricePerNightUsd"] for c in cabins if c["pricePerNightUsd"] is not None), default=None),
            "embarkCity": segments[0]["city"], "returnCity": segments[-1]["city"], "decks": decks,
        },
        "segments": segments,
        "route": [{"name": s["city"], "at": s["arrival"] or s["departure"]} for s in segments],
        "roomTypes": room_types,
        "cabins": cabins,
        "packages": packages,
        "entertainment": entertainment,
    }}
