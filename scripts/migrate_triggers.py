"""Additive migration: §7 business-rule TRIGGERS (bonus tier, D-034/D-035).

Part 1's DDL comments label several §7 rules "trigger-enforced", but Part 2 has
been enforcing all of them in Python app-logic. This adds the triggers as
DEFENCE-IN-DEPTH *behind* that app-logic (it does not replace it): each trigger
mirrors the matching Python rule EXACTLY, so it never rejects a write the app
would accept, and fires only when a write bypasses the app (e.g. a raw INSERT or
UPDATE, a future bug). Each raises SIGNAL SQLSTATE '45000' with a readable
MESSAGE_TEXT whose 3-digit prefix carries the HTTP status the API should return
(409 / 400); utilities/db_errors.signal_http maps it to a clean 4xx.

Each rule is guarded on BOTH inserts AND updates (D-050): the BEFORE INSERT
trigger keeps its original name (so report/doc references stay valid) and a
matching BEFORE UPDATE trigger (suffix _UPD) backstops a raw UPDATE that would
otherwise slip a row into a violating state. The bodies use NEW only, so the
same body serves both events.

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

The structure-lock triggers key on AK_SHIP.IS_LOCKED = 'T' (D-050), matching the
explicit lock the app uses (ship_service._assert_ship_unlocked) — so a locked
ship WITHOUT trips is now protected at the DB too, not only by the API. (The old
version keyed on "the ship has a trip", which missed that case.) DELETE is not
guarded: delete_ship legitimately cascade-deletes a locked-but-tripless ship's
structure.

Not done as triggers (deliberately): r3 trip-date overlap is a segment-set-level
check (awkward per-row); r8 location-price ascending is UI guidance only.

The HTTP status is carried as a 3-digit prefix on the MESSAGE_TEXT ("409 ..." /
"400 ..."); signal_http strips it and uses the rest as the detail. (We do NOT use
MYSQL_ERRNO: the wire error-code field is 16-bit, so a sentinel like 45409 wraps
to a negative value and PyMySQL misclassifies the exception. A text prefix is
version-proof.) The errno therefore stays the real SIGNAL code 1644.

Age is always taken at the trip start via AK_FN_AGE_AT_TRIP_START (D-038) or an
inline COALESCE(MIN(DEPARTURE_DATETIME), NOW()) — both equal
booking_service._age_on(dob, start); a guest under 5 at that date is free and
uncounted, matching the Python bed/package rules.

Idempotent (DROP TRIGGER IF EXISTS before each CREATE). Sent via PyMySQL, which
executes one compound CREATE TRIGGER ... BEGIN ... END as a single statement, so
no DELIMITER is needed here. Pass --down to drop them all.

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


def _trg(name: str, event: str, table: str, body: str) -> str:
    """One BEFORE <event> trigger wrapping a NEW-only rule body."""
    return f"CREATE TRIGGER {name}\nBEFORE {event} ON {table}\nFOR EACH ROW\nBEGIN\n{body}\nEND"


# --------------------------------------------------------------------------- #
# Rule bodies (NEW only, so the same body guards INSERT and UPDATE)
# --------------------------------------------------------------------------- #
_LOCK_BODY = f"""
    IF (SELECT IS_LOCKED FROM AK_SHIP WHERE SHIP_ID = NEW.SHIP_ID) = 'T' THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P409}Ship structure is locked: unlock the ship to change its layout';
    END IF;
"""

_ONE_GROUP_BODY = f"""
    DECLARE v_trip INT;
    SELECT TRIP_ID INTO v_trip FROM AK_GUEST_GROUP WHERE GROUP_ID = NEW.GROUP_ID;
    IF EXISTS (
        SELECT 1 FROM AK_GROUP_MEMBER gm
        JOIN AK_GUEST_GROUP g ON g.GROUP_ID = gm.GROUP_ID
        WHERE g.TRIP_ID = v_trip
          AND gm.PASSENGER_ID = NEW.PASSENGER_ID
          AND gm.GROUP_ID <> NEW.GROUP_ID
          -- A cancelled group's lingering members don't count: a guest whose booking
          -- was cancelled can be re-booked on the same voyage (booking-cancel feature).
          AND g.STATUS <> 'CANCELLED'
    ) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P409}Passenger is already in another group on this trip';
    END IF;
"""

_OCCUPANT_IN_GROUP_BODY = f"""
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
"""

_BED_COUNT_BODY = f"""
    DECLARE v_age INT;
    DECLARE v_beds INT;
    DECLARE v_adults INT;
    -- Age at trip start from the shared UDF (AK_FN_AGE_AT_TRIP_START, D-038).
    SET v_age = AK_FN_AGE_AT_TRIP_START(NEW.PASSENGER_ID, NEW.TRIP_ID);
    IF v_age >= 5 THEN
        SELECT rt.NUM_BEDS INTO v_beds
            FROM AK_STATEROOM r
            JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
            WHERE r.STATEROOM_ID = NEW.STATEROOM_ID;
        -- Exclude this row itself (so an UPDATE that only touches a non-key column doesn't
        -- double-count the guest it is updating), then require room for one more adult.
        SELECT COUNT(*) INTO v_adults
            FROM AK_CABIN_OCCUPANCY o
            WHERE o.TRIP_ID = NEW.TRIP_ID AND o.STATEROOM_ID = NEW.STATEROOM_ID
              AND o.PASSENGER_ID <> NEW.PASSENGER_ID
              AND AK_FN_AGE_AT_TRIP_START(o.PASSENGER_ID, NEW.TRIP_ID) >= 5;
        IF v_adults + 1 > v_beds THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = '{P409}Cabin bed count exceeded: too many guests aged 5+ for this cabin type';
        END IF;
    END IF;
"""

_PACKAGE_AGE_BODY = f"""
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
"""

_ENT_GUEST_AGE_BODY = f"""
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
"""

_CABIN_ON_SHIP_BODY = f"""
    IF (SELECT SHIP_ID FROM AK_STATEROOM WHERE STATEROOM_ID = NEW.STATEROOM_ID)
       <> (SELECT SHIP_ID FROM AK_TRIP WHERE TRIP_ID = NEW.TRIP_ID) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '{P400}Cabin belongs to a different ship than this trip';
    END IF;
"""

# (base name, table, body). Each entry becomes a BEFORE INSERT trigger (original name) AND a
# BEFORE UPDATE trigger (name + '_UPD'). Structure-lock tables are listed separately because
# their shared body guards three tables.
_LOCK_TABLES = [
    ("AK_TRG_STATEROOM_LOCK", "AK_STATEROOM"),
    ("AK_TRG_ENTUNIT_LOCK", "AK_ENTERTAINMENT_UNIT"),
    ("AK_TRG_RESTAURANT_LOCK", "AK_RESTAURANT"),
]
_RULES = [
    ("AK_TRG_GROUP_MEMBER_ONE_GROUP", "AK_GROUP_MEMBER", _ONE_GROUP_BODY),
    ("AK_TRG_OCCUPANCY_IN_GROUP", "AK_CABIN_OCCUPANCY", _OCCUPANT_IN_GROUP_BODY),
    ("AK_TRG_OCCUPANCY_BED_COUNT", "AK_CABIN_OCCUPANCY", _BED_COUNT_BODY),
    ("AK_TRG_PACKAGE_AGE", "AK_PASSENGER_PACKAGE", _PACKAGE_AGE_BODY),
    ("AK_TRG_ENT_GUEST_AGE", "AK_ENT_RESERVATION_GUEST", _ENT_GUEST_AGE_BODY),
    ("AK_TRG_TRIPROOM_SHIP", "AK_TRIP_STATEROOM", _CABIN_ON_SHIP_BODY),
]


def _all_triggers() -> list[tuple[str, str]]:
    """(name, CREATE TRIGGER body) for every trigger, INSERT then its _UPD twin."""
    out: list[tuple[str, str]] = []
    for name, table in _LOCK_TABLES:
        out.append((name, _trg(name, "INSERT", table, _LOCK_BODY)))
        out.append((f"{name}_UPD", _trg(f"{name}_UPD", "UPDATE", table, _LOCK_BODY)))
    for name, table, body in _RULES:
        out.append((name, _trg(name, "INSERT", table, body)))
        out.append((f"{name}_UPD", _trg(f"{name}_UPD", "UPDATE", table, body)))
    return out


TRIGGERS = _all_triggers()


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
