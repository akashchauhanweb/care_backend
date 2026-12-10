"""Both-directions test for the AK_SP_BOOK_CABIN stored procedure (D-037).

Runs every case INSIDE a transaction that is rolled back, so it leaves RDS exactly
as it found it (no booking/occupancy row survives). Picks live fixtures at runtime
(a group with >=2 members on a trip that has a free priced 2-bed cabin, plus a
passenger who is not in that group), so it needs no seeding and is safe to re-run.

    cd care_backend && PYTHONPATH=. .venv/bin/python scripts/test_book_cabin_proc.py

Asserts the normal path books the cabin + seats the guests, and that each §7
violation is rejected with the app-identical SIGNAL message (errno 1644), which
utilities/db_errors.signal_http maps to the matching 4xx on the live endpoint.
"""
import json
import sys

import pymysql

from utilities import db


def _fixtures() -> dict:
    g = db.query_one("""
        SELECT g.GROUP_ID, g.TRIP_ID
        FROM AK_GUEST_GROUP g
        WHERE (SELECT COUNT(*) FROM AK_GROUP_MEMBER m WHERE m.GROUP_ID = g.GROUP_ID) >= 2
          AND EXISTS (
            SELECT 1 FROM AK_TRIP_STATEROOM ts
            JOIN AK_STATEROOM r ON r.STATEROOM_ID = ts.STATEROOM_ID
            JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
            WHERE ts.TRIP_ID = g.TRIP_ID AND rt.NUM_BEDS = 2
              AND NOT EXISTS (SELECT 1 FROM AK_STATEROOM_BOOKING b
                              WHERE b.TRIP_ID = ts.TRIP_ID AND b.STATEROOM_ID = ts.STATEROOM_ID))
        LIMIT 1
    """)
    if not g:
        sys.exit("No suitable fixture group found (need >=2 members + a free 2-bed cabin).")
    trip, group = g["TRIP_ID"], g["GROUP_ID"]
    start = db.query_one("SELECT COALESCE(MIN(DEPARTURE_DATETIME), NOW()) s FROM AK_TRIP_SEGMENT WHERE TRIP_ID=%s", (trip,))["s"]
    adults = [m["PASSENGER_ID"] for m in db.query("""
        SELECT m.PASSENGER_ID FROM AK_GROUP_MEMBER m JOIN AK_PASSENGER p ON p.PASSENGER_ID = m.PASSENGER_ID
        WHERE m.GROUP_ID = %s AND TIMESTAMPDIFF(YEAR, p.DATE_OF_BIRTH, %s) >= 5
        ORDER BY m.PASSENGER_ID""", (group, start))]
    cabin = db.query_one("""
        SELECT ts.STATEROOM_ID FROM AK_TRIP_STATEROOM ts
        JOIN AK_STATEROOM r ON r.STATEROOM_ID = ts.STATEROOM_ID
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        WHERE ts.TRIP_ID = %s AND rt.NUM_BEDS = 2
          AND NOT EXISTS (SELECT 1 FROM AK_STATEROOM_BOOKING b
                          WHERE b.TRIP_ID = ts.TRIP_ID AND b.STATEROOM_ID = ts.STATEROOM_ID)
        LIMIT 1""", (trip,))["STATEROOM_ID"]
    non_member = db.query_one("""
        SELECT PASSENGER_ID FROM AK_PASSENGER
        WHERE PASSENGER_ID NOT IN (SELECT PASSENGER_ID FROM AK_GROUP_MEMBER WHERE GROUP_ID=%s)
        LIMIT 1""", (group,))["PASSENGER_ID"]
    other_group = db.query_one("SELECT GROUP_ID FROM AK_GUEST_GROUP WHERE TRIP_ID <> %s LIMIT 1", (trip,))["GROUP_ID"]
    if len(adults) < 3:
        sys.exit("Fixture group needs >=3 adult members for the bed-count case.")
    return dict(trip=trip, group=group, cabin=cabin, adults=adults, non_member=non_member, other_group=other_group)


def main() -> None:
    f = _fixtures()
    conn = db.get_connection()
    a = f["adults"]
    fails = 0

    def case(name, occupants, *, stateroom=None, group=None, expect_ok, twice=False):
        nonlocal fails
        stateroom = f["cabin"] if stateroom is None else stateroom
        group = f["group"] if group is None else group
        conn.begin()
        cur = conn.cursor()
        try:
            cur.callproc("AK_SP_BOOK_CABIN", (f["trip"], stateroom, group, json.dumps(occupants)))
            if twice:
                cur.callproc("AK_SP_BOOK_CABIN", (f["trip"], stateroom, group, json.dumps([])))
            cur.execute("SELECT COUNT(*) c FROM AK_STATEROOM_BOOKING WHERE TRIP_ID=%s AND STATEROOM_ID=%s", (f["trip"], stateroom))
            b = cur.fetchone()["c"]
            cur.execute("SELECT PASSENGER_ID FROM AK_CABIN_OCCUPANCY WHERE TRIP_ID=%s AND STATEROOM_ID=%s ORDER BY PASSENGER_ID", (f["trip"], stateroom))
            occ = [r["PASSENGER_ID"] for r in cur.fetchall()]
            ok = expect_ok and b == 1 and occ == sorted(occupants)
            print(f"[{'PASS' if ok else 'FAIL'}] {name}: bookings={b} occupants={occ}")
            fails += not ok
        except pymysql.err.OperationalError as e:
            ok = (not expect_ok) and e.args[0] == 1644
            print(f"[{'PASS' if ok else 'FAIL'}] {name}: errno={e.args[0]} -> {e.args[1]!r}")
            fails += not ok
        finally:
            conn.rollback()
            cur.close()

    print("=== NORMAL ===")
    case("book + seat 2 adults", [a[0], a[1]], expect_ok=True)
    case("book with no occupants", [], expect_ok=True)
    print("=== REJECTED ===")
    case("bed-count overflow (3 adults, 2 beds)", [a[0], a[1], a[2]], expect_ok=False)
    case("non-member occupant", [a[0], f["non_member"]], expect_ok=False)
    case("duplicate id in payload", [a[0], a[0]], expect_ok=False)
    case("cabin not priced for trip", [a[0]], stateroom=999999, expect_ok=False)
    case("group on a different trip", [a[0]], group=f["other_group"], expect_ok=False)
    case("already booked (call twice)", [a[0]], twice=True, expect_ok=False)

    left = db.query_one("SELECT COUNT(*) c FROM AK_STATEROOM_BOOKING WHERE TRIP_ID=%s AND STATEROOM_ID=%s", (f["trip"], f["cabin"]))["c"]
    print(f"\nresidue: bookings on trip {f['trip']} cabin {f['cabin']} = {left} (must be 0)")
    fails += left != 0
    print("\nALL GREEN" if fails == 0 else f"\n{fails} FAILURE(S)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
