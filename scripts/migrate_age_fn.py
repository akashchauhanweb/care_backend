"""Additive migration: the AK_FN_AGE_AT_TRIP_START stored function (bonus tier, D-034).

The "age at trip start" rule — a guest's whole-year age measured at the voyage's
first departure, with guests under 5 travelling free / not counted against beds —
is the single most-duplicated piece of business logic in the project. It is spelt
out inline in FIVE places today:

  * Python:        booking_service._age_on() (+ ~8 call sites) and portal_service
  * §7 triggers:   migrate_triggers.py (bed-count + package-age rules)
  * D-037 proc:    migrate_book_cabin_proc.py (per-occupant bed rule)
  * §8 view:       AK_V_GROUP_BALANCE (billable-adult surcharge filter)
  * Insights:      insights_service.overview() age-distribution query

Every SQL copy expands the same shape:

    TIMESTAMPDIFF(YEAR, dob, COALESCE(<trip start>, <now>))

This function makes that one SQL definition. Given a passenger and a trip it reads
the passenger's DATE_OF_BIRTH and the trip's start — COALESCE(MIN(DEPARTURE_DATETIME),
NOW()), exactly AK_V_TRIP_SUMMARY.START_DT with the app's "fall back to now while the
itinerary is unplanned" rule — and returns the integer age in years:

  AK_FN_AGE_AT_TRIP_START(p_passenger_id, p_trip_id) -> INT

Wired (D-034) into FOUR live SQL objects, one of each kind, so the function is the
single SQL source for the rule across the whole DB layer:
  * QUERY:     the admin Insights age-distribution query (services/insights_service.py),
               previously TIMESTAMPDIFF(YEAR, p.DATE_OF_BIRTH, COALESCE(v.START_DT,
               CURDATE())). Drives the age bars/histogram on #/staff/insights.
  * VIEW:      AK_V_GROUP_BALANCE's billable-adult (aged 5+) cabin-surcharge filter
               (migrate_views.py). Keeps its START_DT IS NOT NULL guard, so unplanned
               trips stay excluded — behaviour-neutral.
  * TRIGGER:   AK_TRG_OCCUPANCY_BED_COUNT (migrate_triggers.py), the §7 r2 bed-count
               rule on AK_CABIN_OCCUPANCY inserts.
  * PROCEDURE: AK_SP_BOOK_CABIN's per-occupant bed check (migrate_book_cabin_proc.py).
Every swap is behaviour-neutral: AK_V_TRIP_SUMMARY.START_DT IS MIN(DEPARTURE_DATETIME),
and NOW()/CURDATE() fall on the same calendar day, so the whole-year age is identical.

RUN ORDER: create this function FIRST. AK_V_GROUP_BALANCE references it, and MySQL
resolves a view's function references at CREATE VIEW time, so migrate_views.py will
fail unless the function already exists. (The trigger and proc bodies resolve routine
references at run time, so their order does not matter.) Conversely --down here while
the view still references the function leaves the view broken: drop/rebuild the
dependents, or re-point them inline, before dropping the function.

Characteristic is READS SQL DATA, NOT DETERMINISTIC: the result depends on table data
(and, only for a trip with no segments yet, on NOW()), so it is honestly not
deterministic. It never writes, so it is safe to call from a SELECT.

Idempotent (DROP FUNCTION IF EXISTS before CREATE). Sent via PyMySQL, which runs one
compound CREATE FUNCTION ... BEGIN ... END as a single statement, so no DELIMITER is
needed here (the mirror in AK_Project_Part1_mysql.sql uses DELIMITER $$ because that
file is loaded by the mysql CLI). Pass --down to drop it.

RDS note: creating a function needs log_bin_trust_function_creators = 1 (the master
user lacks SUPER and binlog is ON) — already set via a custom DB parameter group this
project (see [[rds-trigger-parameter]] / D-035).

Run from the care_backend directory so `config` (.env) loads:
    PYTHONPATH=. python scripts/migrate_age_fn.py          # create / replace
    PYTHONPATH=. python scripts/migrate_age_fn.py --down   # drop
"""
import sys

from config import settings
from utilities import db

FN_NAME = "AK_FN_AGE_AT_TRIP_START"

# One compound statement. Reads the passenger's DOB and the trip's first departure
# (COALESCE to NOW() while the itinerary is unplanned, matching AK_V_TRIP_SUMMARY.START_DT
# + the app's _trip_start_date), then returns the whole-year age at that start.
FN_DDL = """
CREATE FUNCTION AK_FN_AGE_AT_TRIP_START(
    p_passenger_id INT,
    p_trip_id      INT
)
RETURNS INT
READS SQL DATA
NOT DETERMINISTIC
BEGIN
    DECLARE v_dob   DATE;
    DECLARE v_start DATETIME;

    SELECT DATE_OF_BIRTH INTO v_dob
        FROM AK_PASSENGER WHERE PASSENGER_ID = p_passenger_id;

    -- Same start as AK_V_TRIP_SUMMARY.START_DT (MIN of the segments' departures),
    -- falling back to NOW() while the trip has no priced itinerary yet.
    SELECT COALESCE(MIN(DEPARTURE_DATETIME), NOW()) INTO v_start
        FROM AK_TRIP_SEGMENT WHERE TRIP_ID = p_trip_id;

    -- A missing passenger leaves v_dob NULL -> TIMESTAMPDIFF returns NULL, which is
    -- the honest answer (no age for a passenger that does not exist).
    RETURN TIMESTAMPDIFF(YEAR, v_dob, v_start);
END
"""


def up() -> None:
    print(f"Creating stored function {FN_NAME} in `{settings.DB_NAME}` on {settings.DB_HOST}")
    db.execute(f"DROP FUNCTION IF EXISTS {FN_NAME}")
    db.execute(FN_DDL.strip())
    print(f"  + {FN_NAME} created")
    print("Done (1 function).")


def down() -> None:
    print(f"Dropping stored function {FN_NAME} in `{settings.DB_NAME}`")
    db.execute(f"DROP FUNCTION IF EXISTS {FN_NAME}")
    print(f"  - {FN_NAME} dropped")
    print("Done.")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
