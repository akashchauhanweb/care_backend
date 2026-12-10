"""Demo: SELECT ... FOR UPDATE prevents a double-booking race (checklist 1.7).

Run from the care_backend directory with the venv active:

    python scripts/demo_for_update.py

What it shows, using TWO independent DB connections (A and B) against the same
priced trip-cabin, the way two booking agents on different Lambda instances would
contend:

  1. A opens a transaction and SELECT ... FOR UPDATE locks the AK_TRIP_STATEROOM row.
  2. B opens a transaction and tries to lock the SAME row. B's session has a short
     innodb_lock_wait_timeout, so instead of hanging forever it reports the wait and
     times out (error 1205) -- proof the row is genuinely locked by A.
  3. A inserts the booking and commits, releasing the lock.
  4. B retries, now acquires the lock, sees the booking already exists, and would
     return 409 -- so the cabin is never double-booked.

The script builds its own throwaway fixture and deletes it at the end; it does not
touch catalogs, staff, or any real data.
"""
import os
import sys
import time

import pymysql
from pymysql.cursors import DictCursor

# Make the care_backend package importable when run as a script.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import settings  # noqa: E402
from utilities.db import _ssl_context  # noqa: E402


def _connect(autocommit: bool) -> pymysql.connections.Connection:
    return pymysql.connect(
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        database=settings.DB_NAME,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=autocommit,
        connect_timeout=10,
        ssl=_ssl_context(),
    )


def _one(cur) -> int:
    return cur.fetchone()["id"]


def build_fixture(setup) -> tuple[int, int]:
    """Create a ship + cabin + trip + priced trip-cabin. Returns (trip_id, stateroom_id)."""
    with setup.cursor() as cur:
        cur.execute("INSERT INTO AK_SHIP (SHIP_NAME) VALUES ('FOR UPDATE demo ship')")
        cur.execute("SELECT LAST_INSERT_ID() AS id"); ship_id = _one(cur)
        # Reuse any existing stateroom type (NUM_BEDS does not matter for this demo).
        cur.execute("SELECT STATEROOM_TYPE_ID AS id FROM AK_STATEROOM_TYPE LIMIT 1")
        row = cur.fetchone()
        if not row:
            print("No stateroom type exists; seed one catalog row first.")
            sys.exit(1)
        type_id = row["id"]
        cur.execute(
            "INSERT INTO AK_STATEROOM (SHIP_ID, STATEROOM_TYPE_ID, LOCATION, DECK_NUMBER, CABIN_NUMBER) "
            "VALUES (%s, %s, 'FORWARD', 9, 'DEMO1')",
            (ship_id, type_id),
        )
        cur.execute("SELECT LAST_INSERT_ID() AS id"); stateroom_id = _one(cur)
        cur.execute("INSERT INTO AK_TRIP (SHIP_ID, TRIP_NAME) VALUES (%s, 'FOR UPDATE demo trip')", (ship_id,))
        cur.execute("SELECT LAST_INSERT_ID() AS id"); trip_id = _one(cur)
        cur.execute(
            "INSERT INTO AK_TRIP_STATEROOM (TRIP_ID, STATEROOM_ID, PRICE_PER_NIGHT_USD) VALUES (%s, %s, 100)",
            (trip_id, stateroom_id),
        )
        # A group so A can actually insert a booking.
        cur.execute("INSERT INTO AK_GUEST_GROUP (TRIP_ID, GROUP_NAME) VALUES (%s, 'demo group')", (trip_id,))
        cur.execute("SELECT LAST_INSERT_ID() AS id"); group_id = _one(cur)
    return trip_id, stateroom_id, ship_id, group_id


def teardown(setup, trip_id, stateroom_id, ship_id, group_id) -> None:
    with setup.cursor() as cur:
        cur.execute("DELETE FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s", (trip_id,))
        cur.execute("DELETE FROM AK_GUEST_GROUP WHERE GROUP_ID = %s", (group_id,))
        cur.execute("DELETE FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s", (trip_id,))
        cur.execute("DELETE FROM AK_TRIP WHERE TRIP_ID = %s", (trip_id,))
        cur.execute("DELETE FROM AK_STATEROOM WHERE STATEROOM_ID = %s", (stateroom_id,))
        cur.execute("DELETE FROM AK_SHIP WHERE SHIP_ID = %s", (ship_id,))


def main() -> None:
    setup = _connect(autocommit=True)
    trip_id, stateroom_id, ship_id, group_id = build_fixture(setup)
    print(f"Fixture: priced, unbooked trip-cabin (trip={trip_id}, cabin={stateroom_id}).\n")

    conn_a = _connect(autocommit=False)
    conn_b = _connect(autocommit=False)
    try:
        with conn_b.cursor() as cur_b:
            cur_b.execute("SET SESSION innodb_lock_wait_timeout = 2")

        # 1) A locks the trip-cabin row.
        conn_a.begin()
        cur_a = conn_a.cursor()
        cur_a.execute(
            "SELECT TRIP_ID FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s AND STATEROOM_ID = %s FOR UPDATE",
            (trip_id, stateroom_id),
        )
        print("A: locked the trip-cabin row (SELECT ... FOR UPDATE), holding it.")

        # 2) B tries to lock the same row -> blocks, then times out.
        conn_b.begin()
        cur_b = conn_b.cursor()
        t0 = time.monotonic()
        try:
            cur_b.execute(
                "SELECT TRIP_ID FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s AND STATEROOM_ID = %s FOR UPDATE",
                (trip_id, stateroom_id),
            )
            print("B: UNEXPECTED -- acquired the lock while A holds it (lock not working!).")
        except pymysql.err.OperationalError as e:
            waited = time.monotonic() - t0
            code = e.args[0] if e.args else None
            print(f"B: blocked on A's lock for ~{waited:.1f}s, then timed out (error {code}). Lock proven.")
            conn_b.rollback()

        # 3) A books the cabin and commits.
        cur_a.execute(
            "INSERT INTO AK_STATEROOM_BOOKING (TRIP_ID, STATEROOM_ID, GROUP_ID, BOOKING_DATE) "
            "VALUES (%s, %s, %s, CURDATE())",
            (trip_id, stateroom_id, group_id),
        )
        conn_a.commit()
        print("A: inserted the booking and committed (lock released).")

        # 4) B retries: now it gets the lock, sees the booking, and would return 409.
        conn_b.begin()
        cur_b.execute(
            "SELECT TRIP_ID FROM AK_TRIP_STATEROOM WHERE TRIP_ID = %s AND STATEROOM_ID = %s FOR UPDATE",
            (trip_id, stateroom_id),
        )
        cur_b.execute(
            "SELECT 1 AS x FROM AK_STATEROOM_BOOKING WHERE TRIP_ID = %s AND STATEROOM_ID = %s",
            (trip_id, stateroom_id),
        )
        already = cur_b.fetchone() is not None
        conn_b.rollback()
        print(f"B: re-checked under the lock -> cabin already booked = {already} -> would return 409.")
        print("\nResult: the two bookings serialized; the cabin was booked exactly once.")
    finally:
        conn_a.close()
        conn_b.close()
        teardown(setup, trip_id, stateroom_id, ship_id, group_id)
        setup.close()
        print("Fixture cleaned up.")


if __name__ == "__main__":
    main()
