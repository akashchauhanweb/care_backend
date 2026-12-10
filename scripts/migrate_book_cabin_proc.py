"""Additive migration: the AK_SP_BOOK_CABIN stored procedure (bonus tier, D-034).

Today the New-booking wizard's Confirm books a cabin as a CHAIN of separate HTTP
writes — POST /bookings, then one POST /bookings/{id}/occupants per guest — each
its own transaction. A failure partway (a 409, a dropped connection) can leave a
cabin booked with no / partial occupants (progress.md records that the wizard
"navigates to the group even on partial failure"). This procedure makes
"book this cabin AND seat these guests" a single atomic DB call:

  CALL AK_SP_BOOK_CABIN(p_trip_id, p_stateroom_id, p_group_id, p_occupants)

Inside one transaction it:
  1. locks the AK_TRIP_STATEROOM row (SELECT ... FOR UPDATE) so two staff booking
     the same cabin serialize here, exactly like booking_service.book_cabin
     (checklist 1.7 pessimistic lock) — and verifies the cabin is priced for the
     trip (§7 r4; the PK on AK_TRIP_STATEROOM already ties it to the trip's ship);
  2. verifies the group exists and belongs to this trip;
  3. rejects a cabin already booked for the trip (the PK is the last-resort guard);
  4. inserts the AK_STATEROOM_BOOKING row;
  5. for each passenger id in p_occupants (a JSON array; may be empty), re-checks
     §7 r7 (occupant must be a member of the booking's group) and §7 r2 (guests
     aged 5+ must not exceed the cabin type's NUM_BEDS; under-5s are free), then
     inserts the AK_CABIN_OCCUPANCY row.

The checks MIRROR the Python in booking_service.book_cabin + assign_occupant
exactly (same rules, same messages, same age-at-trip-start =
COALESCE(MIN(DEPARTURE_DATETIME), NOW()), same TIMESTAMPDIFF(YEAR, dob, start)),
so the procedure never rejects what the two-step app path would have accepted. The
§7 BEFORE INSERT triggers (migrate_triggers.py) still sit behind the AK_CABIN_OCCUPANCY
inserts as defence-in-depth; the procedure's own checks fire first and carry the
app-identical message.

Errors use the SAME convention as the triggers: SIGNAL SQLSTATE '45000' with a
MESSAGE_TEXT prefixed by a 3-digit HTTP status ('409 ...' / '400 ...'), which
utilities/db_errors.signal_http maps to a clean 4xx. So the procedure sits on the
real write path and its rejections surface as the usual error toast.

Idempotent (DROP PROCEDURE IF EXISTS before CREATE). Sent via PyMySQL, which runs
one compound CREATE PROCEDURE ... BEGIN ... END as a single statement, so no
DELIMITER is needed here (the mirror in AK_Project_Part1_mysql.sql uses DELIMITER $$
because that file is loaded by the mysql CLI). Pass --down to drop it.

RDS note: creating a procedure needs log_bin_trust_function_creators = 1 (the master
user lacks SUPER and binlog is ON) — already set via a custom DB parameter group this
project (see [[rds-trigger-parameter]] / D-035).

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_book_cabin_proc.py          # create / replace
    .venv/bin/python scripts/migrate_book_cabin_proc.py --down   # drop
"""
import sys

from config import settings
from utilities import db

PROC_NAME = "AK_SP_BOOK_CABIN"

# One compound statement. The error convention (3-digit HTTP prefix on MESSAGE_TEXT)
# matches the §7 triggers so utilities/db_errors.signal_http maps it to a 4xx.
PROC_DDL = """
CREATE PROCEDURE AK_SP_BOOK_CABIN(
    IN p_trip_id       INT,
    IN p_stateroom_id  INT,
    IN p_group_id      INT,
    IN p_occupants     JSON
)
BEGIN
    DECLARE v_priced_trip INT DEFAULT NULL;
    DECLARE v_grp_trip    INT DEFAULT NULL;
    DECLARE v_booked      INT DEFAULT 0;
    DECLARE v_beds        INT;
    DECLARE v_pid         INT;
    DECLARE v_age         INT;
    DECLARE v_adults      INT;
    DECLARE v_seen        INT DEFAULT 0;
    DECLARE v_done        INT DEFAULT 0;
    DECLARE v_json        JSON;
    DECLARE v_msg         VARCHAR(255);
    -- The occupant payload, expanded to one row per passenger id. References the
    -- local v_json, which is set before OPEN.
    DECLARE cur_occ CURSOR FOR
        SELECT pid FROM JSON_TABLE(v_json, '$[*]' COLUMNS (pid INT PATH '$')) AS jt;
    DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = 1;

    -- 1) §7 r4 + pessimistic lock: the cabin must be priced/offered for this trip;
    --    lock the row so concurrent bookings of the same cabin serialize here. A
    --    missing row leaves v_priced_trip NULL (the NOT FOUND handler fires harmlessly).
    SELECT TRIP_ID INTO v_priced_trip
        FROM AK_TRIP_STATEROOM
        WHERE TRIP_ID = p_trip_id AND STATEROOM_ID = p_stateroom_id
        FOR UPDATE;
    IF v_priced_trip IS NULL THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = '400 Cabin is not offered (priced) for this trip';
    END IF;

    -- 2) the group must exist and be on this trip.
    SELECT TRIP_ID INTO v_grp_trip FROM AK_GUEST_GROUP WHERE GROUP_ID = p_group_id;
    IF v_grp_trip IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '400 Group not found';
    END IF;
    IF v_grp_trip <> p_trip_id THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '400 Group belongs to a different trip';
    END IF;

    -- 3) not already booked (COUNT(*) always returns a row).
    SELECT COUNT(*) INTO v_booked
        FROM AK_STATEROOM_BOOKING
        WHERE TRIP_ID = p_trip_id AND STATEROOM_ID = p_stateroom_id;
    IF v_booked > 0 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '409 Cabin is already booked for this trip';
    END IF;

    -- 4) book the cabin.
    INSERT INTO AK_STATEROOM_BOOKING (TRIP_ID, STATEROOM_ID, GROUP_ID, BOOKING_DATE)
        VALUES (p_trip_id, p_stateroom_id, p_group_id, CURDATE());

    -- Cabin bed count, read once (age-at-trip-start now comes from the shared UDF).
    SELECT rt.NUM_BEDS INTO v_beds
        FROM AK_STATEROOM r
        JOIN AK_STATEROOM_TYPE rt ON rt.STATEROOM_TYPE_ID = r.STATEROOM_TYPE_ID
        WHERE r.STATEROOM_ID = p_stateroom_id;

    -- 5) seat each requested occupant atomically.
    SET v_json = COALESCE(p_occupants, JSON_ARRAY());
    SET v_done = 0;
    OPEN cur_occ;
    seat_loop: LOOP
        FETCH cur_occ INTO v_pid;
        IF v_done = 1 THEN
            LEAVE seat_loop;
        END IF;

        -- already seated in this cabin (also catches a duplicate id in the payload).
        SELECT COUNT(*) INTO v_seen
            FROM AK_CABIN_OCCUPANCY
            WHERE TRIP_ID = p_trip_id AND STATEROOM_ID = p_stateroom_id AND PASSENGER_ID = v_pid;
        IF v_seen > 0 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '409 Passenger is already an occupant of this cabin';
        END IF;

        -- §7 r7: occupant must be a member of the booking's group. (The FK on
        -- AK_GROUP_MEMBER.PASSENGER_ID guarantees a member passenger also exists,
        -- so the age read below never hits NOT FOUND.)
        SELECT COUNT(*) INTO v_seen
            FROM AK_GROUP_MEMBER
            WHERE GROUP_ID = p_group_id AND PASSENGER_ID = v_pid;
        IF v_seen = 0 THEN
            SIGNAL SQLSTATE '45000'
                SET MESSAGE_TEXT = '400 Passenger is not a member of the group that booked this cabin';
        END IF;

        -- §7 r2: guests aged 5+ must not exceed NUM_BEDS; under-5s are free.
        -- Age at trip start via the shared UDF (AK_FN_AGE_AT_TRIP_START, D-038).
        SET v_age = AK_FN_AGE_AT_TRIP_START(v_pid, p_trip_id);
        IF v_age >= 5 THEN
            SELECT COUNT(*) INTO v_adults
                FROM AK_CABIN_OCCUPANCY o
                WHERE o.TRIP_ID = p_trip_id AND o.STATEROOM_ID = p_stateroom_id
                  AND AK_FN_AGE_AT_TRIP_START(o.PASSENGER_ID, p_trip_id) >= 5;
            IF v_adults + 1 > v_beds THEN
                SET v_msg = CONCAT('409 Cabin sleeps ', v_beds,
                                   ' guest(s) aged 5+; adding this guest would exceed it');
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = v_msg;
            END IF;
        END IF;

        INSERT INTO AK_CABIN_OCCUPANCY (TRIP_ID, STATEROOM_ID, PASSENGER_ID)
            VALUES (p_trip_id, p_stateroom_id, v_pid);
    END LOOP;
    CLOSE cur_occ;
END
"""


def up() -> None:
    print(f"Creating stored procedure {PROC_NAME} in `{settings.DB_NAME}` on {settings.DB_HOST}")
    db.execute(f"DROP PROCEDURE IF EXISTS {PROC_NAME}")
    db.execute(PROC_DDL.strip())
    print(f"  + {PROC_NAME} created")
    print("Done (1 procedure).")


def down() -> None:
    print(f"Dropping stored procedure {PROC_NAME} in `{settings.DB_NAME}`")
    db.execute(f"DROP PROCEDURE IF EXISTS {PROC_NAME}")
    print(f"  - {PROC_NAME} dropped")
    print("Done.")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
