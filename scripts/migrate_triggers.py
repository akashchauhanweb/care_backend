"""Additive migration: §7 business-rule TRIGGERS (bonus tier, D-034/D-035).

Part 1's DDL comments label several §7 rules "trigger-enforced", but Part 2 has
been enforcing all of them in Python app-logic. This adds the triggers as
DEFENCE-IN-DEPTH *behind* that app-logic (it does not replace it): each trigger
mirrors the matching Python rule EXACTLY, so it never rejects an insert the app
would accept, and fires only when a write bypasses the app (e.g. a raw INSERT, a
future bug). Each raises SIGNAL SQLSTATE '45000' with a readable MESSAGE_TEXT and
a MYSQL_ERRNO sentinel that carries the HTTP status the API should return
(45409 -> 409, 45400 -> 400); utilities/db_errors.signal_http maps it to a clean
4xx, so the triggers sit on the real write path.

Rules covered (the §7 numbers from the handoff), with the Python rule each mirrors:
  r5  structure lock     AK_STATEROOM / AK_ENTERTAINMENT_UNIT / AK_RESTAURANT
                         (ship_service._assert_ship_unlocked)            -> 409
  r1  one group per trip AK_GROUP_MEMBER
                         (booking_service._assert_one_group_per_trip)    -> 409
  r7  occupant in group  AK_CABIN_OCCUPANCY
                         (booking_service.assign_occupant membership)    -> 400
  r2  bed count (5+)     AK_CABIN_OCCUPANCY
                         (booking_service.assign_occupant bed check)     -> 409
  r6  package age        AK_PASSENGER_PACKAGE
                         (booking_service.sell_package)                  -> 400
  r6  entertainment age  AK_ENT_RESERVATION_GUEST
                         (booking_service._assert_ent_age_ok)            -> 400
  r4  cabin on trip ship AK_TRIP_STATEROOM
                         (trip_service.set_pricing ship check)           -> 400

Not done as triggers (deliberately): r3 trip-date overlap is a segment-set-level
check (awkward per-row); r8 location-price ascending is UI guidance only.

The HTTP status is carried as a 3-digit prefix on the MESSAGE_TEXT ("409 ..." /
"400 ..."); utilities/db_errors.signal_http strips it and uses the rest as the
detail. (We deliberately do NOT use MYSQL_ERRNO for this: the wire error-code field
is 16-bit, so a sentinel like 45409 wraps to a negative value and PyMySQL then
misclassifies the exception. A text prefix is version-proof and self-contained.)
The errno therefore stays the real SIGNAL code 1644 (ER_SIGNAL_EXCEPTION).

Age is always taken at the trip start = COALESCE(MIN(DEPARTURE_DATETIME), NOW()),
exactly like booking_service._trip_start_date; a guest under 5 at that date is free
and uncounted, matching the Python bed/package rules. TIMESTAMPDIFF(YEAR, dob, start)
equals booking_service._age_on(dob, start).

Idempotent (DROP TRIGGER IF EXISTS before each CREATE). Sent via PyMySQL, which
executes one compound CREATE TRIGGER ... BEGIN ... END as a single statement, so no
DELIMITER is needed here (the mirror in AK_Project_Part1_mysql.sql uses DELIMITER $$
because that file is loaded by the mysql CLI). Pass --down to drop them all.

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_triggers.py          # create / replace
    .venv/bin/python scripts/migrate_triggers.py --down   # drop
"""
import sys

from config import settings
from utilities import db

# 3-digit HTTP-status prefix on MESSAGE_TEXT, carried to utilities/db_errors.signal_http.
P409 = "409 "
P400 = "400 "


def _lock_trigger(name: str, table: str) -> str:
    """Structure-lock trigger body for one of the three per-ship structure tables."""
    return f"""
CREATE TRIGGER {name}
BEFORE INSERT ON {table}
FOR EACH ROW
BEGIN
    IF EXISTS (SELECT 1 FROM AK_TRIP WHERE SHIP_ID = NEW.SHIP_ID) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P409}Ship structure is locked: the ship already has at least one trip';
    END IF;
END
"""


ONE_GROUP_PER_TRIP = f"""
CREATE TRIGGER AK_TRG_GROUP_MEMBER_ONE_GROUP
BEFORE INSERT ON AK_GROUP_MEMBER
FOR EACH ROW
BEGIN
    DECLARE v_trip INT;
    SELECT TRIP_ID INTO v_trip FROM AK_GUEST_GROUP WHERE GROUP_ID = NEW.GROUP_ID;
    IF EXISTS (
        SELECT 1 FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        WHERE g.TRIP_ID = v_trip
          AND gm.PASSENGER_ID = NEW.PASSENGER_ID
          AND gm.GROUP_ID <> NEW.GROUP_ID
    ) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P409}Passenger is already in another group on this trip';
    END IF;
END
"""

OCCUPANT_IN_GROUP = f"""
CREATE TRIGGER AK_TRG_OCCUPANCY_IN_GROUP
BEFORE INSERT ON AK_CABIN_OCCUPANCY
FOR EACH ROW
BEGIN
    DECLARE v_group INT;
    SELECT GROUP_ID INTO v_group FROM AK_STATEROOM_BOOKING
        WHERE TRIP_ID = NEW.TRIP_ID AND STATEROOM_ID = NEW.STATEROOM_ID;
    IF v_group IS NULL THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P400}No booking exists for this trip-cabin';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM AK_GROUP_MEMBER
        WHERE GROUP_ID = v_group AND PASSENGER_ID = NEW.PASSENGER_ID
    ) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P400}Passenger is not a member of the group that booked this cabin';
    END IF;
END
"""

BED_COUNT = f"""
CREATE TRIGGER AK_TRG_OCCUPANCY_BED_COUNT
BEFORE INSERT ON AK_CABIN_OCCUPANCY
FOR EACH ROW
BEGIN
    DECLARE v_age INT;
    DECLARE v_beds INT;
    DECLARE v_adults INT;
    -- Age at trip start from the shared UDF (AK_FN_AGE_AT_TRIP_START, D-038) - the
    -- single SQL source for this rule. The function derives the trip start itself
    -- (AK_PASSENGER.DOB vs COALESCE(MIN(DEPARTURE_DATETIME), NOW())), so the inline
    -- v_start lookup and the AK_PASSENGER join below are no longer needed.
    SET v_age = AK_FN_AGE_AT_TRIP_START(NEW.PASSENGER_ID, NEW.TRIP_ID);
    IF v_age >= 5 THEN
        SELECT rt.NUM_BEDS INTO v_beds
            FROM AK_STATEROOM r
            JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
            WHERE r.STATEROOM_ID = NEW.STATEROOM_ID;
        SELECT COUNT(*) INTO v_adults
            FROM AK_CABIN_OCCUPANCY o
            WHERE o.TRIP_ID = NEW.TRIP_ID AND o.STATEROOM_ID = NEW.STATEROOM_ID
              AND AK_FN_AGE_AT_TRIP_START(o.PASSENGER_ID, NEW.TRIP_ID) >= 5;
        IF v_adults + 1 > v_beds THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = '{P409}Cabin bed count exceeded: too many guests aged 5+ for this cabin type';
        END IF;
    END IF;
END
"""

PACKAGE_AGE = f"""
CREATE TRIGGER AK_TRG_PACKAGE_AGE
BEFORE INSERT ON AK_PASSENGER_PACKAGE
FOR EACH ROW
BEGIN
    DECLARE v_start DATETIME;
    DECLARE v_age INT;
    DECLARE v_min INT;
    SELECT COALESCE(MIN(DEPARTURE_DATETIME), NOW()) INTO v_start
        FROM AK_TRIP_SEGMENT WHERE TRIP_ID = NEW.TRIP_ID;
    SELECT COALESCE(MIN_AGE, 5) INTO v_min FROM AK_PACKAGE WHERE PACKAGE_ID = NEW.PACKAGE_ID;
    SELECT TIMESTAMPDIFF(YEAR, DATE_OF_BIRTH, v_start) INTO v_age
        FROM AK_PASSENGER WHERE PASSENGER_ID = NEW.PASSENGER_ID;
    IF v_age < v_min THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P400}Passenger does not meet the minimum age for this package at the trip start date';
    END IF;
END
"""

ENT_GUEST_AGE = f"""
CREATE TRIGGER AK_TRG_ENT_GUEST_AGE
BEFORE INSERT ON AK_ENT_RESERVATION_GUEST
FOR EACH ROW
BEGIN
    DECLARE v_start DATETIME;
    DECLARE v_age INT;
    DECLARE v_min INT;
    DECLARE v_trip INT;
    SELECT g.TRIP_ID, e.MIN_AGE INTO v_trip, v_min
        FROM AK_ENT_RESERVATION r
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = r.GROUP_ID
        JOIN AK_ENTERTAINMENT e ON e.ENTERTAINMENT_ID = r.ENTERTAINMENT_ID
        WHERE r.RESERVATION_ID = NEW.RESERVATION_ID;
    IF v_min IS NOT NULL THEN
        SELECT COALESCE(MIN(DEPARTURE_DATETIME), NOW()) INTO v_start
            FROM AK_TRIP_SEGMENT WHERE TRIP_ID = v_trip;
        SELECT TIMESTAMPDIFF(YEAR, DATE_OF_BIRTH, v_start) INTO v_age
            FROM AK_PASSENGER WHERE PASSENGER_ID = NEW.PASSENGER_ID;
        IF v_age < v_min THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = '{P400}Guest does not meet the minimum age for this activity at the trip start date';
        END IF;
    END IF;
END
"""

CABIN_ON_SHIP = f"""
CREATE TRIGGER AK_TRG_TRIPROOM_SHIP
BEFORE INSERT ON AK_TRIP_STATEROOM
FOR EACH ROW
BEGIN
    IF (SELECT SHIP_ID FROM AK_STATEROOM WHERE STATEROOM_ID = NEW.STATEROOM_ID)
       <> (SELECT SHIP_ID FROM AK_TRIP WHERE TRIP_ID = NEW.TRIP_ID) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P400}Cabin belongs to a different ship than this trip';
    END IF;
END
"""

# (trigger name, CREATE TRIGGER body). Order: the two AK_CABIN_OCCUPANCY triggers
# both fire BEFORE INSERT; order between them is irrelevant (either rejects first).
TRIGGERS = [
    ("AK_TRG_STATEROOM_LOCK", _lock_trigger("AK_TRG_STATEROOM_LOCK", "AK_STATEROOM")),
    ("AK_TRG_ENTUNIT_LOCK", _lock_trigger("AK_TRG_ENTUNIT_LOCK", "AK_ENTERTAINMENT_UNIT")),
    ("AK_TRG_RESTAURANT_LOCK", _lock_trigger("AK_TRG_RESTAURANT_LOCK", "AK_RESTAURANT")),
    ("AK_TRG_GROUP_MEMBER_ONE_GROUP", ONE_GROUP_PER_TRIP),
    ("AK_TRG_OCCUPANCY_IN_GROUP", OCCUPANT_IN_GROUP),
    ("AK_TRG_OCCUPANCY_BED_COUNT", BED_COUNT),
    ("AK_TRG_PACKAGE_AGE", PACKAGE_AGE),
    ("AK_TRG_ENT_GUEST_AGE", ENT_GUEST_AGE),
    ("AK_TRG_TRIPROOM_SHIP", CABIN_ON_SHIP),
]


def up() -> None:
    print(f"Creating §7 triggers in `{settings.DB_NAME}` on {settings.DB_HOST}")
    for name, ddl in TRIGGERS:
        db.execute(f"DROP TRIGGER IF EXISTS {name}")
        db.execute(ddl.strip())
        print(f"  + {name} created")
    print(f"Done ({len(TRIGGERS)} triggers).")


def down() -> None:
    print(f"Dropping §7 triggers in `{settings.DB_NAME}`")
    for name, _ in reversed(TRIGGERS):
        db.execute(f"DROP TRIGGER IF EXISTS {name}")
        print(f"  - {name} dropped")
    print("Done.")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
