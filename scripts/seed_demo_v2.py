"""Rebuild the CARE demo dataset (2026-12-10 session).

What it does, in ONE transaction:
  1. Deletes ship/trip/booking/wallet/audit data ONLY. Keeps the catalogs
     (ports, stateroom types, entertainment, packages), ALL staff accounts, and
     ALL existing passengers + their logins untouched.
  2. Tops the passenger directory up to TARGET_PASSENGERS (adds new ones; never
     deletes an existing passenger). ~ONBOARDED_FRAC of the NEW passengers are
     past first sign-in (MUST_CHANGE='F') with the "Who is your best friend?" /
     "god" security question (bcrypt of the normalised answer, D-039 pattern);
     the rest keep MUST_CHANGE='T'. Every new login's password is the DOB
     (DDMMYYYY), same convention as seed_data.py.
  3. Builds 5 ships:
       - Ship 1 "CARE Zenith"   — 144 studios, decks 7-10 x 36 (Image-2 layout). LOCKED.
       - Ship 2 "CARE Aurora"   — standard requirement layout (decks 5-12). LOCKED. (demo)
       - Ship 3 "CARE Meridian" — standard layout. LOCKED.
       - Ship 4 "CARE Zephyr"   — standard layout, NO trips. UNLOCKED (editable).
       - Ship 5 "CARE Solstice" — smaller custom layout, NO trips. UNLOCKED (editable).
     All ships get the standard 9 restaurants + 17 entertainment units.
  4. ~20 trips across the 3 locked ships (non-overlapping per ship, 2027),
     cabins priced by the ascending-location rule (base x {F1.0,A1.1,L1.2,R1.3},
     extra = base x 0.1).
  5. Groups / bookings / occupancy / packages / reservations (+ some check-in
     fees) / payments, tuned for RICH analytics: a high fraction of each trip's
     priced cabins is booked, and MOST groups are paid in full (a minority
     partial, a few with a refund). Plus a little wallet activity + a few pending
     requests/notifications.

Every insert respects the §7 trigger rules and the §8 money model, so the data
is exactly what the API would have accepted. Deterministic (fixed random seed).

Run from care_backend with the venv active:  PYTHONPATH=. python scripts/seed_demo_v2.py
"""
import os
import random
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utilities import db, security  # noqa: E402

random.seed(6083)

TARGET_PASSENGERS = 130
ONBOARDED_FRAC = 0.30           # of the NEW passengers
SECURITY_QUESTION = "Who is your best friend?"
SECURITY_ANSWER = "god"

# Base nightly price per stateroom type, keyed by TYPE_NAME (from the business case).
TYPE_BASE = {
    "The Haven Suite": 700,
    "Club Balcony Suite": 450,
    "Family Large Balcony": 340,
    "Family Balcony": 280,
    "Oceanview window": 200,
    "Inside stateroom": 150,
    "Studio stateroom": 120,
}
# Standard ship: deck -> stateroom TYPE_NAME (suites high, studios low).
STD_DECK_TYPE = {
    12: "The Haven Suite", 11: "Club Balcony Suite", 10: "Family Large Balcony",
    9: "Family Balcony", 8: "Oceanview window", 7: "Inside stateroom",
    6: "Inside stateroom", 5: "Studio stateroom",
}
# Smaller custom ship (Ship 5): three decks, three modest types.
CUSTOM_DECK_TYPE = {11: "Oceanview window", 10: "Inside stateroom", 9: "Studio stateroom"}

LOCATIONS = ["FORWARD", "AFTER", "LEFT", "RIGHT"]
LOC_MULT = {"FORWARD": 1.0, "AFTER": 1.1, "LEFT": 1.2, "RIGHT": 1.3}  # §7 r8 ascending

# Standard 9 restaurants (per ship).
RESTAURANTS = [
    ("Common Buffet", "BUFFET", None, 6, "07:00:00", "21:00:00", "Breakfast, lunch and dinner"),
    ("Italian Specialty", "SPECIALTY", "Italian", 8, "18:00:00", "22:00:00", "Dinner only"),
    ("Mexican Specialty", "SPECIALTY", "Mexican", 7, "18:00:00", "22:00:00", "Dinner only"),
    ("La-carte Continental", "SPECIALTY", "La-carte", 6, "12:00:00", "20:00:00", "Lunch and dinner"),
    ("Tokyo Ramen Japanese", "SPECIALTY", "Japanese", 5, "12:00:00", "20:00:00", "Lunch and dinner"),
    ("Ming Wok Chinese", "SPECIALTY", "Chinese", 5, "12:00:00", "20:00:00", "Lunch and dinner"),
    ("Round Clock Cafe", "CAFE", None, 10, "00:00:00", "23:59:59", "Open 24 hours; beverages and light food"),
    ("Pool Bar", "BAR", None, 10, "10:00:00", "22:00:00", "Poolside; alcoholic beverages"),
    ("Stout Bar", "BAR", None, 7, "10:00:00", "22:00:00", "Alcoholic beverages"),
]
# Entertainment floor placement by activity name (units per floor).
ENT_FLOORS = {
    "Theaters": [8, 10], "Casino": [7], "Library": [3, 4], "Children play": [3],
    "Gym": [5], "Outdoor pool": [11], "Indoor pool": [9], "Whirlpool": [11, 9],
    "Steam room": [9], "Sauna room": [9], "Yoga room": [5], "Night Club": [8, 11],
    "Tennis court": [11],
}

FIRST_NAMES = ["Marina", "Theo", "Ada", "Ben", "Cyrus", "Dara", "Elan", "Farah", "Gus", "Hana",
               "Iris", "Jonas", "Kira", "Leo", "Mira", "Nils", "Opal", "Pax", "Quinn", "Rhea",
               "Sana", "Tomas", "Uma", "Viktor", "Wren", "Xena", "Yusuf", "Zoe", "Noor", "Dev",
               "Amara", "Bodhi", "Cleo", "Dmitri", "Esme", "Finn", "Greta", "Hugo", "Isla", "Juno"]
LAST_NAMES = ["Delgado", "Novak", "Reyes", "Shaw", "Okafor", "Mehta", "Larsen", "Haddad", "Cole", "Yun",
              "Rossi", "Abara", "Fischer", "Costa", "Bauer", "Nair", "Park", "Silva", "Ortiz", "Khan",
              "Moreau", "Hassan", "Lindqvist", "Tanaka", "Osei", "Romano", "Vargas", "Petrov", "Flores", "Adeyemi"]
NATIONALITIES = ["USA", "Canada", "Mexico", "UK", "Germany", "Japan", "Brazil", "India", "Nigeria", "Spain"]
CITIES = [("Miami", "FL"), ("Austin", "TX"), ("Seattle", "WA"), ("Denver", "CO"), ("Boston", "MA"),
          ("Chicago", "IL"), ("Portland", "OR"), ("Atlanta", "GA"), ("Phoenix", "AZ"), ("Nashville", "TN")]

DELETE_ORDER = [
    "AK_NOTIFICATION", "AK_PAYMENT_REQUEST", "AK_WALLET_TXN", "AK_WALLET",
    "AK_PAYMENT", "AK_ENT_RESERVATION_GUEST", "AK_ENT_RESERVATION",
    "AK_PASSENGER_PACKAGE", "AK_CABIN_OCCUPANCY", "AK_STATEROOM_BOOKING",
    "AK_GROUP_MEMBER", "AK_GUEST_GROUP", "AK_TRIP_STATEROOM", "AK_TRIP_SEGMENT",
    "AK_TRIP", "AK_RESTAURANT", "AK_ENTERTAINMENT_UNIT", "AK_STATEROOM", "AK_SHIP",
    # audit last: deleting AK_PAYMENT above fires the PAYMENT_DELETE audit trigger.
    "AK_AUDIT_LOG",
]


def age_on(dob: date, ref: date) -> int:
    return ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))


def wipe(cur) -> None:
    for tbl in DELETE_ORDER:
        cur.execute(f"DELETE FROM {tbl}")


def add_restaurants_and_units(cur, ship_id, ent_catalog):
    for name, cat, cuisine, floor, open_t, close_t, serves in RESTAURANTS:
        cur.execute(
            "INSERT INTO AK_RESTAURANT (SHIP_ID, RESTAURANT_NAME, CATEGORY, CUISINE, FLOOR_NUMBER, "
            "OPEN_TIME, CLOSE_TIME, SERVES_DESC) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (ship_id, name, cat, cuisine, floor, open_t, close_t, serves),
        )
    for ent_id, ent_name, _min in ent_catalog:
        for seq, fl in enumerate(ENT_FLOORS.get(ent_name, [7]), start=1):
            cur.execute(
                "INSERT INTO AK_ENTERTAINMENT_UNIT (SHIP_ID, ENTERTAINMENT_ID, UNIT_SEQ, FLOOR_NUMBER) "
                "VALUES (%s,%s,%s,%s)",
                (ship_id, ent_id, seq, fl),
            )


def add_cabin(cur, ship_id, type_id, beds, loc, deck, cabin_no, price=None, extra=None):
    cur.execute(
        "INSERT INTO AK_STATEROOM (SHIP_ID, STATEROOM_TYPE_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER) "
        "VALUES (%s,%s,%s,%s,%s)",
        (ship_id, type_id, loc, deck, cabin_no),
    )
    return {"id": cur.lastrowid, "beds": beds, "loc": loc, "type_id": type_id,
            "price": price, "extra": extra}


def build_studio_ship(cur, name, type_by_name):
    """Image-2 layout: decks 7-10, 36 studios each. seq 1-6 FORWARD, 7-18 LEFT,
    19-30 RIGHT, 31-36 AFTER — matching the shared screenshot."""
    cur.execute("INSERT INTO AK_SHIP (SHIP_NAME) VALUES (%s)", (name,))
    ship_id = cur.lastrowid
    tid, beds = type_by_name["Studio stateroom"]
    cabins = []
    for deck in (7, 8, 9, 10):
        for seq in range(1, 37):
            if seq <= 6:
                loc = "FORWARD"
            elif seq <= 18:
                loc = "LEFT"
            elif seq <= 30:
                loc = "RIGHT"
            else:
                loc = "AFTER"
            cabins.append(add_cabin(cur, ship_id, tid, beds, loc, deck, f"{deck}{seq:03d}"))
    return {"id": ship_id, "cabins": cabins}


def build_grid_ship(cur, name, deck_type_map, type_by_name):
    """Standard/custom layout: one cabin per (deck, location)."""
    cur.execute("INSERT INTO AK_SHIP (SHIP_NAME) VALUES (%s)", (name,))
    ship_id = cur.lastrowid
    cabins = []
    for deck, type_name in deck_type_map.items():
        tid, beds = type_by_name[type_name]
        for loc in LOCATIONS:
            cabins.append(add_cabin(cur, ship_id, tid, beds, loc, deck, f"{deck:02d}{loc[0]}"))
    return {"id": ship_id, "cabins": cabins}


def price_cabins(cur, trip_id, cabins, base_by_type):
    for c in cabins:
        base = base_by_type[c["type_id"]]
        c["price"] = round(base * LOC_MULT[c["loc"]])
        c["extra"] = round(base * 0.1)
        cur.execute(
            "INSERT INTO AK_TRIP_STATEROOM (TRIP_ID, STATEROOM_ID, PRICE_PER_NIGHT_USD, EXTRA_PRICE_PER_PAX_NIGHT) "
            "VALUES (%s,%s,%s,%s)",
            (trip_id, c["id"], c["price"], c["extra"]),
        )


def seed() -> None:
    admin = db.query_one("SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = 'admin@care.test'")
    if not admin:
        print("admin@care.test not found — run scripts/seed_admin.py first.")
        sys.exit(1)
    admin_id = admin["ACCOUNT_ID"]

    # Catalogs (kept) — read ids.
    types = db.query("SELECT STATEROOM_TYPE_ID, TYPE_NAME, NUM_BEDS FROM AK_STATEROOM_TYPE")
    type_by_name = {t["TYPE_NAME"]: (t["STATEROOM_TYPE_ID"], t["NUM_BEDS"]) for t in types}
    base_by_type = {}
    for t in types:
        if t["TYPE_NAME"] not in TYPE_BASE:
            print(f"Unknown stateroom type {t['TYPE_NAME']!r}; add it to TYPE_BASE.")
            sys.exit(1)
        base_by_type[t["STATEROOM_TYPE_ID"]] = TYPE_BASE[t["TYPE_NAME"]]
    missing = [n for n in TYPE_BASE if n not in type_by_name]
    if missing:
        print(f"Catalog is missing stateroom types: {missing}")
        sys.exit(1)

    ent_catalog = [(e["ENTERTAINMENT_ID"], e["ENTERTAINMENT_NAME"], e["MIN_AGE"])
                   for e in db.query("SELECT ENTERTAINMENT_ID, ENTERTAINMENT_NAME, MIN_AGE FROM AK_ENTERTAINMENT")]
    packages = [(p["PACKAGE_ID"], p["MIN_AGE"], p["PRICING_UNIT"], float(p["PRICE_USD"]))
                for p in db.query("SELECT PACKAGE_ID, MIN_AGE, PRICING_UNIT, PRICE_USD FROM AK_PACKAGE")]
    port_ids = [p["PORT_ID"] for p in db.query("SELECT PORT_ID FROM AK_PORT ORDER BY PORT_ID")]

    existing_emails = {r["EMAIL"].lower() for r in db.query("SELECT EMAIL FROM AK_PASSENGER")}
    existing_phones = {r["PHONE"] for r in db.query("SELECT PHONE FROM AK_PASSENGER")}
    current_pax = db.query_one("SELECT COUNT(*) c FROM AK_PASSENGER")["c"]
    to_add = max(0, TARGET_PASSENGERS - current_pax)

    with db.transaction() as cur:
        # Attribute the seed's payment/account audit-trigger rows to the admin.
        cur.execute("SET @ak_actor_id = %s", (admin_id,))
        cur.execute("SET @ak_actor_name = 'admin@care.test'")

        wipe(cur)

        # ---- Passengers: top up to target (append only) ---- #
        n_onboard = round(to_add * ONBOARDED_FRAC)
        onboard_flags = [True] * n_onboard + [False] * (to_add - n_onboard)
        random.shuffle(onboard_flags)
        answer_hash = security.hash_answer(SECURITY_ANSWER)
        i = 0
        made = 0
        while made < to_add:
            idx = current_pax + i
            fn = FIRST_NAMES[idx % len(FIRST_NAMES)]
            ln = LAST_NAMES[(idx * 7 + 3) % len(LAST_NAMES)]
            r = random.random()
            if r < 0.60:        # adults 27-70
                dob = date(random.randint(1956, 1999), random.randint(1, 12), random.randint(1, 28))
            elif r < 0.78:      # young adults 18-24 (some under 21)
                dob = date(random.randint(2003, 2009), random.randint(1, 12), random.randint(1, 28))
            elif r < 0.90:      # teens 12-16
                dob = date(random.randint(2011, 2015), random.randint(1, 12), random.randint(1, 28))
            else:               # children under 5
                dob = date(random.randint(2022, 2025), random.randint(1, 12), random.randint(1, 28))
            email = f"{fn}.{ln}{idx}@example.com".lower()
            phone = f"+1 (2{idx:02d}) 555-{1000 + idx:04d}"
            i += 1
            if email in existing_emails or phone in existing_phones:
                continue
            existing_emails.add(email)
            existing_phones.add(phone)
            city, st = random.choice(CITIES)
            cur.execute(
                "INSERT INTO AK_PASSENGER (FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER, NATIONALITY, EMAIL, "
                "PHONE, STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (fn, ln, dob, random.choice(["MALE", "FEMALE", "OTHER"]), random.choice(NATIONALITIES),
                 email, phone, f"{100 + idx} Harbor View", city, st, "USA", f"{30000 + idx}"),
            )
            pid = cur.lastrowid
            onboarded = onboard_flags[made]
            if onboarded:
                cur.execute(
                    "INSERT INTO AK_USER_ACCOUNT (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, "
                    "CREATED_DATE, CREATED_BY, ACCOUNT_TYPE, SECURITY_QUESTION, SECURITY_ANSWER_HASH) "
                    "VALUES (%s,%s,'T','F',NOW(),%s,'PASSENGER',%s,%s)",
                    (email, security.hash_password(dob.strftime("%d%m%Y")), admin_id,
                     SECURITY_QUESTION, answer_hash),
                )
            else:
                cur.execute(
                    "INSERT INTO AK_USER_ACCOUNT (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, "
                    "CREATED_DATE, CREATED_BY, ACCOUNT_TYPE) VALUES (%s,%s,'T','T',NOW(),%s,'PASSENGER')",
                    (email, security.hash_password(dob.strftime("%d%m%Y")), admin_id),
                )
            acct_id = cur.lastrowid
            cur.execute("INSERT INTO AK_PASSENGER_ACCOUNT (ACCOUNT_ID, PASSENGER_ID) VALUES (%s,%s)", (acct_id, pid))
            made += 1

        # Full passenger pool (existing + new) for bookings.
        passengers = [{"id": r["PASSENGER_ID"], "dob": r["DATE_OF_BIRTH"]}
                      for r in db.query("SELECT PASSENGER_ID, DATE_OF_BIRTH FROM AK_PASSENGER")]

        # ---- Ships ---- #
        ship_zenith = build_studio_ship(cur, "CARE Zenith", type_by_name)      # 144 studios, LOCKED
        add_restaurants_and_units(cur, ship_zenith["id"], ent_catalog)
        ship_aurora = build_grid_ship(cur, "CARE Aurora", STD_DECK_TYPE, type_by_name)   # standard, LOCKED (demo)
        add_restaurants_and_units(cur, ship_aurora["id"], ent_catalog)
        ship_meridian = build_grid_ship(cur, "CARE Meridian", STD_DECK_TYPE, type_by_name)  # standard, LOCKED
        add_restaurants_and_units(cur, ship_meridian["id"], ent_catalog)
        ship_zephyr = build_grid_ship(cur, "CARE Zephyr", STD_DECK_TYPE, type_by_name)   # standard, UNLOCKED
        add_restaurants_and_units(cur, ship_zephyr["id"], ent_catalog)
        ship_solstice = build_grid_ship(cur, "CARE Solstice", CUSTOM_DECK_TYPE, type_by_name)  # custom, UNLOCKED
        add_restaurants_and_units(cur, ship_solstice["id"], ent_catalog)

        # ---- Trips on the 3 locked ships ---- #
        locked = [
            (ship_zenith, 6, (40, 60), datetime(2027, 1, 8, 17, 0, 0)),
            (ship_aurora, 8, (24, 30), datetime(2027, 1, 15, 17, 0, 0)),
            (ship_meridian, 6, (24, 30), datetime(2027, 1, 22, 17, 0, 0)),
        ]
        trips = []
        trip_counter = 0
        for ship, n_trips, price_range, start0 in locked:
            cursor_date = start0
            for _ in range(n_trips):
                trip_counter += 1
                nights = random.randint(3, 7)
                dep = cursor_date.replace(hour=17, minute=0)
                final_arr = (dep + timedelta(days=nights)).replace(hour=8, minute=0)
                cur.execute("INSERT INTO AK_TRIP (SHIP_ID, TRIP_NAME) VALUES (%s,%s)",
                            (ship["id"], f"Voyage {trip_counter:02d}"))
                trip_id = cur.lastrowid

                n_mid = min(random.randint(1, 3), nights - 1)
                chosen = random.sample(port_ids, k=2 + n_mid)
                cur.execute(
                    "INSERT INTO AK_TRIP_SEGMENT (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME) "
                    "VALUES (%s,1,%s,%s,%s)", (trip_id, chosen[0], None, dep))
                seq = 1
                for m in range(n_mid):
                    seq += 1
                    arr = (dep + timedelta(days=m + 1)).replace(hour=8)
                    dptr = (dep + timedelta(days=m + 1)).replace(hour=17)
                    cur.execute(
                        "INSERT INTO AK_TRIP_SEGMENT (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME) "
                        "VALUES (%s,%s,%s,%s,%s)", (trip_id, seq, chosen[1 + m], arr, dptr))
                seq += 1
                cur.execute(
                    "INSERT INTO AK_TRIP_SEGMENT (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME) "
                    "VALUES (%s,%s,%s,%s,%s)", (trip_id, seq, chosen[-1], final_arr, None))

                k = min(len(ship["cabins"]), random.randint(*price_range))
                priced = [dict(c) for c in random.sample(ship["cabins"], k=k)]
                price_cabins(cur, trip_id, priced, base_by_type)
                trips.append({"id": trip_id, "start": dep.date(), "nights": nights, "priced": priced})
                cursor_date = final_arr + timedelta(days=random.randint(4, 9))

        # ---- Groups / bookings / occupancy / packages / reservations / payments ---- #
        methods = ["CASH", "CREDIT", "DEBIT", "WALLET"]
        wallet_candidates = []   # (passenger_id, group_id, lead_wallet_payment_id)
        pending_seeds = []       # (group_id, lead_pid)

        for trip in trips:
            ref = trip["start"]
            nights = trip["nights"]
            booked_ids = set()
            target_booked = round(len(trip["priced"]) * random.uniform(0.70, 0.85))
            pool = [p for p in passengers]
            random.shuffle(pool)

            while len(booked_ids) < target_booked and len(pool) >= 2:
                size = random.randint(2, 5)
                size = min(size, len(pool))
                members = [pool.pop() for _ in range(size)]
                five_plus = [m for m in members if age_on(m["dob"], ref) >= 5]
                kids = [m for m in members if age_on(m["dob"], ref) < 5]
                beds_needed = max(1, len(five_plus))

                free = [c for c in trip["priced"] if c["id"] not in booked_ids]
                free.sort(key=lambda c: -c["beds"])
                group_cabins, got = [], 0
                for c in free:
                    if got >= beds_needed:
                        break
                    group_cabins.append(c)
                    booked_ids.add(c["id"])
                    got += c["beds"]
                if not group_cabins:
                    break  # trip's priced cabins exhausted

                adults = [m for m in five_plus if age_on(m["dob"], ref) >= 18]
                lead = adults[0] if adults else (five_plus[0] if five_plus else members[0])
                # Intermediate name, unique per (lead, trip) so a reseed never trips UNIQUE(GROUP_NAME);
                # the migrate_group_name_unique finalize pass rewrites every group to its final slug.
                cur.execute("INSERT INTO AK_GUEST_GROUP (TRIP_ID, GROUP_NAME, GROUP_TYPE) VALUES (%s,%s,%s)",
                            (trip["id"], f"{lead['id']}-party-{trip['id']}", random.choice(["FAMILY", "FRIENDS"])))
                group_id = cur.lastrowid
                for m in members:
                    cur.execute("INSERT INTO AK_GROUP_MEMBER (GROUP_ID, PASSENGER_ID, IS_LEAD) VALUES (%s,%s,%s)",
                                (group_id, m["id"], "T" if m is lead else "F"))
                for c in group_cabins:
                    cur.execute(
                        "INSERT INTO AK_STATEROOM_BOOKING (TRIP_ID, STATEROOM_ID, GROUP_ID, BOOKING_DATE) VALUES (%s,%s,%s,%s)",
                        (trip["id"], c["id"], group_id, ref - timedelta(days=random.randint(10, 70))))

                # Seat: adults fill beds in order, kids ride free in the first cabin.
                cap = {c["id"]: c["beds"] for c in group_cabins}
                adults_in = {c["id"]: 0 for c in group_cabins}
                order = [c["id"] for c in group_cabins]
                for m in five_plus:
                    for cid in order:
                        if adults_in[cid] < cap[cid]:
                            cur.execute("INSERT INTO AK_CABIN_OCCUPANCY (TRIP_ID, STATEROOM_ID, PASSENGER_ID) VALUES (%s,%s,%s)",
                                        (trip["id"], cid, m["id"]))
                            adults_in[cid] += 1
                            break
                for m in kids:
                    cur.execute("INSERT INTO AK_CABIN_OCCUPANCY (TRIP_ID, STATEROOM_ID, PASSENGER_ID) VALUES (%s,%s,%s)",
                                (trip["id"], order[0], m["id"]))

                # Charges — cabins.
                charges = 0.0
                for c in group_cabins:
                    charges += c["price"] * nights + c["extra"] * adults_in[c["id"]] * nights

                # Packages: each 5+ member buys 1-2 eligible; Unlimited Bar only 21+.
                for m in five_plus:
                    a = age_on(m["dob"], ref)
                    eligible = [(pid, mn, unit, price) for (pid, mn, unit, price) in packages if mn is None or a >= mn]
                    for pid, _mn, unit, price in random.sample(eligible, k=min(random.randint(1, 2), len(eligible))):
                        cur.execute(
                            "INSERT INTO AK_PASSENGER_PACKAGE (PASSENGER_ID, TRIP_ID, PACKAGE_ID, PURCHASE_DATE) VALUES (%s,%s,%s,%s)",
                            (m["id"], trip["id"], pid, ref - timedelta(days=random.randint(5, 40))))
                        charges += price * (nights if unit == "PER_NIGHT" else 1)

                # Entertainment: 1-2 reservations; some guests checked in with a small fee.
                for ent_id, ent_name, min_age in random.sample(ent_catalog, k=2):
                    guests = [m for m in members if min_age is None or age_on(m["dob"], ref) >= min_age]
                    if not guests:
                        continue
                    rdt = datetime.combine(ref + timedelta(days=random.randint(1, nights)), datetime.min.time()).replace(hour=20)
                    cur.execute("INSERT INTO AK_ENT_RESERVATION (GROUP_ID, ENTERTAINMENT_ID, RESERVATION_DATETIME) VALUES (%s,%s,%s)",
                                (group_id, ent_id, rdt))
                    res_id = cur.lastrowid
                    charge_this = random.random() < 0.25  # a quarter of reservations carry a check-in fee
                    fee = random.choice([10, 15, 20, 25]) if charge_this else None
                    for m in guests:
                        if fee is not None:
                            checked = datetime.combine(rdt.date(), datetime.min.time()).replace(hour=19, minute=30)
                            cur.execute(
                                "INSERT INTO AK_ENT_RESERVATION_GUEST (RESERVATION_ID, PASSENGER_ID, CHECKED_IN_AT, FEE_APPLIED_USD) "
                                "VALUES (%s,%s,%s,%s)", (res_id, m["id"], checked, fee))
                            charges += fee
                        else:
                            cur.execute("INSERT INTO AK_ENT_RESERVATION_GUEST (RESERVATION_ID, PASSENGER_ID) VALUES (%s,%s)",
                                        (res_id, m["id"]))

                charges = round(charges, 2)

                # Payments — MOST groups fully paid.
                if charges > 0:
                    roll = random.random()
                    refund = 0.0
                    if roll < 0.75:
                        pay_total = charges
                    elif roll < 0.92:
                        pay_total = round(charges * random.uniform(0.40, 0.75), 2)
                    else:
                        pay_total = charges
                        refund = round(charges * random.uniform(0.05, 0.18), 2)

                    lead_wallet_payment_id = None
                    if pay_total > 0:
                        n_pay = 1 if pay_total < 600 or random.random() < 0.5 else 2
                        splits = [round(pay_total, 2)] if n_pay == 1 else [
                            round(pay_total * 0.3, 2), round(pay_total - round(pay_total * 0.3, 2), 2)]
                        for amt in splits:
                            if amt <= 0:
                                continue
                            method = random.choice(methods)
                            cur.execute(
                                "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) "
                                "VALUES (%s,%s,%s,%s,'PAYMENT')",
                                (group_id, ref - timedelta(days=random.randint(1, 45)), amt, method))
                            if method == "WALLET" and lead_wallet_payment_id is None:
                                lead_wallet_payment_id = cur.lastrowid
                    if refund > 0:
                        cur.execute(
                            "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD, PAYMENT_TYPE) "
                            "VALUES (%s,%s,%s,%s,'REFUND')",
                            (group_id, ref - timedelta(days=random.randint(0, 20)), refund, random.choice(methods)))

                    if lead_wallet_payment_id is not None:
                        wallet_candidates.append((lead["id"], group_id, lead_wallet_payment_id))

                if age_on(lead["dob"], ref) >= 18 and random.random() < 0.06:
                    pending_seeds.append((group_id, lead["id"]))

        # ---- Wallet activity + a few pending requests/notifications ---- #
        wallet_owner = {}  # passenger_id -> wallet_id
        random.shuffle(wallet_candidates)
        for pid, group_id, wallet_payment_id in wallet_candidates[:14]:
            if pid in wallet_owner:
                continue
            topup = random.choice([200, 300, 400, 500, 600])
            cur.execute("INSERT INTO AK_WALLET (PASSENGER_ID, BALANCE_USD, CREATED_AT, UPDATED_AT) VALUES (%s,%s,NOW(),NOW())",
                        (pid, 0))
            wid = cur.lastrowid
            wallet_owner[pid] = wid
            bal = topup
            acct = pid_account(cur, pid)
            cur.execute(
                "INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, NOTE, CREATED_AT, CREATED_BY) "
                "VALUES (%s,'TOPUP',%s,%s,'Added funds',NOW(),%s)", (wid, topup, bal, acct))
            # Settle one wallet charge against the balance (if it fits).
            charge = random.choice([120, 180, 240])
            if charge <= bal:
                bal -= charge
                cur.execute("UPDATE AK_WALLET SET BALANCE_USD=%s, UPDATED_AT=NOW() WHERE WALLET_ID=%s", (bal, wid))
                cur.execute(
                    "INSERT INTO AK_WALLET_TXN (WALLET_ID, TXN_TYPE, AMOUNT_USD, BALANCE_AFTER_USD, RELATED_PAYMENT_ID, NOTE, CREATED_AT, CREATED_BY) "
                    "VALUES (%s,'CHARGE',%s,%s,%s,%s,NOW(),%s)",
                    (wid, charge, bal, wallet_payment_id, f"Paid group {group_id}", acct))
            else:
                cur.execute("UPDATE AK_WALLET SET BALANCE_USD=%s, UPDATED_AT=NOW() WHERE WALLET_ID=%s", (bal, wid))

        for group_id, pid in pending_seeds[:4]:
            amt = random.choice([150, 250, 350])
            cur.execute(
                "INSERT INTO AK_PAYMENT_REQUEST (GROUP_ID, PASSENGER_ID, AMOUNT_USD, PAYMENT_TYPE, STATUS, CREATED_AT, CREATED_BY) "
                "VALUES (%s,%s,%s,'PAYMENT','PENDING',NOW(),%s)", (group_id, pid, amt, admin_id))
            req_id = cur.lastrowid
            acct = pid_account(cur, pid)
            if acct:
                cur.execute(
                    "INSERT INTO AK_NOTIFICATION (ACCOUNT_ID, KIND, TITLE, BODY, RELATED_REQUEST_ID, IS_READ, CREATED_AT) "
                    "VALUES (%s,'PAYMENT_REQUEST',%s,%s,%s,'F',NOW())",
                    (acct, "Payment request", f"A ${amt:.2f} wallet payment needs your approval", req_id))


def pid_account(cur, passenger_id: int):
    """Account id for a passenger, read on the transaction's own cursor so it sees
    rows this transaction has inserted but not yet committed."""
    cur.execute("SELECT ACCOUNT_ID FROM AK_PASSENGER_ACCOUNT WHERE PASSENGER_ID = %s", (passenger_id,))
    row = cur.fetchone()
    return row["ACCOUNT_ID"] if row else None


def report() -> None:
    tables = [
        "AK_PORT", "AK_STATEROOM_TYPE", "AK_ENTERTAINMENT", "AK_PACKAGE", "AK_SHIP", "AK_STATEROOM",
        "AK_RESTAURANT", "AK_ENTERTAINMENT_UNIT", "AK_TRIP", "AK_TRIP_SEGMENT", "AK_TRIP_STATEROOM",
        "AK_PASSENGER", "AK_USER_ACCOUNT", "AK_PASSENGER_ACCOUNT", "AK_GUEST_GROUP", "AK_GROUP_MEMBER",
        "AK_STATEROOM_BOOKING", "AK_CABIN_OCCUPANCY", "AK_PASSENGER_PACKAGE", "AK_ENT_RESERVATION",
        "AK_ENT_RESERVATION_GUEST", "AK_PAYMENT", "AK_WALLET", "AK_WALLET_TXN", "AK_PAYMENT_REQUEST",
        "AK_NOTIFICATION", "AK_AUDIT_LOG",
    ]
    print("\nRecord counts:")
    for t in tables:
        print(f"  {t:<26} {db.query_one(f'SELECT COUNT(*) AS c FROM {t}')['c']}")
    print("\nShips:")
    for r in db.query(
        "SELECT s.SHIP_ID, s.SHIP_NAME, s.IS_LOCKED, "
        "(SELECT COUNT(*) FROM AK_STATEROOM r WHERE r.SHIP_ID=s.SHIP_ID) cabins, "
        "(SELECT COUNT(*) FROM AK_TRIP t WHERE t.SHIP_ID=s.SHIP_ID) trips FROM AK_SHIP s ORDER BY s.SHIP_ID"):
        lock = "LOCKED" if r["IS_LOCKED"] == "T" else "unlocked"
        print(f"  {r['SHIP_NAME']:<16} cabins={r['cabins']:<4} trips={r['trips']:<3} {lock}")
    paid = db.query_one(
        "SELECT SUM(CASE WHEN PAYMENT_TYPE='PAYMENT' THEN AMOUNT_USD ELSE 0 END) p, "
        "SUM(CASE WHEN PAYMENT_TYPE='REFUND' THEN AMOUNT_USD ELSE 0 END) r FROM AK_PAYMENT")
    print(f"\nPayments collected: ${paid['p'] or 0:,.2f}   refunds: ${paid['r'] or 0:,.2f}")
    fill = db.query_one(
        "SELECT SUM(PRICED_CABIN_COUNT) priced, SUM(BOOKED_CABIN_COUNT) booked FROM AK_V_TRIP_SUMMARY WHERE SEGMENT_COUNT>0")
    if fill and fill["priced"]:
        print(f"Cabin fill across priced trips: {fill['booked']}/{fill['priced']} "
              f"({100*fill['booked']/fill['priced']:.0f}%)")


if __name__ == "__main__":
    seed()
    # Keep the demo data in step with the schema migrations: lock every ship that has a trip (U8),
    # and rename all groups to globally-unique slugs + add UNIQUE(GROUP_NAME) (B4). Both are idempotent.
    import migrate_ship_lock
    import migrate_group_name_unique
    migrate_ship_lock.main()
    migrate_group_name_unique.main()
    report()
    print("\nSeed complete.")
