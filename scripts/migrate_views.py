"""Additive migration: §8 derived-value SQL VIEWS (bonus tier, D-034 — wired into live paths).

Part 1 declared the derived values (§8: trip nights, start/end port, group balance) as
"computed, never stored". So far they were computed in Python. This adds two read-only
VIEWS that move that math into SQL and are consumed by real request paths:

  AK_V_TRIP_SUMMARY   one row per trip: derived start/end datetime, NIGHTS, start & end
                      PORT names, and segment / priced-cabin / booked-cabin counts.
                      -> backs the passenger portal `/me/trips` list and trip_service reads.

  AK_V_GROUP_BALANCE  one row per group: cabins / packages / entertainment charge totals,
                      payments, refunds and BALANCE_DUE, faithfully replicating
                      booking_service.compute_group_statement's §8 math in SQL.
                      -> compute_group_statement sources its headline totals from it, so the
                         staff statement screen AND the passenger portal statement show the
                         SQL-computed numbers.

Views only read; no table or existing row is touched. Idempotent (CREATE OR REPLACE).
Pass --down to drop them.

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_views.py          # create / replace
    .venv/bin/python scripts/migrate_views.py --down   # drop
"""
import sys

from config import settings
from utilities import db

# --------------------------------------------------------------------------- #
# View definitions
# --------------------------------------------------------------------------- #

# Age at trip start >= 5 is TIMESTAMPDIFF(YEAR, dob, start_date) >= 5, which is exactly
# booking_service._age_on(dob, start) >= 5. NIGHTS = DATEDIFF(final arrival, embarkation
# departure), ignoring time of day, exactly like _trip_nights.

TRIP_SUMMARY = """
CREATE OR REPLACE VIEW AK_V_TRIP_SUMMARY AS
SELECT
    t.TRIP_ID,
    t.SHIP_ID,
    sh.SHIP_NAME,
    t.TRIP_NAME,
    seg.START_DT,
    seg.END_DT,
    CASE WHEN seg.START_DT IS NOT NULL AND seg.END_DT IS NOT NULL
         THEN DATEDIFF(seg.END_DT, seg.START_DT) END          AS NIGHTS,
    sp.PORT_ID                                                AS START_PORT_ID,
    sp.PORT_NAME                                              AS START_PORT_NAME,
    ep.PORT_ID                                                AS END_PORT_ID,
    ep.PORT_NAME                                              AS END_PORT_NAME,
    COALESCE(seg.SEGMENT_COUNT, 0)                            AS SEGMENT_COUNT,
    COALESCE(pr.PRICED_CABIN_COUNT, 0)                        AS PRICED_CABIN_COUNT,
    COALESCE(bk.BOOKED_CABIN_COUNT, 0)                        AS BOOKED_CABIN_COUNT
FROM AK_TRIP t
JOIN AK_SHIP sh ON sh.SHIP_ID = t.SHIP_ID
LEFT JOIN (
    SELECT TRIP_ID,
           MIN(DEPARTURE_DATETIME) AS START_DT,
           MAX(ARRIVAL_DATETIME)   AS END_DT,
           COUNT(*)                AS SEGMENT_COUNT,
           MIN(SEGMENT_SEQUENCE)   AS FIRST_SEQ,
           MAX(SEGMENT_SEQUENCE)   AS LAST_SEQ
    FROM AK_TRIP_SEGMENT
    GROUP BY TRIP_ID
) seg ON seg.TRIP_ID = t.TRIP_ID
LEFT JOIN AK_TRIP_SEGMENT fs ON fs.TRIP_ID = t.TRIP_ID AND fs.SEGMENT_SEQUENCE = seg.FIRST_SEQ
LEFT JOIN AK_PORT sp ON sp.PORT_ID = fs.PORT_ID
LEFT JOIN AK_TRIP_SEGMENT ls ON ls.TRIP_ID = t.TRIP_ID AND ls.SEGMENT_SEQUENCE = seg.LAST_SEQ
LEFT JOIN AK_PORT ep ON ep.PORT_ID = ls.PORT_ID
LEFT JOIN (
    SELECT TRIP_ID, COUNT(*) AS PRICED_CABIN_COUNT
    FROM AK_TRIP_STATEROOM GROUP BY TRIP_ID
) pr ON pr.TRIP_ID = t.TRIP_ID
LEFT JOIN (
    SELECT TRIP_ID, COUNT(*) AS BOOKED_CABIN_COUNT
    FROM AK_STATEROOM_BOOKING GROUP BY TRIP_ID
) bk ON bk.TRIP_ID = t.TRIP_ID
"""

GROUP_BALANCE = """
CREATE OR REPLACE VIEW AK_V_GROUP_BALANCE AS
SELECT
    g.GROUP_ID,
    g.TRIP_ID,
    COALESCE(ts.NIGHTS, 0)                                    AS NIGHTS,
    COALESCE(cab.CABINS_TOTAL, 0)                             AS CABINS_TOTAL,
    COALESCE(pkg.PACKAGES_TOTAL, 0)                           AS PACKAGES_TOTAL,
    COALESCE(ent.ENT_TOTAL, 0)                                AS ENTERTAINMENT_TOTAL,
    COALESCE(cab.CABINS_TOTAL, 0) + COALESCE(pkg.PACKAGES_TOTAL, 0)
        + COALESCE(ent.ENT_TOTAL, 0)                          AS CHARGES_TOTAL,
    COALESCE(pay.PAYMENTS_TOTAL, 0)                           AS PAYMENTS_TOTAL,
    COALESCE(pay.REFUNDS_TOTAL, 0)                            AS REFUNDS_TOTAL,
    COALESCE(cab.CABINS_TOTAL, 0) + COALESCE(pkg.PACKAGES_TOTAL, 0)
        + COALESCE(ent.ENT_TOTAL, 0)
        - COALESCE(pay.PAYMENTS_TOTAL, 0)
        + COALESCE(pay.REFUNDS_TOTAL, 0)                      AS BALANCE_DUE
FROM AK_GUEST_GROUP g
LEFT JOIN AK_V_TRIP_SUMMARY ts ON ts.TRIP_ID = g.TRIP_ID
-- Cabins: base x nights + per-pax (aged 5+ at trip start) surcharge x nights
LEFT JOIN (
    SELECT b.GROUP_ID,
           SUM(trm.PRICE_PER_NIGHT_USD * COALESCE(tsum.NIGHTS, 0)
               + COALESCE(trm.EXTRA_PRICE_PER_PAX_NIGHT, 0)
                 * COALESCE(occ.CNT5, 0) * COALESCE(tsum.NIGHTS, 0)) AS CABINS_TOTAL
    FROM AK_STATEROOM_BOOKING b
    JOIN AK_TRIP_STATEROOM trm
      ON trm.TRIP_ID = b.TRIP_ID AND trm.STATEROOM_ID = b.STATEROOM_ID
    JOIN AK_V_TRIP_SUMMARY tsum ON tsum.TRIP_ID = b.TRIP_ID
    LEFT JOIN (
        SELECT o.TRIP_ID, o.STATEROOM_ID, COUNT(*) AS CNT5
        FROM AK_CABIN_OCCUPANCY o
        JOIN AK_V_TRIP_SUMMARY tst ON tst.TRIP_ID = o.TRIP_ID
        -- Billable adults = guests aged 5+ at trip start, via the shared UDF
        -- (AK_FN_AGE_AT_TRIP_START, D-038). The START_DT IS NOT NULL guard stays
        -- so unplanned trips are still excluded (function would else fall back to
        -- NOW()) - behaviour-neutral vs the old inline TIMESTAMPDIFF.
        WHERE tst.START_DT IS NOT NULL
          AND AK_FN_AGE_AT_TRIP_START(o.PASSENGER_ID, o.TRIP_ID) >= 5
        GROUP BY o.TRIP_ID, o.STATEROOM_ID
    ) occ ON occ.TRIP_ID = b.TRIP_ID AND occ.STATEROOM_ID = b.STATEROOM_ID
    GROUP BY b.GROUP_ID
) cab ON cab.GROUP_ID = g.GROUP_ID
-- Packages held by this group's members on this group's trip (PER_NIGHT x nights else once)
LEFT JOIN (
    SELECT gm.GROUP_ID,
           SUM(CASE WHEN pk.PRICING_UNIT = 'PER_NIGHT'
                    THEN pk.PRICE_USD * COALESCE(tsum.NIGHTS, 0)
                    ELSE pk.PRICE_USD END) AS PACKAGES_TOTAL
    FROM AK_PASSENGER_PACKAGE pp
    JOIN AK_GROUP_MEMBER gm ON gm.PASSENGER_ID = pp.PASSENGER_ID
    JOIN AK_GUEST_GROUP grp ON grp.GROUP_ID = gm.GROUP_ID AND grp.TRIP_ID = pp.TRIP_ID
    JOIN AK_PACKAGE pk ON pk.PACKAGE_ID = pp.PACKAGE_ID
    JOIN AK_V_TRIP_SUMMARY tsum ON tsum.TRIP_ID = pp.TRIP_ID
    GROUP BY gm.GROUP_ID
) pkg ON pkg.GROUP_ID = g.GROUP_ID
-- Entertainment: fees actually applied at check-in (NULL = not charged yet)
LEFT JOIN (
    SELECT r.GROUP_ID, SUM(COALESCE(rg.FEE_APPLIED_USD, 0)) AS ENT_TOTAL
    FROM AK_ENT_RESERVATION r
    JOIN AK_ENT_RESERVATION_GUEST rg ON rg.RESERVATION_ID = r.RESERVATION_ID
    GROUP BY r.GROUP_ID
) ent ON ent.GROUP_ID = g.GROUP_ID
-- Payments vs refunds (a refund hands money back, so it adds to the balance)
LEFT JOIN (
    SELECT GROUP_ID,
           SUM(CASE WHEN PAYMENT_TYPE <> 'REFUND' THEN AMOUNT_USD ELSE 0 END) AS PAYMENTS_TOTAL,
           SUM(CASE WHEN PAYMENT_TYPE =  'REFUND' THEN AMOUNT_USD ELSE 0 END) AS REFUNDS_TOTAL
    FROM AK_PAYMENT
    GROUP BY GROUP_ID
) pay ON pay.GROUP_ID = g.GROUP_ID
"""

VIEWS = [
    ("AK_V_TRIP_SUMMARY", TRIP_SUMMARY),
    ("AK_V_GROUP_BALANCE", GROUP_BALANCE),  # depends on AK_V_TRIP_SUMMARY, so create it second
]


def up() -> None:
    print(f"Creating §8 views in `{settings.DB_NAME}` on {settings.DB_HOST}")
    for name, ddl in VIEWS:
        db.execute(ddl)
        print(f"  + {name} created / replaced")
    print("Done.")


def down() -> None:
    print(f"Dropping §8 views in `{settings.DB_NAME}`")
    for name, _ in reversed(VIEWS):
        db.execute(f"DROP VIEW IF EXISTS {name}")
        print(f"  - {name} dropped")
    print("Done.")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
