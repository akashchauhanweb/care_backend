"""Generate care_web/src/pages/public/landing-data.ts from the live AK_CARE DB.

The public landing page does not load the authenticated /snapshot, so it reads
this static module instead. Featured voyage = the next departure (earliest start).
"""
import sys
from datetime import datetime
from decimal import Decimal

sys.path.insert(0, "/Users/akashweb/Documents/care_pds/care_backend")
from utilities import db  # noqa: E402

OUT = "/Users/akashweb/Documents/care_pds/care_web/src/pages/public/landing-data.ts"
STUDIO_PHOTO_BY_NAME = {
    "The Haven Suite": 1, "Club Balcony Suite": 2, "Family Large Balcony": 3,
    "Family Balcony": 4, "Oceanview window": 5, "Inside stateroom": 6, "Studio stateroom": 7,
}
STUDIO_TYPE_ID = 7  # the mock store's Studio type id the featured cabins map onto


def dt(v):
    return v.strftime("%Y-%m-%dT%H:%M:%S") if isinstance(v, datetime) else None


def num(v):
    f = float(v) if isinstance(v, Decimal) else v
    if isinstance(f, float) and f.is_integer():
        return int(f)
    return f


def ts(v, _k=False):
    if v is None:
        return "undefined"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        import json
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(ts(x) for x in v) + "]"
    if isinstance(v, dict):
        parts = []
        for k, val in v.items():
            if val is None:  # drop optional undefined keys for a tidy file
                continue
            parts.append(f"{k}: {ts(val)}")
        return "{ " + ", ".join(parts) + " }"
    raise TypeError(type(v))


FEATURED_TRIP = 67
FEATURED_SHIP = 29

# ---- featured voyage ----
segs = db.query(
    """SELECT sg.SEGMENT_SEQUENCE seq, p.CITY, p.PORT_NAME, p.COUNTRY,
              sg.ARRIVAL_DATETIME arr, sg.DEPARTURE_DATETIME dep
       FROM AK_TRIP_SEGMENT sg JOIN AK_PORT p ON p.PORT_ID = sg.PORT_ID
       WHERE sg.TRIP_ID = %s ORDER BY sg.SEGMENT_SEQUENCE""",
    (FEATURED_TRIP,),
)
featured_segments = [
    {"seq": r["seq"], "city": r["CITY"], "portName": r["PORT_NAME"], "country": r["COUNTRY"],
     "arrival": dt(r["arr"]), "departure": dt(r["dep"])}
    for r in segs
]
start_dt = dt(segs[0]["dep"]) or dt(segs[0]["arr"])
end_dt = dt(segs[-1]["arr"]) or dt(segs[-1]["dep"])
nights = (datetime.fromisoformat(end_dt).date() - datetime.fromisoformat(start_dt).date()).days
from_trip = num(db.query_one(
    "SELECT MIN(PRICE_PER_NIGHT_USD) m FROM AK_TRIP_STATEROOM WHERE TRIP_ID=%s", (FEATURED_TRIP,))["m"])
decks = [r["d"] for r in db.query(
    "SELECT DISTINCT DECK_NUMBER d FROM AK_STATEROOM WHERE SHIP_ID=%s ORDER BY DECK_NUMBER", (FEATURED_SHIP,))]
featured = {
    "shipId": FEATURED_SHIP, "shipName": "CARE Zenith", "tripId": FEATURED_TRIP, "tripName": "Voyage 01",
    "startDate": start_dt, "endDate": end_dt, "nights": nights, "portCalls": len(segs), "fromUsd": from_trip,
    "embarkCity": segs[0]["CITY"], "embarkPortName": segs[0]["PORT_NAME"], "embarkTime": start_dt[11:16],
    "returnCity": segs[-1]["CITY"], "decks": decks,
}
featured_route = [{"name": s["city"], "at": s["arrival"] or s["departure"]} for s in featured_segments]

# ---- room types + fleet-wide min price ----
types = db.query(
    """SELECT st.STATEROOM_TYPE_ID id, st.TYPE_NAME, st.SIZE_SQFT, st.NUM_BEDS, st.NUM_BATHROOMS, st.NUM_BALCONIES,
         (SELECT MIN(tc.PRICE_PER_NIGHT_USD) FROM AK_TRIP_STATEROOM tc
            JOIN AK_STATEROOM r ON r.STATEROOM_ID = tc.STATEROOM_ID
            WHERE r.STATEROOM_TYPE_ID = st.STATEROOM_TYPE_ID) min_ppn
       FROM AK_STATEROOM_TYPE st ORDER BY st.SIZE_SQFT DESC""")
room_types = [
    {"id": r["id"], "photoId": STUDIO_PHOTO_BY_NAME[r["TYPE_NAME"]], "typeName": r["TYPE_NAME"],
     "sizeSqft": num(r["SIZE_SQFT"]), "numBeds": num(r["NUM_BEDS"]), "numBathrooms": num(r["NUM_BATHROOMS"]),
     "numBalconies": num(r["NUM_BALCONIES"]), "fromUsd": num(r["min_ppn"])}
    for r in types
]

# ---- featured ship cabins (deck plan) ----
booked = {r["STATEROOM_ID"] for r in db.query(
    "SELECT DISTINCT STATEROOM_ID FROM AK_STATEROOM_BOOKING WHERE TRIP_ID=%s", (FEATURED_TRIP,))}
prices = {r["STATEROOM_ID"]: r for r in db.query(
    "SELECT STATEROOM_ID, PRICE_PER_NIGHT_USD, EXTRA_PRICE_PER_PAX_NIGHT FROM AK_TRIP_STATEROOM WHERE TRIP_ID=%s",
    (FEATURED_TRIP,))}
cabin_rows = db.query(
    """SELECT STATEROOM_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER FROM AK_STATEROOM
       WHERE SHIP_ID=%s ORDER BY DECK_NUMBER, CABIN_NUMBER""", (FEATURED_SHIP,))
cabins = []
for r in cabin_rows:
    p = prices.get(r["STATEROOM_ID"])
    cabins.append({
        "stateroomId": r["STATEROOM_ID"], "stateroomTypeId": STUDIO_TYPE_ID, "location": r["LOCATION"],
        "deckNumber": r["DECK_NUMBER"], "cabinNumber": str(r["CABIN_NUMBER"]), "typeName": "Studio stateroom",
        "pricePerNightUsd": num(p["PRICE_PER_NIGHT_USD"]) if p else None,
        "extraPricePerPaxNight": num(p["EXTRA_PRICE_PER_PAX_NIGHT"]) if p and p["EXTRA_PRICE_PER_PAX_NIGHT"] else None,
        "booked": r["STATEROOM_ID"] in booked,
    })

# ---- all on-sale voyages (segments + priced cabins) ----
voy = db.query(
    """SELECT t.TRIP_ID, sh.SHIP_NAME,
         (SELECT MIN(PRICE_PER_NIGHT_USD) FROM AK_TRIP_STATEROOM ts WHERE ts.TRIP_ID=t.TRIP_ID) from_usd
       FROM AK_TRIP t JOIN AK_SHIP sh ON sh.SHIP_ID=t.SHIP_ID
       WHERE EXISTS (SELECT 1 FROM AK_TRIP_SEGMENT g WHERE g.TRIP_ID=t.TRIP_ID)
         AND EXISTS (SELECT 1 FROM AK_TRIP_STATEROOM ts WHERE ts.TRIP_ID=t.TRIP_ID)
       ORDER BY t.TRIP_ID""")
voyages = []
seq_names = {}
for i, r in enumerate(voy):
    sg = db.query(
        """SELECT sg.SEGMENT_SEQUENCE seq, p.CITY, sg.ARRIVAL_DATETIME arr, sg.DEPARTURE_DATETIME dep
           FROM AK_TRIP_SEGMENT sg JOIN AK_PORT p ON p.PORT_ID=sg.PORT_ID
           WHERE sg.TRIP_ID=%s ORDER BY sg.SEGMENT_SEQUENCE""", (r["TRIP_ID"],))
    s0, sN = sg[0], sg[-1]
    sd = dt(s0["dep"]) or dt(s0["arr"])
    ed = dt(sN["arr"]) or dt(sN["dep"])
    voyages.append({
        "tripId": r["TRIP_ID"], "tripName": None, "shipName": r["SHIP_NAME"],
        "startDate": sd, "endDate": ed,
        "nights": (datetime.fromisoformat(ed).date() - datetime.fromisoformat(sd).date()).days,
        "fromUsd": num(r["from_usd"]),
        "route": [{"name": s["CITY"], "at": dt(s["arr"]) or dt(s["dep"])} for s in sg],
    })
# order voyages by departure date, name them Voyage 01.. in that order (stable, human)
voyages.sort(key=lambda v: v["startDate"])
for i, v in enumerate(voyages, 1):
    v["tripName"] = f"Voyage {i:02d}"
# featured trip keeps "Voyage 01" only if it is genuinely first; align featured name to the list
fname = next((v["tripName"] for v in voyages if v["tripId"] == FEATURED_TRIP), "Voyage 01")
featured["tripName"] = fname

# ---- onboard venues ----
rest = {r["RESTAURANT_NAME"]: r for r in db.query(
    "SELECT RESTAURANT_NAME, FLOOR_NUMBER, CUISINE, SERVES_DESC, OPEN_TIME, CLOSE_TIME FROM AK_RESTAURANT WHERE SHIP_ID=%s",
    (FEATURED_SHIP,))}
ent_unit_deck = {}
for r in db.query(
    "SELECT e.ENTERTAINMENT_NAME n, MIN(u.FLOOR_NUMBER) f FROM AK_ENTERTAINMENT_UNIT u "
    "JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID=u.ENTERTAINMENT_ID WHERE u.SHIP_ID=%s GROUP BY e.ENTERTAINMENT_NAME",
    (FEATURED_SHIP,)):
    ent_unit_deck[r["n"]] = r["f"]


def hours(o, c):
    o, c = str(o), str(c)
    if o == "00:00:00" and c == "23:59:59":
        return "Open 24 hours"
    return f"{o[:5]} to {c[:5]}"


def rcard(name, cuisine_label):
    r = rest[name]
    return {"meta": f"Deck {r['FLOOR_NUMBER']}, {cuisine_label}", "detail": hours(r["OPEN_TIME"], r["CLOSE_TIME"])}


def ecard(title, name):
    d = ent_unit_deck.get(name)
    return {"title": title, "meta": f"Deck {d}" if d else None, "detail": "Included"}


venue_cards = [
    {"id": "dining", "title": "Italian Specialty", **rcard("Italian Specialty", "Italian")},
    {"id": "pool", **ecard("Outdoor pool", "Outdoor pool")},
    {"id": "theatre", **ecard("Theaters", "Theaters")},
    {"id": "spa", **ecard("Sauna room", "Sauna room")},
    {"id": "bar", "title": "Pool Bar", **rcard("Pool Bar", "poolside")},
    {"id": "kids", **ecard("Children play", "Children play")},
]

dining = [
    {"restaurantId": r["RESTAURANT_ID"], "restaurantName": r["RESTAURANT_NAME"], "floorNumber": r["FLOOR_NUMBER"],
     "desc": ", ".join(dict.fromkeys(x for x in [r["CUISINE"], r["SERVES_DESC"]] if x)),
     "hours": hours(r["OPEN_TIME"], r["CLOSE_TIME"])}
    for r in db.query(
        "SELECT RESTAURANT_ID, RESTAURANT_NAME, CUISINE, SERVES_DESC, FLOOR_NUMBER, OPEN_TIME, CLOSE_TIME "
        "FROM AK_RESTAURANT WHERE SHIP_ID=%s ORDER BY FLOOR_NUMBER, RESTAURANT_NAME", (FEATURED_SHIP,))
]
entertainment = [
    {"entertainmentId": r["ENTERTAINMENT_ID"], "entertainmentName": r["ENTERTAINMENT_NAME"],
     "feeUsd": num(r["FEE_USD"]), "minAge": r["MIN_AGE"]}
    for r in db.query("SELECT ENTERTAINMENT_ID, ENTERTAINMENT_NAME, FEE_USD, MIN_AGE FROM AK_ENTERTAINMENT ORDER BY ENTERTAINMENT_ID")
]
packages = [
    {"packageId": r["PACKAGE_ID"], "packageName": r["PACKAGE_NAME"], "packageCategory": r["PACKAGE_CATEGORY"],
     "pricingUnit": r["PRICING_UNIT"], "priceUsd": num(r["PRICE_USD"]), "minAge": r["MIN_AGE"]}
    for r in db.query("SELECT PACKAGE_ID, PACKAGE_NAME, PACKAGE_CATEGORY, PRICING_UNIT, PRICE_USD, MIN_AGE FROM AK_PACKAGE ORDER BY PACKAGE_CATEGORY, PRICE_USD")
]
port_cities = [r["CITY"] for r in db.query("SELECT DISTINCT CITY FROM AK_PORT ORDER BY CITY")]

# ---- emit ----
header = '''// AUTO-GENERATED — do not edit by hand. Static snapshot of the live AK_CARE data for the
// PUBLIC landing page, which does not load the authenticated /snapshot. Regenerate with
// care_backend/scripts/gen_landing_data.py. Featured voyage = the next departure.
import type { Location, PackageCategory, PricingUnit } from "@/mock/types";

export interface LandingSegment { seq: number; city: string; portName: string; country: string; arrival?: string; departure?: string }
export interface RouteStop { name: string; at?: string }
export interface LandingCabin { stateroomId: number; stateroomTypeId: number; location: Location; deckNumber: number; cabinNumber: string; typeName: string; pricePerNightUsd?: number; extraPricePerPaxNight?: number; booked: boolean }
export interface LandingRoomType { id: number; photoId: number; typeName: string; sizeSqft: number; numBeds: number; numBathrooms: number; numBalconies: number; fromUsd?: number }
export interface LandingVoyage { tripId: number; tripName: string; shipName: string; startDate: string; endDate: string; nights: number; fromUsd?: number; route: RouteStop[] }
export interface LandingVenueCard { id: string; title: string; meta?: string; detail?: string }
export interface LandingDining { restaurantId: number; restaurantName: string; floorNumber: number; desc: string; hours: string }
export interface LandingEnt { entertainmentId: number; entertainmentName: string; feeUsd: number; minAge?: number }
export interface LandingPackage { packageId: number; packageName: string; packageCategory: PackageCategory; pricingUnit: PricingUnit; priceUsd: number; minAge?: number }

export const STUDIO_TYPE_ID = %d;
''' % STUDIO_TYPE_ID

with open(OUT, "w") as f:
    f.write(header)
    f.write("\nexport const featured = " + ts(featured) + " as const;\n")
    f.write("\nexport const featuredSegments: LandingSegment[] = " + ts(featured_segments) + ";\n")
    f.write("\nexport const featuredRoute: RouteStop[] = " + ts(featured_route) + ";\n")
    f.write("\nexport const roomTypes: LandingRoomType[] = " + ts(room_types) + ";\n")
    f.write("\nexport const cabins: LandingCabin[] = " + ts(cabins) + ";\n")
    f.write("\nexport const onSaleVoyages: LandingVoyage[] = " + ts(voyages) + ";\n")
    f.write("\nexport const venueCards: LandingVenueCard[] = " + ts(venue_cards) + ";\n")
    f.write("\nexport const dining: LandingDining[] = " + ts(dining) + ";\n")
    f.write("\nexport const entertainment: LandingEnt[] = " + ts(entertainment) + ";\n")
    f.write("\nexport const packages: LandingPackage[] = " + ts(packages) + ";\n")
    f.write("\nexport const portCities: string[] = " + ts(port_cities) + ";\n")

print("wrote", OUT)
print("cabins:", len(cabins), "voyages:", len(voyages), "featured nights:", nights, "from:", from_trip)
print("featured name:", featured["tripName"], "decks:", decks)
