"""Seed CARE with a demo dataset (checklist 1.1).

Resets all business/transactional data (preserving STAFF logins — admin + agents),
then repopulates deterministically (random.seed fixed, so re-runs are identical).

Authoritative data from the Part-1 business case (project_part_1.docx) is seeded
verbatim: the 7 stateroom types, 5 packages, 13 entertainment activities, and the
standard CARE ship layout (9 restaurants + 17 entertainment units). Everything the
doc leaves configurable — ports, ship names, cabins, per-trip location pricing,
trips/itineraries, passengers, groups, bookings, occupancy, packages, reservations,
payments — is generated, respecting every §7 rule and the §8 money model so the data
is exactly what the API would have accepted.

Run from the care_backend directory with the venv active:

    python scripts/seed_data.py
"""
import os
import random
import sys
from datetime import date, datetime, timedelta

# Make the care_backend package importable when run as a script.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utilities import db, security  # noqa: E402

random.seed(6083)

# --------------------------------------------------------------------------- #
# Authoritative reference data (from the business case) — seeded verbatim
# --------------------------------------------------------------------------- #
STATEROOM_TYPES = [
    # (name, sqft, beds, bathrooms, balconies, price_base_per_night)
    ("The Haven Suite", 1000, 6, 3.0, 2, 700),
    ("Club Balcony Suite", 800, 4, 2.0, 2, 450),
    ("Family Large Balcony", 600, 4, 2.0, 1, 340),
    ("Family Balcony", 400, 4, 1.5, 1, 280),
    ("Oceanview window", 300, 2, 1.0, 0, 200),
    ("Inside stateroom", 200, 2, 1.0, 0, 150),
    ("Studio stateroom", 150, 1, 1.0, 0, 120),
]

PACKAGES = [
    # (name, category, pricing_unit, price, min_age)
    ("Water and Non-Alcoholic", "BEVERAGE", "PER_NIGHT", 40, None),
    ("Unlimited Bar", "BEVERAGE", "PER_NIGHT", 80, 21),
    ("Internet 200 minutes, 100 GB", "INTERNET", "PER_TRIP", 150, None),
    ("Unlimited internet", "INTERNET", "PER_TRIP", 250, None),
    ("Specialty dining (Italian, La-carte, Mexican, Japanese, Chinese)", "DINING", "PER_NIGHT", 60, None),
]

# (name, min_age, [floors...]) — fee is 0 (free by default); units placed per floor.
ENTERTAINMENT = [
    ("Theaters", None, [8, 10]),
    ("Casino", 21, [7]),
    ("Library", None, [3, 4]),
    ("Children play", None, [3]),
    ("Gym", None, [5]),
    ("Outdoor pool", None, [11]),
    ("Indoor pool", None, [9]),
    ("Whirlpool", None, [11, 9]),
    ("Steam room", None, [9]),
    ("Sauna room", None, [9]),
    ("Yoga room", None, [5]),
    ("Night Club", 21, [8, 11]),
    ("Tennis court", None, [11]),
]

# (name, category, cuisine, floor, open, close, serves) — the standard CARE ship.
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

PORTS = [
    # (name, street, city, state, country, postal, airport, parking)
    ("PortMiami", "1015 N America Way", "Miami", "FL", "USA", "33132", "Miami International (MIA)", 2400),
    ("Port Everglades", "1850 Eller Dr", "Fort Lauderdale", "FL", "USA", "33316", "Fort Lauderdale-Hollywood (FLL)", 2000),
    ("Port Canaveral", "9155 Charles M Rowland Dr", "Cape Canaveral", "FL", "USA", "32920", "Orlando International (MCO)", 1800),
    ("Port of Galveston", "2502 Harborside Dr", "Galveston", "TX", "USA", "77550", "William P. Hobby (HOU)", 1500),
    ("Port of New Orleans", "1100 Port of New Orleans Pl", "New Orleans", "LA", "USA", "70130", "Louis Armstrong (MSY)", 1200),
    ("Manhattan Cruise Terminal", "711 12th Ave", "New York", "NY", "USA", "10019", "John F. Kennedy (JFK)", 900),
    ("Port of Seattle", "2001 Alaskan Way", "Seattle", "WA", "USA", "98121", "Seattle-Tacoma (SEA)", 1100),
    ("Canada Place", "999 Canada Pl", "Vancouver", "BC", "Canada", "V6C 3E1", "Vancouver International (YVR)", 800),
    ("Prince George Wharf", "Woodes Rodgers Walk", "Nassau", None, "Bahamas", None, "Lynden Pindling (NAS)", 600),
    ("Puerta Maya", "Carretera Costera Sur", "Cozumel", None, "Mexico", None, "Cozumel International (CZM)", 700),
    ("Costa Maya Cruise Port", "Carretera Majahual", "Mahahual", None, "Mexico", None, "Chetumal International (CTM)", 500),
    ("George Town Harbour", "Harbour Dr", "George Town", None, "Cayman Islands", None, "Owen Roberts (GCM)", 450),
    ("Pan American Dock", "Calle La Puntilla", "San Juan", None, "Puerto Rico", "00901", "Luis Munoz Marin (SJU)", 650),
    ("Dr. A. C. Wathey Pier", "Walter Nisbeth Rd", "Philipsburg", None, "Sint Maarten", None, "Princess Juliana (SXM)", 400),
    ("Bridgetown Cruise Terminal", "Princess Alice Hwy", "Bridgetown", None, "Barbados", None, "Grantley Adams (BGI)", 500),
]

SHIP_NAMES = ["CARE Aurora", "CARE Meridian", "CARE Zephyr"]
TRIPS_PER_SHIP = [7, 7, 6]  # 20 trips total
LOCATIONS = ["FORWARD", "AFTER", "LEFT", "RIGHT"]
LOC_MULT = {"FORWARD": 1.0, "AFTER": 1.1, "LEFT": 1.2, "RIGHT": 1.3}  # §7 r8 ascending
# Deck -> stateroom type (index into STATEROOM_TYPES); suites high, studios low.
DECK_TYPE = {12: 0, 11: 1, 10: 2, 9: 3, 8: 4, 7: 5, 6: 5, 5: 6}

FIRST_NAMES = ["Marina", "Theo", "Ada", "Ben", "Cyrus", "Dara", "Elan", "Farah", "Gus", "Hana",
               "Iris", "Jonas", "Kira", "Leo", "Mira", "Nils", "Opal", "Pax", "Quinn", "Rhea",
               "Sana", "Tomas", "Uma", "Viktor", "Wren", "Xena", "Yusuf", "Zoe", "Noor", "Dev"]
LAST_NAMES = ["Delgado", "Novak", "Reyes", "Shaw", "Okafor", "Mehta", "Larsen", "Haddad", "Cole", "Yun",
              "Rossi", "Abara", "Fischer", "Costa", "Bauer", "Nair", "Park", "Silva", "Ortiz", "Khan"]


def age_on(dob: date, ref: date) -> int:
    return ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))


def reset(cur) -> None:
    """Delete all business/transactional data, keeping STAFF logins."""
    for tbl in [
        "AK_PAYMENT", "AK_ENT_RESERVATION_GUEST", "AK_ENT_RESERVATION", "AK_PASSENGER_PACKAGE",
        "AK_CABIN_OCCUPANCY", "AK_STATEROOM_BOOKING", "AK_GROUP_MEMBER", "AK_GUEST_GROUP",
        "AK_TRIP_STATEROOM", "AK_TRIP_SEGMENT", "AK_TRIP", "AK_PASSENGER_ACCOUNT",
    ]:
        cur.execute(f"DELETE FROM {tbl}")
    cur.execute("DELETE FROM AK_USER_ACCOUNT WHERE ACCOUNT_TYPE = 'PASSENGER'")
    for tbl in [
        "AK_PASSENGER", "AK_RESTAURANT", "AK_ENTERTAINMENT_UNIT", "AK_STATEROOM", "AK_SHIP",
        "AK_ENTERTAINMENT", "AK_PACKAGE", "AK_STATEROOM_TYPE", "AK_PORT",
    ]:
        cur.execute(f"DELETE FROM {tbl}")


def seed() -> None:
    admin = db.query_one("SELECT ACCOUNT_ID FROM AK_USER_ACCOUNT WHERE USERNAME = 'admin@care.test'")
    if not admin:
        print("admin@care.test not found — run scripts/seed_admin.py first.")
        sys.exit(1)
    admin_id = admin["ACCOUNT_ID"]

    with db.transaction() as cur:
        reset(cur)

        # ---- Catalogs ---- #
        port_ids = []
        for name, street, city, st, country, postal, airport, parking in PORTS:
            cur.execute(
                "INSERT INTO AK_PORT (PORT_NAME, STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE, "
                "NEAREST_AIRPORT_NAME, NUM_PARKING_SPOTS) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                (name, street, city, st, country, postal, airport, parking),
            )
            port_ids.append(cur.lastrowid)

        type_ids, type_beds, type_base = [], {}, {}
        for name, sqft, beds, baths, balc, base in STATEROOM_TYPES:
            cur.execute(
                "INSERT INTO AK_STATEROOM_TYPE (TYPE_NAME, SIZE_SQFT, NUM_BEDS, NUM_BATHROOMS, NUM_BALCONIES) "
                "VALUES (%s,%s,%s,%s,%s)",
                (name, sqft, beds, baths, balc),
            )
            tid = cur.lastrowid
            type_ids.append(tid)
            type_beds[tid] = beds
            type_base[tid] = base

        pkg_ids = []
        for name, cat, unit, price, min_age in PACKAGES:
            cur.execute(
                "INSERT INTO AK_PACKAGE (PACKAGE_NAME, PACKAGE_CATEGORY, PRICING_UNIT, PRICE_USD, MIN_AGE) "
                "VALUES (%s,%s,%s,%s,%s)",
                (name, cat, unit, price, min_age),
            )
            pkg_ids.append((cur.lastrowid, min_age))

        ent_ids = []  # (id, min_age, floors)
        for name, min_age, floors in ENTERTAINMENT:
            cur.execute(
                "INSERT INTO AK_ENTERTAINMENT (ENTERTAINMENT_NAME, FEE_USD, MIN_AGE) VALUES (%s,%s,%s)",
                (name, 0, min_age),
            )
            ent_ids.append((cur.lastrowid, min_age, floors))

        # ---- Ships, with the standard layout + a cabin grid ---- #
        ships = []  # each: {"id":.., "cabins":[{id,beds,type_idx,loc}]}
        for sname in SHIP_NAMES:
            cur.execute("INSERT INTO AK_SHIP (SHIP_NAME) VALUES (%s)", (sname,))
            ship_id = cur.lastrowid

            for name, cat, cuisine, floor, open_t, close_t, serves in RESTAURANTS:
                cur.execute(
                    "INSERT INTO AK_RESTAURANT (SHIP_ID, RESTAURANT_NAME, CATEGORY, CUISINE, FLOOR_NUMBER, "
                    "OPEN_TIME, CLOSE_TIME, SERVES_DESC) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (ship_id, name, cat, cuisine, floor, open_t, close_t, serves),
                )
            for ent_id, _min, floors in ent_ids:
                for seq, fl in enumerate(floors, start=1):
                    cur.execute(
                        "INSERT INTO AK_ENTERTAINMENT_UNIT (SHIP_ID, ENTERTAINMENT_ID, UNIT_SEQ, FLOOR_NUMBER) "
                        "VALUES (%s,%s,%s,%s)",
                        (ship_id, ent_id, seq, fl),
                    )

            cabins = []
            for deck, type_pos in DECK_TYPE.items():
                tid = type_ids[type_pos]
                for loc in LOCATIONS:
                    cabin_no = f"{deck:02d}{loc[0]}"  # e.g. 12F, 05R — unique within ship
                    cur.execute(
                        "INSERT INTO AK_STATEROOM (SHIP_ID, STATEROOM_TYPE_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (ship_id, tid, loc, deck, cabin_no),
                    )
                    cabins.append({"id": cur.lastrowid, "beds": type_beds[tid], "type": tid, "loc": loc})
            ships.append({"id": ship_id, "cabins": cabins})

        # ---- Passengers + their logins ---- #
        passengers = []  # {id, dob}
        used_emails = set()
        today = date(2026, 12, 8)
        for i in range(30):
            fn = FIRST_NAMES[i % len(FIRST_NAMES)]
            ln = LAST_NAMES[i % len(LAST_NAMES)]
            if i < 18:        # adults 29-72
                dob = date(random.randint(1955, 1998), random.randint(1, 12), random.randint(1, 28))
            elif i < 24:      # young adults 18-24 (some under 21)
                dob = date(random.randint(2003, 2009), random.randint(1, 12), random.randint(1, 28))
            elif i < 27:      # teens 12-16
                dob = date(random.randint(2011, 2015), random.randint(1, 12), random.randint(1, 28))
            else:             # children under 5
                dob = date(random.randint(2023, 2025), random.randint(1, 12), random.randint(1, 28))
            email = f"{fn}.{ln}{i}@example.com".lower()
            used_emails.add(email)
            phone = f"+1 (2{i:02d}) 555-{1000 + i:04d}"
            cur.execute(
                "INSERT INTO AK_PASSENGER (FIRST_NAME, LAST_NAME, DATE_OF_BIRTH, GENDER, NATIONALITY, EMAIL, "
                "PHONE, STREET_ADDRESS, CITY, STATE, COUNTRY, POSTAL_CODE) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (fn, ln, dob, random.choice(["MALE", "FEMALE", "OTHER"]), "USA", email, phone,
                 f"{100 + i} Harbor View", "Miami", "FL", "USA", "33101"),
            )
            pid = cur.lastrowid
            cur.execute(
                "INSERT INTO AK_USER_ACCOUNT (USERNAME, PASSWORD_HASH, IS_ACTIVE, MUST_CHANGE_PASSWORD, "
                "CREATED_DATE, CREATED_BY, ACCOUNT_TYPE) VALUES (%s,%s,'T','T',NOW(),%s,'PASSENGER')",
                (email, security.hash_password(dob.strftime("%d%m%Y")), admin_id),
            )
            acct_id = cur.lastrowid
            cur.execute(
                "INSERT INTO AK_PASSENGER_ACCOUNT (ACCOUNT_ID, PASSENGER_ID) VALUES (%s,%s)", (acct_id, pid)
            )
            passengers.append({"id": pid, "dob": dob})

        # ---- Trips per ship (non-overlapping), itineraries, per-trip pricing ---- #
        trips = []  # {id, ship, start_date, nights, priced:[cabin...]}
        trip_counter = 0
        for ship, n_trips in zip(ships, TRIPS_PER_SHIP):
            cursor_date = datetime(2027, 1, 10, 17, 0, 0) + timedelta(days=ships.index(ship) * 3)
            for _ in range(n_trips):
                trip_counter += 1
                nights = random.randint(3, 7)
                dep = cursor_date.replace(hour=17, minute=0)  # embark always boards 17:00
                final_arr = (dep + timedelta(days=nights)).replace(hour=8, minute=0)
                cur.execute(
                    "INSERT INTO AK_TRIP (SHIP_ID, TRIP_NAME) VALUES (%s,%s)",
                    (ship["id"], f"Voyage {trip_counter:02d}"),
                )
                trip_id = cur.lastrowid

                # Itinerary: embark + 1-2 mid calls + final (strictly increasing datetimes).
                n_mid = min(random.randint(1, 2), nights - 1)
                chosen = random.sample(port_ids, k=2 + n_mid)
                seq = 1
                cur.execute(
                    "INSERT INTO AK_TRIP_SEGMENT (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (trip_id, seq, chosen[0], None, dep),
                )
                for m in range(n_mid):
                    seq += 1
                    day = m + 1
                    arr = (dep + timedelta(days=day)).replace(hour=8)
                    dptr = (dep + timedelta(days=day)).replace(hour=17)
                    cur.execute(
                        "INSERT INTO AK_TRIP_SEGMENT (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (trip_id, seq, chosen[1 + m], arr, dptr),
                    )
                seq += 1
                cur.execute(
                    "INSERT INTO AK_TRIP_SEGMENT (TRIP_ID, SEGMENT_SEQUENCE, PORT_ID, ARRIVAL_DATETIME, DEPARTURE_DATETIME) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (trip_id, seq, chosen[-1], final_arr, None),
                )

                # Price a subset of this ship's cabins for the trip.
                priced = random.sample(ship["cabins"], k=16)
                for c in priced:
                    base = type_base[c["type"]]
                    price = round(base * LOC_MULT[c["loc"]])
                    extra = round(base * 0.1)
                    cur.execute(
                        "INSERT INTO AK_TRIP_STATEROOM (TRIP_ID, STATEROOM_ID, PRICE_PER_NIGHT_USD, EXTRA_PRICE_PER_PAX_NIGHT) "
                        "VALUES (%s,%s,%s,%s)",
                        (trip_id, c["id"], price, extra),
                    )
                trips.append({"id": trip_id, "ship": ship, "start": dep.date(), "nights": nights, "priced": priced})
                cursor_date = final_arr + timedelta(days=7)  # gap before this ship's next trip

        # ---- Groups, members, bookings, occupancy, packages, reservations, payments ---- #
        methods = ["CASH", "CREDIT", "DEBIT", "WALLET"]
        for trip in trips:
            ref = trip["start"]
            booked_cabins = set()
            # Passengers not yet in a group on THIS trip.
            available = [p for p in passengers]
            random.shuffle(available)
            n_groups = random.randint(1, 2)
            for gi in range(n_groups):
                size = random.randint(2, 4)
                if len(available) < size:
                    break
                members = [available.pop() for _ in range(size)]
                # Lead: prefer an adult (>=18 at start), else the oldest.
                adults = [m for m in members if age_on(m["dob"], ref) >= 18]
                lead = adults[0] if adults else min(members, key=lambda m: m["dob"])
                cur.execute(
                    "INSERT INTO AK_GUEST_GROUP (TRIP_ID, GROUP_NAME, GROUP_TYPE) VALUES (%s,%s,%s)",
                    (trip["id"], f"{members[0]['id']}-party", random.choice(["FAMILY", "FRIENDS"])),
                )
                group_id = cur.lastrowid
                for m in members:
                    cur.execute(
                        "INSERT INTO AK_GROUP_MEMBER (GROUP_ID, PASSENGER_ID, IS_LEAD) VALUES (%s,%s,%s)",
                        (group_id, m["id"], "T" if m is lead else "F"),
                    )

                # Book a cabin big enough for the 5+ members; add a second if needed.
                five_plus = [m for m in members if age_on(m["dob"], ref) >= 5]
                free_priced = [c for c in trip["priced"] if c["id"] not in booked_cabins]
                free_priced.sort(key=lambda c: -c["beds"])
                group_cabins = []
                if free_priced:
                    first = free_priced[0]
                    group_cabins.append(first)
                    booked_cabins.add(first["id"])
                    # A larger party, or one that won't fit in one cabin, takes a connecting cabin.
                    if (len(five_plus) > first["beds"] or len(members) >= 3) and len(free_priced) > 1:
                        group_cabins.append(free_priced[1])
                        booked_cabins.add(free_priced[1]["id"])
                for c in group_cabins:
                    cur.execute(
                        "INSERT INTO AK_STATEROOM_BOOKING (TRIP_ID, STATEROOM_ID, GROUP_ID, BOOKING_DATE) "
                        "VALUES (%s,%s,%s,%s)",
                        (trip["id"], c["id"], group_id, ref - timedelta(days=random.randint(10, 60))),
                    )

                # Occupancy: fill cabins respecting the 5+ bed count; children ride free.
                if group_cabins:
                    cabin_cap = {c["id"]: c["beds"] for c in group_cabins}
                    cabin_adults = {c["id"]: 0 for c in group_cabins}
                    cabin_order = [c["id"] for c in group_cabins]
                    for m in members:
                        is_adult = age_on(m["dob"], ref) >= 5  # children under 5 ride free, no bed
                        for cid in cabin_order:  # fill the first cabin's beds, then the next
                            if not is_adult or cabin_adults[cid] < cabin_cap[cid]:
                                cur.execute(
                                    "INSERT INTO AK_CABIN_OCCUPANCY (TRIP_ID, STATEROOM_ID, PASSENGER_ID) "
                                    "VALUES (%s,%s,%s)",
                                    (trip["id"], cid, m["id"]),
                                )
                                if is_adult:
                                    cabin_adults[cid] += 1
                                break
                        # If no adult bed is free, the guest simply isn't assigned a bunk.

                # Packages: each guest 5+ buys 1-2; Unlimited Bar only for 21+.
                for m in members:
                    a = age_on(m["dob"], ref)
                    if a < 5:
                        continue
                    eligible = [(pid, mn) for (pid, mn) in pkg_ids if mn is None or a >= mn]
                    for pid, _mn in random.sample(eligible, k=min(2, len(eligible))):
                        cur.execute(
                            "INSERT INTO AK_PASSENGER_PACKAGE (PASSENGER_ID, TRIP_ID, PACKAGE_ID, PURCHASE_DATE) "
                            "VALUES (%s,%s,%s,%s)",
                            (m["id"], trip["id"], pid, ref - timedelta(days=random.randint(5, 30))),
                        )

                # Entertainment: 1-2 reservations, guests meet the activity age limit.
                for ent_id, min_age, _floors in random.sample(ent_ids, k=2):
                    guests = [m for m in members if min_age is None or age_on(m["dob"], ref) >= min_age]
                    if not guests:
                        continue
                    rdt = datetime.combine(ref + timedelta(days=random.randint(1, trip["nights"])), datetime.min.time()).replace(hour=20)
                    cur.execute(
                        "INSERT INTO AK_ENT_RESERVATION (GROUP_ID, ENTERTAINMENT_ID, RESERVATION_DATETIME) VALUES (%s,%s,%s)",
                        (group_id, ent_id, rdt),
                    )
                    res_id = cur.lastrowid
                    for m in guests:
                        cur.execute(
                            "INSERT INTO AK_ENT_RESERVATION_GUEST (RESERVATION_ID, PASSENGER_ID) VALUES (%s,%s)",
                            (res_id, m["id"]),
                        )

                # Payments: 1-2 per group.
                for _ in range(random.randint(1, 2)):
                    cur.execute(
                        "INSERT INTO AK_PAYMENT (GROUP_ID, PAYMENT_DATE, AMOUNT_USD, PAYMENT_METHOD) VALUES (%s,%s,%s,%s)",
                        (group_id, ref - timedelta(days=random.randint(1, 20)),
                         random.choice([250, 500, 750, 1000, 1500, 2000]), random.choice(methods)),
                    )


def report_counts() -> None:
    tables = [
        "AK_PORT", "AK_STATEROOM_TYPE", "AK_PACKAGE", "AK_ENTERTAINMENT", "AK_SHIP",
        "AK_RESTAURANT", "AK_ENTERTAINMENT_UNIT", "AK_STATEROOM", "AK_TRIP", "AK_TRIP_SEGMENT",
        "AK_TRIP_STATEROOM", "AK_PASSENGER", "AK_USER_ACCOUNT", "AK_STAFF_ACCOUNT",
        "AK_PASSENGER_ACCOUNT", "AK_GUEST_GROUP", "AK_GROUP_MEMBER", "AK_STATEROOM_BOOKING",
        "AK_CABIN_OCCUPANCY", "AK_PASSENGER_PACKAGE", "AK_ENT_RESERVATION",
        "AK_ENT_RESERVATION_GUEST", "AK_PAYMENT",
    ]
    print("\nRecord counts:")
    for t in tables:
        n = db.query_one(f"SELECT COUNT(*) AS c FROM {t}")["c"]
        print(f"  {t:<26} {n}")


if __name__ == "__main__":
    seed()
    report_counts()
    print("\nSeed complete.")
